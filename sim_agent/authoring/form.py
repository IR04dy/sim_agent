"""The short form the model fills in, and how a scenario document is made from it by rule.

A small model writes rates, seconds and calls well, and a whole document with templates, limits and cross-references badly. So it is asked for
the first only. Everything that follows from the form or from the target's registration is worked out here: the profile, the names, the limits,
the values a call needs. What comes out is an ordinary document. It passes the same schema and the same guardrails as one a person writes,
and nothing the form says is changed to make it pass.
"""

import re

from ..guardrails.registry import Target
from ..protocol.model import method_of, path_of
from ..protocol.validate import Issue

REQUIRED = ("name", "about", "phases", "calls")
OPTIONAL = ("healthy", "marsad", "large", "slow", "wrong", "search")
USUAL = ["error_rate < 1%"]
_RANGE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)[^A-Za-z0-9_]{1,4}(?:is a whole number, )?(\d+) to (\d+)|([A-Za-z_][A-Za-z0-9_]*) is a whole number, (\d+) to (\d+)")
_MARSAD = re.compile(r"\s*(an incident|no incident|band |gate |silence )", re.IGNORECASE)
_ARABIC = re.compile("[\u0600-\u06ff]")
_HOLDER = re.compile(r"\{([^/{}]+)\}")


class Wrong(Exception):
    def __init__(self, path: str, message: str):
        super().__init__(message)
        self.issue = Issue(path, "form", message)


def known(target: Target, call: str) -> dict:
    """The whole numbers the registration's note names for this call: {"productId": [1, 40]}."""
    path = path_of(call).partition("?")[0]
    for e in target.endpoints:
        pattern = "".join("[^/]+" if part.startswith("{") else re.escape(part) for part in re.split(r"(\{[^/{}]*\})", e["path"]))
        if e["method"] == method_of(call) and re.fullmatch(pattern, path):
            return {(m[1] or m[4]): [int(m[2] or m[5]), int(m[3] or m[6])] for m in _RANGE.finditer(e.get("note", ""))}
    return {}


def _number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e9:
        raise Wrong(path, "This is a number above 0, without a unit.")
    return value


_PER = {"s": 1, "sec": 1, "second": 1, "m": 60, "min": 60, "minute": 60, "h": 3600, "hour": 3600}
_RATE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:/|per )\s*(s|sec|second|m|min|minute|h|hour)\s*\Z")
_LASTS = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(s|sec|seconds?|m|min|minutes?|h|hours?)\s*\Z")


def _rate(value: object, path: str) -> float:
    """Requests in one second. A small model copies "600/m" well and divides it badly."""
    if isinstance(value, str):
        m = _RATE.match(value)
        if not m:
            raise Wrong(path, 'A rate is a number of requests in one second, or text such as "600/m".')
        value = float(m[1]) / _PER[m[2]]
    n = round(_number(value, path), 2)
    if n <= 0:
        raise Wrong(path, "This rate is below one request in 100 seconds.")
    return int(n) if n == int(n) else n


def _lasts(value: object, path: str) -> int:
    if isinstance(value, str):
        m = _LASTS.match(value)
        if not m:
            raise Wrong(path, 'A length of time is text such as "90s", "15m" or "1h".')
        value = float(m[1]) * _PER[m[2].rstrip("s") or "s"]
    n = _number(value, path)
    if n != int(n):
        raise Wrong(path, "A length of time is whole seconds.")
    return int(n)


def _whole(value: object, path: str) -> int:
    n = _number(value, path)
    if n != int(n):
        raise Wrong(path, "This is a whole number.")
    return int(n)


def _described(call: str, target: Target) -> bool:
    path = path_of(call).partition("?")[0]
    return any(e["method"] == method_of(call) and re.fullmatch("".join("[^/]+" if x.startswith("{") else re.escape(x) for x in re.split(r"(\{[^/{}]*\})", e["path"])), path) for e in target.endpoints)


def _slug(text: object, otherwise: str) -> str:
    made = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60].strip("-")
    return made if re.match(r"^[a-z][a-z0-9-]+$", made) else otherwise


def compose(form: dict, target: Target, request: str = "") -> tuple[dict | None, list[Issue]]:
    try:
        return _compose(form, target, request), []
    except Wrong as e:
        return None, [e.issue]


