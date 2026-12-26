"""S0.4: what Artillery can do from configuration alone, measured against the counting target.

    python trials/artillery_trial.py            all parts
    python trials/artillery_trial.py features   one part: features, redirect, timeout, cap, startup, live, rates

It starts the counting target on two spare loopback ports and Artillery as a child process, and stops
both when it ends. It touches nothing else on the machine. Telemetry is off for every run. Results are
printed and written to trials/results/artillery-<part>.json.

Each part writes an Artillery configuration with no processor, no custom function and no plugin that
loads code. That is the point of the trial: every feature the protocol needs must work this way.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import psutil
import yaml

ROOT = Path(__file__).resolve().parent.parent
ARTILLERY = ROOT / "tools" / "artillery" / "node_modules" / "artillery" / "bin" / "run"
WORK = ROOT / "trials" / "work"
RESULTS = ROOT / "trials" / "results"
PORT, SECOND = 5460, 5461
TARGET = f"http://127.0.0.1:{PORT}"
ENV = {**os.environ, "ARTILLERY_DISABLE_TELEMETRY": "true", "NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "FORCE_COLOR": "0"}


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def reset(behaviour: dict | None = None) -> None:
    for port in (PORT, SECOND):
        request = urllib.request.Request(f"http://127.0.0.1:{port}/_standin/reset", data=json.dumps(behaviour or {}).encode(), method="POST")
        urllib.request.urlopen(request, timeout=5).read()


def stats(port: int = PORT) -> dict:
    return get(f"http://127.0.0.1:{port}/_standin/stats")


class Target:
    def __enter__(self):
        self.process = subprocess.Popen([sys.executable, str(ROOT / "tests" / "standin.py"), "--port", str(PORT), "--second", str(SECOND)])
        for _ in range(50):
            try:
                stats()
                return self
            except OSError:
                time.sleep(0.2)
        self.process.kill()
        raise RuntimeError("The counting target did not start.")

    def __exit__(self, *_):
        self.process.kill()
        self.process.wait()


def run(name: str, config: dict, rows: list[list] | None = None, watch: bool = False) -> dict:
    """Runs one configuration. Returns the report, the console lines with their arrival times, and what was seen of the process."""
    folder = WORK / name
    folder.mkdir(parents=True, exist_ok=True)
    if rows is not None:
        (folder / "rows.csv").write_text("\n".join(",".join(str(v) for v in row) for row in rows) + "\n", encoding="utf-8")
    (folder / "test.yml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    report = folder / "report.json"
    report.unlink(missing_ok=True)
    started = time.time()
    process = subprocess.Popen(["node", str(ARTILLERY), "run", "test.yml", "--output", "report.json"], cwd=folder, env=ENV,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    lines: list = []
    seen = {"remote": set(), "samples": 0, "cpu": [], "children": set(), "report_during_run": False}

    def read():
        for line in process.stdout:
            lines.append((round(time.time() - started, 2), line.rstrip()))

    def observe():
        try:
            parent = psutil.Process(process.pid)
            parent.cpu_percent(None)
            while process.poll() is None:
                family = [parent] + parent.children(recursive=True)
                seen["children"].update(p.name() for p in family[1:])
                for p in family:
                    try:
                        for c in p.net_connections(kind="inet"):
                            if c.raddr and c.raddr.ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                                seen["remote"].add(f"{c.raddr.ip}:{c.raddr.port}")
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                seen["samples"] += 1
                if seen["samples"] % 10 == 0:
                    try:
                        seen["cpu"].append(round(sum(p.cpu_percent(None) for p in family), 0))
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                if report.exists():
                    seen["report_during_run"] = True
                time.sleep(0.1)
        except psutil.NoSuchProcess:
            pass

    threads = [threading.Thread(target=read, daemon=True)] + ([threading.Thread(target=observe, daemon=True)] if watch else [])
    for t in threads:
        t.start()
    code = process.wait(timeout=600)
    for t in threads:
        t.join(timeout=5)
    seen["remote"], seen["children"] = sorted(seen["remote"]), sorted(seen["children"])
    return {"exit": code, "seconds": round(time.time() - started, 1), "lines": lines, "seen": seen,
            "report": json.loads(report.read_text(encoding="utf-8")) if report.exists() else None}


def base(phases: list, scenarios: list, **config) -> dict:
    return {"config": {"target": TARGET, "phases": phases, **config}, "scenarios": scenarios}


def counters(result: dict) -> dict:
    return (result["report"] or {}).get("aggregate", {}).get("counters", {})


def save(part: str, data: dict) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"artillery-{part}.json").write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")


# ── Parts ────────────────────────────────────────────────────────────
def features() -> dict:
    """Arrival phases, a ramp, weighted scenarios, data rows read in order, JSON bodies."""
    reset()
    rows = [[1000 + i, ["basic", "standard", "premium"][i % 3]] for i in range(40)]
    config = base(
        [{"name": "warm", "duration": 10, "arrivalRate": 5}, {"name": "ramp", "duration": 10, "arrivalRate": 5, "rampTo": 40},
         {"name": "hold", "duration": 10, "arrivalRate": 40}],
        [{"name": "browse", "weight": 3, "flow": [{"get": {"url": "/api/products/{{ id }}", "followRedirect": False}}]},
         {"name": "order", "weight": 1, "flow": [{"post": {"url": "/api/orders", "followRedirect": False, "json": {"plan": "{{ plan }}", "id": "{{ id }}", "quantity": 2, "gift": True}}}]}],
        payload={"path": "rows.csv", "fields": ["id", "plan"], "order": "sequence"}, http={"timeout": 5})
    result = run("features", config, rows)
    seen = stats()
    start = seen["by_second"][0][0] if seen["by_second"] else 0
    per_second = {s - start: n for s, n in seen["by_second"]}
    browse = sum(n for path, n in seen["by_path"].items() if path.startswith("GET /api/products/"))
    order = seen["by_path"].get("POST /api/orders", 0)
    ids = [int(r["path"].rsplit("/", 1)[1]) if r["method"] == "GET" else int(json.loads(r["body"])["id"]) for r in seen["first"][:40]]
    out = {
        "exit": result["exit"], "target_total": seen["total"], "expected_total": 5 * 10 + (5 + 40) / 2 * 10 + 40 * 10,
        "per_second_warm": [per_second.get(i, 0) for i in range(1, 9)],
        "per_second_ramp": [per_second.get(i, 0) for i in range(10, 20)],
        "per_second_hold": [per_second.get(i, 0) for i in range(21, 29)],
        "browse": browse, "order": order, "browse_share": round(browse / max(1, browse + order), 3),
        "first_ids": ids, "ids_in_file_order": ids == [1000 + i for i in range(len(ids))],
        "first_post_body": next((r["body"] for r in seen["first"] if r["method"] == "POST"), None),
        "agents": seen["agents"], "report_counters": counters(result),
        "console_tail": [line for _, line in result["lines"][-6:]],
    }
    save("features", out)
    return out


def redirect() -> dict:
    """A redirect to another address is not followed when the request says so. And what the default is."""
    out = {}
    for label, flow in (("flag_off", {"get": {"url": "/redirect", "followRedirect": False}}), ("default", {"get": {"url": "/redirect"}})):
        reset()
        result = run(f"redirect-{label}", base([{"duration": 4, "arrivalRate": 5}], [{"flow": [flow]}]))
        out[label] = {"target": stats()["total"], "second_listener": stats(SECOND)["total"], "codes": {k: v for k, v in counters(result).items() if k.startswith("http.codes")}}
    save("redirect", out)
    return out


def timeout() -> dict:
    """A request timeout set in configuration ends a slow request and counts it."""
    reset()
    result = run("timeout", base([{"duration": 5, "arrivalRate": 4}], [{"flow": [{"get": {"url": "/slow?ms=3000", "followRedirect": False}}]}], http={"timeout": 1}))
    out = {"seconds": result["seconds"], "counters": {k: v for k, v in counters(result).items() if k.startswith(("errors", "http.codes", "vusers", "http.requests"))}}
    save("timeout", out)
    return out


def cap() -> dict:
    """A cap on concurrent virtual users holds when the target is slow, and the excess is dropped and counted."""
    reset()
    result = run("cap", base([{"duration": 10, "arrivalRate": 50, "maxVusers": 10}], [{"flow": [{"get": {"url": "/slow?ms=1000", "followRedirect": False}}]}], http={"timeout": 5}))
    seen = stats()
    out = {"asked": 500, "target_total": seen["total"], "max_in_flight_at_target": seen["max_in_flight"],
           "counters": {k: v for k, v in counters(result).items() if k.startswith(("vusers", "http.requests", "errors"))}}
    # The same with a cap well above the number of worker threads Artillery starts.
    reset()
    result = run("cap-100", base([{"duration": 10, "arrivalRate": 200, "maxVusers": 100}], [{"flow": [{"get": {"url": "/slow?ms=1000", "followRedirect": False}}]}], http={"timeout": 5}))
    seen = stats()
    out["cap_100"] = {"asked": 2000, "target_total": seen["total"], "max_in_flight_at_target": seen["max_in_flight"],
                      "counters": {k: v for k, v in counters(result).items() if k.startswith(("vusers", "http.requests", "errors"))}}
    save("cap", out)
    return out


def startup() -> dict:
    """How long Artillery takes from process start to its first request, plain and with the metrics publisher."""
    out = {}
    plain = base([{"duration": 5, "arrivalRate": 5}], [{"flow": [{"get": {"url": "/api/products", "followRedirect": False}}]}])
    statsd = _Statsd()
    statsd.start()
    with_publisher = base([{"duration": 5, "arrivalRate": 5}], [{"flow": [{"get": {"url": "/api/products", "followRedirect": False}}]}],
                          plugins={"publish-metrics": [{"type": "statsd", "host": "127.0.0.1", "port": statsd.port, "prefix": "sim."}]})
    for label, config in (("plain", plain), ("plain_again", plain), ("with_statsd_publisher", with_publisher)):
        reset()
        began = time.time()
        result = run(f"startup-{label}", config)
        first = stats()["first_at"]
        out[label] = {"to_first_request_seconds": first and round(first - began, 1), "run_seconds": result["seconds"],
                      "to_phase_started_line": next((t for t, line in result["lines"] if line.startswith("Phase started")), None)}
    statsd.stop()
    save("startup", out)
    return out


def live() -> dict:
    """Ten-second figures while a run is in progress: when console lines arrive, when the report file appears, what a period holds."""
    reset()
    listener = _Statsd()
    listener.start()
    config = base([{"duration": 35, "arrivalRate": 20}],
                  [{"name": "ok", "weight": 4, "flow": [{"get": {"url": "/api/products", "followRedirect": False}}]},
                   {"name": "bad", "weight": 1, "flow": [{"get": {"url": "/boom", "followRedirect": False}}]}],
                  plugins={"metrics-by-endpoint": {"useOnlyRequestNames": False}, "publish-metrics": [{"type": "statsd", "host": "127.0.0.1", "port": listener.port, "prefix": "sim"}]})
    result = run("live", config, watch=True)
    listener.stop()
    marks = [(t, line) for t, line in result["lines"] if "Metrics for period" in line or "Summary report" in line or "All VUs finished" in line]
    report = result["report"] or {}
    intermediate = report.get("intermediate", [])
    first = intermediate[0] if intermediate else {}
    out = {
        "run_seconds": result["seconds"], "console_period_marks": marks,
        "report_file_seen_before_exit": result["seen"]["report_during_run"],
        "periods_in_report": len(intermediate),
        "period_keys": sorted(first.keys()),
        "period_counters": first.get("counters"), "period_rates": first.get("rates"),
        "period_summaries": {k: {m: v for m, v in s.items() if m in ("min", "max", "median", "p50", "p95", "p99", "count")} for k, s in (first.get("summaries") or {}).items()},
        "period_times": [[p.get("firstMetricAt"), p.get("lastMetricAt"), p.get("period")] for p in intermediate],
        "statsd_packets": listener.count, "statsd_first_at": listener.first_at and round(listener.first_at - listener.started, 1),
        "statsd_arrival_seconds": sorted({int(t - listener.started) for t in listener.times})[:12],
        "statsd_sample": listener.sample[:25],
        "console_sample": [line for _, line in result["lines"][:45]],
    }
    save("live", out)
    return out


class _Statsd:
    """A UDP listener that records what the built-in metrics publisher sends, and when."""
    def __init__(self):
        import socket
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.settimeout(0.3)
        self.port = self.socket.getsockname()[1]
        self.count, self.first_at, self.sample, self.times, self.running = 0, None, [], [], True
        self.started = time.time()

    def start(self):
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        import socket
        while self.running:
            try:
                data, _ = self.socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            now = time.time()
            self.first_at = self.first_at or now
            self.times.append(now)
            for line in data.decode("utf-8", "replace").splitlines():
                self.count += 1
                if len(self.sample) < 60:
                    self.sample.append(line)

    def stop(self):
        self.running = False
        self.thread.join(timeout=2)
        self.socket.close()


def rates() -> dict:
    """How many requests a second one Artillery process sends on this machine, and what it takes to stay up.

    Without a connection pool Artillery opens a new connection for every virtual user. On this machine
    (Windows, Node 24.15) the Node process then dies with exit code 0xC0000409 at 300 a second and above,
    in most runs, with no message and no report. With http.pool set it does not. Both are measured here.
    """
    out = {"without_pool": [], "with_pool_50": []}
    flow = [{"flow": [{"get": {"url": "/api/products", "followRedirect": False}}]}]
    for label, http, steps in (("without_pool", {"timeout": 5}, (100, 300, 300, 600)), ("with_pool_50", {"timeout": 5, "pool": 50}, (100, 300, 600, 1000, 1500, 2000))):
        for rate in steps:
            reset()
            result = run(f"rate-{label}-{rate}", base([{"duration": 12, "arrivalRate": rate}], flow, http=http))
            seen = stats()
            full = [n for _, n in seen["by_second"][1:-1]]   # whole seconds only
            summary = ((result["report"] or {}).get("aggregate", {}).get("summaries", {}) or {}).get("http.response_time", {})
            step = {
                "asked_per_second": rate, "asked_total": rate * 12, "target_total": seen["total"], "exit": result["exit"],
                "target_per_second_min_median_max": [min(full), sorted(full)[len(full) // 2], max(full)] if full else None,
                "connections_opened": seen["connections"], "report_written": result["report"] is not None,
                "artillery_p50_p95_p99_ms": [summary.get("p50"), summary.get("p95"), summary.get("p99")],
                "errors": {k: v for k, v in counters(result).items() if k.startswith("errors")}, "run_seconds": result["seconds"],
            }
            out[label].append(step)
            print(label, json.dumps(step), flush=True)
    save("rates", out)
    return out


def contacts() -> dict:
    """Which addresses the Artillery process connects to during a run with telemetry off. Sampled, so a very short connection can be missed."""
    reset()
    result = run("contacts", base([{"duration": 20, "arrivalRate": 30}], [{"flow": [{"get": {"url": "/api/products", "followRedirect": False}}]}]), watch=True)
    out = {"remote_addresses_seen": result["seen"]["remote"], "samples": result["seen"]["samples"], "child_processes": result["seen"]["children"],
           "cpu_percent_of_one_core_samples": result["seen"]["cpu"], "target_total": stats()["total"], "run_seconds": result["seconds"],
           "telemetry_notice_printed": any("telemetry" in line.lower() for _, line in result["lines"])}
    save("contacts", out)
    return out


PARTS = {"contacts": contacts, "features": features, "redirect": redirect, "timeout": timeout, "cap": cap, "startup": startup, "live": live, "rates": rates}

if __name__ == "__main__":
    chosen = sys.argv[1:] or list(PARTS)
    with Target():
        for part in chosen:
            print(f"\n===== {part}", flush=True)
            result = PARTS[part]()
            if part != "rates":
                print(json.dumps(result, indent=1, default=str)[:6000], flush=True)
