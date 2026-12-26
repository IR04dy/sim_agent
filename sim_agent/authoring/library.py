"""The test library: ready kinds of test, in categories, that a person fills in with a form.

A kind of test holds the shape only: how the load moves, what is sent beside it and what must hold. The requests come from a scenario a
person already wrote for the same target, or from the registration's plain reads, so nothing is guessed about a system. What comes out
is an ordinary scenario: the same reader, the same guardrails and the same approval as any other.

Everything a person reads here is in both languages. The model is not needed for any of it.
"""

import json
from dataclasses import dataclass
from typing import Callable

from ..connectors.http import STRESS_IN_FLIGHT
from ..engine import inputs
from ..engine.limits import ENGINE_MAX, Limits
from ..guardrails.registry import Target
from ..protocol import units, validate_data
from ..protocol.model import method_of, placeholders
from ..protocol.validate import Issue, peak_rate, total_seconds

CATEGORIES = [
    ("smoke", "Smoke", "فحص أولي", "Is it up and answering? Short and light, for after each change.", "هل يعمل ويستجيب؟ قصير وخفيف، يصلح بعد كل تغيير."),
    ("quality", "Quality", "جودة", "Is it fast and correct at its everyday load?", "هل هو سريع وصحيح تحت حمله المعتاد؟"),
    ("integration", "Integration", "تكامل", "Does every part behind it answer, with all calls together?", "هل تستجيب كل الأجزاء التي خلفه حين تأتي كل الطلبات معًا؟"),
    ("regression", "Regression", "انحدار", "Is it worse than it was? The same test, compared with an earlier run.", "هل صار أسوأ مما كان؟ الاختبار نفسه يُقارن بتشغيل سابق."),
    ("load", "Load", "حمل", "Does it keep up as visitors grow, and for a long time?", "هل يصمد مع زيادة الزوار ولمدة طويلة؟"),
    ("stress", "Stress", "ضغط", "What happens above its limit, and where is that limit?", "ماذا يحدث فوق حدّه، وأين هذا الحد؟"),
    ("failure", "Failure and recovery", "فشل وتعافٍ", "Overload makes it fail. Does it come back by itself? Nothing is stopped or broken from inside.", "الحمل الزائد يجعله يفشل. هل يعود وحده؟ لا يُوقَف شيء ولا يُعطَّل من الداخل."),
    ("security", "Security", "أمان", "Does it withstand wrong, huge and very slow requests?", "هل يتحمل الطلبات الخاطئة والضخمة والبطيئة جدًا؟"),
    ("monitoring", "Monitoring", "مراقبة", "Does Marsad notice a real fault, and stay quiet without one?", "هل يلاحظ مرصد العطل الحقيقي، ويسكت حين لا عطل؟"),
]


