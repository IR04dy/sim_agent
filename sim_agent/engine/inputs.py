"""Wrong and boundary values for the fields a scenario names under `inputs` (SIM-FR23).

Each variant is one ordinary request of the scenario with one field changed, so it passes the same compiler,
the same address check and the same limits as any other request. The values come from the fixed lists below,
chosen by the kind of value the field normally holds. Nothing is random: the same scenario gives the same
variants in the same order, and each has a label a person can read, such as "quantity = -1".

A value placed in a path keeps to the characters a path value may have, so it cannot change where the request
goes.
"""

import copy
import json
from dataclasses import dataclass

from ..protocol.model import Request, Scenario, parse_template, placeholders

MAX_VARIANTS = 60           # the load executor builds a table over all weights, so their number is bounded
MISSING = object()

_LONG = "x" * 10_000
_ODD = "'\"<>&;%\\ ‮\u0000é١"
_NUMBERS = [("0", 0), ("-1", -1), ("2147483648", 2_147_483_648), ("a number of 20 digits", 10**19), ("1.5", 1.5), ("text", "abc"), ("empty", ""), ("null", None), ("missing", MISSING)]
_TEXTS = [("empty", ""), ("one space", " "), ("10,000 characters", _LONG), ("signs and control characters", _ODD), ("a number", 12345), ("a list", []), ("null", None), ("missing", MISSING)]
_FLAGS = [("text", "maybe"), ("a number", 2), ("null", None), ("missing", MISSING)]
_PARTS = [("text", "abc"), ("empty list", []), ("null", None), ("missing", MISSING)]
_PATHS = [("0", "0"), ("-1", "-1"), ("2147483648", "2147483648"), ("a number of 20 digits", "1" + "0" * 19), ("1.5", "1.5"), ("text", "abc"), ("128 characters", "a" * 128)]
_QUERY = [("empty", ""), ("-1", "-1"), ("a number of 20 digits", "1" + "0" * 19), ("text", "abc"), ("1,000 characters", "x" * 1000), ("signs", "'\"<>&;%"), ("missing", MISSING)]


@dataclass(frozen=True)
class Variant:
    id: str                 # m0, m1, ... the name its measurements carry
    request: int            # index of the request it was made from
    field: str              # as written under inputs.mutate
    label: str
    changed: Request

    def to_dict(self) -> dict:
        return {"id": self.id, "request": self.request, "call": self.changed.call, "field": self.field, "value": self.label}


def _usual(s: Scenario, value: object) -> object:
    """The kind of value the field normally holds."""
    parsed = parse_template(value) if isinstance(value, str) else None
    if parsed is None:
        return value
    return parsed[1][0] if parsed[0] == "int" else s.data[parsed[1][0]][0]


def _list_for(value: object) -> list:
    if isinstance(value, bool):
        return _FLAGS
    if isinstance(value, (int, float)):
        return _NUMBERS
    return _TEXTS if isinstance(value, str) else _PARTS


def _set(body: object, keys: list[str], value: object) -> object:
    body = copy.deepcopy(body)
    node = body
    for key in keys[:-1]:
        node = node[key]
    if value is MISSING:
        node.pop(keys[-1], None)
    else:
        node[keys[-1]] = value
    return body


def _get(body: object, keys: list[str]) -> object:
    for key in keys:
        if not isinstance(body, dict) or key not in body:
            return MISSING
        body = body[key]
    return body


def variants(s: Scenario) -> list[Variant]:
    out: list[Variant] = []
    if s.inputs is None:
        return out
    for field in s.inputs.mutate:
        for i, request in enumerate(s.requests):
            changes: list[tuple[str, dict]] = []
            if field.startswith("{"):
                name = field[1:-1]
                if name in placeholders(request.call):
                    usual = str(_usual(s, request.params[name]))
                    changes = [(label, {"params": {**request.params, name: value}}) for label, value in _PATHS if value != usual]
            elif field.startswith("query."):
                name = field[6:]
                if name in request.query:
                    changes = [(label, {"query": {k: v for k, v in request.query.items() if k != name} if value is MISSING else {**request.query, name: value}}) for label, value in _QUERY]
            else:
                keys = field.split(".")[1:]
                present = _get(request.body, keys)
                if present is not MISSING:
                    usual = _usual(s, present)
                    changes = [(label, {"body": _set(request.body, keys, value)}) for label, value in _list_for(usual)
                               if value is MISSING or json.dumps(value) != json.dumps(usual)]
            for label, change in changes:
                # model_copy, not a new validation: a wrong value is the point. The compiler checks every address again.
                out.append(Variant(f"m{len(out)}", i, field, label, request.model_copy(update={**change, "name": None, "weight": 1})))
    return out
