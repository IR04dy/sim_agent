"""S1 gate: the scenario protocol (SIM-SC01, SIM-FR01 to FR05).

Every invalid fixture is refused with the expected rule at the expected place. Every valid fixture is
accepted, keeps its digest across runs and a YAML round trip, and has a summary in English and
Arabic that leaves out nothing the document says.
"""

import copy
import json
from pathlib import Path

import pytest
import yaml

from sim_agent.protocol import canonical, canonical_json, digest, summarize, to_yaml, units, validate_data, validate_text
from sim_agent.protocol.render import say_duration, say_rate, say_time

FIXTURES = Path(__file__).parent / "fixtures"
VALID = sorted((FIXTURES / "valid").glob("*.*"))
CASES = yaml.safe_load((FIXTURES / "invalid_cases.yaml").read_text(encoding="utf-8"))


def load(name: str):
    path = next(p for p in VALID if p.stem == name and p.suffix == ".yaml")
    result = validate_text(path.read_text(encoding="utf-8"))
    assert result.ok, [str(i) for i in result.issues]
    return result.scenario


# ── Valid documents ──────────────────────────────────────────────────
def test_there_are_at_least_ten_valid_fixtures():
    assert len(VALID) >= 10


@pytest.mark.parametrize("path", VALID, ids=lambda p: p.name)
def test_valid_fixture_is_accepted(path):
    result = validate_text(path.read_text(encoding="utf-8"))
    assert result.ok, [str(i) for i in result.issues]


@pytest.mark.parametrize("path", VALID, ids=lambda p: p.name)
def test_digest_is_stable_and_survives_a_yaml_round_trip(path):
    text = path.read_text(encoding="utf-8")
    first, second = validate_text(text).scenario, validate_text(text).scenario
    assert digest(first) == digest(second) and len(digest(first)) == 64
    again = validate_text(to_yaml(first), "yaml")
    assert again.ok, [str(i) for i in again.issues]
    assert canonical_json(again.scenario) == canonical_json(first)
    assert digest(again.scenario) == digest(first)
    # And through JSON, the form the model writes.
    as_json = validate_text(json.dumps(canonical(first)), "json")
    assert as_json.ok and digest(as_json.scenario) == digest(first)


def test_the_same_scenario_in_other_spellings_has_the_same_digest():
    assert digest(load("shop-order-surge")) == digest(load("shop-order-surge-shorthand"))
    as_json = validate_text((FIXTURES / "valid" / "shop-browse-steady.json").read_text(encoding="utf-8"))
    assert as_json.ok and digest(as_json.scenario) == digest(load("shop-browse-steady"))


def test_a_different_scenario_has_a_different_digest():
    data = yaml.safe_load((FIXTURES / "valid" / "shop-order-surge.yaml").read_text(encoding="utf-8"))
    base = digest(validate_data(data).scenario)
    data["limits"]["max_arrivals"] = "151/s"
    assert digest(validate_data(data).scenario) != base


def test_author_written_in_the_document_is_dropped_with_a_notice():
    text = (FIXTURES / "valid" / "shop-order-surge-shorthand.yaml").read_text(encoding="utf-8")
    result = validate_text(text)
    assert result.ok and [n.rule for n in result.notices] == ["ignored_key"] and result.notices[0].path == "author"
    assert "author" not in canonical(result.scenario)


# ── Invalid documents ────────────────────────────────────────────────
def build(case: dict) -> str:
    if "text" in case:
        return case["text"]
    data = yaml.safe_load((FIXTURES / "valid" / (case.get("base", "shop-order-surge") + ".yaml")).read_text(encoding="utf-8"))
    data = copy.deepcopy(data)
    for change in case.get("change", []):
        node = data
        for key in change["at"][:-1]:
            node = node[key]
        node[change["at"][-1]] = change["to"]
    # Later paths first, so removing one list item does not move the next.
    for path in sorted(case.get("remove", []), key=str, reverse=True):
        node = data
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return json.dumps(data)


