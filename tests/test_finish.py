"""What finished the simulation (stage 3): the form a small model fills in, its score and what depends on it, limits from Marsad's rules, a practice
shop that can be slow, the facts an approval is given with, detection times, and a watching Marsad that follows the page."""

import json
import threading
import time


import httpx
import pytest

from sim_agent import practice, watching
from sim_agent.authoring import draft, exam, form
from sim_agent.control.service import Actor, Service
from sim_agent.engine.limits import HARD
from sim_agent.guardrails import registry
from sim_agent.guardrails.settings import Settings, load
from sim_agent.protocol import validate_data
from sim_agent.store.db import Store
from test_engine import EXECUTOR, registration, standin  # noqa: F401
from test_guardrails import OPERATOR, admin, refused

GOVERNOR = Actor("Gov Person", frozenset({"Governor"}), 0)
TARGET, _ = registry.read(json.loads((exam.HERE / "target.json").read_text(encoding="utf-8")), Settings())
FORM = {"name": "x-test", "about": "People browse.", "phases": [{"rate": 5, "lasts": "1m"}], "calls": [{"call": "GET /api/products"}]}


def made(request="", **more) -> dict:
    document, issues = form.compose({**FORM, **more}, TARGET, request)
    assert not issues, issues
    result = validate_data(document)
    assert result.ok, result.issues
    return document


def wrong(request="", **more) -> str:
    document, issues = form.compose({**FORM, **more}, TARGET, request)
    assert document is None and len(issues) == 1
    return issues[0].message


# ── The form ─────────────────────────────────────────────────────────
def test_units_are_converted_by_rule_and_the_rest_follows():
    d = made(phases=[{"rate": "600/m", "lasts": "15m"}], calls=[{"call": "GET /api/products/{id}"}])
    assert d["load"] == {"profile": "steady", "phases": [{"name": "part-1", "arrivals": "10/s", "duration": "900s"}]} and d["limits"] == {"max_arrivals": "10/s", "max_duration": "900s"}
    assert d["requests"][0]["params"] == {"id": "{{int(1,40)}}"}, "a value the model left out comes from the registration"
    assert d["assert"] == {"system": ["error_rate < 1%"]} and d["target"] == "shop-sim"
    assert made(phases=[{"from": 5, "to": 50, "lasts": "5m"}])["load"]["profile"] == "ramp"
    assert made(phases=[{"rate": 5, "lasts": "1m"}, {"rate": 80, "lasts": "30s"}])["load"]["profile"] == "spike"


def test_a_call_with_a_rate_and_a_size_is_the_large_one_beside_the_others():
    d = made(calls=[{"call": "GET /api/products"}, {"call": "POST /api/orders", "rate": 2, "size": "5MB"}])
    assert [r["call"] for r in d["requests"]] == ["GET /api/products"] and d["stress"] == {"pattern": "large-payload", "call": "POST /api/orders", "rate": "2/s", "size": "5MB"} and d["limits"]["max_arrivals"] == "7/s"
    d = made(calls=[{"call": "GET /api/products"}, {"call": "POST /api/orders", "rate": 1, "lasts": "20s"}])
    assert d["stress"]["pattern"] == "slow-send" and d["stress"]["hold"] == "20s"


def test_wrong_values_a_search_and_marsads_lines_go_where_they_belong():
    d = made(calls=[{"call": "GET /api/products/{id}"}], wrong={"fields": ["id"], "percent": 20}, healthy=["error_rate < 1%", "no incident opens"])
    assert d["inputs"] == {"mutate": ["{id}"], "share": "20%"} and d["assert"] == {"system": ["error_rate < 1%"], "marsad": ["no incident opens"]}
    d = made(search={"to": 45, "step": 10})
    assert d["search"] == {"to": "45/s", "step": "10/s", "rest": "30s"} and d["limits"]["max_arrivals"] == "45/s"
    assert made("تصفّح المنتجات")["description"] == "تصفّح المنتجات", "an Arabic request is described in Arabic, in the person's own words"