@dataclass(frozen=True)
class Room:
    """What a target leaves for a test."""
    ordinary: int
    top: int
    seconds: int

    @staticmethod
    def of(target: Target, engine: Limits = ENGINE_MAX) -> "Room":
        ceiling = target.ceiling or engine
        return Room(max(1, int(target.ordinary_arrivals)), max(1, int(min(ceiling.max_arrivals, engine.max_arrivals))), int(min(ceiling.max_duration, engine.max_duration)))

    @property
    def peak(self) -> int:
        return max(1, self.top * 14 // 15)


@dataclass(frozen=True)
class Field:
    key: str
    unit: str                   # /s, s, ms, %, MB, or "" for a count
    en: str
    ar: str
    span: Callable              # Room -> (lowest, highest, usual)

    def limits(self, room: Room) -> tuple:
        low, high, usual = self.span(room)
        high = max(high, 1)
        low = min(low, high)
        return low, high, min(max(usual, low), high)


def _rate(key, en, ar, usual, top=lambda r: r.ordinary):
    return Field(key, "/s", en, ar, lambda r: (1, top(r), usual(r)))


def _time(key, en, ar, low, usual, share=1.0):
    return Field(key, "s", en, ar, lambda r: (low, int(r.seconds * share), usual))


RATE = _rate("rate", "Requests a second", "الطلبات في الثانية", lambda r: max(1, r.ordinary // 2))
FULL = _rate("rate", "Requests a second", "الطلبات في الثانية", lambda r: r.ordinary)
CALM = _rate("calm", "Requests a second in calm times", "الطلبات في الثانية وقت الهدوء", lambda r: max(1, r.ordinary // 2))
PEAK = _rate("peak", "Requests a second at the peak", "الطلبات في الثانية عند الذروة", lambda r: r.peak, lambda r: r.top)
P95 = Field("p95", "ms", "95 of 100 answers are faster than", "95 من كل 100 رد أسرع من", lambda r: (10, 30_000, 1000))
FAST = Field("p95", "ms", P95.en, P95.ar, lambda r: (10, 30_000, 500))
ERRORS = Field("errors", "%", "Failed answers stay under", "تبقى الردود الفاشلة أقل من", lambda r: (0.1, 50, 1))
ALERT = Field("alert", "s", "Marsad opens an incident within", "يفتح مرصد حادثة خلال", lambda r: (90, r.seconds, 300))


def _hold(name, rate, seconds):
    return {"name": name, "arrivals": units.format_rate(rate), "duration": units.format_duration(seconds)}


def _steady(v, **more):
    return {"load": {"profile": "steady", "phases": [_hold("main", v["rate"], v["seconds"])]}, **more}


def _spike(*phases):
    """Phases of the same rate are no spike: the validator says so, in words."""
    return {"load": {"profile": "spike", "phases": list(phases)}}


def _quick(v, c):
    return _steady(v, system=[f"p95 < {v['p95']}ms", "error_rate < 1%", "rejected_rate < 1%", "timeouts <= 0"])


def _everyday(v, c):
    return _steady(v, system=[f"p95 < {v['p95']}ms", f"error_rate < {v['errors']}%", "timeouts <= 0"])


def _every_call(v, c):
    for r in c["requests"]:
        r["weight"] = 1
    named = c["requests"][:9]
    return _steady(v, system=[f"p95 < {v['p95']}ms", *(f"{m} < {v['errors']}% for {r['name']}" for r in named for m in ("error_rate", "rejected_rate"))])


def _again(v, c):
    return {**_everyday(v, c), "seed": 1}


def _climb(v, c):
    change = {"name": "climb", "from": units.format_rate(v["calm"]), "to": units.format_rate(v["rate"]), "over": units.format_duration(v["climb"])}
    return {"load": {"profile": "ramp", "phases": [change, _hold("hold", v["rate"], v["seconds"])]}, "system": [f"p95 < {v['p95']}ms", f"error_rate < {v['errors']}%"]}


def _surge(v, c):
    return {**_spike(_hold("usual", v["calm"], 30), _hold("surge", v["peak"], v["seconds"])), "system": [f"p95 < {v['p95']}ms", "timeouts <= 0"]}


def _limit(v, c):
    return {**_steady({"rate": v["start"], "seconds": v["seconds"]}), "search": {"to": units.format_rate(v["peak"]), "step": units.format_rate(v["step"]), "rest": units.format_duration(v["rest"])},
            "system": [f"p95 < {v['p95']}ms", f"error_rate < {v['errors']}%"]}


SETTLE = 10         # seconds after an overload that are not judged: its last failures are not the recovery's


def _recover(v, c):
    return {**_spike(_hold("usual", v["calm"], 30), _hold("break", v["peak"], v["seconds"]), _hold("settle", v["calm"], SETTLE), _hold("recovery", v["calm"], v["after"])),
            "system": ["error_rate < 1% during recovery", f"p95 < {v['p95']}ms during recovery"], "marsad": [f"an incident opens within {v['alert']}s of run start"]}


def _again_and_again(v, c):
    phases = [p for n in range(1, v["times"] + 1) for p in (_hold(f"burst-{n}", v["peak"], v["seconds"]), _hold(f"quiet-{n}", v["calm"], v["after"]))]
    phases.insert(-1, _hold("settle", v["calm"], SETTLE))
    return {**_spike(*phases), "system": [f"error_rate < 1% during quiet-{v['times']}"], "marsad": [f"an incident opens within {v['alert']}s of run start"]}


def _wrong(v, c):
    fields = []
    for r in c["requests"]:
        found = [f"{{{p}}}" for p in placeholders(r["call"])] + [f"query.{q}" for q in r.get("query", {})] + ([f"body.{b}" for b in r["body"]] if isinstance(r.get("body"), dict) else [])
        fields += [f for f in found if f not in fields]
    return _steady(v, inputs={"mutate": fields[:20], "share": f"{v['share']}%"}, system=["error_rate < 0.5%", "timeouts <= 0"])


def _large(v, c):
    return _steady(v, stress={"pattern": "large-payload", "call": c["write"], "rate": units.format_rate(v["bad"]), "size": f"{v['size']}MB"}, system=[f"p95 < {v['p95']}ms", "error_rate < 1%"])


def _slow(v, c):
    return _steady(v, stress={"pattern": "slow-send", "call": c["write"], "rate": units.format_rate(v["bad"]), "hold": units.format_duration(v["hold"])}, system=[f"p95 < {v['p95']}ms", "error_rate < 1%"])


def _quiet(v, c):
    return _steady(v, system=["error_rate < 1%"], marsad=["no incident opens"])


def _notice(v, c):
    return {**_spike(_hold("usual", v["calm"], 30), _hold("fault", v["peak"], v["seconds"])), "system": ["timeouts <= 0"], "marsad": [f"an incident opens within {v['alert']}s of run start"]}


@dataclass(frozen=True)
class Kind:
    id: str
    category: str
    en: str
    ar: str
    what_en: str
    what_ar: str
    fields: tuple
    shape: Callable
    needs: str = ""             # overload, stress or mutation: what the target must unlock
    write: bool = False         # needs a request that carries a body to a fixed path


KINDS = [
    Kind("smoke-quick", "smoke", "Quick check", "فحص سريع", "A few requests of every kind. All must be answered correctly.", "طلبات قليلة من كل نوع، ويجب أن تكون الاستجابة لها كلها صحيحة.",
         (_rate("rate", RATE.en, RATE.ar, lambda r: 2), _time("seconds", "Seconds", "المدة بالثواني", 10, 30, .5), P95), _quick),
    Kind("quality-everyday", "quality", "Everyday quality", "الجودة المعتادة", "The usual load for a few minutes, with strict limits on speed and failures.", "الحمل المعتاد لبضع دقائق بحدود صارمة للسرعة والفشل.",
         (FULL, _time("seconds", "Seconds", "المدة بالثواني", 30, 180), FAST, ERRORS), _everyday),
    Kind("integration-every-call", "integration", "Every call together", "كل الطلبات معًا", "Each call is sent equally often and judged by itself, so one broken part cannot hide behind the others.", "يُرسل كل طلب بالعدد نفسه ويُحكم عليه وحده، فلا يختبئ جزء معطّل خلف غيره.",
         (RATE, _time("seconds", "Seconds", "المدة بالثواني", 30, 120), P95, ERRORS), _every_call),
    Kind("regression-repeat", "regression", "Same test again", "الاختبار نفسه من جديد", "Always sends the same requests. Make a good run the baseline, and each later run is compared with it.", "يرسل الطلبات نفسها كل مرة. اجعل تشغيلًا جيدًا خط الأساس، فيُقارن به كل تشغيل بعده.",
         (RATE, _time("seconds", "Seconds", "المدة بالثواني", 30, 120), FAST, ERRORS), _again),
    Kind("load-climb", "load", "Growing load", "حمل متزايد", "Visitors grow from few to the usual peak, then stay there.", "يزيد الزوار من قليل إلى الذروة المعتادة ثم يبقون عندها.",
         (_rate("calm", "Starts at, requests a second", "يبدأ عند، طلبات في الثانية", lambda r: max(1, r.ordinary // 10)), _rate("rate", "Grows to, requests a second", "يصل إلى، طلبات في الثانية", lambda r: r.ordinary),
          _time("climb", "Seconds of growth", "ثواني الزيادة", 10, 120, .5), _time("seconds", "Seconds at the top", "الثواني عند القمة", 10, 180, .5), P95, ERRORS), _climb),
    Kind("load-endurance", "load", "Long run", "تشغيل طويل", "The usual load for a long time, to find what gets worse slowly.", "الحمل المعتاد مدة طويلة، ليظهر ما يسوء ببطء.",
         (FULL, _time("seconds", "Seconds", "المدة بالثواني", 60, 840), P95, ERRORS), _everyday),
    Kind("stress-surge", "stress", "Sudden surge", "ارتفاع مفاجئ", "The load jumps far above the usual. What it still answers must stay fast.", "يقفز الحمل كثيرًا فوق المعتاد. ويجب أن يبقى ما يُستجاب له سريعًا.",
         (CALM, PEAK, _time("seconds", "Seconds of the surge", "ثواني الارتفاع", 10, 240, .9), P95), _surge, "overload"),
    Kind("stress-limit", "stress", "Find the limit", "اكتشاف الحد", "The load rises step by step until a limit is broken, and the report says at which step.", "يرتفع الحمل خطوة بعد خطوة حتى يُكسر أحد الحدود، ويذكر التقرير عند أي خطوة.",
         (_rate("start", "First step, requests a second", "الخطوة الأولى، طلبات في الثانية", lambda r: max(1, r.peak * 3 // 7), lambda r: max(1, r.top - 1)), PEAK, _rate("step", "Added at each step", "الزيادة في كل خطوة", lambda r: max(1, r.peak // 7), lambda r: r.top),
          _time("seconds", "Seconds of each step", "ثواني كل خطوة", 10, 60, .3), _time("rest", "Seconds of rest between steps", "ثواني الراحة بين الخطوات", 5, 30, .1), P95, ERRORS), _limit, "overload"),
    Kind("failure-recover", "failure", "Fail and recover", "يفشل ثم يتعافى", "Overload until it fails, then calm again. It must recover by itself, and Marsad must notice.", "حمل زائد حتى يفشل، ثم هدوء. يجب أن يتعافى وحده وأن يلاحظ مرصد ذلك.",
         (CALM, PEAK, _time("seconds", "Seconds of overload", "ثواني الحمل الزائد", 10, 240, .5), _time("after", "Seconds to recover", "ثواني التعافي", 20, 180, .4), P95, ALERT), _recover, "overload"),
    Kind("failure-again", "failure", "Fails again and again", "يفشل مرة بعد مرة", "Short bursts with a pause after each. Faults that come and go are easy to miss.", "دفعات قصيرة بعد كل منها هدوء. العطل المتقطع يسهل ألا يُلاحَظ.",
         (CALM, PEAK, Field("times", "", "How many times", "عدد المرات", lambda r: (2, 9, 4)), _time("seconds", "Seconds of each burst", "ثواني كل دفعة", 10, 40, .3), _time("after", "Seconds of calm after it", "ثواني الهدوء بعدها", 20, 60, .3), ALERT), _again_and_again, "overload"),
    Kind("security-wrong-inputs", "security", "Wrong inputs", "مدخلات خاطئة", "Negative, huge, empty and odd values in the fields of the requests. It must refuse them and not fail.", "قيم سالبة وضخمة وفارغة وغريبة في حقول الطلبات. يجب أن يرفضها دون أن يفشل.",
         (RATE, _time("seconds", "Seconds", "المدة بالثواني", 30, 240), Field("share", "%", "Share of wrong requests", "نسبة الطلبات الخاطئة", lambda r: (1, 100, 50))), _wrong, "mutation"),
    Kind("security-large", "security", "Huge requests", "طلبات ضخمة", "A few very large requests beside ordinary visitors, who must not notice.", "طلبات قليلة ضخمة جدًا بجانب زوار عاديين يجب ألا يشعروا بها.",
         (RATE, _time("seconds", "Seconds", "المدة بالثواني", 30, 120), Field("size", "MB", "Size of each huge request", "حجم كل طلب ضخم", lambda r: (1, 16, 2)), Field("bad", "/s", "Huge requests a second", "الطلبات الضخمة في الثانية", lambda r: (1, 5, 1)), FAST), _large, "stress", True),
    Kind("security-slow", "security", "Very slow senders", "مرسلون بطيئون جدًا", "Requests that take very long to arrive hold connections open, beside ordinary visitors who must not notice.", "طلبات يطول وصولها فتشغل الاتصالات، بجانب زوار عاديين يجب ألا يشعروا بها.",
         (RATE, _time("seconds", "Seconds", "المدة بالثواني", 30, 180), Field("bad", "/s", "Slow requests a second", "الطلبات البطيئة في الثانية", lambda r: (1, 4, 1)), Field("hold", "s", "Seconds each one takes to send", "ثواني إرسال كل طلب", lambda r: (2, STRESS_IN_FLIGHT, 15)), FAST), _slow, "stress", True),
    Kind("monitoring-notice", "monitoring", "Marsad notices", "مرصد يلاحظ", "A real fault by overload. Marsad must open an incident in time, and the report says how long it took.", "عطل حقيقي بحمل زائد. يجب أن يفتح مرصد حادثة في وقتها، ويذكر التقرير كم استغرق.",
         (CALM, PEAK, _time("seconds", "Seconds of the fault", "ثواني العطل", 60, 240, .9), ALERT), _notice, "overload"),
    Kind("monitoring-quiet", "monitoring", "No false alarm", "لا إنذار كاذب", "The usual load and nothing wrong. Marsad must open no incident.", "الحمل المعتاد ولا شيء معطّل. يجب ألا يفتح مرصد أي حادثة.",
         (FULL, _time("seconds", "Seconds", "المدة بالثواني", 90, 240)), _quiet),
]
BY_ID = {k.id: k for k in KINDS}


# ── Where the requests come from ─────────────────────────────────────
KEEP = ("credential", "data", "precondition", "requests", "teardown")


def plain_reads(target: Target) -> dict | None:
    """The registration's reads that need no value. Enough to begin with when nobody has written a scenario yet."""
    calls = [e["path"] for e in target.endpoints if e["method"] == "GET" and "{" not in e["path"]][:20]
    return {"requests": [{"name": f"read-{i}", "call": f"GET {path}", "weight": 1} for i, path in enumerate(calls, 1)]} if calls else None


def borrowed(document: dict) -> dict:
    """The part of a written scenario that says what is asked of the system. Every request gets a name, so it can be judged alone."""
    part = json.loads(json.dumps({k: document[k] for k in KEEP if document.get(k)}))
    taken = {r.get("name") for r in part["requests"]}
    for i, r in enumerate(part["requests"], 1):
        if not r.get("name"):
            r["name"] = next(n for n in (f"request-{i}", *(f"request-{i}-{j}" for j in range(2, 60))) if n not in taken)
            taken.add(r["name"])
    return part


def writes(part: dict) -> str:
    return next((r["call"] for r in part["requests"] if method_of(r["call"]) in ("POST", "PUT", "PATCH") and not placeholders(r["call"])), "")


def missing(kind: Kind, target: Target, part: dict | None) -> str:
    """Why this kind cannot be used on the target, as a code, or nothing."""
    if part is None:
        return "no_requests"
    if kind.needs and kind.needs not in target.unlocks:
        return "locked." + kind.needs
    return "no_write" if kind.write and not writes(part) else ""


# ── From a filled form to a scenario ─────────────────────────────────
def check(kind: Kind, room: Room, values: dict) -> tuple[dict, list[Issue]]:
    """Every value inside its own limits. One left out takes its usual value; one outside is refused, never changed."""
    out, issues = {}, []
    if not isinstance(values, dict):
        return {}, [Issue("values", "library.unknown", "The values are an object of name and number.")]
    for key in sorted(set(values) - {f.key for f in kind.fields}):
        issues.append(Issue(str(key)[:40], "library.unknown", "This test has no such value."))
    for f in kind.fields:
        low, high, usual = f.limits(room)
        v = values.get(f.key, usual)
        whole = f.unit != "%"
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (whole and v != int(v)) or round(v, 1) != v or not low <= v <= high:
            issues.append(Issue(f.key, "library.range", f"{f.en}: a {'whole ' if whole else ''}number from {low} to {high}.", (f"{low} - {high}",)))
        else:
            out[f.key] = int(v) if v == int(v) else v
    return out, issues


def write(kind: Kind, target: Target, part: dict, values: dict, weights: dict, name: str, lang: str):
    """(scenario, issues). weights: how often each request is sent beside the others; 0 leaves it out."""
    v, issues = check(kind, Room.of(target), values)
    part = json.loads(json.dumps(part))
    if not isinstance(weights, dict) or set(weights) - {r["name"] for r in part["requests"]} or any(isinstance(w, bool) or not isinstance(w, int) or not 0 <= w <= 1000 for w in weights.values()):
        issues.append(Issue("weights", "library.weights", "A weight is a whole number from 0 to 1000 for a request of this test."))
    if issues:
        return None, issues
    for r in part["requests"]:
        r["weight"] = weights.get(r["name"], r.get("weight", 1))
    part["requests"] = [r for r in part["requests"] if r["weight"]]
    if not part["requests"]:
        return None, [Issue("weights", "library.nothing", "Every request is left out. Keep at least one.")]
    if kind.write and not writes(part):
        return None, [Issue("weights", "library.no_write", "This test needs a request that sends something, such as an order. Keep one.")]
    shape = kind.shape(v, {"requests": part["requests"], "write": writes(part)})
    document = {"protocol": 1, "scenario": name or kind.id, "description": kind.what_ar if lang == "ar" else kind.what_en, "target": target.id, "environment": target.environment, **part,
                **{k: shape[k] for k in ("load", "stress", "inputs", "search", "seed") if k in shape}, "assert": {"system": shape["system"], "marsad": shape.get("marsad", [])}}
    if "inputs" in document and not document["inputs"]["mutate"]:
        return None, [Issue("weights", "library.no_field", "None of these requests has a field that could hold a wrong value.")]
    # Its own limits are what it asks for, no more. The target's ceiling is judged by the planner.
    document["limits"] = {"max_arrivals": "10000/s", "max_duration": "24h"}
    found = validate_data(document)
    while not found.ok or (found.scenario.inputs and len(inputs.variants(found.scenario)) > inputs.MAX_VARIANTS):
        if not found.ok or len(document["inputs"]["mutate"]) == 1:
            return (None, list(found.issues)) if not found.ok else (found.scenario, [])
        document["inputs"]["mutate"].pop()
        found = validate_data(document)
    document["limits"] = {"max_arrivals": units.format_rate(peak_rate(found.scenario)), "max_duration": units.format_duration(total_seconds(found.scenario))}
    found = validate_data(document)
    return found.scenario, list(found.issues)


def describe(target: Target, sources: list[dict]) -> dict:
    """The library as a page shows it for one target. Each source holds id, name and part."""
    room, first = Room.of(target), sources[0]["part"] if sources else None
    return {
        "categories": [{"id": c, "name": {"en": en, "ar": ar}, "what": {"en": we, "ar": wa}} for c, en, ar, we, wa in CATEGORIES],
        "tests": [{"id": k.id, "category": k.category, "name": {"en": k.en, "ar": k.ar}, "what": {"en": k.what_en, "ar": k.what_ar}, "missing": missing(k, target, first),
                   "fields": [{"key": f.key, "unit": f.unit, "name": {"en": f.en, "ar": f.ar}, **dict(zip(("low", "high", "usual"), f.limits(room)))} for f in k.fields]} for k in KINDS],
        "sources": [{"id": s["id"], "name": s["name"], "requests": [{"name": r["name"], "call": r["call"], "weight": r.get("weight", 1)} for r in s["part"]["requests"]]} for s in sources],
    }
