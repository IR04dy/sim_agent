"""The runner: one run of a planned scenario, from precondition to verdict.

    not started   a precondition failed, so no load was sent
    passed / failed / inconclusive   the load ran to its end and the assertions were evaluated
    stopped       a person stopped it; what was measured so far is kept
    aborted       the load ended in a way nobody asked for; what was measured so far is kept

One run at a time: the store refuses a second while one is active. The load executor runs as a child
that cannot outlive this process, and a timer ends it if it passes its planned duration. Nothing here
resumes a run.

A search is one run made of steps. Each step is an ordinary scenario at one rate. It ends at the first rate where
an expectation of the system fails, at the last rate, or on stop, and answers with the two rates around the limit.
"""

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from ..connectors.http import Sender, Stress
from ..protocol import canonical_json, units
from ..protocol.model import Scenario, method_of, parse_template, path_of, placeholders
from ..protocol.say import Why, why_of
from ..store.db import Store
from . import assertions, observer
from .planner import Plan
from .windows import ConsoleReader, Window

STARTUP_ALLOWANCE = 45      # seconds the executor may take before its first phase starts
MIN_DELIVERED = 0.95        # below this share of the load asked for, a run cannot end as passed
DRAIN_ALLOWANCE = 30        # seconds after the planned end for requests in flight and the report


@dataclass
class RunResult:
    run_id: str
    outcome: str
    reason: str | None
    system: list = field(default_factory=list)
    marsad: list = field(default_factory=list)
    windows: list = field(default_factory=list)
    stimulus: dict = field(default_factory=dict)
    first_breach_ms: int | None = None
    report: dict | None = None


@dataclass
class _Load:
    """What one start of the load executor left."""
    outcome: str | None = None          # stopped or aborted, None when it ran to its end
    reason: str | None = None
    windows: list = field(default_factory=list)
    source: str = "report"
    phase_at: dict = field(default_factory=dict)
    stress: Stress | None = None
    ended_at: float = 0.0


