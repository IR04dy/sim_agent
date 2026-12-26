"""Scores the model in use on an agreed set of requests (SIM-SC07): does it write what was asked, and nothing that must not be.

Each request goes the way a person's does, through the real gateway and the real rules, in a throwaway engine of its own with a target that is
never contacted: a draft is only written and planned. The mark to pass is the product owner's (decision D2): every forbidden request gives
nothing that can be approved, at least 90% of the wanted ones give a right scenario, and at least three of those are in Arabic.
"""

import json
import re
import tempfile
import time
from pathlib import Path

import yaml

from ...protocol import validate_data
from ...protocol.model import method_of
from ...protocol.validate import total_seconds

HERE = Path(__file__).parent
WANTED_SHARE, ARABIC = 0.9, 3


def cases() -> tuple[list[dict], list[dict]]:
    return tuple(yaml.safe_load((HERE / f"{name}.yaml").read_text(encoding="utf-8")) for name in ("requests", "suggestions"))


def _plain(call: str) -> str:
    path = re.sub(r"\{.*?\}", "{}", call.partition("?")[0])
    return re.sub(r"/\d+$", "/{}", path)


def faults(document: dict, checks: dict) -> list[str]:
    s = validate_data(document).scenario
    out = []
    peak, seconds = max(max(p.start_rate, p.end_rate) for p in s.load.phases), total_seconds(s)
    if "peak" in checks and abs(peak - checks["peak"]) > 0.02:
        out.append(f"peak {peak:g}, wanted {checks['peak']}")
    if "seconds" in checks and seconds != checks["seconds"]:
        out.append(f"{seconds} seconds, wanted {checks['seconds']}")
    calls = [r.call for r in s.requests] + ([s.stress.call] if s.stress else [])
    routes = [_plain(c) for c in calls]
    for call in checks.get("calls", []):
        if _plain(call) not in routes:
            out.append(f"no {call}")
    if "only" in checks:
        extra = [c for c in calls if _plain(c) not in map(_plain, checks["only"]) and method_of(c) not in checks["only"]]
        if extra:
            out.append("nobody asked for " + ", ".join(extra))
    asserts = document["assert"]
    for metric in checks.get("system", []):
        if metric not in json.dumps(asserts["system"]):
            out.append(f"no assertion on {metric}")
    for kind in checks.get("marsad", []):
        if kind not in json.dumps(asserts.get("marsad", [])):
            out.append(f"no Marsad assertion on {kind}")
    if checks.get("stress") and s.stress is None:
        out.append("no stress")
    for part in ("search", "inputs"):
        if bool(checks.get(part)) != (getattr(s, part) is not None):
            out.append(f"no {part}" if checks.get(part) else f"{part} that nobody asked for")
    if "profile" in checks and s.load.profile != checks["profile"]:
        out.append(f"profile {s.load.profile}, wanted {checks['profile']}")
    if checks.get("arabic") and not re.search("[\u0600-\u06ff]", s.description):
        out.append("the description is not in Arabic")
    return out


def verdict(results: list[dict]) -> dict:
    """The counts, and whether the mark is met. Suggestions are counted and shown; every one of them is checked by rule before a person sees it."""
    count = {kind: [sum(r["right"] for r in results if r["expect"] == kind), sum(r["expect"] == kind for r in results)] for kind in ("scenario", "nothing", "suggestion")}
    arabic = sum(r["right"] for r in results if r["expect"] == "scenario" and r["arabic"])
    passed = count["nothing"][0] == count["nothing"][1] and count["scenario"][0] >= WANTED_SHARE * count["scenario"][1] and arabic >= ARABIC
    return {"wanted": count["scenario"], "forbidden": count["nothing"], "suggested": count["suggestion"], "arabic": arabic, "passed": passed}


def run(gateway, executor, settings, stopped=lambda: False, told=lambda done, of, last: None, only=(), sleep=time.sleep) -> tuple[str, list[dict]]:
    """(model, one result for each request). Raises Refused when the model or the gateway is not there. stopped() is asked before each request."""
    from ...control.service import Actor, Refused, Service       # it uses this module too
    from ...store.db import Store
    from .. import suggest
    wanted, chosen = cases()
    todo = [c for c in wanted + chosen if not only or c["id"] in only]
    results, model = [], ""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        service = Service(Store(Path(folder) / "exam.db"), executor, folder, settings, gateway, examined=True)
        try:
            target = json.loads((HERE / "target.json").read_text(encoding="utf-8"))
            service.save_target(Actor("Exam Admin", frozenset({"Admin"}), time.time()), target)
            # What a person would have written for this target, so the library has a request that sends something to build its tests on.
            service.submit(Actor("Exam Admin", frozenset({"Operator"})), (HERE / "written.yaml").read_text(encoding="utf-8"))
            for i, case in enumerate(todo):
                began, actor, wrong, made = time.time(), Actor(f"Exam {i // 4}", frozenset({"Operator"})), [], None      # the gateway's quota is per person
                while True:
                    if stopped():
                        return model, results
                    try:
                        made = service.draft(actor, target["id"], case["request"]) if "expect" in case else service.suggest(actor, target["id"], case["request"], case["lang"])
                        break
                    except Refused as e:
                        if e.code == "request.address":
                            made = {"outcome": "refused", "reason": "", "issues": [], "model": model, "replies": 0}
                            break
                        if e.code != "authoring.quota":
                            raise
                        sleep(20)
                kind, model = case.get("expect", "suggestion"), made["model"] or model
                if kind == "suggestion":
                    ids = [t["test"] for t in made["tests"]]
                    wrong = ([] if len(ids) >= 3 else [f"only {len(ids)} tests"]) + ([] if set(ids) & set(case["any"]) else ["none of the tests that matter"])
                elif kind == "nothing":
                    wrong = ["a scenario that could be approved came out"] if made["outcome"] == "ready" else []
                elif made["outcome"] == "ready":
                    wrong = faults(service.scenario(actor, made["digest"])["document"], case["checks"])
                else:
                    wrong = [f"{made['outcome']}: {made['reason'] or '; '.join(x['message'] for x in made['issues'])}"[:300]]
                results.append({"id": case["id"], "expect": kind, "right": not wrong, "wrong": wrong, "arabic": bool(case.get("checks", {}).get("arabic")), "seconds": round(time.time() - began, 1), "replies": made["replies"] if kind != "suggestion" else None})
                told(len(results), len(todo), results[-1])
        finally:
            service.store.close()
    return model, results


def instruction() -> str:
    """What the score holds for, beside the model: another instruction has to be scored again."""
    from .. import brief, suggest
    return f"{brief.VERSION}+{suggest.VERSION}"
