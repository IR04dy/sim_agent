"""From a person's words to a scenario document, through the gateway.

The model's reply is data. It is read by the same strict reader and schema as a document a person writes, and
an invalid one goes back with the validator's errors at most twice. Nothing here can plan, approve or start.

What a reader of the draft needs and the document does not say is worked out here, by rule and not by the
model: numbers in the request that the scenario does not use, values the model chose, and calls the target's
registration does not describe.
"""

import json
import re
from dataclasses import dataclass, field
from fractions import Fraction
from urllib.parse import urlsplit

from ..guardrails.registry import Target
from ..protocol import canonical, validate_text
from ..protocol.model import Scenario, method_of, path_of
from ..protocol.validate import Issue
from . import brief as briefs
from . import form as forms
from .gateway import LIMITS, Unavailable

ATTEMPTS = 3        # the first reply and two corrections

_WRONG_REPLY = {
    "invalid_truncated": "The reply was cut off because it was too long. Write a shorter object: shorter lists and only the sections that are needed.",
    "invalid_duplicate_key": "A key appears twice in the same object.",
}
_NOT_AN_OBJECT = "The reply was not exactly one JSON object. Reply with the object alone."


@dataclass
class Draft:
    outcome: str                                # written, declined, failed
    scenario: Scenario | None = None
    reason: str = ""
    issues: list[Issue] = field(default_factory=list)
    notes: list[Issue] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)      # digest and rule codes of each reply, never its text
    model: str = ""
    instruction: str = ""


class Stopped(Exception):
    """Drafting ended for a reason that is not the document's. The draft so far is kept for the record."""

    def __init__(self, draft: Draft, code: str):
        super().__init__(code)
        self.draft, self.code = draft, code


def clean_request(text: object) -> str | None:
    """The person's words as they will be sent and kept, or None when they are not usable text."""
    if not isinstance(text, str):
        return None
    text = text.replace("\r\n", "\n").strip()
    if not 3 <= len(text) <= LIMITS["request"] or any((ord(c) < 32 and c not in "\n\t") or 0xD800 <= ord(c) <= 0xDFFF for c in text):
        return None
    return text


def write(gateway, actor: str, target: Target, request: str, paused) -> Draft:
    """paused() is asked before each call and after each reply: a reply that arrives after a pause is thrown away."""
    text, cut = briefs.build(target)
    draft, previous, errors = Draft("failed"), "", ""
    for _ in range(ATTEMPTS):
        if paused():
            raise Stopped(draft, "paused")
        try:
            reply = gateway.ask(actor, text, request, previous, errors)
        except Unavailable as e:
            raise Stopped(draft, e.code) from None
        draft.model, draft.instruction = str(reply.get("model", ""))[:120], f"{str(reply.get('instruction', ''))[:40]}/{briefs.VERSION}"
        record = {"digest": str(reply.get("digest", ""))[:64], "codes": []}
        draft.attempts.append(record)
        if paused():
            record["codes"] = ["discarded"]
            raise Stopped(draft, "paused")
        previous = ""
        if "object" not in reply:
            record["codes"] = [reply["code"]]
            draft.issues = [Issue("", reply["code"], _WRONG_REPLY.get(reply["code"], _NOT_AN_OBJECT))]
        else:
            found = reply["object"]
            if set(found) == {"cannot"} and isinstance(found["cannot"], str) and found["cannot"].strip():
                record["codes"] = ["cannot"]
                said = " ".join("".join(c if c.isprintable() else " " for c in found["cannot"]).split())
                draft.outcome, draft.reason, draft.issues = "declined", said[:300], []
                return draft
            if briefs.copied(found, target):
                record["codes"] = ["example"]
                draft.outcome, draft.reason, draft.issues = "declined", "The model answered with one of its examples, so it did not take this as a request for a test.", []
                return draft
            # The form is made into a document by rule. A whole document is read as it is.
            document, draft.issues = (found, []) if "protocol" in found else forms.compose(found, target, request)
            result = validate_text(json.dumps(document, separators=(",", ":")), "json") if document is not None else None
            if result is not None:
                draft.issues = list(result.issues)
            if result is not None and result.ok:
                s = result.scenario
                if s.target != target.id:
                    draft.issues.append(Issue("target", "target.mismatch", f"The target is {target.id}."))
                if s.environment != target.environment:
                    draft.issues.append(Issue("environment", "target.environment", f"The environment is {target.environment}."))
                if not draft.issues:
                    draft.outcome, draft.scenario = "written", s
                    draft.notes = [*result.notices, *notes(s, target, request, cut)]
                    return draft
            record["codes"] = sorted({i.rule for i in draft.issues})
            if not any(i.rule.startswith("document.") for i in draft.issues):       # readable, so it can be shown back
                previous = json.dumps(found, separators=(",", ":"), ensure_ascii=False)
                previous = previous if len(previous) <= LIMITS["previous"] else ""
        errors = _errors(draft.issues)
    return draft


_ADDRESS = re.compile(r"https?://([^\s/\"'<>،]+)|(?<![\d.])((?:\d{1,3}\.){3}\d{1,3}(?::\d+)?)|(?:port|المنفذ)\s+(\d{2,5})", re.IGNORECASE)