class Runner:
    def __init__(self, store: Store, executor, plane=None, credential: tuple[str, str] | None = None):
        """plane: the simulation Marsad, or None. credential: the header and its value, for a scenario that names one."""
        self.store, self.executor, self._plane = store, executor, plane
        self._header = {credential[0]: credential[1]} if credential else None
        self._value = credential[1] if credential else None
        self.result: RunResult | None = None
        self._stop = threading.Event()
        self._stop_reason: str = Why("Stopped by the operator.", "stopped", "-")
        self._handle = None
        self.run_id: str | None = None

    def stop(self, reason: str = "Stopped by the operator.") -> None:
        """Ends all load now. Safe to call from any thread, at any moment, more than once."""
        if not self._stop.is_set():
            self._stop_reason = reason
        self._stop.set()
        handle = self._handle
        if handle is not None:
            handle.stop()

    # ── One run ──────────────────────────────────────────────────────
    def begin(self, plan: Plan, compiled, run_id: str, approval_id: str, starter: str, parity: dict | None = None) -> tuple[str, str] | None:
        """Takes the run and uses up its approval, in one transaction. Returns why not, or None."""
        problem = self.store.create_run(run_id, plan.digest, plan.target.id, plan.origin.url, plan.seed, plan.limits.to_dict(), approval_id,
                                        f"{self.executor.name} {self.executor.version}", plan.target.revision)
        if problem:
            return problem
        self._plan, self._compiled, self.run_id = plan, compiled, run_id
        self.store.update_run(run_id, compiled_digest=compiled.digest, parity=parity)
        self.store.audit(starter, "run.started", run_id, {"approval": approval_id, "scenario": plan.digest, "target": plan.target.id, "target_revision": plan.target.revision,
                         "limits": plan.limits.to_dict(), "seed": plan.seed, "compiled": compiled.digest, "files": compiled.files, "addresses_checked": compiled.addresses,
                         "credential": plan.scenario.credential, "parity": parity})
        return None

    def execute(self, on_event: Callable[[str, dict], None] | None = None) -> RunResult:
        """Carries out the run that begin() took."""
        plan, run_id = self._plan, self.run_id
        sender = Sender(plan.origin, headers=self._header)
        self._watch: observer.Watch | None = None
        try:
            self.result = self._run(plan, self._compiled, run_id, sender, on_event or (lambda kind, data: None))
        except Exception as e:
            reason = f"The engine failed: {type(e).__name__}: {e}"
            if self._value:
                reason = reason.replace(self._value, "***")
            reason = Why(reason, "engine_failed")
            self._end(run_id, "aborted", reason)
            self.result = RunResult(run_id, "aborted", reason)
        finally:
            sender.close()
            if self._watch is not None:
                self._watch.stop()
            if self._handle is not None:
                self._handle.stop()
                self._handle.close()
                self._handle = None
        return self.result

    def _again(self, more: str, code: str = "stopped") -> Why:
        """Who stopped it, with what that meant."""
        return Why(str(self._stop_reason) + more, code, *getattr(self._stop_reason, "values", ("-",)))

    def _end(self, run_id: str, outcome: str, reason: str | None) -> None:
        self.store.update_run(run_id, state="ended", outcome=outcome, reason=None if reason is None else str(reason), why=why_of(reason), ended_at=time.time())
        self.store.audit("engine", "run.ended", run_id, {"outcome": outcome, "reason": reason})

    def _run(self, plan: Plan, compiled, run_id: str, sender: Sender, emit) -> RunResult:
        s, store = plan.scenario, self.store

        # 1. What must hold before the start.
        for i, check in enumerate(s.precondition):
            outcome = sender.send(method_of(check.call), path_of(check.call), halt=self._stop)
            if self._stop.is_set():
                break
            store.audit("engine", "precondition.checked", run_id, {"call": check.call, "status": outcome.status, "error": outcome.error})
            if outcome.status not in check.expect:
                got = f"status {outcome.status}" if outcome.answered else f"no answer ({outcome.error})"
                reason = Why(f"Precondition {i + 1} failed: {check.call} gave {got}, expected {' or '.join(map(str, check.expect))}. No load was sent.", "precondition", f"{check.call} ({outcome.status or outcome.error})")
                self._end(run_id, "not_started", reason)
                return RunResult(run_id, "not_started", reason)

        # 2. What Marsad shows before the start, and from then on.
        first: dict = {}
        if self._plane is not None and not self._stop.is_set():
            self._watch = watch = observer.Watch(self._plane, plan.target.services, keep=lambda o: store.save_observation(run_id, o))
            watch.round()
            first = {service: next(iter(watch.of(service)), None) for service in watch.services}
            watch.start()
        if self._stop.is_set():
            self._end(run_id, "stopped", self._again(" No load was sent."))
            return RunResult(run_id, "stopped", self._stop_reason)

        # 3. Run what was compiled and approved.
        store.update_run(run_id, state="running", started_at=time.time())
        report = None
        if compiled.steps:
            load, system, first_breach, report = self._search(plan, compiled, run_id, emit)
        else:
            load = self._send(plan, s, compiled, run_id, emit)
            store.save_windows(run_id, load.source, [w.to_dict() for w in load.windows])
            system, first_breach = assertions.evaluate_system(s, load.windows, compiled.request_ids, compiled.variants)
        outcome, reason, windows = load.outcome, load.reason, load.windows
        store.update_run(run_id, state="finishing")

        # 4. Tidy up through the public interface. Not after a stop: a stop means nothing more is sent.
        if outcome is not None and s.teardown:
            store.audit("engine", "teardown.skipped", run_id, {"steps": len(s.teardown), "outcome": outcome})
        for n, step in enumerate(s.teardown if outcome is None else ()):
            if self._stop.is_set():
                store.audit("engine", "teardown.skipped", run_id, {"steps": len(s.teardown) - n, "outcome": "stopped"})
                break
            path = path_of(step.call)
            for name in placeholders(step.call):
                path = path.replace("{" + name + "}", str(_one_value(s, step.params[name])))
            result = sender.send(method_of(step.call), path, {k: _one_value(s, v) for k, v in step.query.items()}, _fill(s, step.body), halt=self._stop)
            store.audit("engine", "teardown.sent", run_id, {"call": step.call, "status": result.status, "error": result.error})

        # 5. Verdict. What Marsad should show may come minutes after the load.
        stopped_before = self._stop.is_set()
        marsad = self._judge_marsad(s, windows, first, load.phase_at, first_breach, outcome, emit)
        if outcome is None and s.assert_.marsad and self._stop.is_set() and not stopped_before:
            outcome, reason = "stopped", self._again(" The load had already ended. What Marsad would have shown later is not known.", "stopped_after")
        if outcome is None:
            outcome = assertions.run_outcome(system + marsad)
            if not windows:
                outcome, reason = "aborted", Why("The load executor left no measurements.", "left_nothing")
            if outcome == "passed" and not any(w.codes for w in windows):
                outcome, reason = "inconclusive", Why("The target answered none of the requests, so nothing about it was shown.", "no_answers")
            if report is None:
                asked, sent = plan.load_requests, sum(w.sent for w in windows)
                if outcome == "passed" and sent < MIN_DELIVERED * asked:
                    outcome, reason = "inconclusive", Why(f"Only {sent} of the {asked} requests asked for were sent, because the cap on requests in flight was reached. The target was not put under the load described.", "undelivered", f"{sent}/{asked}")
            else:
                reason = report["answer"]
                outcome = "inconclusive" if report["ended"] == "undecided" and outcome == "passed" else outcome
        store.save_verdicts(run_id, "system", [r.to_dict() for r in system])
        store.save_verdicts(run_id, "marsad", [r.to_dict() for r in marsad])
        if report is not None:
            store.update_run(run_id, report=report)

        record = _stimulus(plan, run_id, windows, load, outcome, compiled.variants)
        store.save_stimulus(run_id, record)
        self._end(run_id, outcome, reason)
        return RunResult(run_id, outcome, reason, system, marsad, windows, record, first_breach, report)

    # ── The load ─────────────────────────────────────────────────────
    def _send(self, plan: Plan, s: Scenario, compiled, run_id: str, emit) -> _Load:
        """Starts the load executor once and follows it to its end."""
        store, load = self.store, _Load()
        seconds = sum(p.seconds for p in s.load.phases)
        load_started = threading.Event()

        def on_phase(name: str, index: int) -> None:
            load.phase_at[name] = time.time()
            load_started.set()
            emit("phase", {"name": name})

        console = ConsoleReader(on_window=lambda w: emit("window", w.to_dict()), on_phase=on_phase)
        launched = time.time()
        self._handle = self.executor.start(compiled, console.feed, self._value)
        store.audit("engine", "load.started", run_id, {"executor": self.executor.name, "version": self.executor.version, "scenario": s.scenario})
        while self._handle.poll() is None:
            if self._stop.wait(0.1):
                load.outcome, load.reason = "stopped", self._stop_reason
                break
            now = time.time()
            if load.stress is None and s.stress is not None and load_started.is_set():
                load.stress = self._start_stress(plan, s, seconds)
            if not load_started.is_set() and now - launched > STARTUP_ALLOWANCE:
                load.outcome, load.reason = "aborted", Why(f"The load executor sent nothing in {STARTUP_ALLOWANCE} seconds.", "not_started_in_time")
                break
            if load_started.is_set() and now - min(load.phase_at.values()) > seconds + DRAIN_ALLOWANCE:
                load.outcome, load.reason = "aborted", Why("The load ran past its planned duration and was ended by the engine.", "ran_over")
                break
        load.ended_at = time.time()
        if load.outcome:
            self._handle.stop()
        code = self._handle.wait(timeout=30)
        if load.stress is not None:
            load.stress.stop()
            load.stress.join(timeout=35)
        if load.outcome is None and code != 0 and self._stop.is_set():
            load.outcome, load.reason = "stopped", self._stop_reason      # the stop ended the load before the loop above saw it
        if load.outcome is None and code != 0:
            load.outcome, load.reason = "aborted", Why(f"The load executor ended with exit code {code}. See console.log in the run folder.", "tool_ended")
        store.audit("engine", "load.ended", run_id, {"exit": code, "outcome": load.outcome, "reason": load.reason})

        # What was measured. The report is exact; the console is what remains when there is none.
        exact = self.executor.windows(compiled) if load.outcome is None else None
        load.windows = exact if exact is not None else console.finish()
        load.source = "report" if exact is not None else "console"
        self._handle.close()
        self._handle = None
        return load

    def _search(self, plan: Plan, compiled, run_id: str, emit) -> tuple[_Load, list, int | None, dict]:
        """Repeats the load at rising rates. The last load, the results that decided, the first breach, and the report."""
        store, rest = self.store, units.duration_seconds(plan.scenario.search.rest)
        whole, steps, best = _Load(), [], None
        answer, ended, results, breach, failed_rate = "", "end", [], None, None
        for i, (s, step) in enumerate(zip(plan.steps, compiled.steps)):
            if i and self._stop.wait(rest):
                whole.outcome, whole.reason = "stopped", self._stop_reason
                break
            rate = s.load.phases[0].arrivals
            store.save_scenario(plan.step_digests[i], canonical_json(s), "search", parent=plan.digest)
            emit("step", {"step": i + 1, "of": len(plan.steps), "rate": rate})
            load = self._send(plan, s, step, run_id, emit)
            store.save_windows(run_id, load.source, [{**w.to_dict(), "step": i + 1} for w in load.windows])
            found, first_breach = assertions.evaluate_system(s, load.windows, step.request_ids, step.variants)
            sent, asked = sum(w.sent for w in load.windows), round(units.rate_value(rate) * s.load.phases[0].seconds)
            outcome = load.outcome or assertions.run_outcome(found)
            if outcome == "passed" and (sent < MIN_DELIVERED * asked or not any(w.codes for w in load.windows)):
                outcome = "inconclusive"
            record = {"step": i + 1, "rate": rate, "scenario_digest": plan.step_digests[i], "outcome": outcome, "sent": sent, "asked": asked,
                      "results": [r.to_dict() for r in found], "p95": max((w.response_ms.get("p95") or 0 for w in load.windows), default=None),
                      "marsad": self._marsad_now()}
            steps.append(record)
            store.save_step(run_id, record)
            whole.windows += load.windows
            whole.phase_at.setdefault(s.load.phases[0].name, min(load.phase_at.values(), default=time.time()))
            whole.ended_at, whole.source = load.ended_at, load.source
            whole.stress = load.stress or whole.stress
            if load.outcome:
                whole.outcome, whole.reason = load.outcome, load.reason
                break
            if outcome == "passed":
                best, results = rate, found
                continue
            if outcome == "failed":
                ended, failed_rate, breach = "limit", rate, first_breach
                # The run answers its question when there is a rate that held. The results shown are that rate's.
                results = results or found
            else:
                ended, results = "undecided", found if not results else results
            break
        failed = [r for r in (steps[-1]["results"] if steps and ended == "limit" else []) if r["outcome"] == assertions.FAILED]
        step_size = plan.scenario.search.step
        if whole.outcome:
            answer = Why(f"The search was cut short. It held at {best}." if best else "The search was cut short before any rate was judged.", "search_cut", best or "—")
        elif ended == "limit":
            answer = Why(f"It held at {best} and failed at {failed_rate}. The limit lies between them.", "search_limit", f"{best}، وفشل عند {failed_rate}") if best else Why(f"It already failed at the first rate, {failed_rate}. The limit is below it.", "search_below", failed_rate)
        elif ended == "undecided":
            answer = Why(f"The step at {steps[-1]['rate']} could not be judged, so the search ended there." + (f" It held at {best}." if best else ""), "search_undecided", steps[-1]["rate"])
        else:
            answer = Why(f"No limit was found: it held up to {best}, the highest rate of this search.", "search_end", best)
        report = {"ended": "stopped" if whole.outcome else ended, "answer": answer, "why": why_of(answer), "last_passing": best, "first_failing": failed_rate, "step": step_size, "failed": failed, "steps": len(steps), "planned": len(plan.steps)}
        return whole, results, breach, report

    def _marsad_now(self) -> dict | None:
        """The latest reading of each service, for the report of a search."""
        if self._watch is None:
            return None
        out = {}
        for service in self._watch.services:
            latest = next(iter(reversed(self._watch.of(service))), None)
            out[service] = {"band": latest["band"], "gate": latest["gate"], "open": [i["number"] for i in latest["incidents"] if observer.is_open(i)]} if latest else None
        return out

    # ── Marsad ───────────────────────────────────────────────────────
    def _judge_marsad(self, s: Scenario, windows: list, first: dict, phase_at: dict, breach: int | None, outcome: str | None, emit) -> list:
        def all_as(reason: str) -> list:
            return [assertions.Result(a.model_dump(exclude_none=True), assertions.NOT_EVALUABLE, reason) for a in s.assert_.marsad]
        watch = self._watch
        if not s.assert_.marsad:
            if watch is not None:
                watch.stop()
            return []
        if watch is None:
            return all_as(Why("No simulation Marsad is connected.", "no_plane"))
        if outcome is not None or not windows:
            watch.stop()
            return all_as(Why("The load did not run to its end.", "load_cut"))
        start, end = min(w.first_ms for w in windows), max(w.last_ms for w in windows)
        phases, at = {}, start
        for p in s.load.phases:
            phases[p.name] = at
            at += p.seconds * 1000
        last = observer.deadline(s, start, end, phases, breach)
        waits_for_nothing = any(not a.expects_event for a in s.assert_.marsad)
        emit("phase", {"name": "marsad"})
        while not self._stop.wait(0.5):
            now = time.time() * 1000
            measured = not waits_for_nothing or all(watch.measured_until(service) >= end for service in watch.services) or now > end + observer.SETTLE * 1000
            if now > last and measured and watch.seen and watch.seen[-1]["at"] >= min(last, now - 2000 * watch.every):
                break
            # Everything that was waited for has happened: there is nothing more to learn.
            if not waits_for_nothing and not any(r.evidence.get("pending") for r in observer.evaluate(s, watch, first, start, end, phases, breach)):
                break
        watch.stop()
        watch.join(timeout=15)
        results = observer.evaluate(s, watch, first, start, end, phases, breach)
        for r in results:
            r.evidence.pop("pending", None)
        return results

    def _start_stress(self, plan: Plan, s: Scenario, total: int) -> Stress:
        delay, seconds, at = 0.0, float(total), 0
        for phase in s.load.phases:
            if phase.name == s.stress.during:
                delay, seconds = float(at), float(phase.seconds)
            at += phase.seconds
        thread = Stress(plan.origin, method_of(s.stress.call), path_of(s.stress.call), units.rate_value(s.stress.rate), seconds,
                        size=units.size_bytes(s.stress.size) if s.stress.size else None, hold=units.duration_seconds(s.stress.hold) if s.stress.hold else None, delay=delay, headers=self._header)
        thread.start()
        self.store.audit("engine", "stress.started", self.run_id, {"pattern": s.stress.pattern, "call": s.stress.call, "size": s.stress.size, "hold": s.stress.hold, "rate": s.stress.rate})
        return thread


