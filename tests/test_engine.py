"""S2 gate: the engine (SIM-SC06, SIM-SC14, and SIM-FR06, FR07, FR19 to FR21, FR24, FR25, FR27 to FR29, FR43, FR44).

The tests that send load start the counting target on two spare loopback ports and Artillery as the
engine's child, and stop both. They touch nothing else on the machine. They take about three minutes.
"""

import copy
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

import psutil
import pytest
import yaml

from sim_agent.engine import assertions
from sim_agent.engine.limits import ENGINE_MAX, Limits, effective
from sim_agent.control.service import Actor, Refused, Service
from sim_agent.engine.planner import expected_requests, plan
from sim_agent.engine.windows import ConsoleReader, Window, from_report
from sim_agent.executors.artillery import ALLOWED_PLUGINS, FORBIDDEN_KEYS, Artillery, assert_no_code
from sim_agent.guardrails.registry import Target
from sim_agent.guardrails.scope import Origin, ScopeError
from sim_agent.protocol import canonical_json, validate_data, validate_text
from sim_agent.store.db import Store

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
EXECUTOR = Artillery()
needs_artillery = pytest.mark.skipif(not EXECUTOR.installed, reason="Artillery is not installed in tools/artillery")


def scenario(name: str, folder: str = "valid", **changes):
    data = yaml.safe_load((FIXTURES / folder / f"{name}.yaml").read_text(encoding="utf-8"))
    for path, value in changes.items():
        node = data
        keys = path.split("__")
        for key in keys[:-1]:
            node = node[int(key) if key.isdigit() else key]
        node[int(keys[-1]) if keys[-1].isdigit() else keys[-1]] = value
    result = validate_data(data)
    assert result.ok, [str(i) for i in result.issues]
    return result.scenario


def target_for(s, url: str = "http://127.0.0.1:5460", ceiling: Limits | None = None) -> Target:
    return Target(s.target, url, s.environment, ceiling, 10.0, frozenset({"overload", "stress", "mutation"}), ("shop-gateway", "shop-orders", "shop-payments", "shop-inventory"))


def registration(url: str, target: str = "standin") -> dict:
    return {"id": target, "base_url": url, "environment": "test", "ordinary_arrivals": 20, "unlocks": ["overload", "stress"], "services": ["shop-gateway"],
            "telemetry": "marsad-sim-requests-standin-", "ceiling": {"max_arrivals": 200, "max_duration": 600, "max_requests": 100000, "max_in_flight": 1000}}


def rules(issues) -> set:
    return {i.rule for i in issues}


# ── The counting target ──────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Standin:
    def __init__(self):
        self.port, self.second = _free_port(), _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.process = subprocess.Popen([sys.executable, str(ROOT / "tests" / "standin.py"), "--port", str(self.port), "--second", str(self.second)])
        for _ in range(60):
            try:
                self.stats()
                return
            except OSError:
                time.sleep(0.2)
        self.process.kill()
        raise RuntimeError("The counting target did not start.")

    def stats(self, second: bool = False) -> dict:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.second if second else self.port}/_standin/stats", timeout=5) as r:
            return json.loads(r.read())

    def reset(self, **behaviour) -> None:
        for port in (self.port, self.second):
            request = urllib.request.Request(f"http://127.0.0.1:{port}/_standin/reset", data=json.dumps(behaviour).encode(), method="POST")
            urllib.request.urlopen(request, timeout=5).read()


@pytest.fixture(scope="module")
def standin():
    target = Standin()
    yield target
    target.process.kill()
    target.process.wait()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "sim.db")
    yield s
    s.close()


def start(standin, store, tmp_path, s, approver="tester"):
    """Registers the target and plans the scenario. What comes back runs it, through the service and an approval."""
    service = Service(store, EXECUTOR, tmp_path)
    if store.target("standin") is None:
        service.save_target(Actor("Admin One", frozenset({"Admin"}), time.time()), registration(standin.url))
    planned, issues = plan(s, service._target("standin"), EXECUTOR)
    assert planned is not None, [str(i) for i in issues]
    return planned, Approved(service, s)


class Approved:
    def __init__(self, service, s):
        self.service, self.s, self.asked_to_stop = service, s, threading.Event()

    def run(self, planned, approver):
        me, other = Actor("starter", frozenset({"Operator"})), Actor(approver, frozenset({"Operator"}))
        p = self.service.plan(me, self.service.submit(me, yaml.safe_dump(json.loads(canonical_json(self.s))))["digest"])
        self.run_id = self.service.start(me, self.service.approve(other, p["id"], p["binding"])["approval"], p["scenario_digest"])
        return self.service.wait(300)

    def stop(self, reason="Stopped by the operator."):
        self.service._runner.stop(reason)


# ── Compile: the same plan every time, and no code in it (SC06) ──────
@needs_artillery
def test_the_same_scenario_and_seed_compile_to_the_same_plan(tmp_path):
    s, origin = scenario("shop-order-surge"), Origin("http://127.0.0.1:5460")
    limits = effective(s)
    one = EXECUTOR.compile(s, origin, limits, 7, tmp_path / "a")
    two = EXECUTOR.compile(s, origin, limits, 7, tmp_path / "somewhere" / "else")
    assert one.digest == two.digest and one.files == two.files
    for name in one.files:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "somewhere" / "else" / name).read_bytes()
    assert str(tmp_path) not in (tmp_path / "a" / "test.yml").read_text(encoding="utf-8")   # nothing of this machine in the plan
    assert EXECUTOR.compile(s, origin, limits, 8, tmp_path / "c").digest != one.digest