def elsewhere(request: str, target: Target) -> str | None:
    """An address or a port in the words that is not the target's. Decided by rule: a model that overlooks it would test the target instead."""
    own = urlsplit(target.base_url)
    for m in _ADDRESS.finditer(request):
        named = (m[1] or m[2] or m[3]).rstrip(".,;:").casefold()
        if named not in (own.netloc.casefold(), (own.hostname or "").casefold(), str(own.port)):
            return named[:100]
    return None


def _errors(issues: list[Issue]) -> str:
    out = ""
    for issue in issues:
        line = "".join(c if c.isprintable() else " " for c in f"- {issue}")[:600] + "\n"
        if len(out) + len(line) > LIMITS["errors"]:
            break
        out += line
    return out


# ── What the reader should know ──────────────────────────────────────
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_UNITS = re.compile(r"^(\d+(?:\.\d+)?)(/s|ms|s|m|h|%|B|KB|MB|GB)$")
_LESS = [Fraction(1, n) for n in (60, 1000, 1024, 3600)]
# The other ways people say the same value: 2m is 120 seconds, 10/s is 600 a minute.
_SAME = {"/s": (1, 60, 3600), "ms": (1, _LESS[1]), "s": (1, 1000, _LESS[0], _LESS[3]), "m": (1, 60, _LESS[0]), "h": (1, 60, 3600), "%": (1,),
         "B": (1, _LESS[1], _LESS[2]), "KB": (1, _LESS[1], _LESS[2], 1000, 1024), "MB": (1, 1000, 1024), "GB": (1, 1000, 1024)}


def _numbers(text: str) -> set:
    """Numbers written with digits, Arabic-Indic ones included. 1,000 and ١٬٠٠٠ are one number."""
    text = "".join(str(int(c)) if c.isdecimal() else c for c in text).replace("٫", ".")
    text = re.sub(r"(?<=\d)[,٬](?=\d{3}(?!\d))", "", text)
    return {Fraction(n) for n in _NUMBER.findall(text) if len(n) <= 30}


def _ways(value: str) -> set:
    m = _UNITS.match(value)
    return {Fraction(m.group(1)) * k for k in _SAME[m.group(2)]} if m else _numbers(value)


def _all_values(node: object) -> set:
    if isinstance(node, dict):
        return set().union(*(_numbers(k) | _all_values(v) for k, v in node.items()))
    if isinstance(node, list):
        return set().union(*(_all_values(v) for v in node))
    if isinstance(node, str):
        return _ways(node)
    return _numbers(str(node)) if isinstance(node, (int, float)) and not isinstance(node, bool) else set()


def _chosen(s: Scenario):
    """The values that decide what is sent and what passes, each with its place."""
    for p in s.load.phases:
        for value in (p.arrivals, p.duration, p.from_, p.to, p.over):
            if value:
                yield f"{p.name} {value}", value
    if s.stress:
        for value in (s.stress.rate, s.stress.size, s.stress.hold):
            if value:
                yield f"stress {value}", value
    if s.search:
        yield f"search to {s.search.to}", s.search.to
        yield f"search step {s.search.step}", s.search.step
        yield f"search rest {s.search.rest}", s.search.rest
    if s.inputs:
        yield f"wrong inputs {s.inputs.share}", s.inputs.share
    for a in s.assert_.system:
        yield f"{a.metric} {a.op} {a.value}", str(a.value)
    for a in s.assert_.marsad:
        if a.within:
            yield f"{a.observe} within {a.within}", a.within


def _described(call: str, target: Target) -> bool:
    path = path_of(call).partition("?")[0]
    for e in target.endpoints:
        pattern = "".join("[^/]+" if part.startswith("{") else re.escape(part) for part in re.split(r"(\{[^/{}]*\})", e["path"]))
        if e["method"] == method_of(call) and re.fullmatch(pattern, path):
            return True
    return False


def notes(s: Scenario, target: Target, request: str, cut: int = 0) -> list[Issue]:
    said, out = _numbers(request), []
    document = {k: v for k, v in canonical(s).items() if k not in ("description", "protocol")}
    unused = sorted(said - _all_values(document))
    if unused:
        out.append(Issue("", "draft.unused_numbers", "The request gives numbers the scenario does not use: " + ", ".join(f"{float(n):g}" for n in unused) + ". Check that nothing was left out or changed.", tuple(f"{float(n):g}" for n in unused)))
    chosen = list(dict.fromkeys(label for label, value in _chosen(s) if not _ways(value) & said))
    if chosen:
        out.append(Issue("", "draft.chosen", "The model chose these values. The request does not give them as numbers: " + "; ".join(chosen) + ".", tuple(chosen)))
    harm = [f"{a.metric} {a.op} {a.value}" for a in s.assert_.system if a.op in (">", ">=") and a.metric != "rejected_rate"]
    if harm:
        out.append(Issue("", "draft.expects_harm", "These assertions pass only when the system does badly: " + "; ".join(harm) + ".", tuple(harm)))
    calls = [r.call for r in s.requests] + [c.call for c in s.precondition] + [t.call for t in s.teardown] + ([s.stress.call] if s.stress else [])
    unknown = sorted({c for c in calls if not _described(c, target)})
    if unknown:
        out.append(Issue("", "draft.undescribed_call", "The target's registration does not describe: " + ", ".join(unknown) + ".", tuple(unknown)))
    if cut:
        out.append(Issue("", "draft.endpoints_cut", f"The model was not told about {cut} of the target's {len(target.endpoints)} endpoints. The description was too long.", (cut,)))
    return out