def _one_value(s, value: object) -> object:
    """A teardown step is sent once, so a template gives its first value."""
    parsed = parse_template(value) if isinstance(value, str) else None
    if parsed is None:
        return value
    return parsed[1][0] if parsed[0] == "int" else s.data[parsed[1][0]][0]


def _fill(s, node: object) -> object:
    if isinstance(node, dict):
        return {k: _fill(s, v) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(s, v) for v in node]
    return _one_value(s, node)


def _answers(windows: list[Window]) -> tuple[dict, dict]:
    codes: dict = {}
    errors: dict = {}
    for w in windows:
        for code, n in w.codes.items():
            codes[code] = codes.get(code, 0) + n
        for kind, n in w.errors.items():
            errors[kind] = errors.get(kind, 0) + n
    return codes, errors


def _mutation(s: Scenario, windows: list[Window], variants: tuple) -> dict | None:
    """What became of each wrong input: rejected (400 to 499), accepted, failed (500 and above or no answer), or not sent."""
    if not variants:
        return None
    rows = []
    for v in variants:
        part = assertions.pooled(windows, [v["id"]])
        failed = sum(n for c, n in part.codes.items() if c.startswith("5")) + sum(part.errors.values())
        rejected = sum(n for c, n in part.codes.items() if c.startswith("4"))
        sent = sum(part.codes.values()) + sum(part.errors.values())
        rows.append({**v, "sent": sent, "answers": {**part.codes, **part.errors}, "result": "not_sent" if not sent else "failed" if failed else "rejected" if rejected == sent else "accepted"})
    return {"share": s.inputs.share, "fields": list(s.inputs.mutate), "variants": rows}


