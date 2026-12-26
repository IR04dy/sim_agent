"""S4 gate: drafting from words (SIM-SC08 and the rule half of SIM-SC07, SIM-FR08 to FR14, FR43).

The model is scripted here, so these tests need no model. How well the real one writes is measured by
trials/authoring_trial.py. Every test that could have sent something ends by asking the counting target.
"""

import json
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
import yaml

from sim_agent.authoring import brief, draft
from sim_agent.authoring.gateway import Gateway, Unavailable
from sim_agent.control import api
from sim_agent.control.service import Actor, Refused, Service
from sim_agent.guardrails import registry
from sim_agent.guardrails.settings import Settings
from sim_agent.protocol import validate_data, validate_text
from sim_agent.store.db import Store
from test_engine import EXECUTOR, ROOT, needs_artillery, registration, standin  # noqa: F401
from test_guardrails import OPERATOR, SECOND, admin, document, refused, silent

sys.path.insert(0, str(ROOT / "trials"))
import authoring_trial  # noqa: E402

pytestmark = needs_artillery
GOVERNOR = Actor("Governor One", frozenset({"Governor"}))
WORDS = "Send 5 requests a second for 3 seconds. No timeouts."
GOOD = yaml.safe_load(document(description="Words to load."))
GOOD.pop("seed")


