"""The plain-language summary of a scenario, in English and Arabic.

Written by fixed rules from the document, never by the model, so what the person approves is what
the document says. Every phase, rate, duration, request, stress pattern, mutated field, assertion and
limit in the document has a line here. Identifiers, calls and numbers are kept as written.
"""

import json
from dataclasses import dataclass

from . import units
from .model import MarsadAssertion, Phase, Scenario, SystemAssertion, parse_template
from .validate import peak_rate, search_steps, total_seconds

LANGUAGES = ("en", "ar")
LIST_PREVIEW = 10


@dataclass(frozen=True)
class Part:
    title: str
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Summary:
    language: str
    title: str
    description: str
    parts: tuple[Part, ...]

    @property
    def text(self) -> str:
        blocks = [self.title, self.description]
        blocks += [part.title + "\n" + "\n".join("- " + line for line in part.lines) for part in self.parts]
        return "\n\n".join(blocks) + "\n"


# ── Values ───────────────────────────────────────────────────────────
def _count_ar(n: int, one: str, two: str, few: str, many: str) -> str:
    """Arabic number agreement, in the genitive the sentences here need."""
    if n == 1:
        return one
    if n == 2:
        return two
    return f"{n} {few}" if 3 <= n % 100 <= 10 else f"{n} {many}"


def say_rate(language: str, rate: str) -> str:
    n = rate[:-2]
    if language == "ar":
        return f"{n} طلب/ثانية"
    return f"{n} request a second" if n == "1" else f"{n} requests a second"


def say_duration(language: str, duration: str) -> str:
    n, unit = int(duration[:-1]), duration[-1]
    if language == "ar":
        return {
            "s": _count_ar(n, "ثانية واحدة", "ثانيتين", "ثوانٍ", "ثانية"),
            "m": _count_ar(n, "دقيقة واحدة", "دقيقتين", "دقائق", "دقيقة"),
            "h": _count_ar(n, "ساعة واحدة", "ساعتين", "ساعات", "ساعة"),
        }[unit]
    word = {"s": "second", "m": "minute", "h": "hour"}[unit]
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def say_time(language: str, time: str) -> str:
    return f"{time[:-2]} ملّي ثانية" if language == "ar" else f"{time[:-2]} ms"


