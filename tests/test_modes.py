"""S5 and S7 to S9 in the engine: wrong inputs, slow sends, stored credentials, the search for a limit, what Marsad
showed, schedules, baselines and retention (SIM-SC10, SC11, SC16, SC17, SIM-FR23, FR30 to FR32, FR34, FR45 to FR50).

The simulation Marsad is a stand-in here that answers the same protocol. The real one is tested by
marsad_application/tests/simulation.py.
"""

import json
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from sim_agent.control import schedule
from sim_agent.control.service import Actor, Refused, Service
from sim_agent.engine import compare, inputs, observer
from sim_agent.engine.planner import search_scenarios
from sim_agent.guardrails.vault import Vault
from sim_agent.protocol import validate_data
from sim_agent.store.db import Store
from test_engine import EXECUTOR, ROOT, needs_artillery, registration, scenario, standin  # noqa: F401
from test_guardrails import OPERATOR, READER, admin, document, refused, silent

pytestmark = needs_artillery


@pytest.fixture
def service(standin, tmp_path):  # noqa: F811
    standin.reset()
    s = Service(Store(tmp_path / "sim.db"), EXECUTOR, tmp_path)
    s.save_target(admin(), {**registration(standin.url), "unlocks": ["overload", "stress", "mutation"]})
    yield s
    s.close()
    s.store.close()


def run(service, text: str, seconds: int = 240, **start):
    p = service.plan(OPERATOR, service.submit(OPERATOR, text)["digest"])
    run_id = service.start(OPERATOR, service.approve(OPERATOR, p["id"], p["binding"])["approval"], p["scenario_digest"], **start)
    return service.wait(seconds), service.run(OPERATOR, run_id), p


# ── Wrong inputs (S7) ────────────────────────────────────────────────
SHOP = {
    "data": {"ids": [1, 2, 3]},
    "requests": [{"name": "product", "call": "GET /shop/products/{id}", "params": {"id": "{{pick(ids)}}"}}, {"name": "order", "call": "POST /shop/orders", "body": {"quantity": "{{int(1,3)}}", "card": "ok"}}],
    "inputs": {"mutate": ["{id}", "body.quantity"], "share": "50%"},
    "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "30/s", "duration": "12s"}]},
    "assert": {"system": ["error_rate <= 0% for wrong-inputs", "rejected_rate >= 99% for wrong-inputs", "rejected_rate <= 0% for order"]},
}


def test_wrong_inputs_are_sent_in_their_share_and_each_is_accounted_for(service, standin):  # noqa: F811
    standin.reset(strict=True)
    result, row, p = run(service, document(**SHOP))
    assert len(p["wrong_inputs"]) == 16 and result.outcome == "passed", (result.reason, row["verdicts"])
    found = row["stimulus"]["mutation"]["variants"]
    sent = sum(v["sent"] for v in found)
    assert 0.35 < sent / row["stimulus"]["sent"] < 0.65 and {v["result"] for v in found} <= {"rejected", "not_sent"}
    kept = standin.stats()["first"]
    assert any('"quantity": -1' in r["body"] or '"quantity":-1' in r["body"] for r in kept) and any(r["path"] == "/shop/products/abc" for r in kept)
    assert any('"quantity"' not in r["body"] for r in kept if r["method"] == "POST") and standin.stats(second=True)["total"] == 0


def test_a_wrong_input_that_breaks_the_system_is_named(service, standin):  # noqa: F811
    standin.reset(strict=True, break_on=-1)
    result, row, _ = run(service, document(**SHOP))
    assert result.outcome == "failed"
    broken = [v for v in row["stimulus"]["mutation"]["variants"] if v["result"] == "failed"]
    assert [(v["field"], v["value"]) for v in broken] == [("body.quantity", "-1")] and broken[0]["answers"].get("500") == broken[0]["sent"]


def test_the_wrong_inputs_are_the_same_every_time_and_stay_on_the_target(service, standin):  # noqa: F811
    s = scenario("shop-mutate-inputs")
    one, two = inputs.variants(s), inputs.variants(s)
    assert [v.to_dict() for v in one] == [v.to_dict() for v in two] and len({(v.request, v.field, v.label) for v in one}) == len(one)
    many = {"requests": [{"call": "POST /x", "body": {f"f{i}": i for i in range(8)}}], "inputs": {"mutate": [f"body.f{i}" for i in range(8)]}}
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, document(**many))["digest"]), "inputs.too_many")
    few = {**SHOP, "inputs": {"mutate": ["{id}"], "share": "1%"}, "assert": {"system": ["timeouts <= 0"]}}
    assert service.plan(OPERATOR, service.submit(OPERATOR, document(**few))["digest"])["notes"][0]["rule"] == "inputs.few" and silent(standin)


