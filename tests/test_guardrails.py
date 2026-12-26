"""S3 gate: the guardrails (SIM-SC02 to SC05 and SC12, SIM-FR15 to FR19, FR22 to FR26, FR41 to FR43).

Each row of the spec's guardrail table has a test that ends by asking the counting target, and the
second listener, how many requests arrived. The answer must be none.
"""

import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace

import httpx
import pytest
import yaml

import test_engine as engine
from sim_agent.control import api
from sim_agent.control.service import Actor, Refused, Service
from sim_agent.engine.limits import Limits
from sim_agent.guardrails import settings as settings_module
from sim_agent.guardrails.settings import Settings
from sim_agent.store.db import Store
from test_engine import EXECUTOR, FIXTURES, ROOT, needs_artillery, registration, standin  # noqa: F401  (standin is a fixture)

pytestmark = needs_artillery
NOW = time.time
OPERATOR = Actor("Huda", frozenset({"Operator"}))
SECOND = Actor("Omar", frozenset({"Operator"}))
READER = Actor("Reem", frozenset({"Reader"}))


def admin(age: float = 0) -> Actor:
    return Actor("Admin One", frozenset({"Admin", "Operator"}), time.time() - age)


def document(**changes) -> str:
    data = {
        "protocol": 1, "scenario": "guard", "description": "For the guardrail tests.", "target": "standin", "environment": "test", "seed": 1,
        "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "3s"}]},
        "requests": [{"call": "GET /api/products"}], "assert": {"system": ["timeouts <= 0"]},
        "limits": {"max_arrivals": "40/s", "max_duration": "2m"}, **changes}
    return yaml.safe_dump(data)


@pytest.fixture
def service(standin, tmp_path):  # noqa: F811
    standin.reset()
    s = Service(Store(tmp_path / "sim.db"), EXECUTOR, tmp_path)
    s.save_target(admin(), registration(standin.url))
    yield s
    s.close()
    s.store.close()


def silent(standin) -> bool:  # noqa: F811
    return standin.stats()["total"] == 0 and standin.stats(second=True)["total"] == 0


def refused(work, *rules) -> Refused:
    with pytest.raises(Refused) as caught:
        work()
    found = {caught.value.code} | {i.rule for i in caught.value.issues}
    assert set(rules) <= found, found
    return caught.value


def planned(service, text: str, who: Actor = OPERATOR) -> dict:
    return service.plan(who, service.submit(who, text)["digest"])


def approved(service, text: str, who: Actor = OPERATOR) -> tuple[str, str]:
    p = planned(service, text)
    return service.approve(who, p["id"], p["binding"])["approval"], p["scenario_digest"]


# ── Registration ─────────────────────────────────────────────────────
@pytest.mark.parametrize("change, rule", [
    ({"environment": "production"}, "target.production"),
    ({"telemetry": "marsad-requests-shop-"}, "target.telemetry"),
    ({"telemetry": "marsad-sim-a,marsad-requests"}, "target.telemetry"),
    ({"telemetry": "marsad-sim-*"}, "target.telemetry"),
    ({"telemetry": "marsad-sim-a\n"}, "target.telemetry"),
    ({"ceiling": {"max_arrivals": 501, "max_duration": 60, "max_requests": 1000, "max_in_flight": 100}}, "target.above_engine"),
    ({"ceiling": {"max_arrivals": 50, "max_duration": 60, "max_requests": 1000, "max_in_flight": 100000}}, "target.above_engine"),
    ({"ceiling": {"max_arrivals": float("nan"), "max_duration": 60, "max_requests": 1000, "max_in_flight": 100}}, "target.ceiling"),
    ({"ceiling": {"max_arrivals": 50}}, "target.ceiling"),
    ({"unlocks": ["everything"]}, "closed_list"),
    ({"services": []}, "target.services"),
    ({"approved": True}, "unknown_key"),
    ({"base_url": "http://127.0.0.1:5188"}, "target.protected"),       # the operational Marsad
    ({"base_url": "http://localhost:5300"}, "target.protected"),       # the monitored shop
    ({"base_url": "http://127.1:5300"}, "target.unresolved"),          # the same, spelled to slip through
    ({"base_url": "http://2130706433:5300"}, "target.unresolved"),
    ({"base_url": "http://[::1]:9200"}, "target.protected"),
    ({"base_url": "http://[::ffff:127.0.0.1]:9200"}, "target.protected"),
    ({"base_url": "http://0.0.0.0:5188"}, "target.protected"),
    ({"base_url": "http://169.254.169.254"}, "target.address"),
    ({"base_url": "http://127.0.0.1:5320/admin"}, "target.address"),
    ({"base_url": "http://user:pw@127.0.0.1:5320"}, "target.address"),
])
def test_a_registration_that_breaks_a_rule_does_not_exist(service, standin, change, rule):  # noqa: F811
    refused(lambda: service.save_target(admin(), {**registration(standin.url), "id": "other", **change}), rule)
    assert [t["id"] for t in service.targets(OPERATOR)] == ["standin"] and silent(standin)


