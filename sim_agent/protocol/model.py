"""The scenario protocol, version 1: one document, one schema.

Every key, profile, stress pattern, template function, metric and operator comes from a fixed list.
An unknown key is an error, never ignored. Types are strict: "70" is not 70.

This module checks each value and each section by itself. Rules that span sections (a phase named by
an assertion, a placeholder bound by a parameter, the scenario's own limits) are in validate.py.
"""

import json
import re
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from pydantic_core import PydanticCustomError

from . import shorthand, units

PROTOCOL = 1
MAX_BODY_BYTES = 64 * 1024

_SLUG = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_CALL = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD) (/[A-Za-z0-9/_\-.~%{}?=&,:+*]*)$")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
_TEMPLATE = re.compile(r"^\{\{\s*(pick|seq|int)\(\s*([^(){}]*?)\s*\)\s*\}\}$")
_INT_ARGS = re.compile(r"^(-?\d{1,9})\s*,\s*(-?\d{1,9})$")
_HEADER = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_QUERY_NAME = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,64}$")
_MUTATE = re.compile(r"^(\{[a-z][a-z0-9_]{0,31}\}|query\.[A-Za-z0-9_-]{1,64}|body(\.[A-Za-z0-9_-]{1,64}){1,8})$")
_ANCHOR = re.compile(r"^(run start|first breach|phase ([a-z][a-z0-9-]{1,63}) start)$")

# Headers that carry identity or change how a request travels. A credential is named, never written.
HEADERS_REFUSED = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "host", "content-length", "transfer-encoding",
    "connection", "upgrade", "te", "trailer", "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    "x-real-ip", "user-agent",
})
BODY_METHODS = ("POST", "PUT", "PATCH", "DELETE")
GATES = ("pass", "review", "freeze")


def _fail(rule: str, message: str, **ctx: Any) -> PydanticCustomError:
    return PydanticCustomError(rule, message, ctx or None)


# ── Single values ────────────────────────────────────────────────────
def _slug(value: object) -> object:
    if not isinstance(value, str) or not _SLUG.match(value):
        raise _fail("name.format", "A name is 2 to 64 lower-case letters, digits or hyphens, starting with a letter.")
    return value


def _data_name(value: object) -> object:
    if not isinstance(value, str) or not _NAME.match(value):
        raise _fail("name.format", "This name is 1 to 32 lower-case letters, digits or underscores, starting with a letter.")
    return value


def _call(value: object) -> object:
    """METHOD, one space, a path on the target. Never a full address: the target decides the host."""
    if not isinstance(value, str) or len(value) > 2000:
        raise _fail("call.format", "A call is a method and a path, written like GET /api/products.")
    m = _CALL.match(value)
    if not m:
        raise _fail("call.format", "A call is GET, POST, PUT, PATCH, DELETE or HEAD, one space, then a path starting with one /. A full address is not accepted: the registered target supplies the host.")
    path = m.group(2)
    route, _, query = path.partition("?")
    if "//" in path or any(part in (".", "..") for part in route.split("/")):
        raise _fail("call.path", "The path must not contain //, /./ or /../.")
    if "{" in query or "}" in query or "{" in _PLACEHOLDER.sub("", route) or "}" in _PLACEHOLDER.sub("", route):
        raise _fail("call.path", "Braces are only for a placeholder in the path, written like {id}. Put changing query values under query.")
    return value


def method_of(call: str) -> str:
    return call.split(" ", 1)[0]


def path_of(call: str) -> str:
    return call.split(" ", 1)[1]


def placeholders(call: str) -> list[str]:
    return _PLACEHOLDER.findall(path_of(call).partition("?")[0])


def parse_template(text: str) -> Optional[tuple[str, tuple]]:
    """("pick", ("plans",)), ("seq", ("ids",)) or ("int", (1, 40)); None for ordinary text."""
    m = _TEMPLATE.match(text)
    if not m:
        return None
    function, argument = m.group(1), m.group(2)
    if function == "int":
        pair = _INT_ARGS.match(argument)
        return ("int", (int(pair.group(1)), int(pair.group(2)))) if pair else None
    return (function, (argument,)) if _NAME.match(argument) else None


def _text_or_template(value: str) -> str:
    if "{{" not in value and "}}" not in value:
        return value
    parsed = parse_template(value)
    if parsed is None:
        raise _fail("template.format", "A template is the whole value and is one of {{pick(list)}}, {{seq(list)}} or {{int(low,high)}}.")
    function, arguments = parsed
    if function == "int" and arguments[0] > arguments[1]:
        raise _fail("template.range", "In {{int(low,high)}} the low number must not be above the high one.")
    return "{{" + function + "(" + ",".join(str(a) for a in arguments) + ")}}"