def test_there_are_at_least_thirty_invalid_cases_and_each_has_its_own_name():
    names = [c["name"] for c in CASES]
    assert len(names) >= 30 and len(set(names)) == len(names)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["name"])
def test_invalid_case_is_refused_with_its_rule(case):
    result = validate_text(build(case))
    assert not result.ok and result.scenario is None
    found = [(i.rule, i.path) for i in result.issues]
    assert (case["expect"]["rule"], case["expect"]["path"]) in found, found
    assert all(i.message.strip() for i in result.issues)


def test_every_violation_is_reported_not_only_the_first():
    data = yaml.safe_load((FIXTURES / "valid" / "shop-order-surge.yaml").read_text(encoding="utf-8"))
    data["environment"] = "production"
    data["load"]["phases"][0]["arrivals"] = 5
    data["limits"]["extra"] = 1
    rules = {i.rule for i in validate_data(data).issues}
    assert {"closed_list", "rate.format", "unknown_key"} <= rules


def test_an_unknown_key_is_answered_with_the_known_ones():
    data = yaml.safe_load((FIXTURES / "valid" / "shop-order-surge.yaml").read_text(encoding="utf-8"))
    data["limits"]["max_rate"] = "5/s"
    issue = validate_data(data).issues[0]
    assert issue.rule == "unknown_key" and "max_arrivals" in issue.message and "max_duration" in issue.message


@pytest.mark.parametrize("value", [True, "1", 1.0, None])
def test_protocol_must_be_the_number_one(value):
    data = yaml.safe_load((FIXTURES / "valid" / "shop-browse-steady.yaml").read_text(encoding="utf-8"))
    data["protocol"] = value
    assert not validate_data(data).ok


def test_a_document_over_64_kb_is_refused():
    result = validate_text("protocol: 1\ndescription: " + "x" * 70_000)
    assert [i.rule for i in result.issues] == ["document.size"]


@pytest.mark.parametrize("text, rule", [
    ("[" * 5000 + "]" * 5000, "document.depth"),
    ("a: " + "{a: " * 3000 + "1" + "}" * 3000, "document.depth"),
    ('{"a":' * 5000 + "1" + "}" * 5000, "document.depth"),
    ("protocol: 1" + "0" * 5000, "document.type"),
    ('{"protocol": 1' + "0" * 5000 + "}", "document.type"),
    ('description: "\\ud800"', "document.type"),
    ('{"description": "\\ud800"}', "document.type"),
    ("protocol: 1\x00", "document.syntax"),
    ('protocol: !!python/object/apply:os.system ["echo"]', "document.syntax"),
])
def test_a_hostile_document_is_refused_and_never_an_error(text, rule):
    assert [i.rule for i in validate_text(text).issues] == [rule]


def test_a_date_stays_text():
    data = validate_text("protocol: 1\ndescription: 2026-12-16\n")
    assert "document.type" not in [i.rule for i in data.issues]


# ── Units ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("function, written, normal", [
    (units.rate, "5/s", "5/s"), (units.rate, "5.0/s", "5/s"), (units.rate, "0.50 / s", "0.5/s"),
    (units.duration, "120s", "2m"), (units.duration, "90s", "90s"), (units.duration, "60m", "1h"), (units.duration, "2 m", "2m"),
    (units.time, "1.5s", "1500ms"), (units.time, "800ms", "800ms"),
    (units.percent, "1.0%", "1%"), (units.percent, "99.5%", "99.5%"), (units.percent, "0%", "0%"),
    (units.size, "1024KB", "1MB"), (units.size, "512KB", "512KB"), (units.size, "100B", "100B"),
])
def test_a_unit_value_has_one_normal_spelling(function, written, normal):
    assert function(written) == normal


