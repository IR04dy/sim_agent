"""What the simulation Marsad shows, read while a run goes on, and the verdict on what it should have shown.

The engine is an agent of that Marsad (F24): it reads over the Model Context Protocol with a key of its own, and
only the incidents and measurements of the services a Governor granted it. It can change nothing there.

Only new or changed readings are kept, with the run, so a verdict can be reviewed after the simulation Marsad was
cleared. A missing reading is a gap. It is never counted as "nothing happened".
"""

import json
import threading
import time
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from ..protocol import units
from ..protocol.model import MarsadAssertion, Scenario
from ..protocol.say import Why
from .assertions import FAILED, NOT_EVALUABLE, PASSED, Result

TOOLS = {"incidents": {"number", "stage", "severity", "detectedAt", "recoveredAt"}, "measurements": {"state", "measuredAt", "band", "gate", "silentSince", "allowedPpm"}}
PER_MINUTE = 24             # readings a minute in all: below what Marsad allows one agent
SETTLE = 180                # seconds after the load in which the last of it must have been measured
GATES = ("pass", "review", "freeze")
LATE = 30_000               # an event read this long after its deadline still counts, if Marsad dates it before the deadline


class PlaneError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Plane:
    """The simulation Marsad. Loopback only: the key and the facts travel unencrypted."""

    def __init__(self, url: str, key: str, timeout: float = 10):
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1") or parts.path not in ("", "/") or parts.query or parts.username:
            raise ValueError("The simulation Marsad's address is http on this machine, such as http://127.0.0.1:5420.")
        self._client = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=timeout, trust_env=False, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    def _ask(self, method: str, params: dict) -> dict:
        try:
            answer = self._client.post("/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        except httpx.HTTPError:
            raise PlaneError("unreachable") from None
        if answer.status_code == 401:
            raise PlaneError("key")
        try:
            result = answer.json()["result"]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise PlaneError("answer") from None
        return result if isinstance(result, dict) else {}

    def hello(self) -> dict:
        """Which build this is and which rules are in force, as digests."""
        info = self._ask("initialize", {"protocolVersion": "2025-06-18"}).get("serverInfo") or {}
        return {"build": str(info.get("version", ""))[:100], "rules": str(info.get("rules", ""))[:100]}

    def missing(self, services) -> list[str]:
        """Which readings were not granted, as tool:service."""
        tools = {t.get("name"): (((t.get("inputSchema") or {}).get("properties") or {}).get("service") or {}).get("enum") or [] for t in self._ask("tools/list", {}).get("tools") or []}
        return [f"{tool}:{service}" for tool in TOOLS for service in services if service not in tools.get(tool, [])]

    def _tool(self, name: str, arguments: dict) -> dict:
        result = self._ask("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError") or not isinstance(result.get("structuredContent"), dict):
            text = ((result.get("content") or [{}])[0] or {}).get("text", "")
            raise PlaneError(str(text).removeprefix("Refused: ")[:40] or "answer")
        return result["structuredContent"]

    def read(self, service: str) -> dict:
        m = self._tool("measurements", {"service": service})
        band = m.get("band")
        return {
            "service": service, "state": m.get("state"), "measured_at": _ms(m.get("measuredAt")), "band": band if isinstance(band, int) and band >= 0 else None,
            "gate": m.get("gate") if m.get("gate") in GATES else None, "silent_since": _ms(m.get("silentSince")), "allowed_ppm": m.get("allowedPpm"),
            "incidents": [{"number": str(i.get("number"))[:40], "stage": i.get("stage"), "severity": i.get("severity"), "detected_at": _ms(i.get("detectedAt")), "recovered_at": _ms(i.get("recoveredAt"))}
                          for i in self._tool("incidents", {"service": service, "days": 2}).get("incidents") or []],
        }


def _ms(text: object) -> int | None:
    try:
        return int(datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() * 1000) if text else None
    except ValueError:
        return None


def is_open(incident: dict) -> bool:
    return incident["stage"] not in ("resolved", "reviewed")


class Watch(threading.Thread):
    """Reads every service in turn until it is told to stop. The first round is taken before the load starts."""

    def __init__(self, plane: Plane, services, keep=None):
        super().__init__(daemon=True)
        self._plane, self.services, self._keep = plane, tuple(services), keep or (lambda o: None)
        self.seen: list[dict] = []
        self._last: dict = {}
        self._halt = threading.Event()
        self.every = max(5.0, 60 * 2 * len(self.services) / PER_MINUTE)

    def round(self) -> None:
        for service in self.services:
            if self._halt.is_set():
                return
            try:
                got = self._plane.read(service)
            except PlaneError as e:
                got = {"service": service, "error": e.code}
            observation = {"at": int(time.time() * 1000), **got}
            # What was measured again and stayed the same adds only a newer time.
            same = json.dumps(got, sort_keys=True)
            if self._last.get(service) != same:
                self._last[service] = same
                self._keep(observation)
            self.seen.append(observation)

    def run(self) -> None:
        while not self._halt.wait(self.every):
            self.round()

    def stop(self) -> None:
        self._halt.set()

    def of(self, service: str) -> list[dict]:
        return [o for o in list(self.seen) if o["service"] == service and "error" not in o]

    def measured_until(self, service: str) -> int:
        return max((o["measured_at"] or 0 for o in self.of(service)), default=0)


def _services(a: MarsadAssertion, watch: Watch) -> tuple:
    return (a.service,) if a.service else watch.services


def starting_problem(a: MarsadAssertion, first: dict) -> str | None:
    """Why this can not be decided, given what Marsad shows before the start. first: service -> reading or None."""
    services = [a.service] if a.service else list(first)
    if any(first.get(s) is None for s in services):
        blind = [s for s in services if first.get(s) is None]
        return Why("The simulation Marsad could not be read for: " + ", ".join(blind) + ".", "unread", *blind)
    if a.observe == "incident" and a.opens:
        already = [i["number"] for s in services for i in first[s]["incidents"] if is_open(i)]
        if len([s for s in services if any(is_open(i) for i in first[s]["incidents"])]) == len(services):
            return Why(f"An incident is already open ({', '.join(already)}), and Marsad does not open a second one for the same service. Resolve it in the simulation Marsad first.", "already_open", *already)
    if a.observe == "band" and a.reaches is not None and any((first[s]["band"] or 0) >= a.reaches for s in services):
        return Why(f"The band is already at {a.reaches} or above before the start.", "band_before")
    if a.observe == "gate" and a.reaches is not None and any(first[s]["gate"] and GATES.index(first[s]["gate"]) >= GATES.index(a.reaches) for s in services):
        return Why(f"The gate is already at {a.reaches} or beyond before the start.", "gate_before")
    if a.observe == "band" and a.stays_below is not None and any((first[s]["band"] or 0) >= a.stays_below for s in services):
        return Why(f"The band is not below {a.stays_below} before the start.", "band_before")
    if a.observe == "gate" and a.stays is not None and any(first[s]["gate"] and first[s]["gate"] != a.stays for s in services):
        return Why(f"The gate is not at {a.stays} before the start.", "gate_before")
    return None


def anchor_ms(a: MarsadAssertion, start: int, phases: dict, breach: int | None) -> int | None:
    if a.of is None or a.of == "run start":
        return start
    return breach if a.of == "first breach" else phases.get(a.of[6:-6])


def deadline(s: Scenario, start: int, end: int, phases: dict, breach: int | None) -> int:
    """When the last thing that can still happen has happened or not."""
    last = end
    for a in s.assert_.marsad:
        at = anchor_ms(a, start, phases, breach)
        if a.within and at is not None:
            last = max(last, at + units.duration_seconds(a.within) * 1000 + LATE)
    return last


def _event(a: MarsadAssertion, o: dict, start: int, known: set) -> int | None:
    """The moment this reading says the thing happened, or None when it says it has not."""
    if a.observe == "incident":
        times = [i["detected_at"] for i in o["incidents"] if i["number"] not in known and i["detected_at"] and i["detected_at"] >= start - 1000]
        return min(times, default=None)
    if a.observe == "silence":
        return o["at"] if o["silent_since"] and o["at"] >= start else None
    if (o["measured_at"] or 0) < start:
        return None
    if a.observe == "band":
        level = a.reaches if a.reaches is not None else a.stays_below
        return o["measured_at"] if o["band"] is not None and o["band"] >= level else None
    if a.reaches is not None:
        return o["measured_at"] if o["gate"] and GATES.index(o["gate"]) >= GATES.index(a.reaches) else None
    return o["measured_at"] if o["gate"] and o["gate"] != a.stays else None


def evaluate(s: Scenario, watch: Watch, first: dict, start: int, end: int, phases: dict, breach: int | None) -> list[Result]:
    """start and end of the load, and the start of each phase, in milliseconds."""
    results = []
    for a in s.assert_.marsad:
        record = a.model_dump(exclude_none=True)

        def say(outcome: str, reason: str | None = None, **evidence) -> None:
            results.append(Result(record, outcome, reason, evidence))

        problem = starting_problem(a, first)
        if problem:
            say(NOT_EVALUABLE, problem)
            continue
        at = anchor_ms(a, start, phases, breach)
        if at is None:
            say(NOT_EVALUABLE, Why("No expectation of the system was broken, so there is no first breach to count from.", "no_breach") if a.of == "first breach" else Why("This phase did not start.", "no_phase"))
            continue
        until = at + units.duration_seconds(a.within) * 1000 if a.within else None
        services = _services(a, watch)
        found = []
        for service in services:
            known = {i["number"] for i in first[service]["incidents"]}
            for o in watch.of(service):
                happened = _event(a, o, start, known)
                if happened is not None:
                    numbers = [i["number"] for i in o["incidents"] if i["number"] not in known] if a.observe == "incident" else []
                    found.append((happened, service, o, numbers))
                    break
        found.sort(key=lambda f: f[0])
        hit = next((f for f in found if until is None or f[0] <= until), None)
        seen = {service: watch.measured_until(service) for service in services}
        if a.expects_event:
            if hit:
                happened, service, o, numbers = hit
                say(PASSED, service=service, happened_at=happened, detection_seconds=max(0, round((happened - at) / 1000)), read_at=o["at"], **({"incident": numbers[0]} if numbers else {}))
            elif a.observe != "silence" and max(seen.values()) <= at:
                say(NOT_EVALUABLE, Why("The simulation Marsad measured nothing after this point, so it could not have seen it.", "unmeasured"), measured_until=max(seen.values()), pending=True)
            elif not any(o["at"] >= until for service in services for o in watch.of(service)):
                say(NOT_EVALUABLE, Why("Reading the simulation Marsad ended before the time was over.", "read_ended"), pending=True)
            else:
                # Marsad adds a new fault to an incident that is open already. Where one was, no second one opens, and that is no miss.
                already = [i["number"] for service in services for i in first[service]["incidents"] if is_open(i)] if a.observe == "incident" else []
                if already and not found:
                    say(NOT_EVALUABLE, Why(f"An incident is already open ({', '.join(already)}), and Marsad does not open a second one for the same service. Resolve it in the simulation Marsad first.", "already_open", *already))
                    continue
                late = f" It happened {round((found[0][0] - at) / 1000)} seconds after it." if found else ""
                say(FAILED, Why(f"It did not happen within {a.within} of {a.of}.{late}", "not_in_time", a.within), measured_until=max(seen.values()))
        elif hit:
            happened, service, o, numbers = hit
            say(FAILED, Why(f"It happened for {service}, {round((happened - start) / 1000)} seconds after the start.", "happened", service), service=service, happened_at=happened, **({"incident": numbers[0]} if numbers else {}))
        else:
            # That nothing happened is known only where Marsad was measuring to the end.
            needed = min(end, until) if until else end
            blind = [service for service in services if seen[service] < needed and a.observe != "silence"] or [service for service in services if not watch.of(service)]
            if blind:
                say(NOT_EVALUABLE, Why("The simulation Marsad did not measure to the end of the load for: " + ", ".join(blind) + ".", "blind", *blind))
            else:
                say(PASSED, measured_until=min(seen.values()))
    return results