def _scalar(value: object) -> object:
    """A request value: text, a number, true or false, or one template."""
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and len(value) <= 400:
        return _text_or_template(value)
    raise _fail("value.type", "This value must be text of at most 400 characters, a number, true or false.")


def _plain(value: object) -> object:
    """A list item: text, a number, true or false. No template."""
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and 0 < len(value) <= 400 and "{{" not in value and "}}" not in value:
        return value
    raise _fail("value.type", "A list item must be text of 1 to 400 characters, a number, true or false.")


def _body(value: object) -> object:
    def walk(node: object, depth: int) -> object:
        if depth > 20:
            raise _fail("body.depth", "A body may nest at most 20 levels.")
        if node is None or isinstance(node, (bool, int, float)):
            return node
        if isinstance(node, str):
            return _text_or_template(node)
        if isinstance(node, list):
            return [walk(item, depth + 1) for item in node]
        if isinstance(node, dict) and all(isinstance(k, str) for k in node):
            if any("{{" in k or "}}" in k for k in node):   # the load executor would fill it in
                raise _fail("template.key", "A template is a value, never the name of a field.")
            return {k: walk(v, depth + 1) for k, v in node.items()}
        raise _fail("body.type", "A body is JSON: objects with text keys, lists, text, numbers, true, false and null.")
    out = walk(value, 0)
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MAX_BODY_BYTES:
        raise _fail("body.size", "A body may be at most 64 KB. Use the large-payload stress pattern for more.")
    return out


def _query_name(value: object) -> object:
    if not isinstance(value, str) or not _QUERY_NAME.match(value):
        raise _fail("query.name", "A query name is 1 to 64 letters, digits, dot, hyphen, underscore or square brackets.")
    return value


def _headers(value: object) -> object:
    if not isinstance(value, dict):
        raise _fail("type", "Headers are a mapping of name to text.")
    out = {}
    for name, text in value.items():
        if not isinstance(name, str) or not _HEADER.match(name.lower()):
            raise _fail("header.name", "A header name is letters, digits and hyphens.")
        if name.lower() in HEADERS_REFUSED:
            raise _fail("header.refused", "The header {name} cannot be set by a scenario. A credential is named with the credential key, never written here.", name=name.lower())
        if not isinstance(text, str) or not 0 < len(text) <= 200 or any(ord(c) < 32 or ord(c) == 127 for c in text) or "{{" in text:
            raise _fail("header.value", "A header value is plain text of 1 to 200 characters, with no template.")
        out[name.lower()] = text
    return out


def _statuses(value: object) -> object:
    items = value if isinstance(value, list) else [value]
    if not items or len(items) > 10 or any(isinstance(i, bool) or not isinstance(i, int) or not 100 <= i <= 599 for i in items):
        raise _fail("status.format", "expect is one HTTP status or a list of up to 10, each from 100 to 599.")
    return sorted(set(items))


def _mutate(value: object) -> object:
    if not isinstance(value, str) or not _MUTATE.match(value):
        raise _fail("inputs.format", "Name a field as {placeholder}, query.name or body.path.to.field.")
    return value


def _anchor(value: object) -> object:
    if not isinstance(value, str) or not _ANCHOR.match(value):
        raise _fail("assertion.anchor", "The anchor is run start, first breach, or phase NAME start.")
    return value


def _protocol(value: object) -> object:
    # Literal[1] alone would also take true and 1.0, which equal 1 in Python.
    if isinstance(value, bool) or not isinstance(value, int) or value != PROTOCOL:
        raise _fail("closed_list", "This must be the number 1, the protocol version.")
    return value


def _description(value: object) -> object:
    if not isinstance(value, str):
        raise _fail("type", "The description is text.")
    text = " ".join(value.split())
    if not 1 <= len(text) <= 600:
        raise _fail("description.length", "The description is 1 to 600 characters.")
    return text