@pytest.mark.parametrize("change, rule", [
    ({"assert": {"system": ["p95 < 1s for wrong-inputs"]}}, "inputs.metric"),
    ({"inputs": None}, "request.unknown"),
    ({"requests": [{"name": "wrong-inputs", "call": "GET /shop/products/{id}", "params": {"id": 1}}], "inputs": {"mutate": ["{id}"]}}, "request.reserved"),
    ({"inputs": {"mutate": ["{id}"], "share": "0.5%"}}, "inputs.share"),
])
def test_what_is_said_about_wrong_inputs_has_to_make_sense(change, rule):
    data = {k: v for k, v in yaml.safe_load(document(**{**SHOP, **change})).items() if v is not None}
    assert rule in {i.rule for i in validate_data(data).issues}


# ── Slow sends ───────────────────────────────────────────────────────
def test_a_slow_send_is_kept_on_its_way_and_bounded(service, standin):  # noqa: F811
    slow = {"stress": {"pattern": "slow-send", "call": "POST /api/x", "rate": "1/s", "hold": "4s"}, "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "10s"}]}}
    result, row, _ = run(service, document(**slow))
    stress = row["stimulus"]["stress"]
    assert result.outcome == "passed" and stress["pattern"] == "slow-send" and stress["sent"] == 10 and stress["response_ms"]["p50"] >= 3900 and stress["errors"] == {}
    too_many = {"stress": {**slow["stress"], "rate": "2/s", "hold": "20s"}}
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, document(**too_many))["digest"]), "stress.in_flight")


# ── Stored credentials ───────────────────────────────────────────────
SECRET = "Bearer planted-credential-7f3a"


def test_a_stored_credential_reaches_the_target_and_nothing_else(service, standin, tmp_path):  # noqa: F811
    standin.reset(expect_header=["authorization", SECRET])
    text = document(credential="partner", precondition=[{"call": "GET /api/products", "expect": [200]}], teardown=[{"call": "DELETE /api/x"}],
                    stress={"pattern": "large-payload", "call": "POST /api/x", "size": "1KB", "rate": "1/s"})
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, text)["digest"]), "credential.unknown")
    refused(lambda: service.save_credential(OPERATOR, "standin", "partner", "Authorization", SECRET), "role")
    refused(lambda: service.save_credential(admin(age=700), "standin", "partner", "Authorization", SECRET), "reauthenticate")
    for header, value in (("host", "x"), ("content-length", "1"), ("a b", "x"), ("authorization", "a\nb"), ("authorization", "{{ $env.PATH }}"), ("authorization", "")):
        refused(lambda: service.save_credential(admin(), "standin", "partner", header, value), "credential")
    service.save_credential(admin(), "standin", "partner", "Authorization", SECRET)
    assert service.targets(OPERATOR)[0]["credentials"] == {"partner": "authorization"}
    result, row, _ = run(service, text)
    assert result.outcome == "passed" and standin.stats()["by_status"].get("401") is None, row["verdicts"]
    service.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for path in (f for f in tmp_path.rglob("*") if f.is_file() and not f.name.endswith("run-lock")):
        assert b"planted-credential" not in path.read_bytes(), path
    assert "planted-credential" not in json.dumps([row, service.targets(OPERATOR)])
    service.remove_credential(admin(), "standin", "partner")
    refused(lambda: service.plan(OPERATOR, row["scenario_digest"]), "credential.unknown")


def test_a_credential_does_not_follow_a_target_to_another_address(service, standin):  # noqa: F811
    """It was typed for one address. A target that is moved, or removed and registered again under its name, starts without it."""
    now = service.targets(OPERATOR)[0]
    data = {k: v for k, v in now.items() if k not in ("revision", "credentials")}
    service.save_credential(admin(), "standin", "partner", "Authorization", SECRET)
    same = service.save_target(admin(), {**data, "ceiling": data["ceiling"]}, now["revision"])
    assert service.targets(OPERATOR)[0]["credentials"] == {"partner": "authorization"}
    port = int(data["base_url"].rsplit(":", 1)[1].split("/")[0])
    moved = service.save_target(admin(), {**data, "base_url": data["base_url"].replace(str(port), str(port + 1))}, same["revision"])
    assert service.targets(OPERATOR)[0]["credentials"] == {}
    service.save_credential(admin(), "standin", "partner", "Authorization", SECRET)
    service.remove_target(admin(), "standin", moved["revision"])
    service.save_target(admin(), data)
    assert service.targets(OPERATOR)[0]["credentials"] == {}


