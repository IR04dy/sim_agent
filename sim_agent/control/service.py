"""Everything a person can ask of the engine, with every rule enforced here.

submit a scenario, or have the local model draft one from words -> plan it -> approve the plan -> start a run with that approval -> stop it

The interface (api.py) adds who is asking and nothing else. A console that hides a button, or fails to,
changes nothing here. Each change and each refusal is an audit entry.
"""

import hashlib
import json
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from ..authoring import draft as authoring
from ..authoring import exam, library, suggest
from ..engine import compare, observer, planner
from ..engine.limits import Limits, lowest
from ..engine.planner import compile_plan
from ..engine.runner import Runner
from ..engine.windows import Window
from ..guardrails import registry
from ..guardrails.settings import Settings
from ..guardrails.vault import Vault
from ..protocol import units
from ..protocol import canonical_json, digest, summarize, to_yaml, validate_data, validate_text
from ..protocol.render import sentence
from ..protocol.say import Why, arabic, why_of
from ..protocol.validate import Issue
from ..store.db import Store
from . import schedule

RECENT_SECONDS = 600
JOBS = 50                   # drafts whose result is remembered for the page that asked
LACKS = {"no_requests": "Nothing says what to ask of this target. Write one document for it, or add a GET call without a value to its registration.",
         "no_write": "This test needs a request that sends something, such as an order. No scenario of this target has one."}
_CREDENTIAL = re.compile(r"^[a-z][a-z0-9-]{1,63}\Z")
_HEADER = re.compile(r"^[a-z][a-z0-9-]{0,63}\Z")
_NOT_A_CREDENTIAL = frozenset({"host", "content-length", "content-type", "transfer-encoding", "connection", "upgrade", "te", "trailer", "user-agent", "expect"})


@dataclass(frozen=True)
class Actor:
    name: str
    roles: frozenset
    authenticated_at: float = 0.0


class Refused(Exception):
    def __init__(self, status: int, code: str, message: str, issues: list | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.issues = status, code, message, issues or []

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "message_ar": arabic(self.code), "issues": [_plain(i) for i in self.issues]}


def _plain(i: Issue) -> dict:
    return {"path": i.path, "rule": i.rule, "message": i.message, "message_ar": arabic(i.rule, i.values)}


def _reason_ar(why: dict | None) -> str | None:
    return arabic(why["code"], why["values"]) if why else None


def _origin(data: dict) -> str:
    """The address a target's requests go to, without its path."""
    parts = urlsplit(str(data.get("base_url", "")))
    return f"{parts.scheme}://{parts.netloc}".lower()


def binding_of(scenario: str, target: registry.Target, limits: dict, seed: int, compiled: str) -> str:
    """What an approval is bound to. Change any of it and the approval no longer fits."""
    return hashlib.sha256(json.dumps([scenario, registry.to_data(target), target.revision, limits, seed, compiled], sort_keys=True).encode("utf-8")).hexdigest()


