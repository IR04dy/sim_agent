"""The engine's command line.

    python -m sim_agent serve                                start the engine (127.0.0.1:5440)

The rest are signed calls to the running engine, under the same rules as any other caller:

    python -m sim_agent target-add FILE.json --as NAME       register a target
    python -m sim_agent targets --as NAME
    python -m sim_agent draft TARGET "WORDS" --as NAME       the local model writes a scenario from your words
    python -m sim_agent pause --as NAME | resume --as NAME   stop or allow drafting
    python -m sim_agent plan FILE.yaml --as NAME             check a scenario and show what would run
    python -m sim_agent approve PLAN:BINDING --as NAME
    python -m sim_agent run APPROVAL:SCENARIO --as NAME      start it and follow it
    python -m sim_agent stop RUN --as NAME
    python -m sim_agent runs --as NAME

These read files on this machine and need no engine:

    python -m sim_agent validate FILE | summary FILE [--lang ar] | stimulus [RUN] | audit

This is a tool for the machine's owner. It signs with the engine's own key, so the name given with --as is
taken on trust. In Marsad the name and the roles come from the person's sign-in.
"""

import argparse
import io
import json
import os
import sys
import time
from pathlib import Path

import httpx

from .control import api
from .protocol import digest, summarize, validate_text
from .store.db import Store