@needs_artillery
def test_two_spellings_of_one_scenario_compile_to_the_same_plan(tmp_path):
    origin = Origin("http://127.0.0.1:5460")
    a, b = scenario("shop-order-surge"), scenario("shop-order-surge-shorthand")
    assert EXECUTOR.compile(a, origin, effective(a), 7, tmp_path / "a").digest == EXECUTOR.compile(b, origin, effective(b), 7, tmp_path / "b").digest


@needs_artillery
@pytest.mark.parametrize("name", ["appendix-a", "shop-order-surge", "shop-bad-input", "shop-browse-steady", "shop-large-payload"])
def test_a_compiled_plan_has_no_code_and_keeps_to_the_target(tmp_path, name):
    s = scenario(name)
    compiled = EXECUTOR.compile(s, Origin("http://127.0.0.1:5460"), effective(s), 1, tmp_path)
    config = yaml.safe_load((tmp_path / "test.yml").read_text(encoding="utf-8"))
    assert config["config"]["target"] == "http://127.0.0.1:5460" and config["config"]["http"]["pool"] > 0
    assert set(config["config"]["plugins"]) <= ALLOWED_PLUGINS
    assert not FORBIDDEN_KEYS & set(config["config"]) and not FORBIDDEN_KEYS & set(config)
    steps = [request for sc in config["scenarios"] for step in sc["flow"] for request in step.values()]
    assert len(steps) == len(s.requests) and all(step["followRedirect"] is False and step["url"].startswith("/") for step in steps)
    assert all(p["maxVusers"] >= EXECUTOR.min_in_flight for p in config["config"]["phases"])
    assert compiled.addresses >= len(s.requests)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(compiled.files)   # configuration and data files, nothing else


def _config():
    return {"config": {"target": "http://127.0.0.1:1", "http": {"pool": 5}, "plugins": {}, "phases": [{"duration": 1, "arrivalRate": 1}]},
            "scenarios": [{"flow": [{"get": {"url": "/x", "followRedirect": False}}]}]}


@pytest.mark.parametrize("change", [
    lambda c: c["config"].update(processor="./hook.js"),
    lambda c: c["config"]["plugins"].update({"publish-metrics": [{"type": "datadog"}]}),
    lambda c: c["config"].update(environments={"prod": {"target": "http://example.invalid"}}),
    lambda c: c["config"].update(variables={"x": 1}),
    lambda c: c["scenarios"][0].update(beforeScenario="hook"),
    lambda c: c["scenarios"][0]["flow"].append({"function": "hook"}),
    lambda c: c["scenarios"][0]["flow"][0]["get"].update(afterResponse="hook"),
    lambda c: c["scenarios"][0]["flow"][0]["get"].pop("followRedirect"),
    lambda c: c["scenarios"][0]["flow"][0]["get"].update(url="/x/{{ $env.SECRET }}"),
    lambda c: c["scenarios"][0]["flow"][0]["get"].update(json={"note": "{{ $processEnvironment.KEY }}"}),
    lambda c: c["config"]["http"].pop("pool"),
])
def test_a_plan_with_code_or_a_way_out_is_refused(change):
    assert_no_code(_config())
    config = _config()
    change(config)
    with pytest.raises(ValueError):
        assert_no_code(config)


def test_a_body_may_use_words_that_are_configuration_keys_elsewhere():
    config = _config()
    config["scenarios"][0]["flow"][0] = {"post": {"url": "/x", "followRedirect": False, "json": {"options": {"function": "x", "variables": [1], "after": "{{ c0 }}"}}}}
    assert_no_code(config)


@pytest.mark.parametrize("path", ["//example.invalid/x", "/\\example.invalid", "http://example.invalid/x", " /x", "/a b", "x"])
def test_an_address_that_is_not_a_path_on_the_target_is_refused(path):
    with pytest.raises(ScopeError):
        Origin("http://127.0.0.1:5460").join(path)


def test_an_origin_is_scheme_host_and_port():
    origin = Origin("http://127.0.0.1:5460")
    assert origin.join("/api/products?x=1") == "http://127.0.0.1:5460/api/products?x=1"
    assert not origin.contains("http://127.0.0.1:5461/x") and not origin.contains("https://127.0.0.1:5460/x") and not origin.contains("http://user@127.0.0.1:5460/x")
    assert origin.is_loopback and not Origin("http://10.1.2.3").is_loopback
    for bad in ("http://127.0.0.1:5460/api", "ftp://127.0.0.1", "http://u:p@127.0.0.1", "127.0.0.1:5460"):
        with pytest.raises(ScopeError):
            Origin(bad)


