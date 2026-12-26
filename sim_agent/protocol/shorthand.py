"""The one-line spelling of an assertion, turned into its structured form.

    p95 < 1500ms up to 150/s
    error_rate < 1% during hold
    rejected_rate >= 99% for bad-product
    an incident opens for shop-orders within 5m of first breach
    no incident opens
    band reaches 3 within 5m of first breach
    gate stays pass

A line that does not match one of these forms is refused. Nothing is guessed.
"""

import re

from pydantic_core import PydanticCustomError

_SYSTEM = re.compile(
    r"^(?P<metric>p50|p95|p99|error_rate|rejected_rate|timeouts) ?(?P<op><=|>=|<|>) ?(?P<value>\S+)"
    r"(?: up to (?P<up_to>\S+))?(?: during (?P<during>\S+))?(?: for (?P<request>\S+))?$")

_TAIL = r"(?: for (?P<service>\S+))?(?: within (?P<within>\S+) of (?P<of>run start|first breach|phase \S+ start))?$"
_MARSAD = [
    (re.compile(r"^(?P<no>no )?(?:(?:an|one) )?incident opens" + _TAIL), "incident"),
    (re.compile(r"^(?:burn )?band reaches (?P<reaches>\d+)" + _TAIL), "band"),
    (re.compile(r"^(?:burn )?band stays below (?P<stays_below>\d+)" + _TAIL), "band"),
    (re.compile(r"^gate reaches (?P<reaches>[a-z]+)" + _TAIL), "gate"),
    (re.compile(r"^gate stays (?P<stays>[a-z]+)" + _TAIL), "gate"),
    (re.compile(r"^(?P<no>no )?silence (?:is )?reported" + _TAIL), "silence"),
]

SYSTEM_FORM = "<metric> <op> <value> [up to <rate>] [during <phase>] [for <request>]"
MARSAD_FORMS = (
    "[no] incident opens | band reaches <1-3> | band stays below <1-3> | gate reaches <pass|review|freeze> | "
    "gate stays <pass|review|freeze> | [no] silence reported, then optionally: for <service>, "
    "within <duration> of <run start | first breach | phase NAME start>")


def system(text: str) -> dict:
    m = _SYSTEM.match(" ".join(text.split()))
    if not m:
        raise PydanticCustomError("assertion.shorthand", "This system assertion is not understood. Write it as: {form}", {"form": SYSTEM_FORM})
    out = {k: v for k, v in m.groupdict().items() if v is not None}
    if out["metric"] == "timeouts" and out["value"].isdigit():
        out["value"] = int(out["value"])
    return out


def marsad(text: str) -> dict:
    line = " ".join(text.split())
    for pattern, observe in _MARSAD:
        m = pattern.match(line)
        if not m:
            continue
        found = m.groupdict()
        out: dict = {"observe": observe}
        if observe == "incident":
            out["opens"] = found["no"] is None
        elif observe == "silence":
            out["reported"] = found["no"] is None
        elif found.get("stays_below") is not None:
            out["stays_below"] = int(found["stays_below"])
        elif found.get("stays") is not None:
            out["stays"] = found["stays"]
        else:
            out["reaches"] = int(found["reaches"]) if observe == "band" else found["reaches"]
        for key in ("service", "within", "of"):
            if found.get(key) is not None:
                out[key] = found[key]
        return out
    raise PydanticCustomError("assertion.shorthand", "This Marsad assertion is not understood. The forms are: {form}", {"form": MARSAD_FORMS})
