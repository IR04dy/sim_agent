"""The test library: every ready test makes a scenario that can be planned, and the model can only choose among them."""

import json
import time

import pytest

from sim_agent.authoring import library, suggest
from sim_agent.authoring.gateway import Unavailable
from sim_agent.control.service import Actor, Refused, Service
from sim_agent.engine.planner import plan
from sim_agent.guardrails.registry import from_data
from sim_agent.store.db import Store
from test_authoring import GOVERNOR, Script
from test_engine import EXECUTOR, ROOT, needs_artillery
from test_guardrails import OPERATOR, admin

pytestmark = needs_artillery
ALL = ["overload", "stress", "mutation"]


@pytest.fixture
def shop(tmp_path):
    s = Service(Store(tmp_path / "sim.db"), EXECUTOR, tmp_path, examined=True)
    s.provide_practice(ROOT, 5460)
    yield s
    s.store.close()


def unlock(s):
    data = {k: v for k, v in s.targets(OPERATOR)[0].items() if k not in ("revision", "credentials")}
    s.save_target(admin(), {**data, "unlocks": ALL}, 1)


def make(s, test, values=None, **more):
    source = more.pop("source", s.library(OPERATOR, "standin")["sources"][0]["id"])
    return s.from_library(OPERATOR, "standin", test, values or {}, source, more.get("weights", {}), more.get("name", ""), more.get("lang", "en"))


@pytest.mark.parametrize("kind", library.KINDS, ids=lambda k: k.id)
def test_every_test_can_be_planned_with_its_usual_values(shop, kind):
    unlock(shop)
    d = make(shop, kind.id)["digest"]
    p = shop.plan(OPERATOR, d)
    assert p["expected_requests"] > 0 and set(p["categories"]) <= {kind.needs}
    assert [s["author_kind"] for s in shop.scenarios(OPERATOR) if s["digest"] == d] == ["library"]
    for lang in ("ar", "en"):
        assert p["summary"][lang]


@pytest.mark.parametrize("kind", library.KINDS, ids=lambda k: k.id)
@pytest.mark.parametrize("end", ["low", "high"])
def test_the_ends_of_every_range_are_planned_or_refused_in_words(shop, kind, end):
    unlock(shop)
    fields = next(t for t in shop.library(OPERATOR, "standin")["tests"] if t["id"] == kind.id)["fields"]
    try:
        shop.plan(OPERATOR, make(shop, kind.id, {f["key"]: f[end] for f in fields})["digest"])
    except Refused as e:
        assert e.status == 422 and e.issues and e.to_dict()["message_ar"] and all(i["message_ar"] for i in e.to_dict()["issues"])


def test_a_small_target_gets_values_that_fit_it(shop):
    data = {**{k: v for k, v in shop.targets(OPERATOR)[0].items() if k not in ("revision", "credentials")}, "id": "small", "ordinary_arrivals": 3, "unlocks": ALL,
            "ceiling": {"max_arrivals": 30, "max_duration": 900, "max_requests": 50000, "max_in_flight": 500}}
    target = from_data(data, 1)
    part = library.borrowed(json.loads(shop.store.scenario(shop.library(OPERATOR, "standin")["sources"][0]["id"])["canonical"]))
    for kind in library.KINDS:
        made, issues = library.write(kind, target, part, {}, {}, "", "ar")
        assert made, (kind.id, [str(i) for i in issues])
        planned, issues = plan(made, target, EXECUTOR)
        assert planned, (kind.id, [str(i) for i in issues])


def test_a_form_is_customized_and_never_corrected_in_silence(shop):
    row = shop.store.scenario(make(shop, "stress-surge", {"peak": 133, "seconds": 61}, weights={"product": 0, "order": 9}, name="my-surge")["digest"])
    d = json.loads(row["canonical"])
    assert d["scenario"] == "my-surge" and d["load"]["phases"][1] == {"name": "surge", "arrivals": "133/s", "duration": "61s"}
    assert {r["name"]: r["weight"] for r in d["requests"]} == {"list": 5, "order": 9} and d["limits"]["max_arrivals"] == "133/s"
    for values, more, rule in [({"peak": 151}, {}, "library.range"), ({"peak": 1.5}, {}, "library.range"), ({"peak": True}, {}, "library.range"), ({"peak": "9"}, {}, "library.range"), ({"x": 1}, {}, "library.unknown"),
                               ({}, {"weights": {"list": 0, "product": 0, "order": 0}}, "library.nothing"), ({}, {"weights": {"other": 1}}, "library.weights"), ({}, {"name": "No Slug"}, "name.format")]:
        with pytest.raises(Refused) as e:
            make(shop, "stress-surge", values, **more)
        assert rule in {i.rule for i in e.value.issues}