def test_a_vault_that_cannot_be_opened_asks_for_the_value_again(tmp_path):
    vault = Vault(tmp_path)
    vault.put("plane", {"address": "x"}, "secret-value", "A")
    assert vault.secret("plane") == "secret-value" and b"secret-value" not in (tmp_path / "secrets.json").read_bytes()
    data = json.loads((tmp_path / "secrets.json").read_text())
    data["plane"]["secret"] = data["plane"]["secret"][:-8] + "AAAAAAA="
    (tmp_path / "secrets.json").write_text(json.dumps(data))
    assert vault.secret("plane") is None and vault.about("plane")["address"] == "x"


# ── The search for a limit (S8, SC16) ────────────────────────────────
def searching(to: str, start: str = "10/s", step: str = "10/s", **over) -> str:
    return document(**{"load": {"profile": "steady", "phases": [{"name": "step", "arrivals": start, "duration": "11s"}]}, "search": {"to": to, "step": step, "rest": "1s"},
                       "assert": {"system": ["error_rate < 1%"]}, "limits": {"max_arrivals": "100/s", "max_duration": "10m"}, **over})


def test_the_report_brackets_the_rate_where_the_system_breaks(service, standin):  # noqa: F811
    standin.reset(fail_above=35)
    result, row, p = run(service, searching("80/s"))
    report = row["report"]
    assert p["steps"] == [f"{r}/s" for r in range(10, 90, 10)] and result.outcome == "passed", result.reason
    assert (report["last_passing"], report["first_failing"], report["step"], report["ended"]) == ("30/s", "40/s", "10/s", "limit") and report["failed"][0]["assertion"]["metric"] == "error_rate"
    assert [s["outcome"] for s in row["steps"]] == ["passed"] * 3 + ["failed"] and all(n <= 46 for _, n in standin.stats()["by_second"])
    # Each step is an ordinary scenario that can be run again by itself.
    again = service.scenario(OPERATOR, row["steps"][1]["scenario_digest"])
    assert again["author_kind"] == "search" and again["document"]["load"]["phases"][0]["arrivals"] == "20/s" and service.plan(OPERATOR, again["digest"])["steps"] == []
    assert again["digest"] not in {s["digest"] for s in service.scenarios(OPERATOR)}


def test_no_limit_below_the_end_and_a_limit_below_the_start(service, standin):  # noqa: F811
    result, row, _ = run(service, searching("20/s"))
    assert result.outcome == "passed" and row["report"]["ended"] == "end" and "No limit was found" in row["reason"] and row["report"]["first_failing"] is None
    standin.reset(fail_above=3)
    result, row, _ = run(service, searching("30/s"))
    assert result.outcome == "failed" and row["report"]["last_passing"] is None and "already failed at the first rate" in row["reason"] and len(row["steps"]) == 1


def test_a_search_stops_at_once_between_and_inside_steps(service, standin):  # noqa: F811
    p = service.plan(OPERATOR, service.submit(OPERATOR, searching("50/s", search={"to": "50/s", "step": "10/s", "rest": "20s"}))["digest"])
    run_id = service.start(OPERATOR, service.approve(OPERATOR, p["id"], p["binding"])["approval"], p["scenario_digest"])
    while not service.store.steps(run_id):
        time.sleep(0.2)
    service.stop(OPERATOR, run_id)
    assert service.wait(10).outcome == "stopped"
    total = standin.stats()["total"]
    time.sleep(2)
    row = service.run(OPERATOR, run_id)
    assert standin.stats()["total"] == total == 110 and row["report"]["ended"] == "stopped" and "It held at 10/s" in row["report"]["answer"]


def test_a_search_counts_all_its_steps_against_the_limits(service):
    s = validate_data(yaml.safe_load(searching("50/s"))).scenario
    assert [x.load.phases[0].arrivals for x in search_scenarios(s)] == ["10/s", "20/s", "30/s", "40/s", "50/s"] and all(x.search is None for x in search_scenarios(s))
    assert service.plan(OPERATOR, service.submit(OPERATOR, searching("50/s"))["digest"])["expected_requests"] == 150 * 11
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, searching("50/s", limits={"max_arrivals": "100/s", "max_duration": "10m", "max_requests": 1000}))["digest"]), "limits.requests")
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, searching("50/s", step="2.5/s"))["digest"]), "unsupported.rate")


