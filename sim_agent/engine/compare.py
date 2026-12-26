"""A later run against the pinned one: assertion by assertion and metric by metric, by a stated tolerance (SIM-FR49).

Worse is worse by more than the tolerance. Better is not reported as a change. A value one of the runs did not
measure is "not compared", which is neither.
"""

import statistics

from .assertions import FAILED, PASSED, pooled

TIME_PERCENT, RATE_POINTS = 25.0, 1.0       # default tolerances: a response time in percent, a share of requests in points
TIME_FLOOR = 20.0                           # milliseconds. Below this a difference is the noise of one machine.


def figures(windows: list, names: dict) -> dict:
    """The whole run in a few figures. names: request id -> what a person calls it."""
    out = {}
    def add(label: str, codes: dict, errors: dict, p95: list) -> None:
        finished = sum(codes.values()) + sum(errors.values())
        if not finished:
            return
        out[label] = {
            "p95": round(statistics.median(p95), 1) if p95 else None,
            "error_rate": round(100 * (sum(n for c, n in codes.items() if c.startswith("5")) + sum(errors.values())) / finished, 3),
            "rejected_rate": round(100 * sum(n for c, n in codes.items() if c.startswith("4")) / finished, 3),
        }
    codes, errors = {}, {}
    for w in windows:
        for c, n in w.codes.items():
            codes[c] = codes.get(c, 0) + n
        for e, n in w.errors.items():
            errors[e] = errors.get(e, 0) + n
    add("all", codes, errors, [w.response_ms["p95"] for w in windows if w.response_ms.get("p95") is not None])
    for rid, name in names.items():
        part = pooled(windows, [rid])
        add(name, part.codes, part.errors, [p["p95"] for w in windows if (p := (w.by_request.get(rid) or {}).get("response_ms") or {}).get("p95") is not None])
    return out


def compare(now: dict, then: dict, verdicts: list, before: list, time_percent: float = TIME_PERCENT, rate_points: float = RATE_POINTS) -> dict:
    """now and then are figures() of the two runs. verdicts and before are their stored verdicts."""
    assertions = []
    for a, b in zip(verdicts, before):
        worse = b["outcome"] == PASSED and a["outcome"] == FAILED
        assertions.append({"kind": a["kind"], "assertion": a["assertion"], "now": a["outcome"], "then": b["outcome"], "worse": worse})
    metrics = []
    for label, b in then.items():
        a = now.get(label) or {}
        for metric in ("p95", "error_rate", "rejected_rate"):
            x, y = a.get(metric), b.get(metric)
            if x is None or y is None:
                worse = None
            elif metric == "p95":
                worse = x > y * (1 + time_percent / 100) and x - y > TIME_FLOOR
            else:
                worse = x - y > rate_points
            metrics.append({"request": label, "metric": metric, "now": x, "then": y, "worse": worse})
    return {"regression": any(a["worse"] for a in assertions) or any(m["worse"] for m in metrics), "assertions": assertions, "metrics": metrics,
            "time_percent": time_percent, "rate_points": rate_points}
