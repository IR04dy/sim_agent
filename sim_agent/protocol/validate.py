"""Validates a scenario document and reports every violation with its place and rule.

    result = validate_text(text)
    result.ok          -> the document is a scenario
    result.scenario    -> the Scenario, when ok
    result.issues      -> [Issue(path, rule, message)], when not

Three stages, each run only if the one before passed: reading (loader.py), the schema (model.py), and
the rules that span sections (here). The messages are written to be acted on by a person or by the
model that drafted the document, and the rule codes are stable so tests and screens can rely on them.
"""

import types
import typing
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from . import loader, units
from .model import PROTOCOL, Scenario, method_of, parse_template, placeholders

# Recorded by the system from who acted. A value written into the document is dropped, with a notice.
IGNORED_KEYS = ("author", "approved_by")
MAX_SEARCH_STEPS = 50
WRONG_INPUTS = "wrong-inputs"      # in an assertion: all requests that carry a wrong value, taken together
_SAFE_SEGMENT = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~-"

_BUILT_IN = {
    "extra_forbidden": "unknown_key",
    "missing": "required",
    "literal_error": "closed_list",
    "too_short": "range", "too_long": "range",
    "greater_than": "range", "greater_than_equal": "range", "less_than": "range", "less_than_equal": "range",
}


@dataclass(frozen=True)
class Issue:
    path: str
    rule: str
    message: str
    values: tuple = ()      # what the message is about, for its Arabic text

    def __str__(self) -> str:
        return f"{self.path or '(document)'}: {self.message} [{self.rule}]"


@dataclass(frozen=True)
class Result:
    scenario: Scenario | None
    issues: tuple[Issue, ...]
    notices: tuple[Issue, ...] = ()

    @property
    def ok(self) -> bool:
        return self.scenario is not None and not self.issues


def validate_text(text: str, kind: str | None = None) -> Result:
    try:
        data = loader.read(text, kind)
    except loader.DocumentError as e:
        return Result(None, (Issue("", e.rule, e.message),))
    return validate_data(data)


def validate_data(data: dict) -> Result:
    data = dict(data)
    notices = tuple(
        Issue(key, "ignored_key", f"'{key}' is recorded by the system from who acted. The value in the document is ignored.")
        for key in IGNORED_KEYS if data.pop(key, None) is not None)
    try:
        scenario = Scenario.model_validate(data)
    except ValidationError as e:
        return Result(None, tuple(_issue(error) for error in e.errors(include_url=False)), notices)
    issues = tuple(_across_sections(scenario))
    return Result(None if issues else scenario, issues, notices)


# ── Schema errors, in the protocol's own words ───────────────────────
def _path(loc: tuple) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def _model_at(loc: tuple) -> type[BaseModel] | None:
    """The section class a location points into, so an unknown key can be answered with the known ones."""
    def unwrap(annotation):
        for _ in range(8):
            origin = typing.get_origin(annotation)
            if origin is typing.Annotated:
                annotation = typing.get_args(annotation)[0]
            elif origin in (typing.Union, types.UnionType):
                annotation = next((a for a in typing.get_args(annotation) if a is not type(None)), None)
            elif origin in (list, dict):
                annotation = typing.get_args(annotation)[-1]
            else:
                break
        return annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None

    model: type[BaseModel] | None = Scenario
    for part in loc:
        if model is None:
            return None
        if isinstance(part, int):
            continue
        field = next((f for name, f in model.model_fields.items() if (f.alias or name) == part), None)
        if field is None:
            return None
        model = unwrap(field.annotation)
    return model


def _keys(model: type[BaseModel]) -> str:
    return ", ".join(f.alias or name for name, f in model.model_fields.items())


def _issue(error: dict) -> Issue:
    kind, loc, context = error["type"], tuple(error["loc"]), error.get("ctx") or {}
    path = _path(loc)
    if kind == "extra_forbidden":
        section = _model_at(loc[:-1])
        known = f" The keys here are: {_keys(section)}." if section else ""
        return Issue(path, "unknown_key", f"'{loc[-1]}' is not a key of protocol {PROTOCOL}.{known}")
    if kind == "missing":
        return Issue(path, "required", f"'{loc[-1]}' is required.")
    if kind == "literal_error":
        return Issue(path, "closed_list", f"This must be one of: {context.get('expected', 'the listed values')}.")
    if kind in _BUILT_IN:
        return Issue(path, _BUILT_IN[kind], error["msg"] + ".")
    if kind.endswith("_type") or kind.endswith("_parsing"):
        return Issue(path, "type", error["msg"] + ". Types are strict: a number is not written in quotes, and text is.")
    if "at" in context:   # a rule on a section that names the field at fault
        path = f"{path}.{context['at']}" if path else str(context["at"])
    return Issue(path, kind, error["msg"])