def test_what_the_target_does_not_unlock_is_told_before_and_refused(shop):
    by = {t["id"]: t["missing"] for t in shop.library(OPERATOR, "standin")["tests"]}
    assert by["security-wrong-inputs"] == "", "the practice shop takes wrong inputs"
    now = shop.store.target("standin")
    shop.save_target(admin(), {**now["data"], "unlocks": ["overload", "stress"]}, now["revision"])
    by = {t["id"]: t["missing"] for t in shop.library(OPERATOR, "standin")["tests"]}
    assert by["security-wrong-inputs"] == "locked.mutation" and by["stress-surge"] == by["security-slow"] == ""
    with pytest.raises(Refused) as e:
        make(shop, "security-wrong-inputs")
    assert e.value.to_dict()["issues"][0]["rule"] == "locked.mutation" and e.value.to_dict()["issues"][0]["message_ar"]
    with pytest.raises(Refused) as e:
        make(shop, "security-slow", source="")      # the plain reads send nothing
    assert e.value.issues[0].rule == "library.no_write"


def test_the_requests_come_from_people_and_not_from_the_model(shop):
    names = [s["name"] for s in shop.library(OPERATOR, "standin")["sources"]]
    assert names == ["practice-first-run", "practice-surge", ""]
    make(shop, "smoke-quick")
    assert [s["name"] for s in shop.library(OPERATOR, "standin")["sources"]] == names
    with pytest.raises(Refused):
        shop.library(GOVERNOR, "standin")


def test_an_edited_library_test_is_a_persons(shop):
    d = make(shop, "smoke-quick")["digest"]
    text = shop.scenario(OPERATOR, d)["yaml"].replace("30s", "31s")
    e = shop.submit(OPERATOR, text, d)["digest"]
    assert shop.store.scenario(e)["author_kind"] == "person"


# ── The model chooses ────────────────────────────────────────────────
def pick(test, why="because", **values):
    return {"test": test, "values": values, "why": why}


def test_good_choices_are_kept_and_others_are_counted(shop):
    shop.gateway = Script({"tests": [pick("smoke-quick"), pick("stress-surge", "The\u0007 orders\n call", peak=140), pick("stress-surge"), pick("no-such-test"), pick("load-climb", rate=9999)]},
                          {"tests": [pick("quality-everyday")]})
    got = shop.suggest(OPERATOR, "standin", "", "ar")
    assert [t["test"] for t in got["tests"]] == ["smoke-quick", "stress-surge", "load-climb"] and [t["usual"] for t in got["tests"]] == [False, False, True] and got["tests"][1]["values"]["peak"] == 140 and got["tests"][1]["why"] == "The orders call"
    assert got["dropped"] == 3, "the second of a kind, the unknown one, and the values that did not fit"
    first = shop.gateway.asked[0]
    assert "security-wrong-inputs" in first["brief"] and "/api/orders" in first["brief"] and "5460" not in first["brief"] and "Arabic" in first["brief"]
    assert len(first["brief"]) < 15_000
    for t in got["tests"]:
        shop.plan(OPERATOR, make(shop, t["test"], t["values"])["digest"])


def test_a_choice_the_planner_would_refuse_is_never_suggested(shop):
    shop.gateway = Script({"tests": [pick("security-slow", bad=4, hold=20), pick("stress-surge", peak=150, seconds=810), pick("smoke-quick"), pick("load-climb"), pick("stress-limit")]})
    got = shop.suggest(OPERATOR, "standin", "", "en")
    assert [t["test"] for t in got["tests"]] == ["security-slow", "stress-surge", "smoke-quick", "load-climb", "stress-limit"] and got["dropped"] == 2
    assert [t["usual"] for t in got["tests"]] == [True, True, False, False, False]
    for t in got["tests"]:
        shop.plan(OPERATOR, make(shop, t["test"], t["values"])["digest"])


def test_recovery_is_judged_apart_from_the_overload(shop):
    for test in ("failure-recover", "failure-again"):
        d = json.loads(shop.store.scenario(make(shop, test)["digest"])["canonical"])
        names = [p["name"] for p in d["load"]["phases"]]
        assert names[-2] == "settle" and d["assert"]["system"][0]["during"] == names[-1]


def test_a_model_that_refuses_talks_nonsense_or_is_off_starts_nothing(shop):
    before = len(shop.scenarios(OPERATOR))
    shop.gateway = Script({"cannot": "No."})
    assert shop.suggest(OPERATOR, "standin", "words", "en")["declined"] == "No."
    shop.gateway = Script("invalid_truncated", {"scenario": "x", "tests": 4})
    assert shop.suggest(OPERATOR, "standin", "", "en")["tests"] == []
    shop.gateway = Script(Unavailable("provider_unavailable"))
    with pytest.raises(Refused) as e:
        shop.suggest(OPERATOR, "standin", "", "en")
    assert e.value.status == 503
    shop.gateway = Script()
    shop.pause(GOVERNOR, True)
    with pytest.raises(Refused) as e:
        shop.suggest(OPERATOR, "standin", "", "en")
    assert e.value.code == "authoring.paused" and not shop.gateway.asked
    assert len(shop.scenarios(OPERATOR)) == before and not shop.runs(OPERATOR)


def test_suggestions_are_asked_for_as_a_job(shop):
    shop.gateway = Script({"tests": [pick("smoke-quick"), pick("load-climb"), pick("stress-limit")]})
    job = shop.begin_suggestions(OPERATOR, "standin", "", "en")["job"]
    for _ in range(50):
        if (r := shop.draft_result(OPERATOR, job))["made"]:
            break
        time.sleep(0.05)
    assert len(r["made"]["tests"]) == 3