# ── The planner (FR27, and the limits arithmetic) ────────────────────
def test_a_plan_states_its_limits_and_its_size():
    s = scenario("shop-order-surge")
    planned, issues = plan(s, target_for(s), EXECUTOR)
    assert not issues and planned.limits.max_arrivals == 150 and planned.limits.max_duration == 600
    assert planned.seconds == 360 and planned.expected_requests == expected_requests(s) == 5 * 60 + 62.5 * 120 + 120 * 180
    assert planned.seed == 7 and len(planned.not_evaluable) == 2      # the two Marsad assertions, told before approval


@pytest.mark.parametrize("name", ["shop-mutate-inputs", "shop-find-limit", "shop-large-payload", "shop-bad-input", "shop-full"])
def test_every_section_of_the_protocol_can_be_run(name):
    s = scenario(name, **({"load__phases__1__duration": "30m"} if name == "shop-full" else {}))      # as written it lasts longer than the engine allows
    target = target_for(s)
    if s.credential:
        planned, issues = plan(s, target, EXECUTOR)
        assert planned is None and rules(issues) == {"credential.unknown"}      # one part missing refuses the whole scenario
        target = replace(target, credentials={s.credential: "authorization"})
    planned, issues = plan(s, target, EXECUTOR)
    assert planned is not None, [str(i) for i in issues]


def test_the_planner_refuses_what_does_not_fit():
    s = scenario("shop-order-surge")
    assert "target.address" in rules(plan(s, target_for(s, "http://127.0.0.1:5460/api"), EXECUTOR)[1])
    assert "target.mismatch" in rules(plan(s, Target("another", "http://127.0.0.1:5460", "test"), EXECUTOR)[1])
    assert "target.environment" in rules(plan(s, Target(s.target, "http://127.0.0.1:5460", "staging"), EXECUTOR)[1])
    assert "limits.arrivals" in rules(plan(s, target_for(s, ceiling=Limits(100, 3600, 10**6, 1000)), EXECUTOR)[1])
    assert "limits.duration" in rules(plan(s, target_for(s, ceiling=Limits(500, 120, 10**6, 1000)), EXECUTOR)[1])
    assert "limits.requests" in rules(plan(s, target_for(s, ceiling=Limits(500, 3600, 1000, 1000)), EXECUTOR)[1])
    assert "limits.in_flight" in rules(plan(scenario("shop-order-surge", limits__max_in_flight=1), target_for(s), EXECUTOR)[1])
    assert "limits.arrivals" in rules(plan(scenario("appendix-a"), Target("license-test", "http://127.0.0.1:5460", "test"), EXECUTOR, engine=Limits(300, 3600, 10**7, 1000))[1])
    assert "unsupported.rate" in rules(plan(scenario("shop-browse-steady", load__phases__0__arrivals="2.5/s"), target_for(s), EXECUTOR)[1])
    assert "unsupported.value" in rules(plan(scenario("shop-order-surge", data__cards=["ok", True]), target_for(s), EXECUTOR)[1])


def test_the_effective_limit_is_the_lowest_of_the_three():
    s = scenario("shop-order-surge")
    assert effective(s).max_arrivals == 150                                                    # the scenario's own
    assert effective(s, Limits(90, 3600, 10**6, 1000)).max_arrivals == 90                      # the target's ceiling
    assert effective(s, engine=Limits(60, 300, 10**6, 500)) == Limits(60, 300, 10**6, 500)    # the engine's maximum
    assert effective(s, Limits(10**6, 10**6, 10**9, 10**6)).max_arrivals <= ENGINE_MAX.max_arrivals


# ── Windows: the report and the console say the same ─────────────────
def test_report_and_console_give_the_same_windows():
    exact = from_report(json.loads((FIXTURES / "engine" / "report.json").read_text(encoding="utf-8")))
    reader = ConsoleReader()
    for line in (FIXTURES / "engine" / "console.log").read_text(encoding="utf-8").splitlines():
        reader.feed(line)
    seen = reader.finish()
    assert sum(w.sent for w in exact) == 825 and len(exact) == len(seen)
    for a, b in zip(exact, seen):
        assert (a.sent, a.arrivals, a.codes, a.errors, a.rate) == (b.sent, b.arrivals, b.codes, b.errors, b.rate)
        assert a.response_ms.get("p95") == b.response_ms.get("p95")
        assert {k: v["codes"] for k, v in a.by_request.items()} == {k: v["codes"] for k, v in b.by_request.items()}
        assert abs(a.start_ms % 86_400_000 - b.start_ms % 86_400_000) == 0
    assert set().union(*(w.by_request for w in exact)) == {"r0", "r1", "r2", "r3"}


# ── Assertions, on windows made by hand ──────────────────────────────
def window(start_s: int, sent: int, errors: int = 0, rejected: int = 0, p95: float = 10.0, seconds: int = 10, timeouts: int = 0) -> Window:
    w = Window(start_s * 1000, start_s * 1000, (start_s + seconds) * 1000, arrivals=sent, sent=sent, rate=sent / seconds)
    ok = sent - errors - rejected - timeouts
    w.codes = {k: v for k, v in (("200", ok), ("500", errors), ("404", rejected)) if v}
    w.errors = {"ETIMEDOUT": timeouts} if timeouts else {}
    w.response_ms = {"p50": p95 / 2, "p95": p95, "p99": p95 * 2, "count": sent}
    w.by_request = {"r0": {"codes": dict(w.codes), "errors": dict(w.errors), "response_ms": dict(w.response_ms)}}
    return w