# ── Rules that span sections ─────────────────────────────────────────
def total_seconds(s: Scenario) -> int:
    """How long the scenario sends load, by its own account."""
    phases = sum(p.seconds for p in s.load.phases)
    if s.search is None:
        return phases
    steps = search_steps(s)
    return steps * phases + (steps - 1) * units.duration_seconds(s.search.rest)


def search_steps(s: Scenario) -> int:
    base, to, step = s.load.phases[0].end_rate, units.rate_value(s.search.to), units.rate_value(s.search.step)
    return int((to - base) / step + 1e-9) + 1


def peak_rate(s: Scenario) -> float:
    """The highest arrival rate the scenario asks for, stress included."""
    peak = max(max(p.start_rate, p.end_rate) for p in s.load.phases)
    if s.search is not None:
        peak = max(peak, units.rate_value(s.search.to))
    return peak + (units.rate_value(s.stress.rate) if s.stress else 0)


def _templates(node: object, path: str):
    if isinstance(node, str):
        parsed = parse_template(node)
        if parsed:
            yield path, parsed
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _templates(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _templates(value, f"{path}[{i}]")


def _body_has(body: object, keys: list[str]) -> bool:
    for key in keys:
        if not isinstance(body, dict) or key not in body:
            return False
        body = body[key]
    return True


def _across_sections(s: Scenario):
    phases = [p.name for p in s.load.phases]
    for i, name in enumerate(phases):
        if name in phases[:i]:
            yield Issue(f"load.phases[{i}].name", "phase.duplicate", f"The phase name '{name}' is used twice.")
    names = [r.name for r in s.requests]
    for i, name in enumerate(names):
        if name is not None and name in names[:i]:
            yield Issue(f"requests[{i}].name", "request.duplicate", f"The request name '{name}' is used twice.")
        if name == WRONG_INPUTS:
            yield Issue(f"requests[{i}].name", "request.reserved", f"'{WRONG_INPUTS}' stands for the requests that inputs makes. Use another name.")

    # The profile is a statement about the phases, so it must agree with them.
    rates = [rate for p in s.load.phases for rate in (p.start_rate, p.end_rate)]
    changes = len(set(rates)) > 1
    if s.load.profile == "steady" and changes:
        yield Issue("load.profile", "load.profile", "A steady profile keeps one rate. These phases change it: use ramp or spike.")
    if s.load.profile != "steady" and not changes:
        yield Issue("load.profile", "load.profile", f"A {s.load.profile} profile changes the rate. These phases keep one: use steady.")

    # Requests, steps and checks: every placeholder bound, every parameter used, every list known.
    def bindings(where: str, call: str, params: dict, query: dict, body: object):
        named = placeholders(call)
        for name in named:
            if name not in params:
                yield Issue(f"{where}.call", "call.unbound", f"The placeholder {{{name}}} has no value. Give it under params.")
        for name, value in params.items():
            if name not in named:
                yield Issue(f"{where}.params.{name}", "params.unused", f"The call has no placeholder {{{name}}}.")
                continue
            parsed = parse_template(value) if isinstance(value, str) else None
            # A value placed in the path must not be able to change where the request goes.
            if parsed and parsed[0] in ("pick", "seq"):
                for j, item in enumerate(s.data.get(parsed[1][0], [])):
                    if not _safe_segment(item):
                        yield Issue(f"data.{parsed[1][0]}[{j}]", "params.unsafe", f"This value is placed in a path by {where}. A path value is 1 to 128 letters, digits, dot, hyphen, underscore or tilde.")
            elif not parsed and not _safe_segment(value):
                yield Issue(f"{where}.params.{name}", "params.unsafe", "A path value is 1 to 128 letters, digits, dot, hyphen, underscore or tilde.")
        for path, (function, arguments) in _templates({"params": params, "query": query, "body": body}, where):
            if function in ("pick", "seq") and arguments[0] not in s.data:
                yield Issue(path, "template.unknown_list", f"There is no list '{arguments[0]}' under data.")

    for i, r in enumerate(s.requests):
        yield from bindings(f"requests[{i}]", r.call, r.params, r.query, r.body)
    for i, step in enumerate(s.teardown):
        yield from bindings(f"teardown[{i}]", step.call, step.params, step.query, step.body)
    for i, check in enumerate(s.precondition):
        if placeholders(check.call):
            yield Issue(f"precondition[{i}].call", "call.unbound", "A precondition call is a fixed path, with no placeholder.")
        if method_of(check.call) not in ("GET", "HEAD"):
            yield Issue(f"precondition[{i}].call", "precondition.method", "A precondition only reads: its call is GET or HEAD.")
    if s.stress is not None:
        if placeholders(s.stress.call):
            yield Issue("stress.call", "call.unbound", "A stress call is a fixed path, with no placeholder.")
        if s.stress.during is not None and s.stress.during not in phases:
            yield Issue("stress.during", "phase.unknown", f"There is no phase '{s.stress.during}'. The phases are: {', '.join(phases)}.")

    # Assertions refer to phases and requests that exist.
    for i, a in enumerate(s.assert_.system):
        if a.during is not None and a.during not in phases:
            yield Issue(f"assert.system[{i}].during", "phase.unknown", f"There is no phase '{a.during}'. The phases are: {', '.join(phases)}.")
        if a.request == WRONG_INPUTS and s.inputs is not None:
            if a.metric in ("p50", "p95", "p99"):
                yield Issue(f"assert.system[{i}].metric", "inputs.metric", "Of wrong inputs only error_rate, rejected_rate and timeouts can be asserted.")
        elif a.request is not None and a.request not in names:
            yield Issue(f"assert.system[{i}].request", "request.unknown", f"No request is named '{a.request}'. Give the request a name to assert on it alone.")
    for i, a in enumerate(s.assert_.marsad):
        if a.of is not None and a.of.startswith("phase ") and a.of[6:-6] not in phases:
            yield Issue(f"assert.marsad[{i}].of", "phase.unknown", f"There is no phase '{a.of[6:-6]}'. The phases are: {', '.join(phases)}.")

    # Each field named for mutation exists in at least one request.
    if s.inputs is not None:
        if units.percent_value(s.inputs.share) < 1:
            yield Issue("inputs.share", "inputs.share", "The share of requests with a wrong value is at least 1%.")
        for i, ref in enumerate(s.inputs.mutate):
            if ref.startswith("{"):
                found = any(ref[1:-1] in placeholders(r.call) for r in s.requests)
            elif ref.startswith("query."):
                found = any(ref[6:] in r.query for r in s.requests)
            else:
                found = any(_body_has(r.body, ref.split(".")[1:]) for r in s.requests)
            if not found:
                yield Issue(f"inputs.mutate[{i}]", "inputs.unknown", f"No request has the field {ref}.")

    # Mode C steps one constant phase upward.
    if s.search is not None:
        if len(s.load.phases) != 1 or s.load.phases[0].is_change:
            yield Issue("search", "search.load", "A search repeats one constant phase at rising rates. Give load exactly one phase with arrivals and duration.")
        else:
            base, to = s.load.phases[0].end_rate, units.rate_value(s.search.to)
            if to <= base:
                yield Issue("search.to", "search.range", f"The search must end above the rate it starts from ({units.format_rate(base)}).")
            elif search_steps(s) > MAX_SEARCH_STEPS:
                yield Issue("search.step", "search.steps", f"This search has {search_steps(s)} steps. The most is {MAX_SEARCH_STEPS}: use a larger step.")
            else:
                yield from _own_limits(s)
        return
    yield from _own_limits(s)


def _own_limits(s: Scenario):
    """A scenario must fit inside the limits it states for itself."""
    limit, peak = units.rate_value(s.limits.max_arrivals), peak_rate(s)
    if peak > limit:
        yield Issue("limits.max_arrivals", "limits.arrivals", f"The scenario asks for up to {units.format_rate(peak)}, above its own max_arrivals of {s.limits.max_arrivals}.", (units.format_rate(peak),))
    longest, total = units.duration_seconds(s.limits.max_duration), total_seconds(s)
    if total > longest:
        yield Issue("limits.max_duration", "limits.duration", f"The scenario sends load for {units.format_duration(total)}, longer than its own max_duration of {s.limits.max_duration}.", (units.format_duration(total),))


def _safe_segment(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    return isinstance(value, str) and 1 <= len(value) <= 128 and all(c in _SAFE_SEGMENT for c in value) and value not in (".", "..")