# ── Summary ──────────────────────────────────────────────────────────
def facts(language: str, c: dict) -> list[str]:
    """Every rate, duration, value, name and call in a canonical document, as the summary must show it."""
    out = [c["target"], c["scenario"], c["description"]]
    for phase in c["load"]["phases"]:
        out.append(phase["name"])
        out += [say_rate(language, phase[k]) for k in ("arrivals", "from", "to") if k in phase]
        out += [say_duration(language, phase[k]) for k in ("duration", "over") if k in phase]
    for request in c["requests"]:
        out.append(request["call"])
        out += [request["name"]] if "name" in request else []
        out += list(request.get("params", {})) + list(request.get("query", {})) + list(request.get("headers", {}).values())
    for check in c.get("precondition", []):
        out += [check["call"]] + [str(code) for code in check["expect"]]
    for step in c.get("teardown", []):
        out.append(step["call"])
    for name, values in c.get("data", {}).items():
        out += [name] + [json.dumps(v, ensure_ascii=False) for v in values[:10]]
    if "stress" in c:
        stress = c["stress"]
        out += [stress["call"], say_rate(language, stress["rate"])]
        out += [stress["size"]] if "size" in stress else [say_duration(language, stress["hold"])]
        out += [stress["during"]] if "during" in stress else []
    if "inputs" in c:
        out += c["inputs"]["mutate"] + [c["inputs"].get("share", "10%")]
    if "search" in c:
        out += [say_rate(language, c["search"]["to"]), say_rate(language, c["search"]["step"]), say_duration(language, c["search"]["rest"])]
    for a in c["assert"]["system"]:
        value = a["value"]
        out.append(say_time(language, value) if a["metric"].startswith("p") else str(value))
        out += [say_rate(language, a["up_to"])] if "up_to" in a else []
        out += [a[k] for k in ("during", "request") if k in a]
    for a in c["assert"].get("marsad", []):
        out += [a["service"]] if "service" in a else []
        out += [say_duration(language, a["within"])] if "within" in a else []
        out += [str(a[k]) for k in ("reaches", "stays_below") if k in a and a["observe"] == "band"]
    limits = c["limits"]
    out += [say_rate(language, limits["max_arrivals"]), say_duration(language, limits["max_duration"])]
    out += [str(limits[k]) for k in ("max_requests", "max_in_flight") if k in limits]
    out += [str(c["seed"])] if "seed" in c else []
    out += [c["credential"]] if "credential" in c else []
    return out


@pytest.mark.parametrize("language", ["en", "ar"])
@pytest.mark.parametrize("path", [p for p in VALID if p.suffix == ".yaml"], ids=lambda p: p.name)
def test_the_summary_leaves_out_nothing(path, language):
    scenario = validate_text(path.read_text(encoding="utf-8")).scenario
    text = summarize(scenario, language).text
    missing = [fact for fact in facts(language, canonical(scenario)) if fact not in text]
    assert not missing, missing
    # One line for each assertion, never fewer.
    parts = {part.title: part.lines for part in summarize(scenario, language).parts}
    system_title, marsad_title = ("Expected of the system", "Expected of Marsad") if language == "en" else ("المتوقع من النظام", "المتوقع من مرصد")
    assert len(parts[system_title]) == len(scenario.assert_.system)
    assert len(parts.get(marsad_title, ())) == len(scenario.assert_.marsad)


@pytest.mark.parametrize("name, language", [("appendix-a", "en"), ("appendix-a", "ar"), ("shop-full", "en"), ("shop-full", "ar")])
def test_the_summary_matches_the_reviewed_text(name, language):
    golden = FIXTURES / "golden" / f"{name}.{language}.txt"
    assert summarize(load(name), language).text == golden.read_text(encoding="utf-8")


def test_the_summary_does_not_depend_on_how_the_document_was_spelled():
    for language in ("en", "ar"):
        assert summarize(load("shop-order-surge"), language).text == summarize(load("shop-order-surge-shorthand"), language).text


@pytest.mark.parametrize("duration, words", [
    ("1s", "ثانية واحدة"), ("2s", "ثانيتين"), ("5s", "5 ثوانٍ"), ("45s", "45 ثانية"),
    ("1m", "دقيقة واحدة"), ("2m", "دقيقتين"), ("10m", "10 دقائق"), ("15m", "15 دقيقة"), ("1h", "ساعة واحدة"), ("3h", "3 ساعات"),
])
def test_arabic_durations_agree_with_their_number(duration, words):
    assert say_duration("ar", duration) == words