def _sorted(form: dict) -> dict:
    """Puts what can mean one thing only where it belongs. A call with a rate and a size of its own is the large one beside the others, one
    with a rate and a time is the slow one, and a line about Marsad is not about the system. No value is changed."""
    out, calls = dict(form), []
    for c in form["calls"] if isinstance(form["calls"], list) else []:
        own = {k: c[k] for k in ("call", "rate", "size", "lasts") if k in c} if isinstance(c, dict) else {}
        key = {frozenset(("call", "rate", "size")): "large", frozenset(("call", "rate", "lasts")): "slow"}.get(frozenset(own))
        if key and not out.get(key):
            out[key] = own
        else:
            calls.append(c)
    if calls:
        out["calls"] = calls
    if isinstance(form.get("healthy"), list) and all(isinstance(x, str) for x in form["healthy"]):
        seen = [x for x in form["healthy"] if _MARSAD.match(x)]
        if seen:
            out["healthy"] = [x for x in form["healthy"] if x not in seen]
            out["marsad"] = list(dict.fromkeys([*(form.get("marsad") or []), *seen]))
    return out


def _compose(form: dict, target: Target, request: str) -> dict:
    unknown, lacks = sorted(set(form) - set(REQUIRED) - set(OPTIONAL)), [k for k in REQUIRED if k not in form]
    if unknown or lacks:
        raise Wrong("", " ".join([*(f"'{k}' is not part of the form." for k in unknown), *(f"'{k}' is required." for k in lacks)]))
    if not isinstance(form["about"], str) or not form["about"].strip():
        raise Wrong("about", "This is one sentence.")
    form = _sorted(form)
    data: dict = {}

    def value(given: object, name: str, path: str) -> object:
        """[low, high] is any whole number between them, a longer list or one of texts is one of them, anything else is itself."""
        if isinstance(given, list):
            if len(given) == 2 and all(type(x) is int for x in given) and given[0] < given[1]:
                return "{{int(%d,%d)}}" % tuple(given)
            if len(given) == 1:
                return given[0]
            if not given or any(isinstance(x, (list, dict)) for x in given):
                raise Wrong(path, "This is one value, the smallest and largest whole number, or a list of values.")
            key = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_") or "values"
            while key in data and data[key] != given:
                key += "_"
            data[key] = given
            return "{{pick(%s)}}" % key
        if isinstance(given, str) and "{{" in given:
            raise Wrong(path, "Write the smallest and the largest value as a list, such as [1, 40].")
        return {k: value(v, k, f"{path}.{k}") for k, v in given.items()} if isinstance(given, dict) else given

    # ── The load ──
    if not isinstance(form["phases"], list) or not form["phases"]:
        raise Wrong("phases", "This is a list with at least one phase.")
    phases, rates, seconds = [], [], 0
    for i, p in enumerate(form["phases"]):
        path, name = f"phases[{i}]", f"part-{i + 1}"
        if isinstance(p, dict) and set(p) == {"rate", "lasts"}:
            a = b = _rate(p["rate"], path + ".rate")
        elif isinstance(p, dict) and set(p) == {"from", "to", "lasts"}:
            a, b = _rate(p["from"], path + ".from"), _rate(p["to"], path + ".to")
        elif isinstance(p, dict) and "size" in p:
            raise Wrong(path, 'A size does not belong in a phase. Remove this phase and write "large": {"call": "POST /path", "rate": 1, "size": "2MB"} beside phases. The phases keep the ordinary visitors.')
        elif isinstance(p, dict) and "step" in p:
            raise Wrong(path, 'A step does not belong in a phase. Write one phase {"rate": <where it begins>, "lasts": "60s"} and "search": {"to": 100, "step": 20} beside it.')
        else:
            raise Wrong(path, 'A phase is {"rate": 10, "lasts": "60s"} or {"from": 5, "to": 50, "lasts": "60s"}.')
        long = _lasts(p["lasts"], path + ".lasts")
        phases.append({"name": name, "arrivals": f"{a:g}/s", "duration": f"{long}s"} if a == b else {"name": name, "from": f"{a:g}/s", "to": f"{b:g}/s", "over": f"{long}s"})
        rates.append((a, b))
        seconds += long
    jumps = any(b[0] != a[1] for a, b in zip(rates, rates[1:]))
    profile = "spike" if jumps else "ramp" if any(a != b for a, b in rates) else "steady"
    peak = max(max(r) for r in rates)

    # ── The calls ──
    if not isinstance(form["calls"], list) or not form["calls"]:
        raise Wrong("calls", "This is a list with at least one call.")
    requests, wrong_fields = [], {}
    for i, c in enumerate(form["calls"]):
        path = f"calls[{i}]"
        if not isinstance(c, dict) or not isinstance(c.get("call"), str) or set(c) - {"call", "share", "values", "body"}:
            raise Wrong(path, "A call has call, and may have share, values and body.")
        call = " ".join(c["call"].split())
        if " /" not in call:
            raise Wrong(path + ".call", "A call is a method, one space and a path, such as GET /items.")
        if target.endpoints and not _described(call, target) and path_of(call).partition("?")[0] not in request:
            raise Wrong(path + ".call", f"{call} is not a call of this target, and the team did not name it. Its calls are listed under THE TARGET.")
        notes = known(target, call)
        out: dict = {"name": f"request-{i + 1}", "call": call}
        if "share" in c:
            out["weight"] = _whole(c["share"], path + ".share")
        given = c.get("values") if isinstance(c.get("values"), dict) else {}
        holders = _HOLDER.findall(path_of(call))
        params = {h: value(given[h] if h in given else notes.get(h), h, f"{path}.values.{h}") for h in holders}
        for h, v in params.items():
            if v is None:
                raise Wrong(f"{path}.values", f"{{{h}}} in the path needs a value: \"values\": {{\"{h}\": [1, 40]}}.")
        if params:
            out["params"] = params
            wrong_fields.update({h: "{%s}" % h for h in holders})
        if method_of(call) in ("POST", "PUT", "PATCH", "DELETE"):
            body = c.get("body", {k: v for k, v in given.items() if k not in holders} or None)
            if body is None:
                body = {k: v for k, v in notes.items() if k not in holders} or None
            if body is not None:
                if not isinstance(body, dict):
                    raise Wrong(path + ".body", "A body is an object of names and values.")
                out["body"] = value(body, "body", path + ".body")
                wrong_fields.update({k: f"body.{k}" for k in body})
        requests.append(out)

    document = {"protocol": 1, "scenario": _slug(form["name"], "drafted-test"), "description": " ".join((request if _ARABIC.search(request) and not _ARABIC.search(form["about"]) else form["about"]).split())[:500], "target": target.id, "environment": target.environment,
                "load": {"profile": profile, "phases": phases}, "requests": requests}
    lines = {}
    for key, usual in (("healthy", USUAL), ("marsad", [])):
        lines[key] = form.get(key) or usual
        if not isinstance(lines[key], list) or any(not isinstance(x, str) for x in lines[key]):
            raise Wrong(key, "This is a list of lines.")
    document["assert"] = {"system": lines["healthy"], **({"marsad": lines["marsad"]} if lines["marsad"] else {})}

    # ── What only some tests have ──
    beside = 0
    if form.get("large") and form.get("slow"):
        raise Wrong("large", "A test has large requests or slow ones, not both.")
    for key, pattern, extra in (("large", "large-payload", "size"), ("slow", "slow-send", "lasts")):
        if x := form.get(key):
            if not isinstance(x, dict) or set(x) != {"call", "rate", extra}:
                raise Wrong(key, f"This has call, rate and {extra}.")
            beside = _rate(x["rate"], key + ".rate")
            document["stress"] = {"pattern": pattern, "call": x["call"], "rate": f"{beside:g}/s", **({"size": x["size"]} if key == "large" else {"hold": f"{_lasts(x['lasts'], 'slow.lasts')}s"})}
    if x := form.get("wrong"):
        if not isinstance(x, dict) or set(x) != {"fields", "percent"} or not isinstance(x["fields"], list):
            raise Wrong("wrong", 'This is {"fields": ["id"], "percent": 10}.')
        fields = [wrong_fields.get(str(f).strip("{}").removeprefix("body.")) for f in x["fields"]]
        if not fields or None in fields:
            raise Wrong("wrong.fields", "Name fields of the calls: " + (", ".join(sorted(wrong_fields)) or "they have none") + ".")
        document["inputs"] = {"mutate": fields, "share": f"{_number(x['percent'], 'wrong.percent'):g}%"}
    if x := form.get("search"):
        if len(phases) != 1 or profile != "steady":
            raise Wrong("phases", "A search for the limit has one phase: its rate is where it begins and it lasts as long as each step.")
        x = x if isinstance(x, dict) else {}
        if set(x) - {"to", "step"}:
            raise Wrong("search", 'This is {"to": 100, "step": 20}.')
        top = _rate(x["to"], "search.to") if "to" in x else target.ceiling.max_arrivals
        step = _rate(x["step"], "search.step") if "step" in x else max(1, round((top - peak) / 5))
        if top <= peak:
            raise Wrong("search.to", "The search ends above the rate it begins with.")
        document["search"] = {"to": f"{top:g}/s", "step": f"{step:g}/s", "rest": "30s"}
        steps = int((top - peak) // step) + 2
        peak, seconds = top, steps * (seconds + 30)
    if data:
        document["data"] = data
    document["limits"] = {"max_arrivals": f"{peak + beside:g}/s", "max_duration": f"{seconds}s"}
    return document