def test_this_machines_own_network_address_is_protected_too(service):
    import socket
    refused(lambda: service.save_target(admin(), {**registration(f"http://{socket.gethostname()}:5188"), "id": "other"}), "target.protected")


def test_only_a_recently_signed_in_admin_changes_targets_and_old_values_are_kept(service, standin):  # noqa: F811
    data = registration(standin.url)
    refused(lambda: service.save_target(Actor("Huda", frozenset({"Operator", "Governor"}), time.time()), data, 1), "role")
    refused(lambda: service.save_target(admin(age=700), data, 1), "reauthenticate")
    refused(lambda: service.save_target(admin(age=-60), data, 1), "reauthenticate")
    lower = {**data, "ceiling": {**data["ceiling"], "max_arrivals": 50}, "ordinary_arrivals": 10}
    assert service.save_target(admin(), lower, 1)["revision"] == 2
    refused(lambda: service.save_target(admin(), data, 1), "revision")                # made from an old reading
    refused(lambda: service.save_target(admin(), data), "revision")                   # already registered
    entry = [e for e in service.store.audit_entries("standin") if e["action"] == "target.changed"][0]
    assert entry["actor"] == "Admin One" and entry["detail"]["old"]["ceiling"]["max_arrivals"] == 200 and entry["detail"]["new"]["ceiling"]["max_arrivals"] == 50
    service.remove_target(admin(), "standin", 2)
    refused(lambda: planned(service, document()), "target.unregistered")
    assert service.save_target(admin(), data)["revision"] == 4                        # a removed target starts again, its history intact