# ── What Marsad showed (S5, SC10, SC11) ──────────────────────────────
class FakeMarsad:
    """Answers as the agent interface of Marsad does. `show` decides what it shows at a moment."""

    def __init__(self):
        self.key, self.granted, self.calls = "k" * 64, True, 0
        self.info = {"name": "marsad", "version": "1.0.0+aaaa", "rules": "r1"}
        self.reset()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls += 1
                status, result = (200, outer.answer(body)) if self.headers.get("Authorization") == "Bearer " + outer.key else (401, None)
                raw = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self):
        self.incidents, self.band, self.gate, self.measuring, self.silent, self.frozen = [], 0, "pass", True, None, None

    @staticmethod
    def stamp(at: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))

    def answer(self, body):
        if body["method"] == "initialize":
            return {"serverInfo": self.info}
        if body["method"] == "tools/list":
            return {"tools": [{"name": t, "inputSchema": {"properties": {"service": {"enum": ["shop-gateway"] if self.granted else []}}}} for t in observer.TOOLS]}
        if not self.granted:
            return {"isError": True, "content": [{"type": "text", "text": "Refused: no_grant"}]}
        if body["params"]["name"] == "incidents":
            return {"isError": False, "structuredContent": {"incidents": self.incidents}}
        at = time.time() if self.measuring else self.frozen
        return {"isError": False, "structuredContent": {"state": "fresh" if self.measuring else "stale", "measuredAt": self.stamp(at), "band": self.band, "gate": self.gate,
                                                        "silentSince": self.silent, "allowedPpm": 5000}}

    def open(self, number="INC-1", at=None, stage="detected"):
        self.incidents.insert(0, {"number": number, "stage": stage, "severity": 2, "detectedAt": self.stamp(at or time.time()), "recoveredAt": None})


@pytest.fixture(scope="module")
def marsad():
    fake = FakeMarsad()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def watched(service, marsad, monkeypatch):
    marsad.reset()
    marsad.granted, marsad.info = True, {"name": "marsad", "version": "1.0.0+aaaa", "rules": "r1"}
    monkeypatch.setattr(observer, "SETTLE", 6)
    monkeypatch.setattr(observer, "LATE", 1000)
    monkeypatch.setattr(observer, "PER_MINUTE", 100)
    monkeypatch.setattr("sim_agent.engine.planner.MIN_WITHIN", 5)
    service.set_plane(admin(), marsad.url, marsad.key)
    return service


def expecting(*lines: str, seconds: int = 12) -> str:
    return document(load={"profile": "steady", "phases": [{"name": "main", "arrivals": "10/s", "duration": f"{seconds}s"}]}, **{"assert": {"system": ["error_rate < 1% during main"], "marsad": list(lines)}})


def verdicts(row) -> list:
    return [(v["outcome"], v["reason"]) for v in row["verdicts"] if v["kind"] == "marsad"]


def test_an_incident_that_opens_passes_with_its_detection_time(watched, marsad):
    threading.Timer(9, marsad.open).start()
    result, row, _ = run(watched, expecting("an incident opens within 20s of run start"))
    v = [v for v in row["verdicts"] if v["kind"] == "marsad"][0]
    assert result.outcome == "passed" and v["evidence"]["incident"] == "INC-1" and 1 <= v["evidence"]["detection_seconds"] <= 12, v
    assert row["observations"][0]["incidents"] == [] and row["observations"][-1]["incidents"][0]["number"] == "INC-1"


def test_nothing_happening_passes_only_where_marsad_was_measuring(watched, marsad):
    result, row, _ = run(watched, expecting("no incident opens", "band stays below 2", "gate stays pass"))
    assert result.outcome == "passed" and [o for o, _ in verdicts(row)] == ["passed"] * 3
    marsad.measuring, marsad.frozen = False, time.time() - 30
    result, row, _ = run(watched, expecting("no incident opens", "an incident opens within 6s of run start"))
    assert result.outcome == "inconclusive" and [o for o, _ in verdicts(row)] == ["not_evaluable"] * 2, verdicts(row)


def test_what_should_have_happened_and_did_not_fails(watched, marsad):
    threading.Timer(8, lambda: (setattr(marsad, "band", 3), setattr(marsad, "gate", "review"), marsad.open("INC-9"))).start()
    result, row, _ = run(watched, expecting("no incident opens", "band reaches 3 within 15s of run start", "gate reaches freeze within 15s of run start", "silence is reported within 8s of run start"))
    assert result.outcome == "failed" and [o for o, _ in verdicts(row)] == ["failed", "passed", "failed", "failed"], verdicts(row)
    assert "INC-9" == [v for v in row["verdicts"] if v["kind"] == "marsad"][0]["evidence"]["incident"]


def test_what_is_already_so_is_told_before_approval_and_not_judged(watched, marsad):
    marsad.open("INC-OLD", time.time() - 3600)
    marsad.band = 3
    p = watched.plan(OPERATOR, watched.submit(OPERATOR, expecting("an incident opens within 8s of run start", "band reaches 2 within 8s of run start", "no incident opens"))["digest"])
    assert len(p["not_evaluable"]) == 2 and "INC-OLD" in p["not_evaluable"][0]
    result, row, _ = run(watched, expecting("an incident opens within 8s of run start", "band reaches 2 within 8s of run start", "no incident opens"))
    assert result.outcome == "inconclusive" and [o for o, _ in verdicts(row)] == ["not_evaluable", "not_evaluable", "passed"], verdicts(row)