Slug = Annotated[str, BeforeValidator(_slug)]
DataName = Annotated[str, BeforeValidator(_data_name)]
QueryName = Annotated[str, BeforeValidator(_query_name)]
Call = Annotated[str, BeforeValidator(_call)]
Rate = Annotated[str, BeforeValidator(units.rate)]
Duration = Annotated[str, BeforeValidator(units.duration)]
Percent = Annotated[str, BeforeValidator(units.percent)]
Size = Annotated[str, BeforeValidator(units.size)]
Scalar = Annotated[Any, BeforeValidator(_scalar)]
Plain = Annotated[Any, BeforeValidator(_plain)]
Body = Annotated[Any, BeforeValidator(_body)]
Headers = Annotated[dict[str, str], BeforeValidator(_headers)]
Anchor = Annotated[str, BeforeValidator(_anchor)]


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, populate_by_name=True)


# ── Sections ─────────────────────────────────────────────────────────
class Check(Section):
    """What must hold before the start, asked through the public interface."""
    call: Call
    expect: Annotated[list[int], BeforeValidator(_statuses)]


class Phase(Section):
    """Either a constant rate for a time, or a change from one rate to another over a time."""
    name: Slug
    arrivals: Optional[Rate] = None
    duration: Optional[Duration] = None
    from_: Optional[Rate] = Field(default=None, alias="from")
    to: Optional[Rate] = None
    over: Optional[Duration] = None

    @model_validator(mode="after")
    def _shape(self):
        constant = (self.arrivals, self.duration)
        change = (self.from_, self.to, self.over)
        if all(constant) and not any(change) or all(change) and not any(constant):
            return self
        raise _fail("phase.shape", "A phase has either arrivals and duration, or from, to and over. Not a mix, and not a part.")

    @property
    def is_change(self) -> bool:
        return self.arrivals is None

    @property
    def seconds(self) -> int:
        return units.duration_seconds(self.over if self.is_change else self.duration)

    @property
    def start_rate(self) -> float:
        return units.rate_value(self.from_ if self.is_change else self.arrivals)

    @property
    def end_rate(self) -> float:
        return units.rate_value(self.to if self.is_change else self.arrivals)


class Load(Section):
    profile: Literal["steady", "ramp", "spike"]
    phases: list[Phase] = Field(min_length=1, max_length=20)


class Request(Section):
    name: Optional[Slug] = None
    call: Call
    weight: int = Field(default=1, ge=1, le=1000)
    params: dict[DataName, Scalar] = Field(default_factory=dict, max_length=20)
    query: dict[QueryName, Scalar] = Field(default_factory=dict, max_length=20)
    headers: Headers = Field(default_factory=dict, max_length=10)
    body: Optional[Body] = None

    @model_validator(mode="after")
    def _body_fits_method(self):
        if self.body is not None and method_of(self.call) not in BODY_METHODS:
            raise _fail("request.body", "A {method} request carries no body.", method=method_of(self.call), at="body")
        return self


class Stress(Section):
    """One pattern of external abuse, sent by the engine's own connector."""
    pattern: Literal["large-payload", "slow-send"]
    call: Call
    rate: Rate
    size: Optional[Size] = None
    hold: Optional[Duration] = None
    during: Optional[Slug] = None

    @model_validator(mode="after")
    def _fields_fit_pattern(self):
        if method_of(self.call) not in ("POST", "PUT", "PATCH"):
            raise _fail("stress.call", "A stress pattern sends a body, so its call is POST, PUT or PATCH.", at="call")
        if self.pattern == "large-payload" and (self.size is None or self.hold is not None):
            raise _fail("stress.shape", "large-payload needs size and takes no hold.")
        if self.pattern == "slow-send" and (self.hold is None or self.size is not None):
            raise _fail("stress.shape", "slow-send needs hold, the time one request is kept sending, and takes no size.")
        return self


class Inputs(Section):
    """Which request fields also receive malformed and boundary values. An assertion "for wrong-inputs" judges them apart."""
    mutate: list[Annotated[str, BeforeValidator(_mutate)]] = Field(min_length=1, max_length=20)
    share: Percent = "10%"


class Search(Section):
    """Mode C: repeat the load at rising rates, starting from the rate of the one phase."""
    to: Rate
    step: Rate
    rest: Duration


