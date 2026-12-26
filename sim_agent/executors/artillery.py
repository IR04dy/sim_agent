"""The load executor: Artillery 2, driven by configuration and data files only.

What the S0 trial settled, and this module holds to:

- Every configuration sets a connection pool. Without one the Node process dies at 300 requests a
  second and above on this machine.
- followRedirect is false on every request. The default follows redirects.
- No processor, no custom function, no plugin outside ALLOWED_PLUGINS, no flag that sends results to a
  cloud. assert_no_code refuses a configuration that has any, whatever produced it.
- Artillery chooses which request each arrival sends, by weight, and splits rows across its worker
  threads. The compiled plan is the same for the same scenario and seed. The order of requests is not.
- Rates are whole numbers, and the cap on requests in flight is not below the worker count.

Random choices a scenario asks for (pick, int) are made here at compile time with the seed and
written as data rows, so the engine knows every value that can be sent before anything is.
"""

import csv
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
from pathlib import Path
from typing import Callable

import yaml

from ..connectors.http import STRESS_IN_FLIGHT
from ..engine import inputs
from ..engine.limits import Limits
from ..engine.windows import Window, from_report
from ..guardrails.scope import Origin, ScopeError
from ..protocol import units
from ..protocol.model import Scenario, method_of, parse_template, path_of, placeholders
from ..protocol.validate import Issue, _safe_segment
from .base import Compiled
from .process import Child

ROOT = Path(__file__).resolve().parents[2] / "tools" / "artillery"
ENTRY = ROOT / "node_modules" / "artillery" / "bin" / "run"
ROWS = 2000                 # data rows written for a run; they repeat when a run sends more
POOL = 50                   # connections each worker thread keeps and reuses
REQUEST_TIMEOUT = 10        # seconds
USER_AGENT = "marsad-sim-agent/0.1"
ALLOWED_PLUGINS = {"metrics-by-endpoint"}
# All the child is given of this process's environment. A template that ever slipped through finds no secret here.
ENV_KEEP = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
# Keys that load code, read the environment, or change where a run goes. None may appear anywhere.
FORBIDDEN_KEYS = {
    "processor", "function", "beforeRequest", "afterResponse", "beforeScenario", "afterScenario", "before", "after",
    "engines", "environments", "includeFiles", "bundling", "tls", "variables", "ensure", "options", "loop", "parallel",
}
_COLUMN = re.compile(r"\{\{ c\d+ \}\}")
# The one value that is not in the files: the stored credential. The child finds it in its environment, under this name only.
CREDENTIAL_VARIABLE = "SIM_AGENT_CREDENTIAL"
_CREDENTIAL = "{{ $env." + CREDENTIAL_VARIABLE + " }}"


def workers() -> int:
    """The worker threads Artillery starts: one for each processor but one."""
    return max(1, (os.cpu_count() or 2) - 1)


def assert_no_code(config: dict) -> None:
    """Refuses a configuration that could run code, read the environment or leave the plan."""
    plugins = set((config.get("config") or {}).get("plugins") or {})
    if plugins - ALLOWED_PLUGINS:
        raise ValueError(f"Plugin not allowed: {sorted(plugins - ALLOWED_PLUGINS)}")

    def walk(node: object, where: str, structure: bool = True) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if "{{" in str(key) or "}}" in str(key):
                    raise ValueError(f"Template in a field name at {where}: {key!r}")
                # Inside a body, a query or headers the keys are the scenario's own data, not configuration.
                if structure and key in FORBIDDEN_KEYS:
                    raise ValueError(f"Key not allowed in a compiled configuration: {where}.{key}")
                walk(value, f"{where}.{key}", structure and key not in ("json", "qs", "headers"))
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{where}[{i}]", structure)
        elif node == _CREDENTIAL and where.startswith(".config.http.defaults.headers."):
            pass
        elif isinstance(node, str) and ("{{" in node or "}}" in node) and _COLUMN.sub("", node).count("{") + _COLUMN.sub("", node).count("}"):
            raise ValueError(f"Template not written by the compiler at {where}: {node!r}")

    walk(config, "")
    for i, scenario in enumerate(config.get("scenarios") or []):
        for step in scenario.get("flow") or []:
            for verb, request in step.items():
                if verb not in ("get", "post", "put", "patch", "delete", "head") or request.get("followRedirect") is not False:
                    raise ValueError(f"scenarios[{i}]: every step is one request with followRedirect false")
    http = (config.get("config") or {}).get("http") or {}
    if not http.get("pool"):
        raise ValueError("config.http.pool must be set")