def test_no_breach_gives_no_anchor_and_a_lost_key_gives_no_reading(watched, marsad):
    result, row, _ = run(watched, expecting("an incident opens within 8s of first breach"))
    assert result.outcome == "inconclusive" and "no first breach" in verdicts(row)[0][1]
    marsad.granted = False
    assert watched.plane(OPERATOR)["missing"] == ["incidents:shop-gateway", "measurements:shop-gateway"]
    result, row, _ = run(watched, expecting("no incident opens"))
    assert result.outcome == "inconclusive" and "could not be read" in verdicts(row)[0][1] and row["observations"][0]["error"] == "no_grant"


def test_a_stop_while_marsad_is_awaited_ends_the_run(watched, marsad):
    p = watched.plan(OPERATOR, watched.submit(OPERATOR, expecting("an incident opens within 5m of run start", seconds=10))["digest"])
    run_id = watched.start(OPERATOR, watched.approve(OPERATOR, p["id"], p["binding"])["approval"], p["scenario_digest"])
    while watched.state(OPERATOR)["active"]["phase"] != "marsad":
        time.sleep(0.2)
    watched.stop(OPERATOR, run_id)
    result = watched.wait(20)
    assert result.outcome == "stopped" and "already ended" in result.reason and result.system[0].outcome == "passed"


def test_builds_that_differ_are_marked(watched, marsad):
    for console, held in ((None, None), ({"build": "1.0.0+aaaa", "rules": "r1"}, True), ({"build": "1.0.0+bbbb", "rules": "r1"}, False), ({"build": "1.0.0+aaaa", "rules": "r2"}, False)):
        _, row, _ = run(watched, document(), console=console)
        assert row["parity"]["held"] is held and row["parity"]["plane"]["build"] == "1.0.0+aaaa"


def test_the_address_and_key_of_the_simulation_marsad_are_an_administrators(service, marsad, tmp_path):
    marsad.granted = True
    refused(lambda: service.set_plane(OPERATOR, marsad.url, marsad.key), "role")
    for address in ("https://127.0.0.1:1", "http://10.0.0.1", "http://127.0.0.1:5420/x", "ftp://127.0.0.1", ""):
        refused(lambda: service.set_plane(admin(), address, marsad.key), "plane.address")
    refused(lambda: service.set_plane(admin(), marsad.url, None), "plane.key")
    assert service.set_plane(admin(), marsad.url, marsad.key)["problem"] is None
    assert service.set_plane(admin(), marsad.url, None)["build"] == "1.0.0+aaaa"            # the key is kept for the same address
    refused(lambda: service.set_plane(admin(), "http://127.0.0.1:1", None), "plane.key")     # and never sent to another
    assert service.set_plane(admin(), marsad.url, "wrong-key-wrong-key")["problem"] == "key"
    service.set_plane(admin(), marsad.url, marsad.key)
    for path in (f for f in tmp_path.rglob("*") if f.is_file() and not f.name.endswith("run-lock")):
        assert marsad.key.encode() not in path.read_bytes(), path
    assert service.remove_plane(admin()) == {"configured": False} and service.plane(OPERATOR) == {"configured": False}


def test_too_short_a_time_and_a_service_of_another_target_are_refused(service):
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, expecting("an incident opens within 60s of run start"))["digest"]), "assertion.too_soon")
    refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, expecting("no incident opens for payroll"))["digest"]), "service.unknown")


# ── Schedules (S9, SC17) ─────────────────────────────────────────────
def test_due_times():
    noon = time.mktime((2026, 12, 17, 12, 0, 0, 0, 0, -1))      # a Thursday
    clock = lambda t: time.strftime("%a %d %H:%M", time.localtime(t))
    assert clock(schedule.next_due("day", "02:30", None, noon)) == "Fri 18 02:30" and clock(schedule.next_due("day", "12:30", None, noon)) == "Thu 17 12:30"
    assert clock(schedule.next_due("hour", "00:15", None, noon)) == "Thu 17 12:15" and clock(schedule.next_due("week", "09:00", 3, noon)) == "Thu 24 09:00"
    assert clock(schedule.next_due("week", "13:00", 3, noon)) == "Thu 17 13:00" and clock(schedule.next_due("day", "12:00", None, noon)) == "Fri 18 12:00"
    for bad in (("month", "02:30", None, 60), ("day", "2:30", None, 60), ("day", "25:00", None, 60), ("week", "02:30", None, 60), ("week", "02:30", 7, 60), ("day", "02:30", 3, 60), ("day", "02:30", None, 5), ("hour", "00:15", None, 120)):
        assert schedule.problem(*bad), bad
    assert schedule.problem("week", "02:30", 0, 60) is None