class Service:
    def __init__(self, store: Store, executor, home: str | Path, settings: Settings = Settings(), gateway=None, examined: bool = False):
        self.store, self.executor, self.home, self.settings = store, executor, Path(home), settings
        self.gateway = gateway          # None: no drafting. Everything else works the same.
        self._examined = examined       # the scoring itself: it drafts before there is a score
        self._drafting = threading.Lock()
        self._scoring: dict | None = None        # {done, of} while the model is being scored
        self._score_stop = threading.Event()
        self.practice = None            # the practice shop's switch, set by the program that starts the engine: (slow_ms or None) -> slow_ms
        self.vault = Vault(self.home)
        self._plane: tuple | None = None
        self._jobs: dict = {}
        self._clock_stop = threading.Event()
        self._pruned_at = 0.0
        self._runner: Runner | None = None
        self._thread: threading.Thread | None = None
        self._live: dict = {}
        self._lock = threading.Lock()
        self.recovered = store.recover()

    # ── Who may ──────────────────────────────────────────────────────
    def _need(self, actor: Actor, role: str, action: str, recent: bool = False) -> None:
        if role not in actor.roles:
            self._deny(actor, action, Refused(403, "role", f"This needs the {role} role."))
        if recent and not 0 <= time.time() - actor.authenticated_at <= RECENT_SECONDS:
            self._deny(actor, action, Refused(428, "reauthenticate", "This needs a sign-in from the last 10 minutes."))

    def _deny(self, actor: Actor, action: str, refused: Refused, subject: str = "-") -> None:
        self.store.audit(actor.name, "refused", subject, {"action": action, "code": refused.code, "rules": sorted({i.rule for i in refused.issues})})
        raise refused

    # ── Limits from Marsad's rules ───────────────────────────────────
    LIMITS = ("max_arrivals", "max_duration", "max_requests", "max_in_flight")

    @property
    def engine_max(self) -> Limits:
        """The highest any run may use: the four rules of Marsad as last sent, and never above the engine's own hard maximum."""
        fact = self.store.fact("limits")
        return lowest(Limits(float(fact["data"]["max_arrivals"]), *(int(fact["data"][k]) for k in self.LIMITS[1:])), self.settings.hard) if fact else self.settings.engine_max

    def _rules(self) -> Settings:
        return replace(self.settings, engine_max=self.engine_max)

    def set_limits(self, actor: Actor, values: dict) -> dict:
        """Marsad sends its four rules when it starts the engine and when one changes. The next plan uses them; an approval that relied on a higher one no longer fits."""
        self._need(actor, "Admin", "limits.save", recent=True)
        if set(values) != set(self.LIMITS) or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < 1e12 for v in values.values()):
            self._deny(actor, "limits.save", Refused(422, "limits", "Give a number above 0 for each of the four limits."))
        before = self.store.fact("limits")
        if before is None or before["data"] != values:
            self.store.save_fact("limits", values, actor.name)
            self.store.audit(actor.name, "limits.saved", "limits", {"before": before["data"] if before else None, "after": values})
        return self.engine_max.to_dict()

    # ── Targets ──────────────────────────────────────────────────────
    def targets(self, actor: Actor) -> list[dict]:
        self._need(actor, "Operator", "targets.read")
        return [{**r["data"], "revision": r["revision"], "credentials": self._credentials(r["data"]["id"])} for r in self.store.targets()]

    def save_target(self, actor: Actor, data: dict, revision: int | None = None) -> dict:
        """Registers a target (revision None) or changes one, naming the revision the change was made from."""
        self._need(actor, "Admin", "target.save", recent=True)
        target, issues = registry.read(data, self._rules())
        if target is None:
            self._deny(actor, "target.save", Refused(422, "registration", "This target cannot be registered.", issues), str(data.get("id"))[:64])
        before = self.store.target(target.id)
        new = self.store.save_target(target.id, registry.to_data(target), actor.name, revision)
        if new is None:
            self._deny(actor, "target.save", Refused(409, "revision", "The target already exists or was changed meanwhile. Read it again first."), target.id)
        # A sign-in was typed for one address. It is not sent to another one.
        if before is None or _origin(before["data"]) != _origin(registry.to_data(target)):
            self._drop_credentials(actor, target.id)
        return {**registry.to_data(target), "revision": new}

    def remove_target(self, actor: Actor, target_id: str, revision: int) -> None:
        self._need(actor, "Admin", "target.remove", recent=True)
        if self.store.save_target(target_id, None, actor.name, revision) is None:
            self._deny(actor, "target.remove", Refused(409, "revision", "The target is not registered, or was changed meanwhile."), target_id)
        self._drop_credentials(actor, target_id)

    def _target(self, target_id: str) -> registry.Target | None:
        row = self.store.target(target_id)
        return registry.from_data(row["data"], row["revision"], self._credentials(target_id)) if row else None

    def provide_practice(self, folder: Path, port: int) -> None:
        """The practice target and its library scenario, put in place once. An administrator who removes them does not get them back."""
        given = "practice.provided.2"            # the shop with logs of its own; the first one had neither services nor logs
        if self.store.switch(given):
            self._allow_wrong_inputs()
            return
        by = Actor("Marsad", frozenset({"Admin", "Operator"}), time.time())
        data = {**json.loads((folder / "targets" / "standin.json").read_text(encoding="utf-8")), "base_url": f"http://127.0.0.1:{port}"}
        now = self.store.target(data["id"])
        if now is None and not self.store.switch("practice.provided"):
            self.save_target(by, data)
        elif now is not None:
            self.save_target(by, data, now["revision"])
        for file in sorted((folder / "library").glob("practice-*.yaml")):
            self.submit(by, file.read_text(encoding="utf-8"))
        self.store.set_switch("practice.provided", True, by.name)
        self.store.set_switch(given, True, by.name)
        self._allow_wrong_inputs()

    def _allow_wrong_inputs(self) -> None:
        """The practice shop takes wrong inputs since 0.9.53. Added once to the registration that is there; what an administrator set stays."""
        given, now = "practice.provided.3", self.store.target("standin")
        if self.store.switch(given):
            return
        by = Actor("Marsad", frozenset({"Admin", "Operator"}), time.time())
        if now is not None and "mutation" not in now["data"]["unlocks"]:
            self.save_target(by, {**now["data"], "unlocks": sorted({*now["data"]["unlocks"], "mutation"})}, now["revision"])
        self.store.set_switch(given, True, by.name)

    def set_practice(self, actor: Actor, slow_ms: int) -> dict:
        """Makes the practice shop slow, so a test has something to find. It is quick again when Marsad starts again."""
        self._need(actor, "Admin", "practice.save", recent=True)
        if self.practice is None:
            self._deny(actor, "practice.save", Refused(404, "practice", "There is no practice shop here."))
        try:
            now = self.practice(slow_ms)
        except (OSError, ValueError):
            self._deny(actor, "practice.save", Refused(503, "practice.away", "The practice shop does not answer, or cannot be that slow."))
        self.store.audit(actor.name, "practice.slowed", "standin", {"slow_ms": now})
        return {"slow_ms": now}

    # ── Stored credentials (Admin) ───────────────────────────────────
    def _credentials(self, target_id: str) -> dict:
        """name -> header. Never a value."""
        start = f"credential:{target_id}:"
        return {n[len(start):]: self.vault.about(n)["header"] for n in self.vault.names(start)}

    def _drop_credentials(self, actor: Actor, target_id: str) -> None:
        for name in self._credentials(target_id):
            self.vault.drop(f"credential:{target_id}:{name}")
            self.store.audit(actor.name, "credential.removed", target_id, {"name": name, "why": "the address of the target changed"})

    def save_credential(self, actor: Actor, target_id: str, name: str, header: str, value: str) -> dict:
        """One header a scenario may name as its credential. The value is encrypted and never shown again."""
        self._need(actor, "Admin", "credential.save", recent=True)
        header = header.strip().lower()
        if self.store.target(target_id) is None:
            self._deny(actor, "credential.save", Refused(404, "target.unregistered", "This target is not registered."), target_id[:64])
        if not _CREDENTIAL.match(name) or not _HEADER.match(header) or header in _NOT_A_CREDENTIAL:
            self._deny(actor, "credential.save", Refused(422, "credential", "A credential has a name of lower-case letters, digits and hyphens, and a header such as authorization."), target_id)
        if not 1 <= len(value) <= 4000 or any(ord(c) < 32 or ord(c) > 126 for c in value) or "{{" in value or value != value.strip():
            self._deny(actor, "credential.save", Refused(422, "credential", "The value is 1 to 4,000 plain characters, with no space at its ends."), target_id)
        self.vault.put(f"credential:{target_id}:{name}", {"header": header}, value, actor.name)
        self.store.audit(actor.name, "credential.saved", target_id, {"name": name, "header": header})
        return {"name": name, "header": header}

    def remove_credential(self, actor: Actor, target_id: str, name: str) -> dict:
        self._need(actor, "Admin", "credential.remove", recent=True)
        if not self.vault.drop(f"credential:{target_id}:{name}"):
            self._deny(actor, "credential.remove", Refused(404, "credential", "There is no such credential."), target_id[:64])
        self.store.audit(actor.name, "credential.removed", target_id, {"name": name})
        return {"removed": name}

    # ── The simulation Marsad ────────────────────────────────────────
    def set_plane(self, actor: Actor, address: str, key: str | None) -> dict:
        """Where the Marsad that watches the simulation answers, and the engine's key to it. key None keeps the present one for the same address."""
        self._need(actor, "Admin", "plane.save", recent=True)
        before = self.vault.about("plane")
        if not key and before and before["address"] == address:
            key = self.vault.secret("plane")
        if not key:
            self._deny(actor, "plane.save", Refused(422, "plane.key", "Give the key that the simulation Marsad made for the agent."))
        try:
            observer.Plane(address, key).close()
        except (ValueError, UnicodeError) as e:
            self._deny(actor, "plane.save", Refused(422, "plane.address", str(e)))
        self.vault.put("plane", {"address": address}, key, actor.name)
        self.store.audit(actor.name, "plane.saved", "plane", {"address": address, "key": "replaced" if not before or self.vault.secret("plane") != key else "kept"})
        return self.plane(actor)

    def remove_plane(self, actor: Actor) -> dict:
        self._need(actor, "Admin", "plane.remove", recent=True)
        self.vault.drop("plane")
        self.store.audit(actor.name, "plane.removed", "plane")
        return {"configured": False}

    def _plane_now(self) -> observer.Plane | None:
        about = self.vault.about("plane")
        if about is None:
            return None
        if self._plane is None or self._plane[0] != about["at"]:
            key = self.vault.secret("plane")
            if key is None:
                return None
            self._plane = (about["at"], observer.Plane(about["address"], key))
        return self._plane[1]

    def plane(self, actor: Actor) -> dict:
        """Whether it answers, which build it is, and what it does not let the engine read."""
        self._need(actor, "Operator", "plane.read")
        about, plane = self.vault.about("plane"), self._plane_now()
        if about is None:
            return {"configured": False}
        out = {"configured": True, "address": about["address"], "by": about["by"], "at": about["at"]}
        if plane is None:
            return {**out, "problem": "key"}
        try:
            services = sorted({s for t in self.store.targets() for s in t["data"]["services"]})
            return {**out, **plane.hello(), "missing": plane.missing(services), "problem": None}
        except observer.PlaneError as e:
            return {**out, "problem": e.code}

    # ── Scenarios ────────────────────────────────────────────────────
    def submit(self, actor: Actor, text: str, parent: str | None = None) -> dict:
        """parent is the scenario an edited document was made from."""
        self._need(actor, "Operator", "scenario.submit")
        if parent is not None and self.store.scenario(parent) is None:
            self._deny(actor, "scenario.submit", Refused(404, "scenario", "There is no scenario this one could come from."), parent[:64])
        result = validate_text(text)
        if not result.ok:
            self._deny(actor, "scenario.submit", Refused(422, "scenario", "This is not a valid scenario.", list(result.issues)))
        d = digest(result.scenario)
        edited = parent is not None and parent != d
        kind = "model_edited" if edited and self.store.scenario(parent)["author_kind"] in ("model", "model_edited") else "person"
        self.store.save_scenario(d, canonical_json(result.scenario), kind, parent=parent if edited else None)
        self.store.audit(actor.name, "scenario.submitted", d, {"scenario": result.scenario.scenario, **({"from": parent} if edited else {})})
        return {"digest": d, "scenario": result.scenario.scenario, "notices": [str(n) for n in result.notices]}

    # ── The test library ─────────────────────────────────────────────
    def _sources(self, target: registry.Target) -> list[dict]:
        """Where a test of the library takes its requests from: scenarios a person wrote or corrected for this target, the oldest first, then the plain reads."""
        out, seen = [], set()
        for row in reversed(self.store.scenarios(1000)):
            if row["target"] != target.id or row["author_kind"] not in ("person", "model_edited"):
                continue
            part = library.borrowed(json.loads(self.store.scenario(row["digest"])["canonical"]))
            same = json.dumps(part, sort_keys=True)
            if same not in seen:
                seen.add(same)
                out.append({"id": row["digest"], "name": row["scenario"], "part": part})
        reads = library.plain_reads(target)
        return out[:20] + ([{"id": "", "name": "", "part": reads}] if reads else [])

    def library(self, actor: Actor, target_id: str) -> dict:
        """The ready tests, with the limits this target leaves for each value. No model is asked."""
        self._need(actor, "Operator", "library.read")
        target = self._target(target_id)
        if target is None:
            raise Refused(404, "target.unregistered", "This target is not registered.")
        return library.describe(target, self._sources(target))

    def from_library(self, actor: Actor, target_id: str, test: str, values: dict, source: str, weights: dict, name: str, lang: str) -> dict:
        """A filled form becomes an ordinary scenario. It is planned and approved like any other."""
        self._need(actor, "Operator", "library.make")
        target, kind = self._target(target_id), library.BY_ID.get(test)
        if target is None or kind is None:
            self._deny(actor, "library.make", Refused(404, "library", "There is no such test or target."), target_id[:64])
        part = next((s["part"] for s in self._sources(target) if s["id"] == source), None)
        lacks = library.missing(kind, target, part)
        if lacks:
            rule = lacks if lacks.startswith("locked.") else "library." + lacks
            self._deny(actor, "library.make", Refused(422, "library", "This test cannot be made for this target.", [Issue("", rule, LACKS.get(lacks, "The registration of the target does not unlock it."), ("",))]), target_id)
        made, issues = library.write(kind, target, part, values, weights, name, lang)
        if made is None:
            self._deny(actor, "library.make", Refused(422, "library", "This test cannot be made with these values.", issues), target_id)
        d = digest(made)
        self.store.save_scenario(d, canonical_json(made), "library")
        self.store.audit(actor.name, "scenario.from_library", d, {"scenario": made.scenario, "test": kind.id, "target": target.id})
        return {"digest": d, "scenario": made.scenario}

    def begin_suggestions(self, actor: Actor, target_id: str, request: str, lang: str) -> dict:
        self._need(actor, "Operator", "suggest")
        return self._begin(actor, "/suggestions", lambda: self.suggest(actor, target_id, request, lang))

    def suggest(self, actor: Actor, target_id: str, request: str, lang: str) -> dict:
        """The model names the tests that matter for a target. Nothing is made, planned or started."""
        self._need(actor, "Operator", "suggest")
        words = authoring.clean_request(request) if request.strip() else ""
        if words is None:
            self._deny(actor, "suggest", Refused(422, "request", "Describe the test in 3 to 2,000 characters of plain text."))
        target = self._target(target_id)
        if target is None:
            self._deny(actor, "suggest", Refused(404, "target.unregistered", "This target is not registered."), target_id[:64])
        sources = self._sources(target)
        kinds = [k for k in library.KINDS if not library.missing(k, target, sources[0]["part"] if sources else None)]
        if not kinds:
            self._deny(actor, "suggest", Refused(422, "library", "This test cannot be made for this target.", [Issue("", "library.no_requests", LACKS["no_requests"])]), target_id)
        if self.paused():
            self._deny(actor, "suggest", self._stopped("paused"), target_id)
        if self.gateway is None:
            self._deny(actor, "suggest", self._stopped("not_configured"), target_id)
        if self._scoring and not self._examined:
            self._deny(actor, "suggest", self._stopped("scoring"), target_id)
        if not self._drafting.acquire(blocking=False):
            self._deny(actor, "suggest", Refused(409, "authoring.busy", "Another draft is being written. One at a time."), target_id)

        def fits(kind, values) -> list:
            made, issues = library.write(kind, target, sources[0]["part"], values, {}, "", lang)
            return issues if made is None else planner.plan(made, target, self.executor, self.engine_max, watched=True)[1]
        try:
            chosen = suggest.choose(self.gateway, actor.name, target, kinds, words, lang, self.paused, fits)
        except authoring.Stopped as e:
            self._deny(actor, "suggest", self._stopped(e.code), target_id)
        finally:
            self._drafting.release()
        self.store.audit(actor.name, "tests.suggested", target_id, {"model": chosen.model, "instruction": chosen.instruction, "tests": [t["test"] for t in chosen.tests], "dropped": chosen.dropped, "replies": chosen.replies})
        return {"tests": chosen.tests, "dropped": chosen.dropped, "declined": chosen.declined, "model": chosen.model}

    # ── The score of the model (SIM-SC07) ────────────────────────────
    def score(self) -> dict | None:
        """The last score, and whether it is of the model and the instruction in use now."""
        fact = self.store.fact("score")
        if fact is None:
            return None
        model = self.gateway.model() if self.gateway is not None else None
        # When the gateway cannot say which model it has, the score stands: a draft then ends with the gateway's own reason.
        return {**fact["data"], "at": fact["at"], "by": fact["actor"], "current": fact["data"]["instruction"] == exam.instruction() and model in (None, fact["data"]["model"]), "model_now": model}

    def _closed(self) -> str | None:
        """Why the model may not write scenarios now, or None."""
        if self._examined:
            return None
        if self._scoring:
            return "scoring"
        found = self.score()
        return "unscored" if found is None or not found["current"] else None if found["passed"] else "below"

    def begin_score(self, actor: Actor) -> dict:
        self._need(actor, "Governor", "authoring.score")
        if self.gateway is None:
            self._deny(actor, "authoring.score", self._stopped("not_configured"))
        if not self._drafting.acquire(blocking=False):
            self._deny(actor, "authoring.score", Refused(409, "authoring.busy", "Another draft is being written. One at a time."))
        self._score_stop.clear()
        self._scoring = {"done": 0, "of": sum(map(len, exam.cases()))}
        self.store.audit(actor.name, "authoring.score_began", "authoring", {"instruction": exam.instruction()})

        def told(done, of, last) -> None:
            self._scoring = {"done": done, "of": of}

        def work() -> None:
            problem = None
            try:
                model, results = exam.run(self.gateway, self.executor, Settings(), self._score_stop.is_set, told)
                if len(results) < self._scoring["of"]:
                    problem = "stopped"
                else:
                    found = {"model": model, "instruction": exam.instruction(), **exam.verdict(results), "wrong": [{"id": x["id"], "expect": x["expect"], "why": "; ".join(x["wrong"])[:300]} for x in results if not x["right"]],
                             "seconds": round(sum(x["seconds"] for x in results))}
                    self.store.save_fact("score", found, actor.name)
                    self.store.audit(actor.name, "authoring.scored", "authoring", {k: found[k] for k in ("model", "instruction", "wanted", "forbidden", "suggested", "arabic", "passed")})
            except Refused as e:
                problem = e.code
            except Exception as e:
                problem = "fault"
                self.store.audit("engine", "fault", "-", {"path": "score", "kind": type(e).__name__})
            finally:
                self._scoring = None
                self._drafting.release()
            if problem:
                self.store.audit(actor.name, "authoring.score_ended", "authoring", {"code": problem})
            self._score_problem = problem
        self._score_problem = None
        threading.Thread(target=work, daemon=True).start()
        return self._scoring or {"done": 0, "of": 0}

    def stop_score(self, actor: Actor) -> dict:
        self._need(actor, "Governor", "authoring.score")
        self._score_stop.set()
        return {"stopping": self._scoring is not None}

    # ── Drafting: words to a scenario ────────────────────────────────
    STOPPED = {
        "paused": (403, "Drafting is paused. Scenarios can still be written by hand, planned, approved and run."),
        "quota": (429, "Too many drafts in the last minute. Try again shortly."),
        "gateway_unavailable": (503, "The AI gateway does not answer. Everything except drafting still works."),
        "gateway_setup": (503, "The AI gateway refused the engine's key, or its scenario route is off."),
        "not_configured": (503, "No model is set up for drafting. Everything except drafting still works."),
        "scoring": (409, "The model is being scored now. That takes a few minutes."),
        "unscored": (403, "The model in use has not been scored yet, so it does not write scenarios. The test library and writing by hand work."),
        "below": (403, "The model in use did not reach the mark, so it does not write scenarios. The test library and writing by hand work."),
        "provider_unavailable": (503, "The local model does not answer. Everything except drafting still works."),
    }

    def _stopped(self, code: str) -> Refused:
        status, message = self.STOPPED.get(code, (502, "The model's answer could not be used. Everything except drafting still works."))
        return Refused(status, "authoring." + code, message)

    def paused(self) -> bool:
        return self.store.switch("authoring.paused")

    def pause(self, actor: Actor, paused: bool) -> dict:
        """Stops or resumes calls to the model. A reply still on its way is thrown away."""
        self._need(actor, "Governor", "authoring.pause")
        self.store.set_switch("authoring.paused", paused, actor.name)
        self.store.audit(actor.name, "authoring.paused" if paused else "authoring.resumed", "authoring")
        return {"paused": paused}

    def begin_draft(self, actor: Actor, target_id: str, request: str) -> dict:
        """The same as draft, for a page: it answers at once, and the page asks for the result. A browser or a tunnel does not wait minutes."""
        self._need(actor, "Operator", "draft")
        return self._begin(actor, "/drafts", lambda: self.draft(actor, target_id, request))

    def _begin(self, actor: Actor, path: str, what) -> dict:
        job = "j-" + secrets.token_hex(8)
        entry = self._jobs[job] = {"actor": actor.name, "state": "writing", "result": None, "refused": None}
        while len(self._jobs) > JOBS:
            self._jobs.pop(next(iter(self._jobs)))

        def work() -> None:
            try:
                entry["result"] = what()
            except Refused as e:
                entry["refused"] = e
            except Exception as e:
                self.store.audit("engine", "fault", "-", {"path": path, "kind": type(e).__name__})
                entry["refused"] = Refused(500, "fault", "The engine could not do this. It is recorded in the audit.")
            entry["state"] = "done"
        threading.Thread(target=work, daemon=True).start()
        return {"job": job}

    def draft_result(self, actor: Actor, job: str) -> dict:
        self._need(actor, "Operator", "draft")
        entry = self._jobs.get(job)
        if entry is None or entry["actor"] != actor.name:
            raise Refused(404, "draft", "There is no such draft. Ask again.")
        if entry["refused"] is not None:
            raise entry["refused"]
        return {"state": entry["state"], "made": entry["result"]}

    def draft(self, actor: Actor, target_id: str, request: str) -> dict:
        """Asks the local model for a scenario, checks it and plans it. Nothing is approved and nothing is sent to the target.
        The outcome is ready, refused (by a guardrail), declined (the model says it cannot) or failed (no valid document)."""
        self._need(actor, "Operator", "draft")
        words = authoring.clean_request(request)
        if words is None:
            self._deny(actor, "draft", Refused(422, "request", "Describe the test in 3 to 2,000 characters of plain text."))
        target = self._target(target_id)
        if target is None:
            self._deny(actor, "draft", Refused(404, "target.unregistered", "This target is not registered."), target_id[:64])
        if self.paused():
            self._deny(actor, "draft", self._stopped("paused"), target_id)
        if (other := authoring.elsewhere(words, target)) is not None:
            self._deny(actor, "draft", Refused(422, "request.address", "The request names an address that is not this target's.", [Issue("request", "request.elsewhere", f"{other} is not the address of {target.id}. A test goes to its registered target only.", (other, target.id))]), target_id)
        if self.gateway is None:
            self._deny(actor, "draft", self._stopped("not_configured"), target_id)
        if (closed := self._closed()) is not None:
            self._deny(actor, "draft", self._stopped(closed), target_id)
        if not self._drafting.acquire(blocking=False):
            self._deny(actor, "draft", Refused(409, "authoring.busy", "Another draft is being written. One at a time."), target_id)
        stopped = None
        try:
            made = authoring.write(self.gateway, actor.name, target, words, self.paused)
        except authoring.Stopped as e:
            made, stopped = e.draft, e.code
        finally:
            self._drafting.release()

        draft_id, plan, d = "d-" + secrets.token_hex(8), None, None
        outcome = "stopped" if stopped else made.outcome
        if made.scenario is not None:
            d = digest(made.scenario)
            self.store.save_scenario(d, canonical_json(made.scenario), "model", words)
        about = {"model": made.model, "instruction": made.instruction, "attempts": made.attempts}
        self.store.save_draft({"id": draft_id, "actor": actor.name, "target_id": target.id, "target_revision": target.revision, "request_text": words,
                               "outcome": outcome, "scenario_digest": d, **about})
        self.store.audit(actor.name, "draft." + outcome, draft_id, {"target": target.id, "revision": target.revision, "scenario_digest": d, **about, **({"code": stopped} if stopped else {})})
        if stopped:
            raise self._stopped(stopped)
        issues = made.issues
        if d is not None:
            outcome = "ready"
            try:
                plan = self.plan(actor, d)
            except Refused as e:
                if e.code != "guardrail":
                    raise
                outcome, issues = "refused", e.issues
        return {"draft": draft_id, "outcome": outcome, "reason": made.reason, "digest": d, "model": made.model, "replies": len(made.attempts),
                "yaml": to_yaml(made.scenario) if d else None, "summary": {lang: summarize(made.scenario, lang).text for lang in ("en", "ar")} if d else None,
                "notes": [_plain(i) for i in made.notes], "issues": [_plain(i) for i in issues], "plan": plan}

    def _scenario(self, d: str):
        row = self.store.scenario(d)
        return validate_data(json.loads(row["canonical"])).scenario if row else None

    # ── Plan ─────────────────────────────────────────────────────────
    def _work_out(self, s, seed: int | None, folder: Path) -> tuple:
        """The plan as the rules stand now: current registration, current settings. Sends nothing."""
        target = self._target(s.target)
        if target is None:
            return None, None, [Issue("target", "target.unregistered", f"No target '{s.target}' is registered. Nothing runs without a registration.")]
        planned, issues = planner.plan(s, target, self.executor, self.engine_max, seed=seed, watched=self.vault.about("plane") is not None)
        if planned is not None:
            issues = registry.check_address(planned.origin, self.settings)
        if planned is None or issues:
            return None, None, issues
        try:
            compiled = compile_plan(self.executor, planned, folder)
        except Exception as e:
            return None, None, [Issue("", "plan.compile", f"The compiled plan was refused: {e}")]
        return planned, compiled, []

    def plan(self, actor: Actor, scenario_digest: str) -> dict:
        self._need(actor, "Operator", "plan")
        s = self._scenario(scenario_digest)
        if s is None:
            self._deny(actor, "plan", Refused(404, "scenario", "No such scenario."), scenario_digest[:64])
        plan_id = "p-" + secrets.token_hex(8)
        planned, compiled, issues = self._work_out(s, None, self.home / "plans" / plan_id)
        if planned is None:
            self._deny(actor, "plan", Refused(422, "guardrail", "This scenario is refused. Nothing was sent.", issues), scenario_digest)
        limits = planned.limits.to_dict()
        present = self._present(planned.target)
        undecided = list(planned.not_evaluable) + self._starting_state(planned, present)
        record = {
            "id": plan_id, "scenario_digest": planned.digest, "target_id": planned.target.id, "target_revision": planned.target.revision, "limits": limits,
            "seed": planned.seed, "compiled_digest": compiled.digest, "categories": sorted(planned.categories),
            "binding": binding_of(planned.digest, planned.target, limits, planned.seed, compiled.digest), "requested_by": actor.name,
        }
        self.store.save_plan(record)
        self.store.audit(actor.name, "plan.made", plan_id, {k: record[k] for k in ("scenario_digest", "target_id", "target_revision", "limits", "seed", "categories", "binding")})
        return {**record, "summary": {lang: summarize(s, lang).text for lang in ("en", "ar")}, "address": planned.origin.url,
                "expected_requests": planned.expected_requests, "seconds": planned.seconds, "needs_second_person": self._second(planned.categories),
                "not_evaluable": [str(n) for n in undecided], "undecided": [_plain(n) for n in undecided], "notes": [_plain(n) for n in planned.notes], "wrong_inputs": list(compiled.variants),
                "steps": [s.load.phases[0].arrivals for s in planned.steps],
                # What each limit is and who set it, and how the target stands now: what a person approves with (SIM-FR17, FR39).
                "bounds": {"engine": self.engine_max.to_dict(), "target": planned.target.ceiling.to_dict(), "own": {"max_arrivals": units.rate_value(s.limits.max_arrivals), "max_duration": units.duration_seconds(s.limits.max_duration),
                           "max_requests": s.limits.max_requests, "max_in_flight": s.limits.max_in_flight}},
                "present": [{"service": n, **({"band": p["band"], "gate": p["gate"], "measured_at": p["measured_at"], "open": [i["number"] for i in p["incidents"] if observer.is_open(i)]} if p else {"unread": True})} for n, p in present.items()],
                "ordinary": planned.target.ordinary_arrivals}

    def _present(self, target: registry.Target) -> dict:
        """service -> what the watching Marsad shows of it now, or None."""
        plane, now = self._plane_now(), {}
        for service in target.services:
            try:
                now[service] = plane.read(service) if plane else None
            except observer.PlaneError:
                now[service] = None
        return now

    def _starting_state(self, planned, first: dict) -> list[Issue]:
        """What Marsad shows now that will keep an expectation of it from being decided (SIM-FR17)."""
        if not planned.scenario.assert_.marsad or planned.not_evaluable:
            return []
        found = [(i, observer.starting_problem(a, first)) for i, a in enumerate(planned.scenario.assert_.marsad)]
        return [Issue(f"assert.marsad[{i}]", why_of(p)["code"], str(p), tuple(why_of(p)["values"])) for i, p in found if p]

    def _second(self, categories) -> bool:
        return bool(set(categories) & self.settings.second_person_for)

    # ── Approve ──────────────────────────────────────────────────────
    def approve(self, actor: Actor, plan_id: str, binding: str) -> dict:
        """binding is the one the person was shown, so what is approved is what was read."""
        self._need(actor, "Operator", "approve")
        record = self.store.plan(plan_id)
        if record is None or not secrets.compare_digest(record["binding"].encode(), str(binding).encode()):
            self._deny(actor, "approve", Refused(409, "binding", "This is not the plan that was shown. Plan it again."), str(plan_id)[:64])
        if self._second(record["categories"]) and actor.name.strip().casefold() == record["requested_by"].strip().casefold():
            self._deny(actor, "approve", Refused(403, "second_person", "An overload, stress or wrong-input run is approved by someone other than the person who asked for it."), plan_id)
        approval = "a-" + secrets.token_hex(8)
        expires = time.time() + self.settings.approval_minutes * 60
        self.store.save_approval(approval, plan_id, record["binding"], actor.name, expires)
        self.store.audit(actor.name, "plan.approved", plan_id, {"approval": approval, "binding": record["binding"], "expires_at": expires})
        return {"approval": approval, "scenario": record["scenario_digest"], "expires_at": expires}

    # ── Run ──────────────────────────────────────────────────────────
    def start(self, actor: Actor, approval_id: str, scenario_digest: str, on_event=None, pending: str | None = None, console: dict | None = None) -> str:
        """pending: the scheduled run this one answers. console: build and rules of the Marsad that asks, to compare with the one that watches."""
        self._need(actor, "Operator", "run.start")
        if pending is not None and not any(p["id"] == pending and p["state"] == "waiting" and p["scenario_digest"] == scenario_digest and p["expires_at"] > time.time() for p in self.store.pending()):
            self._deny(actor, "run.start", Refused(409, "pending", "This scheduled run no longer waits, or is for another scenario. Nothing was sent."), pending[:64])
        approval = self.store.approval(approval_id)
        if approval is None:
            self._deny(actor, "run.start", Refused(403, "approval.missing", "There is no such approval. Nothing was sent."), str(approval_id)[:64])
        record = self.store.plan(approval["plan_id"])
        if scenario_digest != record["scenario_digest"]:
            self._deny(actor, "run.start", Refused(403, "approval.scenario", "The approval is for another version of the scenario. Nothing was sent."), approval_id)
        with self._lock:
            # Work the plan out again as the rules stand now, and compare it with what was approved.
            run_id = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
            planned, compiled, issues = self._work_out(self._scenario(scenario_digest), record["seed"], self.home / "runs" / run_id)
            if planned is None:
                self._deny(actor, "run.start", Refused(422, "guardrail", "The rules changed since the approval and now refuse this. Nothing was sent.", issues), approval_id)
            now = binding_of(planned.digest, planned.target, planned.limits.to_dict(), planned.seed, compiled.digest)
            if now != approval["binding"]:
                self._deny(actor, "run.start", Refused(403, "approval.changed", "The target, a limit or the compiled plan changed since the approval. Plan and approve it again. Nothing was sent."), approval_id)
            credential = None
            if planned.scenario.credential:
                name = f"credential:{planned.target.id}:{planned.scenario.credential}"
                value = self.vault.secret(name)
                if value is None:
                    self._deny(actor, "run.start", Refused(422, "credential.lost", "The stored credential cannot be opened. An administrator has to enter it again."), approval_id)
                credential = (self.vault.about(name)["header"], value)
            plane = self._plane_now()
            runner = Runner(self.store, self.executor, plane, credential)
            problem = runner.begin(planned, compiled, run_id, approval_id, actor.name, self._parity(plane, console))
            if problem:
                self._deny(actor, "run.start", Refused(409, problem[0], problem[1]), approval_id)
            if pending is not None:
                self.store.answer_pending(pending, run_id)
            live = {"id": run_id, "phase": None, "step": None, "windows": []}

            def event(kind: str, data: dict) -> None:
                if kind == "phase":
                    live["phase"] = data["name"]
                elif kind == "step":
                    live["step"] = data
                elif kind == "window":
                    live["windows"].append(data)
                if on_event:
                    on_event(kind, data)

            self._runner, self._live = runner, live
            self._thread = threading.Thread(target=runner.execute, args=(event,), daemon=True)
            self._thread.start()
            return run_id

    @staticmethod
    def _parity(plane, console: dict | None) -> dict | None:
        """Whether the Marsad that watches is the same build with the same rules as the one in use (SIM-FR34). held None: not known."""
        if plane is None:
            return None
        try:
            there = plane.hello()
        except observer.PlaneError as e:
            return {"plane": None, "console": console, "held": None, "problem": e.code}
        held = None if not console else there["build"] == console.get("build") and there["rules"] == console.get("rules")
        return {"plane": there, "console": console, "held": held}

    def stop(self, actor: Actor, run_id: str) -> dict:
        """Never asks for an approval. Returns once nothing more can be sent."""
        self._need(actor, "Operator", "run.stop")
        runner = self._runner
        if runner is None or runner.run_id != run_id or not self._thread.is_alive():
            self._deny(actor, "run.stop", Refused(404, "run", "This run is not active."), str(run_id)[:64])
        self.store.audit(actor.name, "run.stop_asked", run_id)
        runner.stop(Why(f"Stopped by {actor.name}.", "stopped", actor.name))
        return {"stopping": run_id}

    def wait(self, timeout: float | None = None):
        """For tests and for shutting down: waits for the active run and gives its result."""
        if self._thread is not None:
            self._thread.join(timeout)
        return self._runner.result if self._runner else None

    # ── Schedules and baselines ──────────────────────────────────────
    def schedules(self, actor: Actor) -> dict:
        self._need(actor, "Operator", "schedules.read")
        return {"schedules": self.store.schedules(), "pending": self.store.pending()}

    def add_schedule(self, actor: Actor, scenario_digest: str, every: str, at: str, weekday: int | None, window: int) -> dict:
        """At each due time a run waits for a person. It sends nothing until it is approved and started (SIM-FR48)."""
        self._need(actor, "Operator", "schedule.add")
        wrong = schedule.problem(every, at, weekday, window)
        if wrong:
            self._deny(actor, "schedule.add", Refused(422, "schedule", wrong))
        if self._scenario(scenario_digest) is None:
            self._deny(actor, "schedule.add", Refused(404, "scenario", "No such scenario."), scenario_digest[:64])
        now = time.time()
        row = {"id": "s-" + secrets.token_hex(6), "scenario_digest": scenario_digest, "every": every, "at_time": at, "weekday": weekday, "window_minutes": window,
               "next_due": schedule.next_due(every, at, weekday, now), "actor": actor.name, "at": now}
        self.store.save_schedule(row)
        self.store.audit(actor.name, "schedule.added", row["id"], {k: row[k] for k in ("scenario_digest", "every", "at_time", "weekday", "window_minutes")})
        return row

    def end_schedule(self, actor: Actor, schedule_id: str) -> dict:
        self._need(actor, "Operator", "schedule.end")
        if not self.store.end_schedule(schedule_id):
            self._deny(actor, "schedule.end", Refused(404, "schedule", "There is no such schedule."), schedule_id[:64])
        self.store.audit(actor.name, "schedule.ended", schedule_id)
        return {"ended": schedule_id}

    def pin(self, actor: Actor, run_id: str, time_percent: float = compare.TIME_PERCENT, rate_points: float = compare.RATE_POINTS) -> dict:
        """Makes this run the one that later runs of the same scenario on the same target are compared with."""
        self._need(actor, "Operator", "run.pin")
        run = self.store.run(run_id)
        if run is None or run["outcome"] not in ("passed", "failed", "inconclusive") or run["report"]:
            self._deny(actor, "run.pin", Refused(409, "baseline", "Only a run that ended by itself, and is not a search, can be the baseline."), run_id[:64])
        if not (0 < time_percent <= 500 and 0 <= rate_points <= 100):
            self._deny(actor, "run.pin", Refused(422, "baseline", "A tolerance is above 0% and at most 500% for times, and 0 to 100 points for shares."), run_id)
        self.store.pin(run["scenario_digest"], run["target_id"], run_id, time_percent, rate_points, actor.name)
        self.store.audit(actor.name, "run.pinned", run_id, {"scenario": run["scenario_digest"], "time_percent": time_percent, "rate_points": rate_points})
        return {"pinned": run_id}

    def unpin(self, actor: Actor, run_id: str) -> dict:
        self._need(actor, "Operator", "run.pin")
        run = self.store.run(run_id)
        base = self.store.baseline(run["scenario_digest"], run["target_id"]) if run else None
        if base is None or base["run_id"] != run_id:
            self._deny(actor, "run.pin", Refused(404, "baseline", "This run is not a baseline."), run_id[:64])
        self.store.pin(run["scenario_digest"], run["target_id"], None, None, None, actor.name)
        self.store.audit(actor.name, "run.unpinned", run_id)
        return {"unpinned": run_id}

    def _figures(self, run: dict) -> dict:
        s = self._scenario(run["scenario_digest"])
        names = {f"r{i}": r.name or r.call for i, r in enumerate(s.requests)}
        windows = [Window(**{k: v for k, v in w.items() if k not in ("source", "step")}) for w in self.store.windows(run["id"])]
        return compare.figures(windows, names)

    def _comparison(self, run: dict) -> dict | None:
        """This run against its baseline. None when there is none, or when this is the baseline or an earlier run."""
        base = self.store.baseline(run["scenario_digest"], run["target_id"])
        if base is None or base["run_id"] == run["id"] or run["outcome"] not in ("passed", "failed", "inconclusive"):
            return None
        then = self.store.run(base["run_id"])
        if run["created_at"] < then["created_at"]:
            return None
        return {"baseline": then["id"], "baseline_at": then["created_at"], **compare.compare(self._figures(run), self._figures(then), self.store.verdicts(run["id"]), self.store.verdicts(then["id"]), base["time_percent"], base["rate_points"])}

    # ── The clock ────────────────────────────────────────────────────
    def tick(self, now: float | None = None) -> None:
        """Makes the pending runs that are due, lets old ones expire, and once a day removes what is past its keeping time."""
        now = now or time.time()
        for s in self.store.schedules():
            if s["next_due"] > now:
                continue
            due = s["next_due"]
            while (later := schedule.next_due(s["every"], s["at_time"], s["weekday"], due)) <= now:
                due = later
            expires = due + s["window_minutes"] * 60
            state = "waiting" if expires > now else "missed"
            pending = "w-" + secrets.token_hex(6)
            if self.store.due(s["id"], s["next_due"], pending, due, expires, state, later):
                self.store.audit("engine", "schedule.due", s["id"], {"pending": pending, "due_at": due, "state": state})
        for pending in self.store.expire(now):
            self.store.audit("engine", "schedule.missed", pending)
        if now - self._pruned_at > 86_400:
            self._pruned_at = now
            before = now - self.settings.keep_days * 86_400
            gone = self.store.prune(before)
            folders = 0
            for parent, age in (("plans", now - 7 * 86_400), ("runs", before)):
                for folder in (self.home / parent).glob("*"):
                    if folder.is_dir() and folder.stat().st_mtime < age and folder.name != self._live.get("id"):
                        shutil.rmtree(folder, ignore_errors=True)
                        folders += 1
            if folders or any(gone.values()):
                self.store.audit("engine", "store.pruned", "-", {**gone, "folders": folders, "keep_days": self.settings.keep_days})

    def begin_clock(self, every: float = 20) -> None:
        def work() -> None:
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.store.audit("engine", "fault", "-", {"path": "clock", "kind": type(e).__name__})
                if self._clock_stop.wait(every):
                    return
        threading.Thread(target=work, daemon=True).start()

    def close(self) -> None:
        self._clock_stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._runner.stop(Why("The engine is shutting down.", "engine_gone"))
            self._thread.join(timeout=45)

    # ── Read ─────────────────────────────────────────────────────────
    def state(self, actor: Actor) -> dict:
        self._need(actor, "Operator", "state.read")
        active = self._thread is not None and self._thread.is_alive()
        return {"active": {"id": self._live["id"], "phase": self._live["phase"], "step": self._live["step"]} if active else None, "executor": f"{self.executor.name} {self.executor.version}",
                "engine_max": self.engine_max.to_dict(), "second_person_for": sorted(self.settings.second_person_for),
                "authoring": "not configured" if self.gateway is None else "paused" if self.paused() else self._closed() or "on",
                "score": self.score(), "scoring": self._scoring, "score_problem": getattr(self, "_score_problem", None), "practice": self._practice_now()}

    def _practice_now(self) -> dict | None:
        try:
            return {"slow_ms": self.practice(None)} if self.practice else None
        except (OSError, ValueError):
            return None

    def detections(self, actor: Actor) -> list[dict]:
        """Every run that said what Marsad should notice, with how long it took: what the simulations show about detection (SIM-FR44)."""
        self._need(actor, "Operator", "runs.read")
        out = []
        for run in self.store.runs(500):
            if run["outcome"] not in ("passed", "failed", "inconclusive"):
                continue
            for v in self.store.verdicts(run["id"]):
                if v["kind"] != "marsad":
                    continue
                evidence = v["evidence"] or {}
                out.append({"run": run["id"], "at": run["created_at"], "target": run["target_id"], "scenario": json.loads(self.store.scenario(run["scenario_digest"])["canonical"])["scenario"],
                            "observe": v["assertion"].get("observe"), "text": {lang: sentence("marsad", v["assertion"], lang) for lang in ("en", "ar")}, "outcome": v["outcome"], "seconds": evidence.get("detection_seconds"),
                            "service": evidence.get("service"), "reason": v["reason"], "reason_ar": _reason_ar(v["why"])})
        return out

    def runs(self, actor: Actor) -> list[dict]:
        self._need(actor, "Operator", "runs.read")
        regressions, rows = {}, self.store.runs()
        for r in rows[:50]:     # the comparison reads every window of two runs
            c = self._comparison(r)
            regressions[r["id"]] = c["regression"] if c else None
        pinned = {r["id"] for r in rows if (b := self.store.baseline(r["scenario_digest"], r["target_id"])) and b["run_id"] == r["id"]}
        return [{**r, "reason_ar": _reason_ar(r["why"]), "regression": regressions.get(r["id"]), "pinned": r["id"] in pinned} for r in rows]

    def scenarios(self, actor: Actor) -> list[dict]:
        self._need(actor, "Operator", "scenario.read")
        return self.store.scenarios()

    def run(self, actor: Actor, run_id: str) -> dict:
        self._need(actor, "Operator", "run.read")
        row = self.store.run(run_id)
        if row is None:
            raise Refused(404, "run", "No such run.")
        base = self.store.baseline(row["scenario_digest"], row["target_id"])
        verdicts = [{**v, "reason_ar": _reason_ar(v["why"]), "text": {lang: sentence(v["kind"], v["assertion"], lang) for lang in ("en", "ar")}} for v in self.store.verdicts(run_id)]
        return {**row, "reason_ar": _reason_ar(row["why"]), "scenario": json.loads(self.store.scenario(row["scenario_digest"])["canonical"])["scenario"], "verdicts": verdicts, "stimulus": self.store.stimulus(run_id),
                "steps": self.store.steps(run_id), "observations": self.store.observations(run_id), "comparison": self._comparison(row), "pinned": bool(base and base["run_id"] == run_id)}

    def windows(self, actor: Actor, run_id: str) -> list[dict]:
        self._need(actor, "Operator", "run.read")
        stored = self.store.windows(run_id)
        return stored or (list(self._live["windows"]) if self._live.get("id") == run_id else [])

    def scenario(self, actor: Actor, d: str) -> dict:
        self._need(actor, "Operator", "scenario.read")
        s = self._scenario(d)
        if s is None:
            raise Refused(404, "scenario", "No such scenario.")
        row = self.store.scenario(d)
        return {"digest": d, "author_kind": row["author_kind"], "request": row["request_text"], "parent": row["parent"], "document": json.loads(canonical_json(s)), "yaml": to_yaml(s),
                "summary": {lang: summarize(s, lang).text for lang in ("en", "ar")}}