def say_seconds(language: str, seconds: int) -> str:
    """A computed total, in hours, minutes and seconds: 3690 is 1 hour 1 minute 30 seconds."""
    pieces = [(seconds // 3600, "h"), (seconds % 3600 // 60, "m"), (seconds % 60, "s")]
    words = [say_duration(language, f"{n}{unit}") for n, unit in pieces if n]
    return (" و" if language == "ar" else " ").join(words)


def _value(language: str, value: object) -> str:
    """A request value as the person will read it: a template in words, anything else as written."""
    parsed = parse_template(value) if isinstance(value, str) else None
    if parsed is None:
        return json.dumps(value, ensure_ascii=False)
    function, arguments = parsed
    if language == "ar":
        return {
            "pick": f"عنصر عشوائي من القائمة {arguments[0]}",
            "seq": f"عناصر القائمة {arguments[0]} بالتناوب",
            "int": f"عدد صحيح عشوائي من {arguments[0]} إلى {arguments[-1]}",
        }[function]
    return {
        "pick": f"a random item of the list {arguments[0]}",
        "seq": f"the items of the list {arguments[0]} in turn",
        "int": f"a random whole number from {arguments[0]} to {arguments[-1]}",
    }[function]


def _body(language: str, body: object) -> str:
    def words(node: object) -> object:
        if isinstance(node, dict):
            return {k: words(v) for k, v in node.items()}
        if isinstance(node, list):
            return [words(v) for v in node]
        if isinstance(node, str) and parse_template(node):
            return "<" + _value(language, node) + ">"
        return node
    return json.dumps(words(body), ensure_ascii=False, sort_keys=True)


# ── Sentences ────────────────────────────────────────────────────────
_T = {
    "en": {
        "title": "Simulation on `{target}` ({environment}): {scenario}",
        "environment": {"test": "test", "staging": "staging"},
        "setup": "Set-up", "before": "Before it starts", "load": "Load", "requests": "Requests", "stress": "Stress",
        "inputs": "Wrong input", "search": "Search for the limit", "system": "Expected of the system",
        "marsad": "Expected of Marsad", "after": "Afterwards", "limits": "Limits",
        "profile": {"steady": "Steady load.", "ramp": "Load that ramps.", "spike": "Load with a spike."},
        "seed": "Random choices are fixed by seed {seed}.",
        "no_seed": "No seed is given: random choices differ from run to run, and the seed used is recorded.",
        "credential": "Signs in with the stored credential `{name}`. Its value is not in this document.",
        "list": "List `{name}`, {count} values: {values}",
        "more": " and {n} more in the document",
        "check": "`{call}` must answer {codes}.",
        "constant": "`{name}`: {rate} for {duration}.",
        "change": "`{name}`: from {start} to {end} over {duration}.",
        "total": "In all: {duration}, with a peak of {rate}{stress}.",
        "with_stress": ", the stress pattern included", "or": " or ",
        "request": "{share}% `{call}`",
        "named": " (named `{name}`)",
        "param": "{name} = {value}", "query": "query {name} = {value}", "header": "header {name}: {value}", "body": "body {body}",
        "large-payload": "Large payload: a body of {size} to `{call}` at {rate}{during}.",
        "slow-send": "Slow send: each request to `{call}` is kept sending for {hold}, at {rate}{during}.",
        "during": ", during phase `{phase}`",
        "mutate": "{share} of requests also carry malformed or boundary values in: {fields}.",
        "search_line": "The phase is repeated at rising rates: from {start} to {end} in steps of {step}, {steps} steps, resting {rest} between steps. It stops at the first expectation of the system that fails.",
        "metric": {
            "p50": "The median response time", "p95": "The response time of 95% of requests", "p99": "The response time of 99% of requests",
            "error_rate": "Server errors (status 500 and above, or no answer)", "rejected_rate": "Rejections (status 400 to 499)",
            "timeouts": "Requests that time out",
        },
        "op": {"<": "below", "<=": "at most", ">": "above", ">=": "at least"},
        "of_requests": "{value} of requests", "plain": "{value}",
        "system_line": "{metric}{scope}: {op} {value}{bound}.",
        "up_to": ", up to {rate}. Above that nothing is asserted",
        "scope": " of the request `{name}`",
        "incident_yes": "An incident opens", "incident_no": "No incident opens",
        "band_reaches": "The band reaches {n}", "band_below": "The band stays below {n}",
        "gate_reaches": "The budget gate reaches {gate}", "gate_stays": "The budget gate stays at {gate}",
        "silence_yes": "Silence is reported", "silence_no": "No silence is reported",
        "gate": {"pass": "\"pass\"", "review": "\"review\"", "freeze": "\"freeze\""},
        "for_service": " for the service `{service}`", "any_service": " for any service of the target", "every_service": " for every service of the target",
        "within": " within {duration} of {anchor}", "whole_run": " during the run",
        "anchor": {"run start": "the start of the run", "first breach": "the first breach of an expectation of the system"},
        "anchor_phase": "the start of phase `{phase}`",
        "step": "`{call}`",
        "max_arrivals": "Never above {rate}.", "max_duration": "Never longer than {duration}.",
        "max_requests": "Never more than {n} requests in all.", "max_in_flight": "Never more than {n} requests in flight at once.",
        "ceiling": "The target's ceiling can lower these and never raises them.",
    },
    "ar": {
        "title": "محاكاة على `{target}` ({environment}): {scenario}",
        "environment": {"test": "اختبار", "staging": "ما قبل الإنتاج"},
        "setup": "الإعداد", "before": "قبل البدء", "load": "الحمل", "requests": "الطلبات", "stress": "الضغط",
        "inputs": "المدخلات الخاطئة", "search": "البحث عن الحد", "system": "المتوقع من النظام",
        "marsad": "المتوقع من مرصد", "after": "بعد الانتهاء", "limits": "الحدود",
        "profile": {"steady": "حمل ثابت.", "ramp": "حمل متصاعد.", "spike": "حمل فيه قفزة."},
        "seed": "الاختيارات العشوائية مثبّتة بالبذرة {seed}.",
        "no_seed": "لم تُحدَّد بذرة: تختلف الاختيارات العشوائية من تشغيل إلى آخر، وتُسجَّل البذرة المستخدمة.",
        "credential": "يسجّل الدخول ببيانات الدخول المحفوظة `{name}`. قيمتها ليست في هذا المستند.",
        "list": "القائمة `{name}`، عدد قيمها {count}: {values}",
        "more": " و{n} أخرى في المستند",
        "check": "يجب أن يستجيب `{call}` بالحالة {codes}.",
        "constant": "`{name}`: {rate} لمدة {duration}.",
        "change": "`{name}`: من {start} إلى {end} خلال {duration}.",
        "total": "يستمر الإرسال {duration} إجمالًا، والذروة {rate}{stress}.",
        "with_stress": "، شاملةً نمط الضغط", "or": " أو ",
        "request": "{share}% `{call}`",
        "named": " (اسمه `{name}`)",
        "param": "{name} = {value}", "query": "الاستعلام {name} = {value}", "header": "الترويسة {name}: {value}", "body": "المحتوى {body}",
        "large-payload": "حمولة كبيرة: محتوى حجمه {size} إلى `{call}` بمعدل {rate}{during}.",
        "slow-send": "إرسال بطيء: يستمر إرسال كل طلب إلى `{call}` مدة {hold}، بمعدل {rate}{during}.",
        "during": "، خلال المرحلة `{phase}`",
        "mutate": "{share} من الطلبات تحمل أيضًا قيمًا خاطئة أو حدّية في: {fields}.",
        "search_line": "تُكرَّر المرحلة بمعدلات متصاعدة: من {start} إلى {end} بزيادة {step} في كل خطوة، وعدد الخطوات {steps}، مع استراحة {rest} بين الخطوات. يتوقف عند أول توقع من النظام لا يتحقق.",
        "metric": {
            "p50": "وسيط زمن الاستجابة", "p95": "زمن استجابة 95% من الطلبات", "p99": "زمن استجابة 99% من الطلبات",
            "error_rate": "أخطاء الخادم (الحالة 500 فأعلى، أو بلا استجابة)", "rejected_rate": "الطلبات المرفوضة (الحالة 400 إلى 499)",
            "timeouts": "الطلبات التي تنتهي مهلتها",
        },
        "op": {"<": "أقل من", "<=": "لا يزيد على", ">": "أكثر من", ">=": "لا يقل عن"},
        "of_requests": "{value} من الطلبات", "plain": "{value}",
        "system_line": "{metric}{scope}: {op} {value}{bound}.",
        "up_to": "، حتى {rate}. ما فوق ذلك لا يُشترط فيه شيء",
        "scope": " للطلب `{name}`",
        "incident_yes": "تُفتح حادثة", "incident_no": "لا تُفتح أي حادثة",
        "band_reaches": "تصل درجة الاستنزاف إلى {n}", "band_below": "تبقى درجة الاستنزاف دون {n}",
        "gate_reaches": "تصل حالة التغيير إلى {gate}", "gate_stays": "تبقى حالة التغيير على {gate}",
        "silence_yes": "يُبلَّغ عن صمت", "silence_no": "لا يُبلَّغ عن أي صمت",
        "gate": {"pass": "«مسموح»", "review": "«بحذر»", "freeze": "«مجمّد»"},
        "for_service": " للخدمة `{service}`", "any_service": " لأي خدمة من خدمات الهدف", "every_service": " لكل خدمة من خدمات الهدف",
        "within": " خلال {duration} من {anchor}", "whole_run": " طوال التشغيل",
        "anchor": {"run start": "بداية التشغيل", "first breach": "أول إخلال بتوقع من النظام"},
        "anchor_phase": "بداية المرحلة `{phase}`",
        "step": "`{call}`",
        "max_arrivals": "لا يتجاوز المعدل {rate} أبدًا.", "max_duration": "لا تزيد المدة على {duration} أبدًا.",
        "max_requests": "لا يزيد مجموع الطلبات على {n}.", "max_in_flight": "لا يزيد عدد الطلبات الجارية في آن واحد على {n}.",
        "ceiling": "سقف الهدف قد يخفض هذه الحدود ولا يرفعها أبدًا.",
    },
}


def _phase(t: dict, language: str, p: Phase) -> str:
    if p.is_change:
        return t["change"].format(name=p.name, start=say_rate(language, p.from_), end=say_rate(language, p.to), duration=say_duration(language, p.over))
    return t["constant"].format(name=p.name, rate=say_rate(language, p.arrivals), duration=say_duration(language, p.duration))


def _details(t: dict, language: str, params: dict, query: dict, headers: dict, body: object) -> str:
    # Sorted, so the summary is the same however the document ordered its keys.
    items = [t["param"].format(name=k, value=_value(language, v)) for k, v in sorted(params.items())]
    items += [t["query"].format(name=k, value=_value(language, v)) for k, v in sorted(query.items())]
    items += [t["header"].format(name=k, value=v) for k, v in sorted(headers.items())]
    if body is not None:
        items.append(t["body"].format(body=_body(language, body)))
    separator = "، " if language == "ar" else ", "
    return (" — " + separator.join(items)) if items else ""


def _system(t: dict, language: str, a: SystemAssertion) -> str:
    if a.metric in ("p50", "p95", "p99"):
        value = say_time(language, a.value)
    elif a.metric == "timeouts":
        value = t["plain"].format(value=a.value)
    else:
        value = t["of_requests"].format(value=a.value)
    bound = ""
    if a.up_to is not None:
        bound = t["up_to"].format(rate=say_rate(language, a.up_to))
    elif a.during is not None:
        bound = t["during"].format(phase=a.during)
    scope = t["scope"].format(name=a.request) if a.request is not None else ""
    return t["system_line"].format(metric=t["metric"][a.metric], op=t["op"][a.op], value=value, bound=bound, scope=scope)


def _marsad(t: dict, language: str, a: MarsadAssertion) -> str:
    if a.observe == "incident":
        head = t["incident_yes"] if a.opens else t["incident_no"]
    elif a.observe == "silence":
        head = t["silence_yes"] if a.reported else t["silence_no"]
    elif a.observe == "band":
        head = t["band_reaches"].format(n=a.reaches) if a.reaches is not None else t["band_below"].format(n=a.stays_below)
    else:
        head = t["gate_reaches"].format(gate=t["gate"][a.reaches]) if a.reaches is not None else t["gate_stays"].format(gate=t["gate"][a.stays])
    # "Stays" must hold for every service. The other forms are about any one of them.
    everywhere = a.stays is not None or a.stays_below is not None
    where = t["for_service"].format(service=a.service) if a.service is not None else t["every_service" if everywhere else "any_service"]
    if a.within is None:
        when = t["whole_run"]
    else:
        anchor = t["anchor"].get(a.of) or t["anchor_phase"].format(phase=a.of[6:-6])
        when = t["within"].format(duration=say_duration(language, a.within), anchor=anchor)
    return head + where + when + "."


def sentence(kind: str, assertion: dict, language: str) -> str:
    """One stored assertion in words: kind is system or marsad."""
    t = _T[language]
    return _system(t, language, SystemAssertion(**assertion)) if kind == "system" else _marsad(t, language, MarsadAssertion(**assertion))


def summarize(s: Scenario, language: str = "en") -> Summary:
    if language not in LANGUAGES:
        raise ValueError(f"language must be one of {LANGUAGES}")
    t = _T[language]
    parts: list[Part] = []

    setup = [t["seed"].format(seed=s.seed) if s.seed is not None else t["no_seed"]]
    if s.credential is not None:
        setup.append(t["credential"].format(name=s.credential))
    for name, values in sorted(s.data.items()):
        shown = ", ".join(json.dumps(v, ensure_ascii=False) for v in values[:LIST_PREVIEW])
        more = t["more"].format(n=len(values) - LIST_PREVIEW) if len(values) > LIST_PREVIEW else ""
        setup.append(t["list"].format(name=name, count=len(values), values=shown) + more)
    parts.append(Part(t["setup"], tuple(setup)))

    if s.precondition:
        parts.append(Part(t["before"], tuple(
            t["check"].format(call=c.call, codes=t["or"].join(str(code) for code in c.expect)) for c in s.precondition)))

    load = [t["profile"][s.load.profile]] + [_phase(t, language, p) for p in s.load.phases]
    if s.search is None:
        load.append(t["total"].format(duration=say_seconds(language, total_seconds(s)), rate=say_rate(language, units.format_rate(peak_rate(s))), stress=t["with_stress"] if s.stress else ""))
    parts.append(Part(t["load"], tuple(load)))

    weight = sum(r.weight for r in s.requests)
    requests = []
    for r in s.requests:
        share = units._number(round(100 * r.weight / weight, 1))
        line = t["request"].format(share=share, call=r.call) + (t["named"].format(name=r.name) if r.name else "")
        requests.append(line + _details(t, language, r.params, r.query, r.headers, r.body))
    parts.append(Part(t["requests"], tuple(requests)))

    if s.stress is not None:
        during = t["during"].format(phase=s.stress.during) if s.stress.during else ""
        if s.stress.pattern == "large-payload":
            line = t["large-payload"].format(size=s.stress.size, call=s.stress.call, rate=say_rate(language, s.stress.rate), during=during)
        else:
            line = t["slow-send"].format(hold=say_duration(language, s.stress.hold), call=s.stress.call, rate=say_rate(language, s.stress.rate), during=during)
        parts.append(Part(t["stress"], (line,)))

    if s.inputs is not None:
        fields = ("، " if language == "ar" else ", ").join(s.inputs.mutate)
        parts.append(Part(t["inputs"], (t["mutate"].format(share=s.inputs.share, fields=fields),)))

    if s.search is not None:
        base = s.load.phases[0]
        parts.append(Part(t["search"], (
            t["search_line"].format(start=say_rate(language, base.arrivals), end=say_rate(language, s.search.to),
                                    step=say_rate(language, s.search.step), steps=search_steps(s), rest=say_duration(language, s.search.rest)),
            t["total"].format(duration=say_seconds(language, total_seconds(s)), rate=say_rate(language, units.format_rate(peak_rate(s))), stress=t["with_stress"] if s.stress else ""),
        )))

    parts.append(Part(t["system"], tuple(_system(t, language, a) for a in s.assert_.system)))
    if s.assert_.marsad:
        parts.append(Part(t["marsad"], tuple(_marsad(t, language, a) for a in s.assert_.marsad)))

    if s.teardown:
        parts.append(Part(t["after"], tuple(
            t["step"].format(call=step.call) + _details(t, language, step.params, step.query, {}, step.body) for step in s.teardown)))

    limits = [t["max_arrivals"].format(rate=say_rate(language, s.limits.max_arrivals)), t["max_duration"].format(duration=say_duration(language, s.limits.max_duration))]
    if s.limits.max_requests is not None:
        limits.append(t["max_requests"].format(n=s.limits.max_requests))
    if s.limits.max_in_flight is not None:
        limits.append(t["max_in_flight"].format(n=s.limits.max_in_flight))
    limits.append(t["ceiling"])
    parts.append(Part(t["limits"], tuple(limits)))

    title = t["title"].format(target=s.target, environment=t["environment"][s.environment], scenario=s.scenario)
    return Summary(language, title, s.description, tuple(parts))