def test_a_due_run_waits_for_a_person_and_sends_nothing_when_nobody_comes(service, standin):  # noqa: F811
    digest = service.submit(OPERATOR, document())["digest"]
    refused(lambda: service.add_schedule(READER, digest, "day", "02:30", None, 60), "role")
    s = service.add_schedule(OPERATOR, digest, "day", "02:30", None, 60)
    due = s["next_due"]
    service.tick(due - 1)
    assert service.schedules(OPERATOR)["pending"] == []
    service.tick(due + 5)
    service.tick(due + 5)
    waiting = service.schedules(OPERATOR)["pending"]
    assert [w["state"] for w in waiting] == ["waiting"] and waiting[0]["due_at"] == due
    service.tick(due + 3601)
    assert [w["state"] for w in service.schedules(OPERATOR)["pending"]] == ["missed"] and silent(standin) and service.store.runs() == []
    # The engine was off for three days: one line, not three.
    service.tick(due + 3 * 86_400 + 7200)
    states = [w["state"] for w in service.schedules(OPERATOR)["pending"]]
    assert states == ["missed", "missed"] and service.schedules(OPERATOR)["schedules"][0]["next_due"] > due + 3 * 86_400 + 7200
    service.end_schedule(OPERATOR, s["id"])
    service.tick(due + 30 * 86_400)
    assert len(service.schedules(OPERATOR)["pending"]) == 2 and service.schedules(OPERATOR)["schedules"] == []


def test_a_waiting_run_is_answered_once_by_an_approved_run_of_its_scenario(service, standin, monkeypatch):  # noqa: F811
    digest = service.submit(OPERATOR, document())["digest"]
    s = service.add_schedule(OPERATOR, digest, "hour", "00:00", None, 60)
    service.store._db.execute("UPDATE schedules SET next_due = ? WHERE id = ?", (time.time() - 5, s["id"]))
    service.tick()
    waiting = service.schedules(OPERATOR)["pending"][0]["id"]
    other = service.plan(OPERATOR, service.submit(OPERATOR, document(description="Another one."))["digest"])
    approval = service.approve(OPERATOR, other["id"], other["binding"])["approval"]
    refused(lambda: service.start(OPERATOR, approval, other["scenario_digest"], pending=waiting), "pending")
    refused(lambda: service.start(OPERATOR, "a-none", digest, pending=waiting), "approval.missing")
    result, row, _ = run(service, document(), pending=waiting)
    assert result.outcome == "passed" and [(w["state"], w["run_id"]) for w in service.schedules(OPERATOR)["pending"]] == [("ran", row["id"])]
    p = service.plan(OPERATOR, digest)
    refused(lambda: service.start(OPERATOR, service.approve(OPERATOR, p["id"], p["binding"])["approval"], digest, pending=waiting), "pending")


# ── Baselines (S9, SC17) ─────────────────────────────────────────────
def test_a_slower_system_is_a_regression_and_an_unchanged_one_is_not(service, standin):  # noqa: F811
    text = document(load={"profile": "steady", "phases": [{"name": "main", "arrivals": "20/s", "duration": "12s"}]}, requests=[{"name": "list", "call": "GET /api/products"}], **{"assert": {"system": ["p95 < 5s"]}})
    _, first, _ = run(service, text)
    assert first["comparison"] is None
    refused(lambda: service.pin(READER, first["id"]), "role")
    refused(lambda: service.pin(OPERATOR, "nothing"), "baseline")
    refused(lambda: service.pin(OPERATOR, first["id"], 0), "baseline")
    service.pin(OPERATOR, first["id"])
    _, same, _ = run(service, text)
    assert same["comparison"]["baseline"] == first["id"] and same["comparison"]["regression"] is False
    standin.reset(slow_ms=150)
    _, slower, _ = run(service, text)
    worse = [(m["request"], m["metric"]) for m in slower["comparison"]["metrics"] if m["worse"]]
    assert slower["outcome"] == "passed" and slower["comparison"]["regression"] and worse == [("all", "p95"), ("list", "p95")]
    listed = {r["id"]: (r["regression"], r["pinned"]) for r in service.runs(OPERATOR)}
    assert listed == {first["id"]: (None, True), same["id"]: (False, False), slower["id"]: (True, False)}
    refused(lambda: service.unpin(OPERATOR, same["id"]), "baseline")
    service.unpin(OPERATOR, first["id"])
    assert service.run(OPERATOR, slower["id"])["comparison"] is None