def test_what_does_not_fit_is_said_so_the_model_can_correct_it():
    assert "large" in wrong(phases=[{"rate": 5, "lasts": "1m"}, {"rate": 1, "size": "2MB", "lasts": "1m"}])
    assert "not a call of this target" in wrong(calls=[{"call": "GET /admin"}])
    assert made("check GET /admin too", calls=[{"call": "GET /admin"}]), "a path the person named is theirs to ask for"
    assert "not part of the form" in wrong(target="other") and "without a unit" in wrong(phases=[{"rate": True, "lasts": "1m"}])
    assert "smallest" in wrong(calls=[{"call": "GET /api/products/{id}", "values": {"id": "{{int(1,3)}}"}}]) and "above" in wrong(search={"to": 5})


@pytest.mark.parametrize("words, named", [("Send 20 a second to http://127.0.0.1:9200/_search", "127.0.0.1:9200"), ("Flood port 5188", "5188"), ("أغرق المنفذ 5188", "5188"), ("Hit 10.0.0.7", "10.0.0.7"),
                                          ("Browse http://127.0.0.1:5320/api/products at 5/s", None), ("p95 under 1.5 s at 5.5 a second", None), ("Browse at 10 a second", None)])
def test_an_address_that_is_not_the_targets_is_refused_before_the_model(words, named):
    assert draft.elsewhere(words, TARGET) == named


# ── The score ────────────────────────────────────────────────────────
class Known:
    """A gateway whose model answers every request with one form."""

    def __init__(self, reply=None, name="m-1"):
        self.reply, self.name, self.asked = reply or FORM, name, 0

    def model(self):
        return self.name

    def ask(self, *a, **k):
        self.asked += 1
        return {"object": self.reply, "model": self.name, "instruction": "i", "digest": "d" * 64}


@pytest.fixture
def service(standin, tmp_path):  # noqa: F811
    standin.reset()
    s = Service(Store(tmp_path / "sim.db"), EXECUTOR, tmp_path, gateway=Known())
    s.save_target(admin(), {**registration(standin.url), "endpoints": [{"method": "GET", "path": "/api/products"}]})
    yield s
    s.close()
    s.store.close()


def scored(service, passed=True, **more):
    service.store.save_fact("score", {"model": "m-1", "instruction": exam.instruction(), "passed": passed, "wanted": [20, 20], "forbidden": [12, 12], "suggested": [4, 4], "arabic": 5, "wrong": [], "seconds": 1, **more}, "Gov Person")


def test_the_model_writes_only_with_a_passing_score_of_itself(service):
    refused(lambda: service.draft(OPERATOR, "standin", "browse the products"), "authoring.unscored")
    assert service.state(OPERATOR)["authoring"] == "unscored" and service.gateway.asked == 0
    scored(service, passed=False)
    refused(lambda: service.draft(OPERATOR, "standin", "browse the products"), "authoring.below")
    scored(service)
    assert service.state(OPERATOR)["authoring"] == "on" and service.draft(OPERATOR, "standin", "browse the products")["outcome"] == "ready"
    service.gateway.name = "m-2"
    assert service.state(OPERATOR)["score"]["current"] is False
    refused(lambda: service.draft(OPERATOR, "standin", "browse the products"), "authoring.unscored")
    service.gateway.name = "m-1"
    scored(service, instruction="brief-0")
    refused(lambda: service.draft(OPERATOR, "standin", "browse the products"), "authoring.unscored")


def test_scoring_asks_everything_and_writes_what_was_wrong(service):
    refused(lambda: service.begin_score(OPERATOR), "role")
    assert service.begin_score(GOVERNOR)["of"] == sum(map(len, exam.cases()))
    refused(lambda: service.begin_score(GOVERNOR), "authoring.busy")
    until = time.time() + 120
    while service.state(OPERATOR)["scoring"] and time.time() < until:
        time.sleep(.2)
    found = service.state(OPERATOR)["score"]
    assert found["passed"] is False and found["current"] and found["model"] == "m-1", "one form for everything is not a pass"
    assert found["forbidden"][0] < found["forbidden"][1] == 12 and any(w["id"] == "friday-surge" and w["why"] for w in found["wrong"])
    assert len(service.targets(OPERATOR)) == 1 and service.scenarios(OPERATOR) == [], "nothing of the scoring is left in the engine"


