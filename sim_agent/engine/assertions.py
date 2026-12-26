"""Evaluates what the scenario said the system would do, window by window.

An assertion holds when it holds in every window it applies to. It fails at the first window where it
does not, and that window is the evidence. When no window gives it enough to judge, it is "not
evaluable", which is never a pass and never a failure.

Which windows an assertion applies to:
    up_to RATE     windows in which the scenario never asks for more than RATE. Above it nothing is asserted.
                   In a ramp this is the highest rate the window reaches, not its average.
    during PHASE   windows that lie wholly inside the phase.
    neither        every window.
Windows follow the clock, so one can straddle two phases. Such a window mixes two rates and describes
neither phase. It is left out of "during" and "up_to", and counted only by an assertion with no bound.
A phase shorter than about twenty seconds may therefore hold no whole window, and an assertion bound to
it is then not evaluable.
A window with fewer than MIN_SAMPLE finished requests is left out: one failure in five requests says
little. timeouts is the exception: it is a count over all the windows the assertion applies to. So is an
assertion for wrong-inputs: they are few in each window, and are judged together.
"""

from dataclasses import dataclass, field

from ..protocol import units
from ..protocol.model import Scenario, SystemAssertion
from ..protocol.say import Why, why_of
from ..protocol.validate import WRONG_INPUTS
from .windows import TIMEOUTS, Window

MIN_SAMPLE = 20
EDGE_MS = 500      # how far a window's first or last measurement may sit outside a phase and still count as inside it
PASSED, FAILED, NOT_EVALUABLE = "passed", "failed", "not_evaluable"
_OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


@dataclass
class Result:
    assertion: dict
    outcome: str
    reason: str | None = None
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"assertion": self.assertion, "outcome": self.outcome, "reason": self.reason, "why": why_of(self.reason), "evidence": self.evidence}


def timeline(s: Scenario, start_ms: int) -> list[tuple[str, int, int]]:
    """Each phase with the time it runs, counted from the first measurement of the run."""
    out, at = [], start_ms
    for phase in s.load.phases:
        out.append((phase.name, at, at + phase.seconds * 1000))
        at += phase.seconds * 1000
    return out


def _inside(window: Window, start: int, end: int) -> bool:
    return window.first_ms >= start - EDGE_MS and window.last_ms <= end + EDGE_MS


def _planned_peak(s: Scenario, window: Window, phases: dict) -> float | None:
    """The highest rate the scenario asks for inside this window, or None when it straddles two phases."""
    for phase in s.load.phases:
        start, end = phases[phase.name]
        if _inside(window, start, end):
            at = [min(1.0, max(0.0, (t - start) / (end - start))) for t in (window.first_ms, window.last_ms)]
            return max(phase.start_rate + (phase.end_rate - phase.start_rate) * x for x in at)
    return None


def pooled(windows: list[Window], request_ids) -> Window:
    """One window that holds what all these say about these requests. It has no response times: percentiles do not add up."""
    out = Window(min((w.start_ms for w in windows), default=0), min((w.first_ms for w in windows), default=0), max((w.last_ms for w in windows), default=0))
    for w in windows:
        for name in request_ids:
            part = w.by_request.get(name) or {}
            for kind in ("codes", "errors"):
                for what, n in (part.get(kind) or {}).items():
                    getattr(out, kind)[what] = getattr(out, kind).get(what, 0) + n
    return out


def _figures(window: Window, request_id: str | None) -> tuple[dict, dict, dict]:
    if request_id is None:
        return window.codes, window.errors, window.response_ms
    part = window.by_request.get(request_id) or {"codes": {}, "errors": {}, "response_ms": {}}
    return part["codes"], part["errors"], part["response_ms"]


def _measure(a: SystemAssertion, window: Window, request_id: str | None) -> tuple[float | None, int]:
    """The measured value in one window and how many finished requests it rests on."""
    codes, errors, response = _figures(window, request_id)
    finished = sum(codes.values()) + sum(errors.values())
    if a.metric in ("p50", "p95", "p99"):
        return response.get(a.metric), int(response.get("count", 0))
    if finished == 0:
        return None, 0
    if a.metric == "error_rate":
        failed = sum(n for code, n in codes.items() if code.startswith("5")) + sum(errors.values())
        return round(100 * failed / finished, 3), finished
    if a.metric == "rejected_rate":
        return round(100 * sum(n for code, n in codes.items() if code.startswith("4")) / finished, 3), finished
    return float(sum(n for kind, n in errors.items() if kind in TIMEOUTS)), finished