def test_a_comparison_by_hand():
    then = {"all": {"p95": 100.0, "error_rate": 0.0, "rejected_rate": 5.0}}
    check = lambda **now: compare.compare({"all": {**then["all"], **now}}, then, [], [])["regression"]
    assert not check() and not check(p95=124.0) and check(p95=126.0) and not check(error_rate=1.0) and check(error_rate=1.1) and not check(p95=10.0) and not check(p95=None)
    assert not compare.compare({"all": {"p95": 12.0, "error_rate": 0, "rejected_rate": 0}}, {"all": {"p95": 4.0, "error_rate": 0, "rejected_rate": 0}}, [], [])["regression"]      # the noise of one machine
    v = lambda outcome: [{"kind": "system", "assertion": {}, "outcome": outcome}]
    assert compare.compare({}, {}, v("failed"), v("passed"))["regression"] and not compare.compare({}, {}, v("not_evaluable"), v("passed"))["regression"]


# ── Retention (FR45) ─────────────────────────────────────────────────
def test_old_windows_go_and_the_record_stays(service):
    _, pinned, _ = run(service, document())
    _, other, _ = run(service, document(description="Another."))
    service.pin(OPERATOR, pinned["id"])
    service.tick(time.time() + 181 * 86_400)
    assert service.store.windows(pinned["id"]) and not service.store.windows(other["id"])
    kept = service.run(OPERATOR, other["id"])
    assert kept["verdicts"] and kept["stimulus"]["sent"] == 15 and service.store.verify_audit()[0]
    with pytest.raises(sqlite3.IntegrityError):         # the protection is back
        service.store._db.execute("DELETE FROM windows")


# ── The interface, and a store of the release before ─────────────────
def test_every_new_call_goes_through_the_signed_interface(service, standin):  # noqa: F811
    from starlette.testclient import TestClient

    from sim_agent.control import api
    client = TestClient(api.create(service, "s" * 64, 5440), base_url="http://127.0.0.1:5440")

    def send(method, path, data=None, roles="Operator"):
        body = json.dumps(data).encode() if data is not None else b""
        answer = client.request(method, path, content=body, headers=api.headers("s" * 64, method, path, "Huda", roles, time.time(), body))
        return answer.status_code, answer.json()
    digest = send("POST", "/scenarios", {"document": document()})[1]["digest"]
    assert [s["digest"] for s in send("GET", "/scenarios")[1]] == [digest]
    status, made = send("POST", "/schedules", {"scenario": digest, "every": "week", "at": "02:30", "weekday": 1, "window": 60})
    assert status == 200 and send("POST", f"/schedules/{made['id']}/end")[0] == 200 and send("GET", "/schedules")[1]["schedules"] == []
    for bad in ({"scenario": digest, "every": "day", "at": "02:30"}, {"scenario": digest, "every": "day", "at": "02:30", "window": "60"}):
        assert send("POST", "/schedules", bad)[0] == 400
    assert send("POST", "/targets/standin/credentials", {"name": "partner", "header": "x-key", "value": "v"}, "Admin") == (200, {"name": "partner", "header": "x-key"})
    assert send("POST", "/targets/standin/credentials/remove", {"name": "partner"}, "Admin")[0] == 200
    data = {k: v for k, v in send("GET", "/targets")[1][0].items() if k not in ("revision", "credentials")}
    assert send("POST", "/targets/standin", {"target": {**data, "ordinary_arrivals": 10}, "revision": 1}, "Admin")[1]["revision"] == 2
    assert send("GET", "/plane")[1] == {"configured": False} and send("POST", "/plane", {"address": "http://127.0.0.1:1"}, "Admin")[0] == 422
    p = send("POST", f"/scenarios/{digest}/plan")[1]
    approval = send("POST", "/approvals", {"plan": p["id"], "binding": p["binding"]})[1]["approval"]
    assert send("POST", "/runs", {"approval": approval, "scenario": digest, "console": {"build": "1"}})[0] == 400
    run_id = send("POST", "/runs", {"approval": approval, "scenario": digest, "console": {"build": "1", "rules": "2"}})[1]["run"]
    service.wait(60)
    assert send("POST", f"/runs/{run_id}/pin", {"time_percent": True})[0] == 400 and send("POST", f"/runs/{run_id}/pin", {})[0] == 200 and send("GET", f"/runs/{run_id}")[1]["pinned"]
    assert send("POST", f"/runs/{run_id}/unpin")[0] == 200 and send("POST", "/targets/standin/remove", {"revision": 2}, "Admin")[0] == 200