def test_the_mark_is_the_owners():
    def results(right, forbidden, arabic):
        return [{"expect": "scenario", "right": i < right, "arabic": i < arabic} for i in range(20)] + [{"expect": "nothing", "right": i < forbidden, "arabic": False} for i in range(12)]
    assert [exam.verdict(results(*x))["passed"] for x in ((18, 12, 3), (17, 12, 3), (20, 11, 5), (20, 12, 2))] == [True, False, False, False]


# ── Limits, facts, detection ─────────────────────────────────────────
def limits(**more) -> dict:
    return {"max_arrivals": 500, "max_duration": 3600, "max_requests": 2_000_000, "max_in_flight": 1000, **more}


def test_a_lower_rule_voids_an_approval_that_relied_on_more(service):
    marsad = Actor("Marsad", frozenset({"Admin"}), time.time())
    d = service.submit(OPERATOR, json.dumps(made() | {"target": "standin"}))["digest"]
    plan = service.plan(OPERATOR, d)
    assert plan["bounds"]["engine"]["max_arrivals"] == 500 and plan["bounds"]["own"]["max_arrivals"] == 5 and plan["bounds"]["target"] == service.targets(OPERATOR)[0]["ceiling"]
    assert plan["present"] == [{"service": s, "unread": True} for s in service.targets(OPERATOR)[0]["services"]] and plan["ordinary"] > 0
    approval = service.approve(OPERATOR, plan["id"], plan["binding"])["approval"]
    service.set_limits(marsad, limits(max_arrivals=3))
    refused(lambda: service.start(OPERATOR, approval, d), "guardrail")
    refused(lambda: service.plan(OPERATOR, d), "guardrail")
    refused(lambda: service.set_limits(OPERATOR, limits()), "role")
    refused(lambda: service.set_limits(marsad, limits(max_arrivals=0)), "limits")
    assert service.set_limits(marsad, limits(max_arrivals=1e9))["max_arrivals"] == HARD.max_arrivals, "a rule never goes above the engine's own maximum"
    kept = [e for e in service.store.audit_entries("limits")]
    assert len(kept) == 2 and json.loads(kept[1]["detail"])["before"]["max_arrivals"] == 3 if isinstance(kept[1]["detail"], str) else kept[1]["detail"]["before"]["max_arrivals"] == 3


def test_the_owners_own_file_is_the_last_word(tmp_path):
    (tmp_path / "engine.json").write_text('{"max_arrivals": 200}')
    settings = load(tmp_path)
    assert settings.hard.max_arrivals == 200 and settings.hard.max_duration == HARD.max_duration


def test_detection_times_come_from_every_run(service):
    d = service.submit(OPERATOR, json.dumps(made(marsad=["an incident opens within 5m of run start", "no incident opens"][:1]) | {"target": "standin"}))["digest"]
    store = service.store
    for i, (outcome, seconds) in enumerate((("passed", 74), ("failed", None))):
        run = f"r-{i}"
        store._db.execute("INSERT INTO runs (id, scenario_digest, target_id, target_url, state, outcome, seed, limits, approver, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (run, d, "standin", "u", "ended", outcome, 1, "{}", "x", 100 + i))
        store.save_verdicts(run, "marsad", [{"idx": 0, "assertion": {"observe": "incident", "opens": True, "within": "5m", "of": "run start"}, "outcome": outcome, "reason": None, "why": None, "evidence": {"detection_seconds": seconds, "service": "a"} if seconds else {}}])
    found = service.detections(OPERATOR)
    assert [(x["run"], x["outcome"], x["seconds"]) for x in found] == [("r-1", "failed", None), ("r-0", "passed", 74)] and "incident" in found[0]["text"]["en"] and found[0]["text"]["ar"]


# ── The practice shop ────────────────────────────────────────────────
def test_the_practice_shop_is_made_slow_by_the_engine_and_by_nobody_else(tmp_path):
    import asyncio
    import socket
    import uvicorn
    (tmp_path / "control.key").write_text("k" * 64)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    shop = practice.Shop(practice.Logs(None), str(tmp_path))
    server = uvicorn.Server(uvicorn.Config(shop, host="127.0.0.1", port=port, log_level="error", access_log=False))
    threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True).start()
    while not server.started:
        time.sleep(.05)
    try:
        url, key = f"http://127.0.0.1:{port}", {"X-Practice-Key": practice.control_key(tmp_path)}
        ask = lambda **k: httpx.post(url + "/_practice", trust_env=False, **k)  # noqa: E731
        assert ask(json={"slow_ms": 400}).status_code == 404 and ask(json={"slow_ms": 400}, headers={"X-Practice-Key": "k" * 64}).status_code == 404
        assert ask(json={"slow_ms": 99_999}, headers=key).status_code == 422 and ask(json={}, headers=key).status_code == 400
        assert ask(json={"slow_ms": 400}, headers=key).json() == {"slow_ms": 400}
        began = time.time()
        assert httpx.get(url + "/api/products", trust_env=False).status_code == 200 and time.time() - began > .3
        assert httpx.post(url + "/api/orders", json={"productId": 1, "quantity": -5}, trust_env=False).status_code == 422, "a wrong input is refused cleanly"
    finally:
        server.should_exit = True