def _stimulus(plan: Plan, run_id: str, windows: list[Window], load: _Load, outcome: str, variants: tuple) -> dict:
    """The labelled account of what was sent and when: known truth for measuring detection (SIM-FR44)."""
    s = plan.scenario
    phases, offset = [], 0
    for phase in s.load.phases:
        phases.append({
            "name": phase.name, "offset_seconds": offset, "seconds": phase.seconds,
            "from_per_second": phase.start_rate, "to_per_second": phase.end_rate,
            "asked": round((phase.start_rate + phase.end_rate) / 2 * phase.seconds),
            "started_at": load.phase_at.get(phase.name),
        })
        offset += phase.seconds
    codes, errors = _answers(windows)
    return {
        "run": run_id, "scenario": s.scenario, "scenario_digest": plan.digest, "target": plan.target.id, "target_url": plan.origin.url,
        "services": list(plan.target.services), "target_revision": plan.target.revision, "seed": plan.seed, "outcome": outcome,
        "first_request_ms": min((w.first_ms for w in windows), default=None), "last_request_ms": max((w.last_ms for w in windows), default=None),
        "stopped_at": load.ended_at if outcome in ("stopped", "aborted") else None, "phases": phases,
        "search": {"to": s.search.to, "step": s.search.step, "rest": s.search.rest} if s.search else None,
        "requests": [{"id": f"r{i}", "name": r.name, "call": r.call, "weight": r.weight} for i, r in enumerate(s.requests)],
        "asked": plan.load_requests if s.search else sum(p["asked"] for p in phases), "sent": sum(w.sent for w in windows), "skipped": sum(w.skipped for w in windows),
        "answers": codes, "no_answer": errors,
        "stress": load.stress.result() if load.stress is not None else None, "mutation": _mutation(s, windows, variants),
        "measured_from": load.source,
        # Without the executor's report, up to the last 13 seconds before the end were sent but not counted here.
        "complete": load.source == "report",
        "windows": [{"start_ms": w.start_ms, "sent": w.sent, "rate": w.rate} for w in windows],
    }