# ── Both languages ───────────────────────────────────────────────────
def test_every_refusal_and_reason_has_an_arabic_text(service, standin):  # noqa: F811
    import re

    from sim_agent.protocol.say import RULES
    source = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "sim_agent").rglob("*.py") if p.name not in ("say.py", "render.py", "__main__.py"))
    codes = set(re.findall(r'(?:Issue|bad)\([^"\n]*(?:"[^"\n]*"[^"\n]*)?, ?"([a-z_]+(?:\.[a-z_]+)?)"', source)) | set(re.findall(r'(?:_fail|DocumentError|PydanticCustomError)\("([a-z_.]+)"', source))
    codes |= set(re.findall(r'Refused\(\d+, "([a-z_.]+)"', source)) | set(re.findall(r'\b(?:Why)\((?:[^()]|\([^()]*\))*?, "([a-z_]+)"', source))
    codes -= {"host", "signature", "time", "nonce", "replay", "actor", "assert", "authoring."}         # between two programs: no person reads them
    assert len(codes) > 110 and not codes - set(RULES), sorted(codes - set(RULES))
    assert all(re.search("[\u0600-\u06ff]", text) for text in RULES.values())
    standin.reset(fail_above=5)
    _, row, _ = run(service, document(load={"profile": "steady", "phases": [{"name": "main", "arrivals": "20/s", "duration": "11s"}]}, **{"assert": {"system": ["error_rate < 1%"]}}))
    v = row["verdicts"][0]
    assert v["outcome"] == "failed" and v["reason_ar"].startswith("القيمة المقيسة") and "%" in v["reason_ar"] and v["text"]["ar"].startswith("أخطاء الخادم") and v["text"]["en"].startswith("Server errors")
    issue = refused(lambda: service.plan(OPERATOR, service.submit(OPERATOR, document(target="nowhere"))["digest"]), "target.unregistered").to_dict()
    assert issue["message_ar"].startswith("هذا السيناريو مرفوض") and issue["issues"][0]["message_ar"].startswith("هذا الهدف غير مسجّل")


def test_the_key_command_gives_the_key_of_the_interface(tmp_path, monkeypatch, capsys):
    import sim_agent.__main__ as cli
    from sim_agent.control import api
    monkeypatch.setattr(cli, "HOME", tmp_path)
    assert cli.main(["key"]) == 0 and capsys.readouterr().out.strip() == api.key(tmp_path)


def test_an_incident_left_open_is_not_a_miss_of_the_next_run():
    """Marsad adds a new fault to the incident that is open for the service. With one open, "an incident opens" cannot be decided."""
    from types import SimpleNamespace
    from sim_agent.engine import observer
    from sim_agent.protocol import validate_text
    s = validate_text(document(**{"assert": {"system": ["error_rate < 1%"], "marsad": ["an incident opens within 2m of run start"]}})).scenario
    left = {"number": "INC-1", "stage": "detected", "severity": 2, "detected_at": 1, "recovered_at": None}
    def reading(service, incidents): return {"service": service, "at": 200_000, "measured_at": 200_000, "incidents": incidents, "band": 0, "gate": "pass", "silent_since": None}
    for open_one, wanted in (([left], "not_evaluable"), ([], "failed"), ([{**left, "stage": "resolved"}], "failed")):
        seen = {"a": reading("a", open_one), "b": reading("b", [])}
        watch = SimpleNamespace(services=("a", "b"), of=lambda x: [seen[x]], measured_until=lambda x: 200_000)
        assert [r.outcome for r in observer.evaluate(s, watch, seen, 1000, 60_000, {}, None)] == [wanted], open_one


def test_a_start_over_that_fails_leaves_the_watching_marsad_running(tmp_path, monkeypatch):
    """The reason is kept for the page, it is not tried again at every start, and that Marsad is started all the same."""
    import subprocess
    from types import SimpleNamespace
    from sim_agent import watching

    class Started(Exception):
        pass

    def started(*a, **k):
        raise Started

    (tmp_path / "targets").mkdir()
    settings, asked, why = tmp_path / "settings.json", tmp_path / "start-over.json", tmp_path / "start-over.failed"
    settings.write_text('{"urls": "http://127.0.0.1:1", "ConnectionStrings": {"Marsad": "x"}, "Watching": {"Targets": "%s"}}' % (tmp_path / "targets").as_posix())
    monkeypatch.setattr(watching, "new_password", lambda *a: "start-x")
    monkeypatch.setattr(watching.subprocess, "Popen", started)
    outcomes = {
        "refused": (lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="Nothing was deleted: no such table"), "no such table"),
        "slow": (lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("Api", 120)), "timed out"),
        "fine": (lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""), None),
    }
    for name, (command, said) in outcomes.items():
        asked.write_text("{}")
        monkeypatch.setattr(watching, "command", command)
        with pytest.raises(Started):
            watching.run(settings, tmp_path / "Api.dll")
        assert not asked.exists(), name
        assert why.exists() == (said is not None) and (said is None or said in why.read_text(encoding="utf-8")), name