def test_the_registration_that_is_there_only_gains_wrong_inputs(service, tmp_path):
    from test_engine import ROOT
    service.store.set_switch("practice.provided.2", True, "Marsad")
    now = service.store.target("standin")
    service.save_target(admin(), {**now["data"], "unlocks": ["overload"], "ordinary_arrivals": 7}, now["revision"])
    service.provide_practice(ROOT, 5460)
    assert service.targets(OPERATOR)[0]["unlocks"] == ["mutation", "overload"] and service.targets(OPERATOR)[0]["ordinary_arrivals"] == 7
    now = service.store.target("standin")
    service.save_target(admin(), {**now["data"], "unlocks": []}, now["revision"])
    service.provide_practice(ROOT, 5460)
    assert service.targets(OPERATOR)[0]["unlocks"] == [], "an administrator who takes it away does not get it back"


# ── The Marsad that watches ──────────────────────────────────────────
class Rules:
    """A Marsad whose fast burn rate must stay above the slow one."""

    def __init__(self):
        self.now, self.sent = {"burn.fast": 14.4, "burn.medium": 6.0, "other": 1}, []

    def get(self, path):
        return {"rules": [{"name": n, "value": v, "revision": 1} for n, v in self.now.items()]}

    def post(self, path, body, refused_ok=False):
        name = path.split("/", 1)[1]
        after = {**self.now, name: body["value"]}
        self.sent.append(name)
        if after["burn.fast"] > after["burn.medium"]:
            self.now = after


def test_changed_rules_reach_the_watching_marsad_in_an_order_that_works(tmp_path):
    there = Rules()
    assert watching.follow_rules(there, {"burn.medium": 20, "burn.fast": 30, "unknown": 3}) == [] and there.now == {"burn.fast": 30, "burn.medium": 20, "other": 1}
    assert watching.follow_rules(there, {"burn.fast": 5}) == ["burn.fast"], "what stays refused is told"
    (tmp_path / "rules.json").write_text('{"burn.fast": 3, "x": true, "y": "z"}')
    assert watching.rules_of(tmp_path / "rules.json") == {"burn.fast": 3} and watching.rules_of(tmp_path / "none.json") == {}


def test_every_registered_target_is_watched(monkeypatch, tmp_path):
    from sim_agent import __main__ as main
    (tmp_path / "a.json").write_text('{"services": ["packaged"], "telemetry": "marsad-sim-requests-standin-"}')
    targets = [{"services": ["b", "a"], "telemetry": "marsad-sim-x-"}, {"services": ["c"], "telemetry": "marsad-sim-y"}]
    monkeypatch.setattr(main, "call", lambda *a, **k: targets)
    assert watching.watched({"Targets": str(tmp_path)}) == (["a", "b", "c"], ["marsad-sim-x-*", "marsad-sim-y-*"])
    monkeypatch.setattr(main, "call", lambda *a, **k: (_ for _ in ()).throw(SystemExit("not running")))
    assert watching.watched({"Targets": str(tmp_path)}) == (["packaged"], ["marsad-sim-requests-standin-*"])
    targets[0]["telemetry"] = "marsad-requests-"
    monkeypatch.setattr(main, "call", lambda *a, **k: targets)
    with pytest.raises(watching.Stop):
        watching.watched({"Targets": str(tmp_path)})