class _Columns:
    """Gives each changing value a column, in one of two files: numbers (read as numbers) and text (read as text)."""

    def __init__(self, scenario: Scenario, seed: int):
        self._data, self._rng = scenario.data, random.Random(seed)
        self.typed: list[list] = []
        self.text: list[list] = []
        self.names: dict = {}

    def use(self, value: object) -> object:
        """A plain value comes back as it is. A template comes back as the reference to its column."""
        parsed = parse_template(value) if isinstance(value, str) else None
        if parsed is None:
            return value
        function, arguments = parsed
        if function == "int":
            values, numeric = [self._rng.randint(arguments[0], arguments[1]) for _ in range(ROWS)], True
        else:
            items = self._data[arguments[0]]
            values = [items[j % len(items)] for j in range(ROWS)] if function == "seq" else [self._rng.choice(items) for _ in range(ROWS)]
            numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in items)
        name = f"c{len(self.typed) + len(self.text)}"
        (self.typed if numeric else self.text).append([name, values])
        return "{{ " + name + " }}"

    def walk(self, node: object) -> object:
        # Keys in sorted order, so two spellings of one scenario compile to the same plan.
        if isinstance(node, dict):
            return {k: self.walk(v) for k, v in sorted(node.items())}
        if isinstance(node, list):
            return [self.walk(v) for v in node]
        return self.use(node)

    @staticmethod
    def write(columns: list[list], path: Path) -> None:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        for row in zip(*(values for _, values in columns)):
            writer.writerow(row)
        path.write_bytes(buffer.getvalue().encode("utf-8"))


def _weights(s: Scenario, wrong: int) -> list[int]:
    """One weight for each request and each wrong input. Artillery builds a table of a hundred places for each unit of
    weight, so every wrong input weighs the least that keeps the proportions, and the ordinary requests share the rest."""
    own = [r.weight for r in s.requests]
    if not wrong:
        return own
    share, total = units.percent_value(s.inputs.share), sum(own)
    if share >= 100:
        return [0] * len(own) + [1] * wrong
    rest = wrong * (100 - share) / share
    scale = max(1, math.ceil(400 / rest))
    return [max(1, round(rest * scale * w / total)) for w in own] + [scale] * wrong


def _path_values(scenario: Scenario, value: object) -> list:
    parsed = parse_template(value) if isinstance(value, str) else None
    if parsed is None:
        return [value]
    if parsed[0] == "int":
        return sorted(set(parsed[1]))       # whole numbers are always safe in a path: the ends stand for the range
    return list(dict.fromkeys(scenario.data[parsed[1][0]]))