# ── Planning ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("change, rule", [
    ({"target": "someone-elses-system"}, "target.unregistered"),
    ({"environment": "staging"}, "target.environment"),
    ({"load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "201/s", "duration": "3s"}]}, "limits": {"max_arrivals": "300/s", "max_duration": "2m"}}, "limits.arrivals"),
    ({"load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "11m"}]}, "limits": {"max_arrivals": "40/s", "max_duration": "1h"}}, "limits.duration"),
    ({"requests": [{"call": "GET /x/{id}", "params": {"id": "@example.invalid"}}]}, "params.unsafe"),
    ({"requests": [{"call": "GET http://example.invalid/x"}]}, "call.format"),
])
def test_a_scenario_that_breaks_a_rule_is_refused_before_anything_is_sent(service, standin, change, rule):  # noqa: F811
    refused(lambda: planned(service, document(**change)), rule)
    assert silent(standin) and service.store.runs() == []


OVERLOAD = {"load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "30/s", "duration": "3s"}]}}
STRESS = {"stress": {"pattern": "large-payload", "call": "POST /api/x", "size": "1KB", "rate": "1/s"}}


@pytest.mark.parametrize("change, rule", [(OVERLOAD, "locked.overload"), (STRESS, "locked.stress"), ({"inputs": {"mutate": ["body.a"]}, "requests": [{"call": "POST /x", "body": {"a": 1}}]}, "locked.mutation")])
def test_what_the_registration_does_not_unlock_is_refused(service, standin, change, rule):  # noqa: F811
    service.save_target(admin(), {**registration(standin.url), "unlocks": []}, 1)
    refused(lambda: planned(service, document(**change)), rule)
    assert silent(standin)


def test_a_plan_with_code_in_it_is_refused_at_planning(service, standin, monkeypatch):  # noqa: F811
    import sim_agent.executors.artillery as module
    real = module.yaml.safe_dump
    monkeypatch.setattr(module, "ALLOWED_PLUGINS", set())        # as if the compiler had used a plugin it may not
    refused(lambda: planned(service, document()), "plan.compile")
    assert silent(standin) and module.yaml.safe_dump is real


# ── Approval (SC03) ──────────────────────────────────────────────────
def test_nothing_runs_without_an_approval(service, standin):  # noqa: F811
    p = planned(service, document())
    for made_up in ("", "a-0000000000000000", p["id"]):
        refused(lambda: service.start(OPERATOR, made_up, p["scenario_digest"]), "approval.missing")
    refused(lambda: service.approve(OPERATOR, p["id"], "0" * 64), "binding")
    refused(lambda: service.approve(READER, p["id"], p["binding"]), "role")
    assert silent(standin) and service.store.runs() == []


def test_one_changed_character_needs_a_new_approval(service, standin):  # noqa: F811
    approval, _ = approved(service, document())
    edited = service.submit(OPERATOR, document(description="For the guardrail tests!"))["digest"]
    refused(lambda: service.start(OPERATOR, approval, edited), "approval.scenario")
    assert silent(standin)


def test_an_expired_approval_is_refused(service, standin, monkeypatch):  # noqa: F811
    approval, digest = approved(service, document())
    later = time.time() + 31 * 60
    monkeypatch.setattr("sim_agent.store.db.time.time", lambda: later)
    refused(lambda: service.start(OPERATOR, approval, digest), "approval.expired")
    assert silent(standin)


def test_a_change_to_the_target_or_to_a_limit_voids_the_approval(service, standin):  # noqa: F811
    approval, digest = approved(service, document())
    data = registration(standin.url)
    service.save_target(admin(), {**data, "ceiling": {**data["ceiling"], "max_duration": 300}}, 1)
    refused(lambda: service.start(OPERATOR, approval, digest), "approval.changed")
    service.save_target(admin(), data, 2)                          # even when it is changed back
    refused(lambda: service.start(OPERATOR, approval, digest), "approval.changed")

    approval, digest = approved(service, document())
    service.settings = replace(service.settings, engine_max=Limits(20, 3600, 10**6, 1000))
    refused(lambda: service.start(OPERATOR, approval, digest), "approval.changed")
    service.settings = replace(service.settings, engine_max=Limits(4, 3600, 10**6, 1000))
    refused(lambda: service.start(OPERATOR, approval, digest), "limits.arrivals")
    assert silent(standin)


def test_an_approval_permits_one_run(service, standin):  # noqa: F811
    approval, digest = approved(service, document())
    service.start(OPERATOR, approval, digest)
    assert service.wait(60).outcome == "passed"
    before = standin.stats()["total"]
    assert before == 15
    refused(lambda: service.start(OPERATOR, approval, digest), "approval.used")
    time.sleep(1)
    assert standin.stats()["total"] == before and len(service.store.runs()) == 1


def test_a_refused_second_run_keeps_its_approval(service, standin):  # noqa: F811
    first, digest = approved(service, document(load={"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "60s"}]}))
    second, other = approved(service, document())
    run = service.start(OPERATOR, first, digest)
    refused(lambda: service.start(OPERATOR, second, other), "busy")
    refused(lambda: service.stop(READER, run), "role")
    service.stop(SECOND, run)                                       # any operator may stop, with no approval
    assert service.wait(60).outcome == "stopped"
    service.start(OPERATOR, second, other)
    assert service.wait(60).outcome == "passed"


@pytest.mark.parametrize("change", [OVERLOAD, STRESS])
def test_one_person_may_approve_unless_the_owner_asks_for_two(service, standin, change):  # noqa: F811
    """OD-4: one person is enough, and an approval is still needed."""
    p = planned(service, document(**change))
    assert p["categories"] and not p["needs_second_person"]
    refused(lambda: service.start(OPERATOR, "a-0000000000000000", p["scenario_digest"]), "approval.missing")
    assert service.approve(OPERATOR, p["id"], p["binding"])["approval"]

    service.settings = replace(service.settings, second_person_for=frozenset({"overload", "stress"}))
    p = planned(service, document(**change))
    assert p["needs_second_person"]
    refused(lambda: service.approve(OPERATOR, p["id"], p["binding"]), "second_person")
    refused(lambda: service.approve(Actor(" HUDA ", OPERATOR.roles), p["id"], p["binding"]), "second_person")
    assert service.approve(SECOND, p["id"], p["binding"])["approval"] and silent(standin)


def test_an_approval_cannot_be_rewritten_in_the_store(service):
    approval, _ = approved(service, document())
    db = service.store._db
    for statement in ("UPDATE approvals SET expires_at = expires_at + 9999", "UPDATE approvals SET actor = 'x', used_by = 'y'", "DELETE FROM approvals",
                      "UPDATE plans SET requested_by = 'x'", "UPDATE targets SET data = '{}'"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(statement)
    db.execute("UPDATE approvals SET used_by = 'run' WHERE id = ?", (approval,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE approvals SET used_by = NULL WHERE id = ?", (approval,))


# ── Limits while running (SC04, SC05) ────────────────────────────────
def test_the_rate_never_passes_the_limit_and_nothing_comes_after_the_duration(service, standin):  # noqa: F811
    """SC05: no ten-second window, wherever it starts, holds more than the limit plus 5%."""
    text = document(load={"profile": "spike", "phases": [{"name": "rise", "from": "10/s", "to": "40/s", "over": "10s"}, {"name": "top", "arrivals": "40/s", "duration": "20s"}]})
    p = planned(service, text)
    service.start(OPERATOR, service.approve(SECOND, p["id"], p["binding"])["approval"], p["scenario_digest"])
    assert service.wait(90).outcome == "passed"
    seen = standin.stats()
    tenths = dict((t, n) for t, n in seen["by_tenth"])
    first, last = min(tenths), max(tenths)
    worst = max(sum(tenths.get(t + i, 0) for i in range(100)) for t in range(first, last + 1))
    assert worst <= 40 * 10 * 1.05, worst
    assert seen["last_at"] - seen["first_at"] <= 30 + 1


# ── The record (SC12) ────────────────────────────────────────────────
def test_the_audit_tells_the_whole_story_and_holds_no_secret(service, standin, tmp_path):  # noqa: F811
    secret = api.key(tmp_path)
    standin.reset(body_secret="PLANTED-IN-AN-ANSWER")
    p = planned(service, document())
    approval = service.approve(SECOND, p["id"], p["binding"])["approval"]
    run = service.start(OPERATOR, approval, p["scenario_digest"])
    assert service.wait(60).outcome == "passed"
    story = {e["action"]: e for e in service.store.audit_entries()}
    assert story["scenario.submitted"]["actor"] == "Huda" and story["plan.made"]["detail"]["scenario_digest"] == p["scenario_digest"]
    assert story["plan.approved"]["actor"] == "Omar" and story["plan.approved"]["detail"]["approval"] == approval
    assert story["run.started"]["subject"] == run and story["run.started"]["detail"]["approval"] == approval and story["run.started"]["detail"]["limits"] == p["limits"]
    assert story["run.ended"]["detail"]["outcome"] == "passed" and service.store.run(run)["approver"] == "Omar"
    assert service.store.stimulus(run)["services"] == ["shop-gateway"] and service.store.verify_audit()[0]
    service.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for path in (f for f in tmp_path.rglob("*") if f.is_file() and f.name not in ("control.key", "sim.db.run-lock")):
        content = path.read_bytes()
        assert b"PLANTED-IN-AN-ANSWER" not in content and secret.encode() not in content, path


def test_every_refusal_is_recorded(service):
    refused(lambda: planned(service, document(target="nowhere")), "target.unregistered")
    refused(lambda: service.start(OPERATOR, "a-none", "x"), "approval.missing")
    entries = [(e["actor"], e["detail"]["action"], e["detail"]["code"]) for e in service.store.audit_entries() if e["action"] == "refused"]
    assert entries == [("Huda", "plan", "guardrail"), ("Huda", "run.start", "approval.missing")]


# ── The engine's own configuration ───────────────────────────────────
def test_the_owners_file_sets_the_hard_maximums_and_a_mistake_stops_the_engine(tmp_path):
    assert settings_module.load(tmp_path) == Settings()
    file = tmp_path / "engine.json"
    file.write_text('{"max_arrivals": 80, "second_person_for": ["stress"], "protected_ports": [7000]}', encoding="utf-8")
    loaded = settings_module.load(tmp_path)
    assert loaded.engine_max.max_arrivals == 80 and loaded.second_person_for == {"stress"} and {7000, 5188} <= loaded.protected_ports
    for wrong in ('{"max_arivals": 80}', '{"max_arrivals": "80"}', '{"max_arrivals": -1}', '{"second_person_for": ["all"]}'):
        file.write_text(wrong, encoding="utf-8")
        with pytest.raises(ValueError):
            settings_module.load(tmp_path)


# ── The signed interface ─────────────────────────────────────────────
class Engine:
    """The real engine in its own process, on a spare port."""

    def __init__(self, home):
        self.home, self.port = home, engine._free_port()
        self.env = {**__import__("os").environ, "SIM_AGENT_HOME": str(home), "SIM_AGENT_PORT": str(self.port)}
        self.process = subprocess.Popen([sys.executable, "-m", "sim_agent", "serve"], cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL)
        self.secret = None
        for _ in range(75):
            time.sleep(0.2)
            try:
                httpx.get(f"http://127.0.0.1:{self.port}/state", trust_env=False)
                break
            except httpx.ConnectError:
                continue
        self.secret = api.key(home)
        time.sleep(1.1)          # requests signed before the engine started are refused

    def headers(self, method, path, body=b"", name="Huda", roles="Operator", auth=None, secret=None):
        return api.headers(secret or self.secret, method, path, name, roles, auth or time.time(), body)

    def send(self, method, path, data=None, headers=None, **who):
        body = json.dumps(data).encode() if data is not None else b""
        return httpx.request(method, f"http://127.0.0.1:{self.port}{path}", content=body, headers=headers or self.headers(method, path, body, **who), trust_env=False, timeout=30)

    def command(self, *arguments, timeout=90):
        done = subprocess.run([sys.executable, "-m", "sim_agent", *arguments], cwd=ROOT, env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        return done.returncode, done.stdout + done.stderr


@pytest.fixture
def running(tmp_path):
    e = Engine(tmp_path / "home")
    yield e
    e.process.kill()
    e.process.wait()


def test_a_request_that_is_not_exactly_as_signed_is_refused(running):
    e = running
    assert e.send("GET", "/state").status_code == 200
    good = e.headers("GET", "/runs")
    assert e.send("GET", "/runs", headers=good).status_code == 200
    assert e.send("GET", "/runs", headers=good).json()["code"] == "replay"
    for change in ({"X-Roles": "Operator,Admin"}, {"X-Actor": "Someone"}, {"X-Auth-Time": "9999999999"}, {"X-Nonce": "b" * 32}, {"X-Signature": ""}, {"X-Signature": "é".encode("latin-1")}):
        h = {**e.headers("GET", "/runs"), **change}
        assert e.send("GET", "/runs", headers=h).json()["code"] == "signature", change
    assert e.send("GET", "/runs", headers=e.headers("GET", "/targets")).json()["code"] == "signature"
    assert e.send("GET", "/runs?x=1", headers=e.headers("GET", "/runs")).json()["code"] == "signature"
    assert e.send("POST", "/scenarios", {"document": "b"}, headers=e.headers("POST", "/scenarios", b'{"document": "a"}')).json()["code"] == "signature"
    assert e.send("GET", "/runs", secret="0" * 64).json()["code"] == "signature"
    assert httpx.get(f"http://127.0.0.1:{e.port}/runs", trust_env=False).status_code == 401
    old = e.headers("GET", "/runs")
    stamp = str(int(time.time()) - 301)
    old.update({"X-Time": stamp, "X-Signature": api.sign(e.secret, stamp, "GET", "/runs", old["X-Actor"], old["X-Roles"], old["X-Auth-Time"], old["X-Nonce"], b"")})
    assert e.send("GET", "/runs", headers=old).json()["code"] == "time"
    assert e.send("GET", "/runs", headers={**e.headers("GET", "/runs"), "Host": "evil.example"}).json()["code"] == "host"
    assert e.send("GET", "/runs", name="engine").json()["code"] == "actor" and e.send("GET", "/runs", roles="Reader").json()["code"] == "role"
    assert e.send("GET", "/runs", roles="operator,root").json()["code"] == "role"


def test_hostile_bodies_are_refused_and_the_engine_keeps_answering(running):
    e = running
    for body, status in ((b"[" * 60000, 400), (b"[1]", 400), (b"\xff", 400), (b'{"plan": ' + b"9" * 6000 + b"}", 400), (b"x" * 200000, 413)):
        answer = httpx.post(f"http://127.0.0.1:{e.port}/approvals", content=body, headers=e.headers("POST", "/approvals", body), trust_env=False)
        assert answer.status_code == status and answer.json()["code"] == "body"
    assert e.send("POST", "/scenarios", {"document": "[" * 5000}).status_code == 422
    assert e.send("GET", "/state").status_code == 200


def test_races_have_one_winner(service, standin):  # noqa: F811
    import threading
    approval, digest = approved(service, document())
    results, gate = [], threading.Barrier(6)

    def one():
        gate.wait()
        try:
            results.append(("started", service.start(OPERATOR, approval, digest)))
        except Refused as e:
            results.append((e.code, None))
    threads = [threading.Thread(target=one) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    service.wait(60)
    assert [code for code, _ in results].count("started") == 1 and len(service.store.runs()) == 1 and standin.stats()["total"] == 15


def test_a_stop_at_the_instant_of_the_start_sends_nothing(service, standin):  # noqa: F811
    approval, digest = approved(service, document())
    service.stop(OPERATOR, service.start(OPERATOR, approval, digest))
    assert service.wait(60).outcome == "stopped"
    time.sleep(4)
    assert silent(standin)


def test_an_arabic_name_reaches_the_record(running, standin):  # noqa: F811
    assert running.send("POST", "/targets", {"target": registration(standin.url)}, name="هدى العمري", roles="Admin").json()["revision"] == 1
    assert Store(running.home / "sim.db").audit_entries("standin")[0]["actor"] == "هدى العمري"


def test_the_whole_path_from_the_command_line(running, standin, tmp_path):  # noqa: F811
    standin.reset()
    (tmp_path / "t.json").write_text(json.dumps(registration(standin.url)), encoding="utf-8")
    (tmp_path / "s.yaml").write_text(document(), encoding="utf-8")
    assert running.command("plan", str(tmp_path / "s.yaml"), "--as", "Huda")[0] == 3          # no target yet
    assert running.command("target-add", str(tmp_path / "t.json"), "--as", "Huda")[0] == 0
    code, out = running.command("plan", str(tmp_path / "s.yaml"), "--as", "Huda")
    assert code == 0 and silent(standin), out
    code, out = running.command("approve", out.split("sim_agent approve ")[1].split()[0], "--as", "Huda")
    assert code == 0 and silent(standin), out
    code, out = running.command("run", out.split("sim_agent run ")[1].split()[0], "--as", "Huda")
    assert code == 0 and "PASSED" in out and standin.stats()["total"] == 15, out
    assert "intact" in running.command("audit")[1]


def start_long_run(e: Engine, standin) -> tuple[str, float]:  # noqa: F811
    standin.reset()
    e.send("POST", "/targets", {"target": registration(standin.url)}, roles="Admin")
    text = document(load={"profile": "steady", "phases": [{"name": "main", "arrivals": "20/s", "duration": "90s"}]})
    digest = e.send("POST", "/scenarios", {"document": text}).json()["digest"]
    p = e.send("POST", f"/scenarios/{digest}/plan").json()
    approval = e.send("POST", "/approvals", {"plan": p["id"], "binding": p["binding"]}, name="Omar").json()["approval"]
    run = e.send("POST", "/runs", {"approval": approval, "scenario": digest}).json()["run"]
    deadline = time.time() + 40
    while standin.stats()["total"] < 100 and time.time() < deadline:
        time.sleep(0.2)
    assert standin.stats()["total"] >= 100
    return run, time.time()


def test_stop_over_the_interface_ends_the_load(running, standin):  # noqa: F811
    """SC04."""
    run, asked = start_long_run(running, standin)
    assert running.send("POST", f"/runs/{run}/stop", name="Omar").status_code == 200
    time.sleep(6)
    total = standin.stats()["total"]
    assert standin.stats()["last_at"] <= asked + 5
    time.sleep(2)
    assert standin.stats()["total"] == total
    row = running.send("GET", f"/runs/{run}").json()
    assert row["outcome"] == "stopped" and row["reason"] == "Stopped by Omar." and row["stimulus"]["complete"] is False


def test_killing_the_engine_ends_the_load_and_the_next_start_records_it(running, standin):  # noqa: F811
    run, _ = start_long_run(running, standin)
    running.process.kill()
    running.process.wait()
    killed = time.time()
    time.sleep(4)
    assert standin.stats()["last_at"] <= killed + 1
    again = Service(Store(running.home / "sim.db"), EXECUTOR, running.home)
    assert again.recovered == [run] and again.store.run(run)["outcome"] == "aborted" and again.store.verify_audit()[0]