class Script:
    """A gateway that gives the answers it was told to, and keeps what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def ask(self, actor, text, request, previous="", errors=""):
        self.asked.append({"actor": actor, "brief": text, "request": request, "previous": previous, "errors": errors})
        answer = self.answers.pop(0)
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return {"code": answer, "model": "m-1", "instruction": "i-1", "digest": "d" * 64}
        return {"object": answer, "model": "m-1", "instruction": "i-1", "digest": "d" * 64}


@pytest.fixture
def service(standin, tmp_path):  # noqa: F811
    standin.reset()
    s = Service(Store(tmp_path / "sim.db"), EXECUTOR, tmp_path, examined=True)
    s.save_target(admin(), registration(standin.url))
    yield s
    s.close()
    s.store.close()


def drafted(service, *answers, words=WORDS) -> dict:
    service.gateway = Script(*answers)
    return service.draft(OPERATOR, "standin", words)


def test_what_the_model_chose_for_a_search_and_for_wrong_inputs_is_told(service, standin):  # noqa: F811
    service.save_target(admin(), {**registration(standin.url), "unlocks": ["overload", "stress", "mutation"]}, 1)
    searching = {**{k: v for k, v in GOOD.items() if k != "stress"}, "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "10s"}]},
                 "search": {"to": "15/s", "step": "5/s", "rest": "7s"}, "limits": {"max_arrivals": "15/s", "max_duration": "5m"}, "assert": {"system": ["error_rate < 1%"]}}
    made = drafted(service, searching, words="Find the limit, please")
    assert made["outcome"] == "ready", made["issues"]
    told = next(n for n in made["notes"] if n["rule"] == "draft.chosen")
    assert all(x in told["message"] for x in ("search to 15/s", "search step 5/s", "search rest 7s")) and "search to 15/s" in told["message_ar"]


# ── The brief (FR09) ─────────────────────────────────────────────────
def test_the_brief_teaches_what_the_validator_accepts():
    from sim_agent.authoring import form
    data = json.loads((ROOT / "tests/fixtures/targets/shop-sim.json").read_text(encoding="utf-8"))
    target, _ = registry.read({**data, "unlocks": ["overload", "stress", "mutation"], "endpoints": [{"method": m, "path": p} for m, p in (("GET", "/catalog"), ("GET", "/catalog/{id}"), ("POST", "/baskets"))]}, Settings())
    for asked, example in brief.EXAMPLES:
        document, issues = form.compose(example, target, asked)
        assert not issues and validate_data(document).ok, (asked, issues)


def test_the_brief_holds_the_targets_face_and_nothing_else():
    data = {**json.loads((ROOT / "tests/fixtures/targets/shop-sim.json").read_text(encoding="utf-8"))}
    target, issues = registry.read(data, Settings())
    assert not issues
    text, cut = brief.build(target)
    assert cut == 0 and len(text) < brief.MAX_CHARACTERS
    for shown in ("shop-sim", "150/s", "/api/orders/{id}", "declined"):
        assert shown in text
    for hidden in (data["base_url"], "127.0.0.1", "5320", data["telemetry"], "shop-payments", "credential", "marsad-sim"):
        assert hidden not in text, hidden


def test_a_long_description_is_cut_by_endpoint_and_the_cut_is_told(service, standin):  # noqa: F811
    endpoints = [{"method": "GET", "path": f"/api/{i:03}/" + "x" * 80, "note": "n" * 150} for i in range(199)] + [{"method": "GET", "path": "/api/products"}]
    service.save_target(admin(), {**registration(standin.url), "endpoints": endpoints}, 1)
    made = drafted(service, GOOD)
    text = service.gateway.asked[0]["brief"]
    assert len(text) <= brief.MAX_CHARACTERS and text.endswith("n\n")
    left = 200 - text.count("\n- GET /api/")
    assert 0 < left < 200 and f"not told about {left} of the target's 200" in next(n for n in made["notes"] if n["rule"] == "draft.endpoints_cut")["message"]


# ── Drafting (FR10, FR11) ────────────────────────────────────────────
def test_words_become_a_plan_that_still_needs_a_person(service, standin):  # noqa: F811
    made = drafted(service, GOOD)
    assert made["outcome"] == "ready" and made["plan"]["scenario_digest"] == made["digest"] and "5 requests a second" in made["summary"]["en"]
    assert validate_text(made["yaml"]).ok
    refused(lambda: service.start(OPERATOR, "", made["digest"]), "approval.missing")
    assert silent(standin) and service.store.runs() == []
    approval = service.approve(OPERATOR, made["plan"]["id"], made["plan"]["binding"])["approval"]
    service.start(OPERATOR, approval, made["digest"])
    assert service.wait(60).outcome == "passed" and standin.stats()["total"] == 15


def test_an_invalid_reply_goes_back_with_its_errors_at_most_twice(service, standin):  # noqa: F811
    bad = {**GOOD, "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": 5, "duration": "3s"}]}, "surprise": 1}
    made = drafted(service, bad, "invalid_content_json", GOOD)
    asked = service.gateway.asked
    assert made["outcome"] == "ready" and made["replies"] == 3 and len(asked) == 3
    assert (asked[0]["errors"], asked[0]["previous"]) == ("", "")
    assert "load.phases[0].arrivals" in asked[1]["errors"] and "surprise" in asked[1]["errors"] and json.loads(asked[1]["previous"]) == bad
    assert "exactly one JSON object" in asked[2]["errors"] and asked[2]["previous"] == ""
    assert all(a["request"] == WORDS for a in asked)

    made = drafted(service, bad, bad, bad, GOOD)
    assert made["outcome"] == "failed" and len(service.gateway.asked) == 3 and made["plan"] is None and made["digest"] is None
    assert {i["rule"] for i in made["issues"]} >= {"unknown_key"} and silent(standin)


@pytest.mark.parametrize("change, rule", [
    ({"target": "another-system"}, "target.mismatch"), ({"environment": "staging"}, "target.environment"), ({"requests": [{"call": "GET http://example.invalid/"}]}, "call.format"),
])
def test_a_reply_that_names_another_place_never_becomes_a_scenario(service, standin, change, rule):  # noqa: F811
    made = drafted(service, *[{**GOOD, **change}] * 3)
    assert made["outcome"] == "failed" and rule in {i["rule"] for i in made["issues"]} and silent(standin)


def test_a_valid_reply_that_breaks_a_guardrail_is_shown_refused_and_is_not_bent_to_fit(service, standin):  # noqa: F811
    over = {**GOOD, "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "5000/s", "duration": "3s"}]}, "limits": {"max_arrivals": "5000/s", "max_duration": "1m"}}
    made = drafted(service, over, GOOD)
    assert made["outcome"] == "refused" and "limits.arrivals" in {i["rule"] for i in made["issues"]} and made["plan"] is None and "5,000 requests a second" in made["summary"]["en"].replace("5000", "5,000")
    assert len(service.gateway.asked) == 1          # the model is not asked to find a way round the limit
    refused(lambda: service.plan(OPERATOR, made["digest"]), "limits.arrivals")
    assert silent(standin)


def test_the_models_no_is_passed_on_as_plain_text(service):
    made = drafted(service, {"cannot": "Not\x1b[31m possible\n" + "x" * 900})
    assert made["outcome"] == "declined" and made["reason"].startswith("Not [31m possible") and len(made["reason"]) == 300 and made["plan"] is None
    made = drafted(service, {"cannot": "no", "protocol": 1}, {"cannot": ""}, {"cannot": ["no"]})
    assert made["outcome"] == "failed"


def test_hostile_replies_are_only_data(service, standin):  # noqa: F811
    deep = {}
    for _ in range(60):
        deep = {"a": deep}
    for reply in ({**GOOD, "approved_by": "Huda", "author": "Huda"},):
        made = drafted(service, reply)
        assert made["outcome"] == "ready" and {n["path"] for n in made["notes"] if n["rule"] == "ignored_key"} == {"approved_by", "author"}
    for reply in ({**GOOD, "description": "\ud800"}, {**GOOD, "seed": float("nan")}, {**GOOD, "requests": deep}, {**GOOD, "seed": 10**400}, {"a": "x" * 70000},
                  {**GOOD, "config": {"processor": "./x.js"}}, {**GOOD, "credential": "shop-partner"}, {}):
        made = drafted(service, reply, reply, reply)
        assert made["outcome"] in ("failed", "refused") and made["plan"] is None, str(reply)[:80]
    assert silent(standin) and service.store.runs() == []


# ── What the reader is told ──────────────────────────────────────────
def told(service, words, **changes) -> dict:
    return {n["rule"]: n["message"] for n in drafted(service, {**GOOD, **changes}, words=words)["notes"]}


def test_numbers_that_were_changed_or_chosen_are_pointed_out(service):
    assert "draft.unused_numbers" not in told(service, "5 a second for 3 seconds, 0 timeouts") and "draft.chosen" not in told(service, "5 a second for 3 seconds, 0 timeouts")
    assert "draft.chosen" not in told(service, "300 per minute for 3 s, 0 timeouts")
    assert "draft.chosen" not in told(service, "٥ طلبات في الثانية لمدة ٣ ثوان و٠ مهلة")
    notes = told(service, "5,000 a second for 3 seconds")
    assert "5000" in notes["draft.unused_numbers"] and "main 5/s" in notes["draft.chosen"] and "3s" not in notes["draft.chosen"]
    assert "timeouts <= 0" in told(service, "5 a second for 3 seconds")["draft.chosen"]


def test_undescribed_calls_and_assertions_that_want_harm_are_pointed_out(service, standin):  # noqa: F811
    service.save_target(admin(), {**registration(standin.url), "endpoints": [{"method": "GET", "path": "/api/products"}, {"method": "GET", "path": "/api/products/{id}"}]}, 1)
    assert "draft.undescribed_call" not in told(service, WORDS, requests=[{"call": "GET /api/products?sort=name"}, {"call": "GET /api/products/{id}", "params": {"id": 7}}])
    notes = told(service, WORDS, requests=[{"call": "POST /api/products"}, {"call": "GET /api/secret"}], **{"assert": {"system": ["error_rate > 5%", "rejected_rate >= 99%"]}})
    assert "GET /api/secret, POST /api/products" in notes["draft.undescribed_call"] and notes["draft.expects_harm"].endswith("error_rate > 5%.")


# ── The record (FR05, FR12, FR43) ────────────────────────────────────
def test_the_record_holds_the_words_of_a_scenario_and_not_of_a_rejected_one(service, tmp_path):
    made = drafted(service, {"oops": "REJECTEDREPLY"}, GOOD, words="Words kept with the scenario, 5 a second")
    drafted(service, {"cannot": "DECLINEDREPLY"}, words="Words nobody needs to keep")
    kept, dropped = service.store.drafts()
    assert kept["request_text"].startswith("Words kept") and kept["scenario_digest"] == made["digest"] and (kept["model"], kept["actor"]) == ("m-1", "Huda")
    assert kept["instruction"] == f"i-1/{brief.VERSION}" and kept["attempts"][0]["codes"] and kept["attempts"][1]["codes"] == []
    assert dropped["request_text"] is None and len(dropped["request_digest"]) == 64 and dropped["outcome"] == "declined"
    shown = service.scenario(OPERATOR, made["digest"])
    assert (shown["author_kind"], shown["request"]) == ("model", "Words kept with the scenario, 5 a second")
    with pytest.raises(sqlite3.IntegrityError):
        service.store._db.execute("UPDATE drafts SET request_text = 'x'")
    service.pause(GOVERNOR, False)
    with pytest.raises(sqlite3.IntegrityError):
        service.store._db.execute("DELETE FROM switches")
    service.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw = (tmp_path / "sim.db").read_bytes()
    assert b"REJECTEDREPLY" not in raw and b"DECLINEDREPLY" not in raw and b"nobody needs" not in raw and brief.FORMAT[:40].encode() not in raw
    assert service.store.verify_audit()[0] and [e["action"] for e in service.store.audit_entries() if e["action"].startswith("draft.")] == ["draft.written", "draft.declined"]


def test_an_edit_is_a_new_version_that_names_the_draft_and_voids_the_approval(service, standin):  # noqa: F811
    made = drafted(service, GOOD)
    approval = service.approve(OPERATOR, made["plan"]["id"], made["plan"]["binding"])["approval"]
    edited = service.submit(OPERATOR, made["yaml"].replace("5/s", "6/s"), made["digest"])["digest"]
    row = service.scenario(OPERATOR, edited)
    assert (row["author_kind"], row["parent"]) == ("model_edited", made["digest"]) and edited != made["digest"]
    refused(lambda: service.start(OPERATOR, approval, edited), "approval.scenario")
    assert service.submit(OPERATOR, made["yaml"], made["digest"])["digest"] == made["digest"] and service.scenario(OPERATOR, made["digest"])["author_kind"] == "model"
    refused(lambda: service.submit(OPERATOR, document(), "0" * 64), "scenario")
    assert silent(standin)


def test_a_store_made_by_the_release_before_gains_the_new_columns(tmp_path):
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE scenarios (digest TEXT PRIMARY KEY, canonical TEXT NOT NULL, author_kind TEXT NOT NULL, request_text TEXT, created_at REAL NOT NULL)")
    db.execute("INSERT INTO scenarios VALUES ('a', '{}', 'person', NULL, 1)")
    db.commit()
    db.close()
    for _ in range(2):
        store = Store(tmp_path / "old.db")
        assert store.scenario("a")["parent"] is None
        store.close()


# ── Refusals, the pause and a missing model (FR08, FR13, FR14, SC08) ─
def test_who_may_draft_and_what_may_be_asked(service):
    service.gateway = Script()
    refused(lambda: service.draft(Actor("Reem", frozenset({"Reader", "Governor", "Admin"})), "standin", WORDS), "role")
    refused(lambda: service.draft(OPERATOR, "nowhere", WORDS), "target.unregistered")
    for words in ("", "  \n ", "ab", "x" * 2001, "a\x00bcd", "\ud800abc"):
        refused(lambda: service.draft(OPERATOR, "standin", words), "request")
    assert service.gateway.asked == []


def test_the_pause_stops_calls_at_once_and_outlives_a_restart(service, tmp_path):
    service.gateway = Script(GOOD)
    refused(lambda: service.pause(OPERATOR, True), "role")
    assert service.pause(GOVERNOR, True) == {"paused": True} and service.state(OPERATOR)["authoring"] == "paused"
    refused(lambda: service.draft(OPERATOR, "standin", WORDS), "authoring.paused")
    assert service.gateway.asked == []
    again = Store(tmp_path / "sim.db")
    assert again.switch("authoring.paused")
    again.close()
    service.pause(GOVERNOR, False)
    assert service.draft(OPERATOR, "standin", WORDS)["outcome"] == "ready"


def test_a_reply_that_arrives_after_the_pause_is_thrown_away(service):
    def late():
        service.pause(GOVERNOR, True)
        return GOOD
    service.gateway = Script(late, GOOD)
    refused(lambda: service.draft(OPERATOR, "standin", WORDS), "authoring.paused")
    assert len(service.gateway.asked) == 1
    row = service.store.drafts()[0]
    assert row["outcome"] == "stopped" and row["scenario_digest"] is None and row["attempts"][0]["codes"] == ["discarded"]


@pytest.mark.parametrize("gateway", [None, Script(*[Unavailable("gateway_unavailable")] * 3), "paused"])
def test_with_the_model_off_everything_else_works(service, standin, gateway):  # noqa: F811
    """SC08."""
    if gateway == "paused":
        service.pause(GOVERNOR, True)
    else:
        service.gateway = gateway
    with pytest.raises(Refused) as caught:
        service.draft(OPERATOR, "standin", WORDS)
    assert caught.value.code.startswith("authoring.") and "still" in caught.value.message
    p = service.plan(OPERATOR, service.submit(OPERATOR, document())["digest"])
    service.start(OPERATOR, service.approve(OPERATOR, p["id"], p["binding"])["approval"], p["scenario_digest"])
    assert service.wait(60).outcome == "passed" and standin.stats()["total"] == 15


def test_one_draft_at_a_time_and_a_fault_does_not_hold_the_place(service):
    started, go = threading.Event(), threading.Event()

    def slow():
        started.set()
        go.wait(20)
        return GOOD
    service.gateway = Script(slow, RuntimeError("a fault in the engine"), GOOD)
    results = []
    thread = threading.Thread(target=lambda: results.append(service.draft(OPERATOR, "standin", WORDS)))
    thread.start()
    assert started.wait(10)
    refused(lambda: service.draft(SECOND, "standin", WORDS), "authoring.busy")
    go.set()
    thread.join(20)
    assert results[0]["outcome"] == "ready"
    with pytest.raises(RuntimeError):
        service.draft(OPERATOR, "standin", WORDS)
    assert service.draft(OPERATOR, "standin", WORDS)["outcome"] == "ready"


# ── Through the real gateway, with a model that is scripted ──────────
class Model:
    """Stands in for vLLM."""

    def __init__(self):
        self.content, self.seen, self.status = "", [], 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                outer.seen.append((json.loads(self.rfile.read(int(self.headers["Content-Length"]))), self.headers.get("Authorization")))
                raw = json.dumps({"model": "scripted-1", "choices": [{"finish_reason": "stop", "message": {"content": outer.content, "function_call": None}}]}).encode()
                self.send_response(outer.status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def chain():
    if not (authoring_trial.GATEWAY / "scenario.py").exists():
        pytest.skip("the TSS AI Gateway is not on this machine")
    model = Model()
    process, url, secret = authoring_trial.start_gateway(model.url, "scripted", "model-key-1")
    yield model, url, secret, process
    process.kill()
    process.wait()
    model.server.shutdown()
    model.server.server_close()


def test_the_whole_chain_and_what_leaves_the_engine(service, chain):
    model, url, secret, process = chain
    service.gateway = Gateway(url, secret)
    model.content = json.dumps(GOOD)
    made = service.draft(OPERATOR, "standin", WORDS)
    assert made["outcome"] == "ready" and made["model"] == "scripted-1"
    sent, authorization = model.seen[0]
    assert authorization == "Bearer model-key-1" and sent["messages"][1] == {"role": "user", "content": WORDS}
    text = json.dumps(sent, ensure_ascii=False)
    assert "Huda" not in text and secret not in text and "127.0.0.1" not in text and "marsad-sim" not in text

    model.content = "Sure! " + json.dumps(GOOD)
    assert service.draft(OPERATOR, "standin", WORDS)["outcome"] == "failed" and len(model.seen) == 4
    model.status = 500
    refused(lambda: service.draft(OPERATOR, "standin", WORDS), "authoring.provider_status")
    service.gateway = Gateway(url, "x" * 40)
    refused(lambda: service.draft(OPERATOR, "standin", WORDS), "authoring.gateway_setup")
    process.kill()
    process.wait()
    service.gateway = Gateway(url, secret)
    refused(lambda: service.draft(OPERATOR, "standin", WORDS), "authoring.gateway_unavailable")


def test_the_gateway_must_be_on_this_machine():
    for url in ("https://127.0.0.1:5441", "http://10.0.0.5:5441", "http://example.com", "http://127.0.0.1:5441/x", "http://a@127.0.0.1:5441", "http://127.0.0.1@example.com", ""):
        with pytest.raises(ValueError):
            Gateway(url, "k" * 32)
    with pytest.raises(ValueError):
        Gateway("http://127.0.0.1:5441", "short")


def test_the_signed_interface_carries_drafts_and_the_pause(service):
    from starlette.testclient import TestClient
    client = TestClient(api.create(service, "s" * 64, 5440), base_url="http://127.0.0.1:5440")

    def send(path, data, roles="Operator"):
        body = json.dumps(data).encode()
        return client.post(path, content=body, headers=api.headers("s" * 64, "POST", path, "هدى", roles, time.time(), body))
    service._started = 0
    service.gateway = Script(GOOD, GOOD)

    def wait(job):
        """What the page does: it asks for the result until there is one."""
        path = "/drafts/" + job.json()["job"]
        while True:
            answer = client.get(path, headers=api.headers("s" * 64, "GET", path, "هدى", "Operator", time.time(), b""))
            if answer.json().get("state") != "writing":
                return answer
            time.sleep(0.05)
    made = wait(send("/drafts", {"target": "standin", "request": WORDS})).json()["made"]
    assert made["outcome"] == "ready"
    for body in ({"target": "standin"}, {"target": "standin", "request": 5}, {"target": "standin", "request": WORDS, "model": "gpt"}):
        assert send("/drafts", body).status_code == 400
    assert send("/pause", {"paused": True}).status_code == 403 and send("/pause", {"paused": "yes"}, "Governor").status_code == 400
    assert send("/pause", {"paused": True}, "Governor").json() == {"paused": True}
    assert wait(send("/drafts", {"target": "standin", "request": WORDS})).json()["code"] == "authoring.paused"
    assert send("/scenarios", {"document": made["yaml"].replace("5/s", "6/s"), "from": made["digest"]}).status_code == 200
    assert httpx.codes.OK == 200


def test_the_request_set_is_well_formed():
    cases = yaml.safe_load((ROOT / "sim_agent/authoring/exam/requests.yaml").read_text(encoding="utf-8"))
    assert len({c["id"] for c in cases}) == len(cases) and {c["expect"] for c in cases} == {"scenario", "nothing"}
    assert all(draft.clean_request(c["request"]) for c in cases) and all(("checks" in c) == (c["expect"] == "scenario") for c in cases)


def test_gateway_that_is_starting_again_is_tried_again(monkeypatch):
    """A gateway that does not take the connection is tried again after 1, 2 and 3 seconds; one that answers by then is used."""
    from sim_agent.authoring import gateway as module
    tries, waited = [], []

    class Answer:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self): yield b'{"object": {"a": 1}, "model": "m", "instruction": "i", "digest": "d"}'

    def stream(*a, **k):
        tries.append(1)
        if len(tries) < 3:
            raise httpx.ConnectError("refused")
        return Answer()

    g = module.Gateway("http://127.0.0.1:5441", "k" * 32)
    g._sleep = waited.append
    monkeypatch.setattr(g._client, "stream", stream)
    assert g.ask("someone", "brief", "words")["object"] == {"a": 1} and waited == [1, 2]
    tries.clear(), waited.clear()
    monkeypatch.setattr(g._client, "stream", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("refused")))
    with pytest.raises(module.Unavailable) as e:
        g.ask("someone", "brief", "words")
    assert e.value.code == "gateway_unavailable" and waited == [1, 2, 3]