class SystemAssertion(Section):
    metric: Literal["p50", "p95", "p99", "error_rate", "rejected_rate", "timeouts"]
    op: Literal["<", "<=", ">", ">="]
    value: Any
    up_to: Optional[Rate] = None
    during: Optional[Slug] = None
    request: Optional[Slug] = None

    @model_validator(mode="before")
    @classmethod
    def _read(cls, data: object) -> object:
        if isinstance(data, str):
            data = shorthand.system(data)
        if isinstance(data, dict) and "value" in data and isinstance(data.get("metric"), str):
            data = dict(data)
            metric, value = data["metric"], data["value"]
            try:
                if metric in ("p50", "p95", "p99"):
                    data["value"] = units.time(value)
                elif metric in ("error_rate", "rejected_rate"):
                    data["value"] = units.percent(value)
                elif metric == "timeouts" and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**9):
                    raise _fail("assertion.value", "timeouts is compared with a whole number of requests.")
            except PydanticCustomError as e:
                raise PydanticCustomError(e.type, e.message_template, {**(e.context or {}), "at": "value"}) from None
        return data

    @model_validator(mode="after")
    def _one_bound(self):
        if self.up_to is not None and self.during is not None:
            raise _fail("assertion.bound", "An assertion is bounded by up_to or by during, not both.")
        return self


class MarsadAssertion(Section):
    observe: Literal["incident", "band", "gate", "silence"]
    opens: Optional[bool] = None
    reaches: Optional[Any] = None
    stays_below: Optional[int] = None
    stays: Optional[str] = None
    reported: Optional[bool] = None
    service: Optional[Slug] = None
    within: Optional[Duration] = None
    of: Optional[Anchor] = None

    @model_validator(mode="before")
    @classmethod
    def _read(cls, data: object) -> object:
        return shorthand.marsad(data) if isinstance(data, str) else data

    @model_validator(mode="after")
    def _predicate(self):
        given = [k for k in ("opens", "reaches", "stays_below", "stays", "reported") if getattr(self, k) is not None]
        allowed = {"incident": ("opens",), "band": ("reaches", "stays_below"), "gate": ("reaches", "stays"), "silence": ("reported",)}[self.observe]
        if len(given) != 1 or given[0] not in allowed:
            raise _fail("assertion.predicate", "For {observe}, give exactly one of: {allowed}.", observe=self.observe, allowed=", ".join(allowed))
        if self.observe == "band":
            level = self.reaches if self.reaches is not None else self.stays_below
            if isinstance(level, bool) or not isinstance(level, int) or not 1 <= level <= 3:
                raise _fail("assertion.value", "A band is 1, 2 or 3.", at=given[0])
        if self.observe == "gate" and (self.reaches if self.reaches is not None else self.stays) not in GATES:
            raise _fail("assertion.value", "A gate is pass, review or freeze.", at=given[0])
        if (self.within is None) != (self.of is None):
            raise _fail("assertion.window", "within and of are given together: a time, and what it is counted from.")
        if self.expects_event and self.within is None:
            raise _fail("assertion.window", "An assertion that something happens needs within and of, so it can be decided.")
        return self

    @property
    def expects_event(self) -> bool:
        """True when the assertion waits for something to happen, false when it asserts that nothing does."""
        return self.opens is True or self.reported is True or self.reaches is not None


class Asserts(Section):
    system: list[SystemAssertion] = Field(min_length=1, max_length=20)
    marsad: list[MarsadAssertion] = Field(default_factory=list, max_length=20)


class Step(Section):
    """A request that tidies up afterwards, through the public interface."""
    call: Call
    params: dict[DataName, Scalar] = Field(default_factory=dict, max_length=20)
    query: dict[QueryName, Scalar] = Field(default_factory=dict, max_length=20)
    body: Optional[Body] = None


class Limits(Section):
    """The scenario's own caps. They can lower the target's ceiling and never raise it."""
    max_arrivals: Rate
    max_duration: Duration
    max_requests: Optional[int] = Field(default=None, ge=1, le=10**9)
    max_in_flight: Optional[int] = Field(default=None, ge=1, le=100_000)


class Scenario(Section):
    protocol: Annotated[Literal[1], BeforeValidator(_protocol)]
    scenario: Slug
    description: Annotated[str, BeforeValidator(_description)]
    target: Slug
    environment: Literal["test", "staging"]
    credential: Optional[Slug] = None
    seed: Optional[int] = Field(default=None, ge=0, le=2**31 - 1)
    data: dict[DataName, Annotated[list[Plain], Field(min_length=1, max_length=1000)]] = Field(default_factory=dict, max_length=20)
    precondition: list[Check] = Field(default_factory=list, max_length=5)
    load: Load
    requests: list[Request] = Field(min_length=1, max_length=50)
    stress: Optional[Stress] = None
    inputs: Optional[Inputs] = None
    search: Optional[Search] = None
    assert_: Asserts = Field(alias="assert")
    teardown: list[Step] = Field(default_factory=list, max_length=10)
    limits: Limits