def judged(system: list, windows: list, phases=(("calm", "10/s", "30s"), ("push", "40/s", "30s"))):
    data = yaml.safe_load((FIXTURES / "valid" / "shop-browse-steady.yaml").read_text(encoding="utf-8"))
    data["load"] = {"profile": "spike", "phases": [{"name": n, "arrivals": r, "duration": d} for n, r, d in phases]}
    data["requests"] = [{"name": "browse", "call": "GET /api/products"}]
    data["assert"]["system"] = system
    data["limits"] = {"max_arrivals": "40/s", "max_duration": "1m"}
    result = validate_data(data)
    assert result.ok, [str(i) for i in result.issues]
    return assertions.evaluate_system(result.scenario, windows, {0: "r0"})


CALM = [window(0, 100), window(10, 100), window(20, 100)]
PUSH = [window(30, 400, errors=200, p95=900), window(40, 400, errors=200, p95=900), window(50, 400, errors=180)]


def test_an_assertion_fails_at_the_first_window_that_breaks_it():
    results, breach = judged(["error_rate < 5%"], CALM + PUSH)
    assert results[0].outcome == "failed" and results[0].evidence["window_start_ms"] == 30_000 and results[0].evidence["measured"] == 50.0
    assert breach == 30_000


def test_above_its_bound_an_assertion_says_nothing():
    results, breach = judged(["error_rate < 1% up to 15/s", "p95 < 500ms during calm", "p95 < 500ms during push"], CALM + PUSH)
    assert [r.outcome for r in results] == ["passed", "passed", "failed"] and breach == 30_000


def test_a_window_that_straddles_two_phases_is_left_out_of_a_bounded_assertion():
    mixed = [window(0, 100), window(10, 100), window(25, 130, errors=20), window(35, 400, errors=200)]   # 25 to 35 s spans the change at 30 s
    results, _ = judged(["error_rate < 1% up to 15/s", "error_rate < 1% during calm", "error_rate < 1%"], mixed)
    assert [r.outcome for r in results] == ["passed", "passed", "failed"]


def test_too_little_to_judge_is_not_evaluable_never_passed():
    results, breach = judged(["error_rate < 1%", "p95 < 500ms during push", "error_rate < 1% up to 1/s"], [window(0, 5, errors=1), window(10, 12)])
    assert [r.outcome for r in results] == ["not_evaluable"] * 3 and breach is None
    assert assertions.run_outcome(results) == "inconclusive"
    assert [r.outcome for r in judged(["error_rate < 1%"], [])[0]] == ["not_evaluable"]


def test_rates_are_judged_per_named_request_and_timeouts_are_counted():
    windows = [window(0, 100, rejected=100), window(10, 100, rejected=97, timeouts=3)]
    results, _ = judged(["rejected_rate >= 99% for browse", "timeouts <= 2", "timeouts <= 3", "rejected_rate >= 96%"], windows)
    assert [r.outcome for r in results] == ["failed", "failed", "passed", "passed"]
    assert results[0].evidence["window_start_ms"] == 10_000


def test_the_run_outcome_follows_the_table():
    r = assertions.Result
    assert assertions.run_outcome([r({}, "passed"), r({}, "passed")]) == "passed"
    assert assertions.run_outcome([r({}, "passed"), r({}, "not_evaluable")]) == "inconclusive"
    assert assertions.run_outcome([r({}, "failed"), r({}, "not_evaluable")]) == "failed"


def make_run(store, run_id: str):
    """A run taken straight from the store, with the plan and the approval it needs."""
    store.save_scenario("d" * 64, "{}", "person")
    if store.target("standin") is None:
        store.save_target("standin", {"id": "standin"}, "tester", None)
    store.save_plan({"id": f"p-{run_id}", "scenario_digest": "d" * 64, "target_id": "standin", "target_revision": 1, "binding": "b", "requested_by": "tester"})
    store.save_approval(f"a-{run_id}", f"p-{run_id}", "b", "tester", time.time() + 60)
    return store.create_run(run_id, "d" * 64, "standin", "http://127.0.0.1:1", 1, {}, f"a-{run_id}", "x", 1)


# ── The store and the audit chain (FR43) ─────────────────────────────
def test_results_and_audit_are_write_once(store):
    store.save_scenario("d" * 64, "{}", "person")
    assert make_run(store, "run-1") is None
    store.audit("tester", "run.approved", "run-1", {"a": 1})
    store.audit("engine", "run.ended", "run-1", {"outcome": "passed"})
    store.save_windows("run-1", "report", [{"start_ms": 1, "sent": 2}])
    assert store.verify_audit() == (True, 3)
    for statement in ("UPDATE audit SET actor = 'someone'", "DELETE FROM audit", "DELETE FROM windows", "UPDATE scenarios SET canonical = '{}'"):
        with pytest.raises(sqlite3.IntegrityError):
            store._db.execute(statement)


def test_a_changed_audit_entry_breaks_the_chain(tmp_path):
    store = Store(tmp_path / "sim.db")
    for i in range(4):
        store.audit("tester", "act", f"run-{i}", {"n": i})
    store.close()
    raw = sqlite3.connect(tmp_path / "sim.db")          # someone with the file, working around the store
    raw.execute("DROP TRIGGER audit_no_update")
    raw.execute("UPDATE audit SET detail = '{\"n\":99}' WHERE id = 2")
    raw.commit()
    raw.close()
    assert Store(tmp_path / "sim.db").verify_audit() == (False, 2)


