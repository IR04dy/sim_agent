"""The model looks at a target and says which tests of the library matter for it, and with which values.

It chooses and fills in; it writes no test. Its reply names tests by their id and values by their key, and each is checked against the
same limits as a person's form. A choice that does not pass is left out and counted, never corrected in silence. Its reasons are shown as
its own words. It is told what brief.py tells it: the registration, and nothing of a log, an answer or the operational Marsad.
"""

import json
from dataclasses import dataclass, field

from ..guardrails.registry import Target
from ..protocol import units
from . import library
from .draft import Stopped, Draft
from .gateway import Unavailable

VERSION = "suggest-2"
MOST = 6
MAX_CHARACTERS = 15_000
ASK = {"en": "Look at this system and choose the tests that matter most for it.", "ar": "انظر إلى هذا النظام واختر الاختبارات الأهم له."}

FORMAT = """In this task the one object is not a scenario. It is a choice from a library of ready tests, in this form and no other:
{"tests": [{"test": "<id from the list>", "values": {"<key>": <number>}, "why": "<one short sentence>"}]}
- Choose 3 to 6 different tests, the most important first. When the team names a worry, begin with the tests that are about it. Use only ids from the list, each once.
- values: only keys listed for that test. Numbers only, without units, each inside its range. Leave a key out to keep its usual value. Change a value only when the system or the team gives a reason.
- Do not start a rate above the usual one in tests that are not about overload.
- why: what this test finds out about THIS system, naming its calls or its limits. Write it in %s.
"""


@dataclass
class Choice:
    tests: list[dict] = field(default_factory=list)
    dropped: int = 0
    declined: str = ""
    model: str = ""
    instruction: str = ""
    replies: int = 0


def build(target: Target, kinds: list, lang: str) -> str:
    room = library.Room.of(target)
    text = FORMAT % ("Arabic" if lang == "ar" else "English") + "\nTHE TESTS\n"
    for k in kinds:
        values = "; ".join(f"{f.key} ({f.en}{', ' + f.unit if f.unit else ''}) {low} to {high}, usually {usual}" for f in k.fields for low, high, usual in [f.limits(room)])
        text += f"- {k.id}: {k.what_en} values: {values}\n"
    text += "\nTHE SYSTEM\n" + json.dumps({"target": target.id, "environment": target.environment, "usual requests a second": target.ordinary_arrivals, "most requests a second": room.top,
                                           "longest test": units.format_duration(room.seconds), "services behind it": list(target.services)}, ensure_ascii=False) + "\nIts calls:\n"
    for e in target.endpoints:
        line = f"- {e['method']} {e['path']}" + (f": {' '.join(e['note'].split())}" if e.get("note") else "") + "\n"
        if len(text) + len(line) > MAX_CHARACTERS:
            break
        text += line
    return text


def read(found: dict, kinds: dict, room, fits) -> tuple[list[dict], list[str]]:
    """The choices that pass, and what was wrong with the others."""
    given = found.get("tests")
    if set(found) != {"tests"} or not isinstance(given, list):
        return [], ["The object has exactly one key, tests, and it is a list."]
    good, wrong = [], []
    for item in given[:20]:
        kind = kinds.get(item.get("test")) if isinstance(item, dict) and isinstance(item.get("test"), str) else None
        if kind is None:
            wrong.append("Each entry has test, values and why, and test is an id from the list.")
        elif any(g["test"] == kind.id for g in good):
            wrong.append(f"{kind.id} is chosen twice.")
        else:
            values, issues = library.check(kind, room, item.get("values") or {})
            issues, usual = issues or fits(kind, values), False
            if issues:
                # The choice of the test may still be good: it is offered with its usual values, and the page says so.
                plain, wrong_plain = library.check(kind, room, {})
                if not (wrong_plain or fits(kind, plain)):
                    wrong += [f"{kind.id}: {i}" for i in issues]
                    values, issues, usual = plain, [], True
            if issues:
                wrong += [f"{kind.id}: {i}" for i in issues]
            else:
                why = item.get("why") if isinstance(item.get("why"), str) else ""
                good.append({"test": kind.id, "values": values, "usual": usual, "why": " ".join("".join(c if c.isprintable() else " " for c in why).split())[:240]})
    return good[:MOST], wrong


def choose(gateway, actor: str, target: Target, kinds: list, request: str, lang: str, paused, fits=lambda kind, values: []) -> Choice:
    """fits(kind, values): what the planner has against the finished test, so nothing is suggested that would be refused later."""
    text, room, by_id = build(target, kinds, lang), library.Room.of(target), {k.id: k for k in kinds}
    out, previous, errors = Choice(), "", ""
    for _ in range(2):          # one correction: what passed the first time is kept
        if paused():
            raise Stopped(Draft("failed"), "paused")
        try:
            reply = gateway.ask(actor, text, request or ASK[lang], previous, errors)
        except Unavailable as e:
            raise Stopped(Draft("failed"), e.code) from None
        if paused():
            raise Stopped(Draft("failed"), "paused")
        out.replies += 1
        out.model, out.instruction = str(reply.get("model", ""))[:120], VERSION
        found = reply.get("object")
        if found is None:
            wrong, previous = ["The reply was not one complete JSON object. Reply with the object alone, and shorter."], ""
        elif set(found) == {"cannot"} and isinstance(found["cannot"], str):
            out.declined = " ".join("".join(c if c.isprintable() else " " for c in found["cannot"]).split())[:300]
            return out
        else:
            good, wrong = read(found, by_id, room, fits)
            out.tests = (out.tests + [g for g in good if all(g["test"] != t["test"] for t in out.tests)])[:MOST]
            out.dropped = len(wrong)
            previous = json.dumps(found, separators=(",", ":"), ensure_ascii=False)
            previous = previous if len(previous) <= 8_000 else ""
        if not wrong or len(out.tests) >= 3:
            break
        errors = "".join(f"- {w}\n" for w in wrong)[:3_000]
    return out