class Artillery:
    name = "artillery"

    def __init__(self, node: str | None = None):
        self._node = node or shutil.which("node")
        package = ROOT / "node_modules" / "artillery" / "package.json"
        self.version = json.loads(package.read_text(encoding="utf-8"))["version"] if package.exists() else "not installed"

    @property
    def min_in_flight(self) -> int:
        """A cap on requests in flight below the worker count loses arrivals without counting them (S0 trial)."""
        return workers()

    @property
    def installed(self) -> bool:
        return bool(self._node) and ENTRY.exists()

    # ── What it can run ──────────────────────────────────────────────
    def supports(self, s: Scenario) -> list[Issue]:
        out = []
        for i, phase in enumerate(s.load.phases):
            for key, rate in (("arrivals", phase.arrivals), ("from", phase.from_), ("to", phase.to)):
                if rate is not None and units.rate_value(rate) != int(units.rate_value(rate)):
                    out.append(Issue(f"load.phases[{i}].{key}", "unsupported.rate", "The load executor sends whole numbers of requests a second. Use 1/s or more, with no fraction."))
        used = set()
        for where, node in [(f"requests[{i}]", [r.params, r.query, r.body]) for i, r in enumerate(s.requests)]:
            stack = [node]
            while stack:
                item = stack.pop()
                if isinstance(item, dict):
                    stack.extend(item.values())
                elif isinstance(item, list):
                    stack.extend(item)
                elif isinstance(item, str) and (parsed := parse_template(item)) and parsed[0] in ("pick", "seq"):
                    used.add(parsed[1][0])
        for name in sorted(used):
            items = s.data.get(name, [])
            numbers = [isinstance(v, (int, float)) and not isinstance(v, bool) for v in items]
            if any(isinstance(v, bool) for v in items) or (any(numbers) and not all(numbers)):
                out.append(Issue(f"data.{name}", "unsupported.value", "A list used by a template holds numbers only or text only. The load executor cannot keep the type of true and false, or of a mix."))
        return out

    # ── Compile ──────────────────────────────────────────────────────
    def compile(self, s: Scenario, origin: Origin, limits: Limits, seed: int, folder: Path, credential: str | None = None) -> Compiled:
        """credential is the name of the header that carries the stored credential. Its value is not known here."""
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        columns = _Columns(s, seed)
        # The cap covers everything in flight, so the stress pattern's share is taken off the load's.
        cap = int(limits.max_in_flight) - (STRESS_IN_FLIGHT if s.stress else 0)
        phases = []
        for phase in s.load.phases:
            entry = {"name": phase.name, "duration": phase.seconds, "arrivalRate": int(phase.start_rate)}
            if phase.is_change:
                entry["rampTo"] = int(phase.end_rate)
            entry["maxVusers"] = cap
            phases.append(entry)

        scenarios, ids, addresses = [], {}, 0
        wrong = inputs.variants(s)
        weights = _weights(s, len(wrong))
        for i, (rid, request) in enumerate([(f"r{i}", r) for i, r in enumerate(s.requests)] + [(v.id, v.changed) for v in wrong]):
            if i < len(s.requests):
                ids[i] = rid
            path = path_of(request.call)
            # Every address this request can produce is built and checked before anything is sent.
            names = placeholders(request.call)
            # A value is one path segment, so it is enough to check each value of each placeholder once.
            choices = {name: _path_values(s, request.params[name]) for name in names}
            first = {name: values[0] for name, values in choices.items()}
            for filled in [first] + [{**first, name: value} for name, values in choices.items() for value in values[1:]]:
                concrete = path
                for name, value in filled.items():
                    if not _safe_segment(value):
                        raise ScopeError(f"Not safe in a path: {value!r}")
                    concrete = concrete.replace("{" + name + "}", str(value))
                origin.join(concrete)
                addresses += 1
            for name in names:
                path = path.replace("{" + name + "}", str(columns.use(request.params[name])))
            step: dict = {"url": path, "name": rid, "followRedirect": False}
            if request.query:
                step["qs"] = {k: columns.use(v) for k, v in sorted(request.query.items())}
            if request.headers:
                step["headers"] = dict(sorted(request.headers.items()))
            if request.body is not None:
                step["json"] = columns.walk(request.body)
            scenarios.append({"name": rid, "weight": weights[i], "flow": [{method_of(request.call).lower(): step}]})

        payload, files = [], {}
        for name, group, cast in (("numbers.csv", columns.typed, True), ("text.csv", columns.text, False)):
            if group:
                _Columns.write(group, folder / name)
                payload.append({"path": name, "fields": [column for column, _ in group], "order": "sequence", "cast": cast, "skipHeader": False})
                files[name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()

        config: dict = {
            "config": {
                "target": origin.url,
                "http": {"timeout": REQUEST_TIMEOUT, "pool": POOL, "defaults": {"headers": {"user-agent": USER_AGENT}}},
                "plugins": {"metrics-by-endpoint": {"useOnlyRequestNames": True}},
                "phases": phases,
            },
            "scenarios": scenarios,
        }
        if payload:
            config["config"]["payload"] = payload
        if credential:
            config["config"]["http"]["defaults"]["headers"][credential.lower()] = _CREDENTIAL
        assert_no_code(config)
        text = yaml.safe_dump(config, sort_keys=False, allow_unicode=True, width=200)
        (folder / "test.yml").write_bytes(text.encode("utf-8"))
        files["test.yml"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        digest = hashlib.sha256(json.dumps({"executor": self.name, "version": self.version, "files": files}, sort_keys=True).encode("utf-8")).hexdigest()
        (folder / "report.json").unlink(missing_ok=True)
        return Compiled(digest, folder, files, ids, addresses, tuple(v.to_dict() for v in wrong))

    # ── Run ──────────────────────────────────────────────────────────
    def start(self, compiled: Compiled, on_line: Callable[[str], None], credential: str | None = None) -> Child:
        if not self.installed:
            raise RuntimeError("Artillery is not installed. Run: npm ci --ignore-scripts in sim_agent/tools/artillery")
        # Re-read what will run: the file on disk must still be the plan that was compiled and checked.
        for name, expected in compiled.files.items():
            if hashlib.sha256((compiled.folder / name).read_bytes()).hexdigest() != expected:
                raise RuntimeError(f"{name} changed on disk after it was checked.")
        text = (compiled.folder / "test.yml").read_bytes()
        assert_no_code(yaml.safe_load(text))
        env = {k: v for k, v in os.environ.items() if k.upper() in ENV_KEEP}
        env.update({"ARTILLERY_DISABLE_TELEMETRY": "true", "NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "FORCE_COLOR": "0", "NO_PROXY": "*"})
        if credential is not None:
            env[CREDENTIAL_VARIABLE] = credential
        # Only these arguments, ever. --record, --key, --dotenv, --overrides, --environment, --target, --variables and --platform are never passed.
        return Child([self._node, str(ENTRY), "run", "test.yml", "--output", "report.json"], str(compiled.folder), env, on_line, str(compiled.folder / "console.log"))

    def windows(self, compiled: Compiled) -> list[Window] | None:
        report = compiled.folder / "report.json"
        if not report.exists():
            return None
        try:
            return from_report(json.loads(report.read_text(encoding="utf-8")))
        except (ValueError, KeyError):
            return None