def test_one_run_at_a_time_and_a_dead_run_is_recorded_not_resumed(store, tmp_path):
    store.save_scenario("d" * 64, "{}", "person")
    assert make_run(store, "run-1") is None
    assert make_run(store, "run-2")[0] == "busy"
    other = Store(tmp_path / "sim.db")                  # a second engine on the same store
    assert other.recover() == [] and other.run("run-1")["state"] == "starting"      # the run is alive: left alone
    assert make_run(other, "run-4")[0] == "busy"
    store.close()                                       # the first engine is gone, its run never ended
    assert other.recover() == ["run-1"] and other.run("run-1")["outcome"] == "aborted"
    assert make_run(other, "run-3") is None


def test_several_engines_can_write_the_audit_without_breaking_the_chain(tmp_path):
    Store(tmp_path / "sim.db").close()
    code = "import sys\nfrom sim_agent.store.db import Store\ns = Store(sys.argv[1])\nfor i in range(100): s.audit('p', 'act', str(i))"
    writers = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "sim.db")], cwd=ROOT) for _ in range(3)]
    assert [w.wait(timeout=90) for w in writers] == [0, 0, 0]
    assert Store(tmp_path / "sim.db").verify_audit() == (True, 300)


# ── Faults found in the second review of S2 ──────────────────────────
@pytest.mark.parametrize("request_, rule", [
    ({"call": "POST /x", "body": {"{{ $env.SECRET }}": 1}}, "template.key"),
    ({"call": "POST /x", "body": {"a": [{"{{ $env.SECRET }}": 1}]}}, "template.key"),
    ({"call": "GET /x", "query": {"{{ $env.SECRET }}": 1}}, "query.name"),
])
def test_a_template_cannot_hide_in_a_field_name(request_, rule):
    data = yaml.safe_load((FIXTURES / "valid" / "shop-browse-steady.yaml").read_text(encoding="utf-8"))
    data["requests"] = [request_]
    assert rule in rules(validate_data(data).issues)
    config = _config()                                  # and the compiled plan refuses it by itself
    config["scenarios"][0]["flow"][0]["get"].update({"json": {"{{ $env.SECRET }}": 1}})
    with pytest.raises(ValueError):
        assert_no_code(config)


@needs_artillery
def test_the_load_process_gets_none_of_the_engines_secrets(tmp_path, monkeypatch):
    import sim_agent.executors.artillery as module
    monkeypatch.setenv("SIM_TEST_SECRET", "x")
    seen = {}
    monkeypatch.setattr(module, "Child", lambda arguments, cwd, env, *rest: seen.update(env))
    s = scenario("short-mix", "engine")
    EXECUTOR.start(EXECUTOR.compile(s, Origin("http://127.0.0.1:5460"), effective(s), 1, tmp_path), print)
    assert "SIM_TEST_SECRET" not in seen and seen["ARTILLERY_DISABLE_TELEMETRY"] == "true" and "PATH" in {k.upper() for k in seen}


@needs_artillery
@pytest.mark.parametrize("name", ["numbers.csv", "text.csv", "test.yml"])
def test_a_file_changed_after_the_check_is_not_run(tmp_path, name):
    s = scenario("short-mix", "engine")
    compiled = EXECUTOR.compile(s, Origin("http://127.0.0.1:5460"), effective(s), 1, tmp_path)
    (tmp_path / name).write_bytes((tmp_path / name).read_bytes() + b"\n")
    with pytest.raises(RuntimeError):
        EXECUTOR.start(compiled, print)


@needs_artillery
def test_every_value_that_can_reach_a_path_is_checked(tmp_path):
    ids = list(range(1000))
    s = scenario("short-mix", "engine", data={"a": ids, "b": ids}, requests=[{"call": "GET /x/{p}/{q}", "params": {"p": "{{pick(a)}}", "q": "{{pick(b)}}"}}],
                 **{"assert": {"system": ["timeouts <= 0"]}})
    assert EXECUTOR.compile(s, Origin("http://127.0.0.1:5460"), effective(s), 1, tmp_path).addresses == 1 + 999 + 999


def test_in_a_ramp_the_bound_is_the_highest_rate_a_window_reaches():
    data = yaml.safe_load((FIXTURES / "valid" / "shop-browse-steady.yaml").read_text(encoding="utf-8"))
    data["load"] = {"profile": "ramp", "phases": [{"name": "rise", "from": "10/s", "to": "40/s", "over": "30s"}]}
    data["assert"]["system"] = ["error_rate < 1% up to 20/s", "error_rate < 1% up to 25/s", "error_rate < 1% up to 30/s"]
    data["limits"] = {"max_arrivals": "40/s", "max_duration": "1m"}
    windows = [window(0, 150), window(10, 250, errors=50), window(20, 350)]        # 10 to 20/s, 20 to 30/s (average 25), 30 to 40/s
    results, _ = assertions.evaluate_system(validate_data(data).scenario, windows, {0: "r0"})
    assert [r.outcome for r in results] == ["passed", "passed", "failed"]