HOME = Path(os.environ.get("SIM_AGENT_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Marsad" / "simulation")
PORT = int(os.environ.get("SIM_AGENT_PORT") or 5440)


def _load(path: str):
    result = validate_text(Path(path).read_text(encoding="utf-8"))
    for notice in result.notices:
        print(f"note: {notice}")
    if not result.ok:
        for issue in result.issues:
            print(issue)
        raise SystemExit(2)
    return result.scenario


def _show_issues(issues: list[dict]) -> None:
    for issue in issues:
        print(f"  {issue['path'] or '-'}: {issue['message']} [{issue['rule']}]")


def call(name: str, method: str, path: str, data: dict | None = None, timeout: float = 60):
    body = json.dumps(data).encode("utf-8") if data is not None else b""
    signed = api.headers(api.key(HOME), method, path, name, "Reader,Operator,Governor,Admin", time.time(), body)
    try:
        answer = httpx.request(method, f"http://127.0.0.1:{PORT}{path}", content=body, headers=signed, timeout=timeout, trust_env=False)
    except httpx.ConnectError:
        raise SystemExit("The engine is not running. Start it with: python -m sim_agent serve") from None
    result = answer.json()
    if answer.status_code >= 400:
        print(f"Refused ({result['code']}). {result['message']}")
        _show_issues(result["issues"])
        raise SystemExit(3)
    return result


def _practice(port: int):
    """Asks the practice shop how slow it is, or tells it."""
    from .practice import control_key

    def ask(slow_ms: int | None) -> int:
        try:
            answer = httpx.request("GET" if slow_ms is None else "POST", f"http://127.0.0.1:{port}/_practice", json=None if slow_ms is None else {"slow_ms": slow_ms},
                                   headers={"X-Practice-Key": control_key(HOME)}, timeout=3, trust_env=False)
            answer.raise_for_status()
            return int(answer.json()["slow_ms"])
        except (httpx.HTTPError, KeyError, TypeError) as e:
            raise OSError(str(e)[:100]) from None
    return ask


def serve() -> int:
    import uvicorn

    from .authoring.gateway import Gateway
    from .control.service import Refused, Service
    from .executors.artillery import Artillery
    from .guardrails.settings import load
    settings, key = load(HOME), os.environ.pop("SIM_AGENT_GATEWAY_KEY", "")
    gateway = Gateway(os.environ.get("SIM_AGENT_GATEWAY_URL") or "http://127.0.0.1:5441", key) if key else None
    store = Store(HOME / "sim.db")
    # An installed Marsad brings its own Node. Without the setting the one on the path is used.
    service = Service(store, Artillery(os.environ.get("SIM_AGENT_NODE") or None), HOME, settings, gateway)
    if practice := os.environ.get("SIM_AGENT_PRACTICE_PORT"):
        try:
            service.practice = _practice(int(practice))
            service.provide_practice(Path(__file__).resolve().parents[1], int(practice))
        except (Refused, OSError, ValueError) as e:
            print(f"note: the practice target was not put in place: {e}", flush=True)
    service.begin_clock()
    for run in service.recovered:
        print(f"note: run {run} was active when the engine last stopped. It is recorded as aborted.")
    print(f"Simulation engine on http://127.0.0.1:{PORT}, data in {HOME}. Ctrl+C stops it and any active run.", flush=True)
    print("Drafting by the local model: " + ("off. Start-Simulation.ps1 starts the engine with it." if gateway is None else "paused." if service.paused() else "on."), flush=True)
    try:
        uvicorn.run(api.create(service, api.key(HOME), PORT), host="127.0.0.1", port=PORT, log_level="warning", access_log=False, server_header=False)
    finally:
        service.close()
        store.close()
    return 0


def _show_plan(plan: dict, lang: str) -> None:
    print(plan["summary"][lang])
    print(f"To {plan['address']}: about {plan['expected_requests']} requests over {plan['seconds']} seconds. Seed {plan['seed']}.")
    print(f"Effective limits: {plan['limits']}")
    if plan["steps"]:
        print(f"Steps: {', '.join(plan['steps'])}")
    if plan["wrong_inputs"]:
        print("Wrong inputs: " + "; ".join(f"{v['field']} = {v['value']}" for v in plan["wrong_inputs"]))
    for note in plan["notes"]:
        print(f"Note: {note['message']}")
    for note in plan["not_evaluable"]:
        print(f"Will not be decided: {note}")
    who = "SOMEONE-ELSE" if plan["needs_second_person"] else "NAME"
    print(f"\nNothing was sent. To approve it{' (a second person is needed)' if plan['needs_second_person'] else ''}:\n  python -m sim_agent approve {plan['id']}:{plan['binding']} --as {who}")


def _draft(args) -> int:
    print("The local model is writing. This can take a minute.", flush=True)
    job, made = call(args.name, "POST", "/drafts", {"target": args.target, "request": args.request})["job"], None
    while made is None:
        time.sleep(1)
        made = call(args.name, "GET", f"/drafts/{job}")["made"]
    if made["outcome"] == "declined":
        print(f"The model did not write a scenario. It says: {made['reason']}")
        return 3
    if made["outcome"] == "failed":
        print(f"No valid scenario after {made['replies']} replies. Say it more simply, or write the document by hand. The last problems were:")
        _show_issues(made["issues"])
        return 3
    if args.save:
        try:
            with open(args.save, "x", encoding="utf-8") as f:
                f.write(made["yaml"])
            print(f"Saved to {args.save}. After an edit:\n  python -m sim_agent plan {args.save} --from {made['digest']} --as NAME\n")
        except OSError as e:
            print(f"Not saved to {args.save}: {e.strerror}.\n")
    if made["notes"]:
        print("Check before you approve:")
        for note in made["notes"]:
            print(f"  - {note['message']}")
        print()
    if made["outcome"] == "refused":
        print(made["summary"][args.lang])
        print("This scenario is refused and cannot be approved:")
        _show_issues(made["issues"])
        return 3
    _show_plan(made["plan"], args.lang)
    return 0


def _show(run: dict) -> int:
    for step in run["steps"]:
        print(f"  step {step['step']}: {step['rate']:>7}  {step['outcome']:12} sent {step['sent']}")
    for v in ((run["stimulus"] or {}).get("mutation") or {}).get("variants", []):
        print(f"  wrong input {v['field']} = {v['value']}: {v['result']}  {v['answers']}")
    if run["comparison"]:
        print("  REGRESSION against " + run["comparison"]["baseline"] if run["comparison"]["regression"] else "  no worse than " + run["comparison"]["baseline"])
    print(f"\nRun {run['id']}: {(run['outcome'] or run['state']).upper()}" + (f"  ({run['reason']})" if run["reason"] else ""))
    for v in run["verdicts"]:
        print(f"  {v['outcome']:13} {v['kind']}  {json.dumps(v['assertion'], ensure_ascii=False)}" + (f"  — {v['reason']}" if v["reason"] else ""))
    return 0 if run["outcome"] == "passed" else 1


def _follow(name: str, run_id: str) -> int:
    shown = 0
    while True:
        run = call(name, "GET", f"/runs/{run_id}")
        windows = call(name, "GET", f"/runs/{run_id}/windows")
        for w in windows[shown:]:
            answers = " ".join(f"{k}:{n}" for k, n in sorted({**w["codes"], **w["errors"]}.items()))
            print(f"{time.strftime('%H:%M:%S')}  {w['rate']:>7.1f}/s  sent {w['sent']:>6}  {answers}  p95 {w['response_ms'].get('p95', '-')} ms", flush=True)
        shown = max(shown, len(windows))
        if run["state"] == "ended":
            return _show(run)
        time.sleep(1)


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="sim_agent", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, argument in (("target-add", "file"), ("targets", None), ("draft", "target"), ("pause", None), ("resume", None), ("plan", "file"), ("approve", "plan"), ("run", "approval"), ("stop", "run"), ("runs", None)):
        p = sub.add_parser(name)
        if argument:
            p.add_argument(argument)
        p.add_argument("--as", dest="name", required=True, help="Your name. It is recorded with what you do.")
        p.add_argument("--lang", choices=["en", "ar"], default="en")
        if name == "draft":
            p.add_argument("request", help="What should happen, in your own words. Write no password and no personal data.")
            p.add_argument("--save", metavar="FILE", help="Also write the scenario to this new file, to read or edit.")
        if name == "plan":
            p.add_argument("--from", dest="parent", metavar="DIGEST", help="The draft this file was edited from.")
    sub.add_parser("serve")
    sub.add_parser("key", help="Shows the key to enter in Marsad, on the Simulation page under Set-up.")
    sub.add_parser("validate").add_argument("file")
    p = sub.add_parser("summary")
    p.add_argument("file")
    p.add_argument("--lang", choices=["en", "ar"], default="en")
    sub.add_parser("stimulus").add_argument("run", nargs="?")
    sub.add_parser("audit")
    args = parser.parse_args(argv)

    if args.command == "key":
        print(api.key(HOME))
        return 0
    if args.command == "serve":
        return serve()
    if args.command == "validate":
        scenario = _load(args.file)
        print(f"valid  {scenario.scenario}  digest {digest(scenario)}")
        return 0
    if args.command == "summary":
        print(summarize(_load(args.file), args.lang).text)
        return 0
    if args.command in ("stimulus", "audit"):
        store = Store(HOME / "sim.db")
        try:
            if args.command == "audit":
                ok, n = store.verify_audit()
                print(f"audit chain intact, {n} entries" if ok else f"audit chain BROKEN at entry {n}")
                return 0 if ok else 1
            for run_id in [args.run] if args.run else [r["id"] for r in reversed(store.runs())]:
                record = store.stimulus(run_id)
                if record:
                    print(json.dumps(record, ensure_ascii=False))
            return 0
        finally:
            store.close()

    if args.command == "target-add":
        target = call(args.name, "POST", "/targets", {"target": json.loads(Path(args.file).read_text(encoding="utf-8"))})
        print(f"Registered {target['id']} at {target['base_url']}, revision {target['revision']}.")
    elif args.command == "targets":
        for t in call(args.name, "GET", "/targets"):
            print(f"{t['id']}  r{t['revision']}  {t['base_url']}  {t['environment']}  up to {t['ceiling']['max_arrivals']:g}/s  unlocks {', '.join(t['unlocks']) or 'nothing'}")
    elif args.command in ("pause", "resume"):
        paused = call(args.name, "POST", "/pause", {"paused": args.command == "pause"})["paused"]
        print("Drafting is paused. Everything else works." if paused else "Drafting is on.")
    elif args.command == "draft":
        return _draft(args)
    elif args.command == "plan":
        submitted = call(args.name, "POST", "/scenarios", {"document": Path(args.file).read_text(encoding="utf-8"), **({"from": args.parent} if args.parent else {})})
        _show_plan(call(args.name, "POST", f"/scenarios/{submitted['digest']}/plan"), args.lang)
    elif args.command == "approve":
        plan_id, _, binding = args.plan.partition(":")
        approval = call(args.name, "POST", "/approvals", {"plan": plan_id, "binding": binding})
        print(f"Approved for one run until {time.strftime('%H:%M', time.localtime(approval['expires_at']))}. To start it:\n  python -m sim_agent run {approval['approval']}:{approval['scenario']} --as NAME")
    elif args.command == "run":
        approval, _, scenario = args.approval.partition(":")
        run_id = call(args.name, "POST", "/runs", {"approval": approval, "scenario": scenario})["run"]
        print(f"Run {run_id} started. Ctrl+C stops it.", flush=True)
        try:
            return _follow(args.name, run_id)
        except KeyboardInterrupt:
            call(args.name, "POST", f"/runs/{run_id}/stop")
            return _follow(args.name, run_id)
    elif args.command == "stop":
        call(args.name, "POST", f"/runs/{args.run}/stop")
        print("Stopped.")
    elif args.command == "runs":
        for r in call(args.name, "GET", "/runs"):
            print(f"{r['id']}  {r['outcome'] or r['state']:13}  {r['target_id']}  approved by {r['approver']}  {r['reason'] or ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