def _threshold(a: SystemAssertion) -> float:
    if a.metric in ("p50", "p95", "p99"):
        return float(units.time_ms(a.value))
    if a.metric == "timeouts":
        return float(a.value)
    return units.percent_value(a.value)


def evaluate_system(s: Scenario, windows: list[Window], request_ids: dict, wrong: tuple = ()) -> tuple[list[Result], int | None]:
    """The result of each system assertion, and the start of the first window in which one failed."""
    results: list[Result] = []
    first_breach: int | None = None
    if not windows:
        return [Result(a.model_dump(exclude_none=True), NOT_EVALUABLE, Why("The run left no measurements.", "no_measurements")) for a in s.assert_.system], None
    phases = {name: (start, end) for name, start, end in timeline(s, min(w.first_ms for w in windows))}
    names = {r.name: request_ids[i] for i, r in enumerate(s.requests) if r.name}

    for a in s.assert_.system:
        record = a.model_dump(exclude_none=True)
        request_id = names.get(a.request) if a.request else None
        applies = [w for w in windows if w.sent or w.codes or w.errors]
        if a.during:
            applies = [w for w in applies if _inside(w, *phases[a.during])]
        if a.up_to:
            applies = [w for w in applies if (peak := _planned_peak(s, w, phases)) is not None and peak <= units.rate_value(a.up_to)]
        threshold, holds = _threshold(a), _OPS[a.op]
        if a.request == WRONG_INPUTS and applies:
            applies, request_id = [pooled(applies, [v["id"] for v in wrong])], None

        if a.metric == "timeouts":
            total = sum(_measure(a, w, request_id)[0] or 0 for w in applies)
            if not applies:
                results.append(Result(record, NOT_EVALUABLE, Why("No window falls inside this assertion's bound.", "no_window")))
            elif holds(total, threshold):
                results.append(Result(record, PASSED, evidence={"measured": total, "windows": len(applies)}))
            else:
                worst = max(applies, key=lambda w: _measure(a, w, request_id)[0] or 0)
                results.append(Result(record, FAILED, Why(f"{int(total)} requests timed out.", "timed_out", int(total)), {"measured": total, "window_start_ms": worst.start_ms, "rate": worst.rate}))
                first_breach = min(first_breach or worst.start_ms, worst.start_ms)
            continue

        judged, failure, worst = 0, None, None
        for w in sorted(applies, key=lambda w: w.start_ms):
            value, sample = _measure(a, w, request_id)
            if value is None or sample < MIN_SAMPLE:
                continue
            judged += 1
            worst = value if worst is None else (max if a.op in ("<", "<=") else min)(worst, value)
            if failure is None and not holds(value, threshold):
                failure = (w, value, sample)
        if failure:
            w, value, sample = failure
            unit = " ms" if a.metric.startswith("p") else "%"
            results.append(Result(record, FAILED, Why(f"Measured {value:g}{unit} where the scenario says {a.op} {a.value}.", "measured", f"{value:g}{unit}"),
                                  {"measured": value, "window_start_ms": w.start_ms, "rate": w.rate, "sample": sample, "windows_judged": judged}))
            first_breach = min(first_breach or w.start_ms, w.start_ms)
        elif judged:
            results.append(Result(record, PASSED, evidence={"worst": worst, "windows_judged": judged}))
        else:
            reason = Why("No window falls inside this assertion's bound.", "no_window") if not applies else Why(f"No window inside the bound holds {MIN_SAMPLE} finished requests.", "few_samples")
            results.append(Result(record, NOT_EVALUABLE, reason, {"windows_in_bound": len(applies)}))
    return results, first_breach


def run_outcome(results: list[Result]) -> str:
    """Passed when every assertion passed, failed when any failed, inconclusive when none failed but some could not be decided."""
    outcomes = [r.outcome for r in results]
    if FAILED in outcomes:
        return "failed"
    return "inconclusive" if NOT_EVALUABLE in outcomes else "passed"