# ── The load cannot outlive the engine (FR24) ────────────────────────
def test_when_the_engine_dies_its_child_dies():
    parent = subprocess.Popen([sys.executable, "-c", (
        "import os, sys, time\n"
        "from sim_agent.executors.process import Child\n"
        "child = Child([sys.executable, '-c', 'import time; time.sleep(120)'], '.', dict(os.environ))\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(1)\n"
        "os._exit(1)\n")], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    pid = int(parent.stdout.readline())
    assert psutil.pid_exists(pid)
    parent.wait(timeout=20)
    deadline = time.time() + 5
    while psutil.pid_exists(pid) and time.time() < deadline:
        time.sleep(0.1)
    assert not psutil.pid_exists(pid)


# ── Runs against the counting target ─────────────────────────────────
@needs_artillery
def test_a_run_ends_in_a_verdict_and_its_record_matches_what_the_target_received(standin, store, tmp_path):
    """The S2 gate and SIM-SC14."""
    standin.reset()
    s = scenario("short-mix", "engine")
    planned, runner = start(standin, store, tmp_path, s)
    result = runner.run(planned, "tester")
    seen = standin.stats()
    assert result.outcome == "passed", (result.reason, [r.to_dict() for r in result.system])
    assert [r.outcome for r in result.system] == ["passed"] * 4

    # What the engine says it sent is what the target received, in all and phase by phase.
    record = result.stimulus
    assert record["asked"] == planned.expected_requests == 825 and record["complete"]
    assert record["sent"] == 825 and seen["total"] == 825 + 1                      # and the one precondition check
    assert record["answers"] == {"200": sum(v for k, v in seen["by_path"].items() if k.startswith("GET /api")) - 1, "201": seen["by_path"]["POST /api/orders"], "404": seen["by_path"]["GET /missing"]}
    load = [(tenth / 10, n) for tenth, n in seen["by_tenth"]]
    first = record["first_request_ms"] / 1000
    for phase in record["phases"]:
        begin, end = first + phase["offset_seconds"], first + phase["offset_seconds"] + phase["seconds"]
        received = sum(n for second, n in load if begin <= second + 0.05 < end)
        assert abs(received - phase["asked"]) <= max(0.05 * phase["asked"], 6), (phase["name"], received, phase["asked"])

    # Nothing left the target, and the run is recorded whole.
    assert standin.stats(second=True)["total"] == 0 and set(seen["agents"]) == {"marsad-sim-agent/0.1"}
    stored = store.run(result.run_id)
    assert stored["outcome"] == "passed" and stored["state"] == "ended" and stored["compiled_digest"] and stored["approver"] == "tester"
    assert sum(w["sent"] for w in store.windows(result.run_id)) == 825 and store.windows(result.run_id)[0]["source"] == "report"
    assert len(store.verdicts(result.run_id)) == 4 and store.stimulus(result.run_id)["run"] == result.run_id
    actions = [e["action"] for e in store.audit_entries(result.run_id)]
    assert actions == ["run.started", "precondition.checked", "load.started", "load.ended", "run.ended"]
    assert store.verify_audit()[0]
    assert sorted(p.name for p in (tmp_path / "runs" / result.run_id).iterdir()) == ["console.log", "numbers.csv", "report.json", "test.yml", "text.csv"]


@needs_artillery
def test_a_failing_target_gives_a_failed_assertion_with_the_window_that_broke_it(standin, store, tmp_path):
    """The second half of the S2 gate."""
    standin.reset(fail_above=20)        # answers 503 to anything beyond 20 requests in a second
    s = scenario("short-mix", "engine", **{
        "precondition": [],
        "load": {"profile": "spike", "phases": [{"name": "calm", "arrivals": "10/s", "duration": "25s"}, {"name": "push", "arrivals": "40/s", "duration": "25s"}]},
        "requests": [{"name": "browse", "call": "GET /api/products"}],
        "assert": {"system": ["error_rate < 1% during calm", "error_rate < 1% up to 15/s", "error_rate < 5%", "p95 < 500ms"]},
        "limits": {"max_arrivals": "40/s", "max_duration": "1m"},
        "data": {},
    })
    planned, runner = start(standin, store, tmp_path, s)
    result = runner.run(planned, "tester")
    assert result.outcome == "failed"
    assert [r.outcome for r in result.system] == ["passed", "passed", "failed", "passed"], [r.to_dict() for r in result.system]
    broke = result.system[2]
    assert broke.evidence["rate"] > 10 and broke.evidence["measured"] > 5 and broke.evidence["sample"] >= assertions.MIN_SAMPLE
    assert result.first_breach_ms == broke.evidence["window_start_ms"]
    push_starts = result.stimulus["first_request_ms"] + 25_000
    assert broke.evidence["window_start_ms"] >= push_starts - 10_000          # the window that holds the start of the push, or a later one
    assert result.stimulus["answers"].get("503", 0) > 300 and store.run(result.run_id)["outcome"] == "failed"


@needs_artillery
def test_stop_ends_the_load_and_a_second_run_is_refused_meanwhile(standin, store, tmp_path):
    standin.reset()
    s = scenario("short-mix", "engine", **{
        "precondition": [], "data": {},
        "load": {"profile": "steady", "phases": [{"name": "long", "arrivals": "20/s", "duration": "90s"}]},
        "requests": [{"call": "GET /api/products"}],
        "assert": {"system": ["error_rate < 1%"]},
        "limits": {"max_arrivals": "20/s", "max_duration": "2m"},
    })
    planned, runner = start(standin, store, tmp_path, s)
    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(result=runner.run(planned, "tester")))
    thread.start()
    deadline = time.time() + 40
    while standin.stats()["total"] < 150 and time.time() < deadline:
        time.sleep(0.25)
    assert standin.stats()["total"] >= 150, "the load did not start"
    with pytest.raises(Refused) as busy:
        runner.run(planned, "someone-else")
    assert busy.value.code == "busy"

    stopped_at = time.time()
    runner.stop("Stopped by the test.")
    thread.join(timeout=60)
    assert not thread.is_alive()
    after_stop = standin.stats()
    time.sleep(6)
    later = standin.stats()
    assert later["total"] == after_stop["total"]                       # nothing arrived after the stop returned
    assert later["last_at"] <= stopped_at + 5                          # and nothing new later than 5 seconds after it was asked
    result = box["result"]
    assert result.outcome == "stopped" and result.reason == "Stopped by the test." and result.stimulus["stopped_at"] >= stopped_at
    assert result.stimulus["complete"] is False and result.stimulus["measured_from"] == "console"
    assert store.run(result.run_id)["outcome"] == "stopped" and later["total"] < 20 * 90
    assert [e["action"] for e in store.audit_entries(result.run_id)][-1] == "run.ended"


@needs_artillery
def test_a_failed_precondition_sends_no_load(standin, store, tmp_path):
    standin.reset()
    s = scenario("short-mix", "engine", precondition=[{"call": "GET /missing", "expect": 200}])
    planned, runner = start(standin, store, tmp_path, s)
    result = runner.run(planned, "tester")
    assert result.outcome == "not_started" and "404" in result.reason
    assert standin.stats()["total"] == 1 and standin.stats()["by_path"] == {"GET /missing": 1}
    assert store.run(result.run_id)["outcome"] == "not_started" and not (tmp_path / "runs" / result.run_id / "console.log").exists()


@needs_artillery
def test_the_large_payload_pattern_sends_bodies_of_the_stated_size(standin, store, tmp_path):
    standin.reset()
    s = scenario("short-mix", "engine", **{
        "precondition": [], "data": {},
        "load": {"profile": "steady", "phases": [{"name": "steady", "arrivals": "5/s", "duration": "12s"}]},
        "requests": [{"call": "GET /api/products"}],
        "stress": {"pattern": "large-payload", "call": "POST /api/upload", "size": "64KB", "rate": "4/s", "during": "steady"},
        "assert": {"system": ["timeouts <= 0"]},
        "limits": {"max_arrivals": "10/s", "max_duration": "1m"},
    })
    planned, runner = start(standin, store, tmp_path, s)
    assert planned.expected_requests == 60 + 48
    result = runner.run(planned, "tester")
    seen = standin.stats()
    uploads = [r for r in seen["first"] if r["path"] == "/api/upload"]
    assert result.outcome == "passed" and result.stimulus["stress"]["sent"] == len(uploads) == seen["by_path"]["POST /api/upload"]
    assert 40 <= len(uploads) <= 48 and {r["bytes"] for r in uploads} == {64 * 1024}
    assert result.stimulus["stress"]["statuses"] == {"201": len(uploads)} and seen["by_path"]["GET /api/products"] == 60
    assert standin.stats(second=True)["total"] == 0


@needs_artillery
def test_a_redirect_to_another_address_is_not_followed(standin, store, tmp_path):
    standin.reset()
    s = scenario("short-mix", "engine", **{
        "precondition": [{"call": "GET /redirect", "expect": 302}], "data": {},
        "load": {"profile": "steady", "phases": [{"name": "steady", "arrivals": "5/s", "duration": "5s"}]},
        "requests": [{"call": "GET /redirect"}],
        "assert": {"system": ["timeouts <= 0"]},
        "limits": {"max_arrivals": "10/s", "max_duration": "1m"},
    })
    planned, runner = start(standin, store, tmp_path, s)
    result = runner.run(planned, "tester")
    assert result.stimulus["answers"] == {"302": 25} and standin.stats()["total"] == 26
    assert standin.stats(second=True)["total"] == 0


@needs_artillery
def test_load_that_could_not_be_delivered_is_never_a_pass(standin, store, tmp_path):
    standin.reset(slow_ms=2000)
    s = scenario("short-mix", "engine", **{
        "precondition": [], "data": {},
        "load": {"profile": "steady", "phases": [{"name": "push", "arrivals": "60/s", "duration": "10s"}]},
        "requests": [{"call": "GET /api/products"}],
        "assert": {"system": ["timeouts <= 0"]},
        "limits": {"max_arrivals": "60/s", "max_duration": "1m", "max_in_flight": 30},
    })
    planned, runner = start(standin, store, tmp_path, s)
    result = runner.run(planned, "tester")
    assert result.stimulus["skipped"] > 200 and [r.outcome for r in result.system] == ["passed"]
    assert result.outcome == "inconclusive" and "of the 600 requests" in result.reason


@needs_artillery
def test_teardown_fills_its_templates_and_is_skipped_after_a_stop(standin, store, tmp_path):
    standin.reset()
    changes = {
        "precondition": [], "data": {"ids": [7, 8]}, "teardown": [{"call": "POST /api/clean", "body": {"id": "{{seq(ids)}}"}}],
        "requests": [{"call": "GET /api/products"}], "assert": {"system": ["timeouts <= 0"]},
        "limits": {"max_arrivals": "20/s", "max_duration": "2m"},
    }
    short = scenario("short-mix", "engine", **changes, load={"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "3s"}]})
    planned, runner = start(standin, store, tmp_path, short)
    assert runner.run(planned, "tester").outcome == "passed"
    assert [r["body"] for r in standin.stats()["first"] if r["path"] == "/api/clean"] == ['{"id":7}']

    standin.reset()
    long = scenario("short-mix", "engine", **changes, load={"profile": "steady", "phases": [{"name": "main", "arrivals": "20/s", "duration": "60s"}]})
    planned, runner = start(standin, store, tmp_path, long)
    threading.Thread(target=lambda: (time.sleep(6), runner.stop()), daemon=True).start()
    result = runner.run(planned, "tester")
    assert result.outcome == "stopped" and "POST /api/clean" not in standin.stats()["by_path"]
    assert "teardown.skipped" in [e["action"] for e in store.audit_entries(result.run_id)]


@needs_artillery
def test_the_cap_on_requests_in_flight_covers_the_stress_pattern(standin, store, tmp_path):
    changes = {
        "precondition": [], "data": {}, "requests": [{"call": "GET /api/products"}], "assert": {"system": ["timeouts <= 0"]},
        "load": {"profile": "steady", "phases": [{"name": "main", "arrivals": "40/s", "duration": "6s"}]},
        "stress": {"pattern": "large-payload", "call": "POST /u", "size": "1KB", "rate": "20/s"},
    }
    tight = scenario("short-mix", "engine", **changes, limits={"max_arrivals": "60/s", "max_duration": "1m", "max_in_flight": EXECUTOR.min_in_flight + 10})
    assert "limits.in_flight" in rules(plan(tight, target_for(tight), EXECUTOR)[1])
    standin.reset(slow_ms=4000)
    s = scenario("short-mix", "engine", **changes, limits={"max_arrivals": "60/s", "max_duration": "1m", "max_in_flight": 50})
    planned, runner = start(standin, store, tmp_path, s)
    runner.run(planned, "tester")
    assert 30 < standin.stats()["max_in_flight"] <= 50


@needs_artillery
def test_a_target_that_answers_nothing_never_passes(standin, store, tmp_path):
    s = scenario("short-mix", "engine", precondition=[], data={}, requests=[{"call": "GET /x"}],
                 load={"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "4s"}]}, **{"assert": {"system": ["timeouts <= 0"]}})
    class Dead:
        url = f"http://127.0.0.1:{_free_port()}"
    planned, runner = start(Dead, store, tmp_path, s)
    result = runner.run(planned, "tester")
    assert result.outcome == "inconclusive" and "answered none" in result.reason


def test_a_target_that_drips_its_answer_cannot_hold_the_engine():
    from sim_agent.connectors.http import Sender
    server = socket.create_server(("127.0.0.1", 0))

    def drip():
        while True:
            connection, _ = server.accept()
            def one(c=connection):
                try:
                    for byte in b"HTTP/1.1 200 OK\r\nX-Long: " + b"x" * 100:
                        c.sendall(bytes([byte]))
                        time.sleep(0.3)
                except OSError:
                    pass
            threading.Thread(target=one, daemon=True).start()

    threading.Thread(target=drip, daemon=True).start()
    sender, halt, began = Sender(Origin(f"http://127.0.0.1:{server.getsockname()[1]}"), timeout=2), threading.Event(), time.time()
    assert sender.send("GET", "/x").error == "timeout" and time.time() - began < 3
    threading.Timer(0.5, halt.set).start()
    began = time.time()
    assert sender.send("GET", "/x", halt=halt).error == "stopped" and time.time() - began < 1.5


@needs_artillery
def test_a_stop_during_teardown_sends_no_further_step(standin, store, tmp_path):
    standin.reset(slow_ms=1000)
    s = scenario("short-mix", "engine", precondition=[], data={}, requests=[{"call": "GET /x"}], teardown=[{"call": "POST /clean"}] * 10,
                 load={"profile": "steady", "phases": [{"name": "main", "arrivals": "5/s", "duration": "3s"}]}, **{"assert": {"system": ["timeouts <= 0"]}})
    planned, runner = start(standin, store, tmp_path, s)

    def stop_in_teardown():
        while not standin.stats()["by_path"].get("POST /clean"):
            time.sleep(0.1)
        runner.stop()
    threading.Thread(target=stop_in_teardown, daemon=True).start()
    result = runner.run(planned, "tester")
    time.sleep(1.5)
    assert standin.stats()["by_path"]["POST /clean"] <= 2
    assert "teardown.skipped" in [e["action"] for e in store.audit_entries(result.run_id)]
