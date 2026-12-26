"""Runs the Marsad that watches simulations: the installed Marsad program, started with a database, a port and settings of its own.

    python -m sim_agent.watching --settings FILE --api Api.dll

FILE is the settings file of that Marsad, written by the installer. Its section "Watching" is for this program:
    Targets     the folder with the registrations of the targets: their services and their log index
    Elastic     Address, User, PasswordFile, Fingerprint: the sign-in that may read marsad-sim-* and nothing else. Without it nothing is read

It has no mail server, no webhook and no escalation, so it tells nobody. Marsad starts this program after the engine and ends it with itself.
Everything it does can be done again: at each start it makes what is missing, renews the engine's key, and tells the engine where it is.
"""

import argparse
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

from .guardrails.vault import Vault
from .practice import ask

AGENT, PREFIX, SYSTEM = "simulation-engine", "marsad-sim-", "simulation"
FIELDS = {"time": "@timestamp", "service": "service.name", "status": "http.response.status_code", "endpoint": "endpoint", "client": "client", "code": "code",
          "duration": "ms", "agent": "userAgent", "trace": "traceId"}
WANTED = {"incidents": ["number", "stage", "severity", "detectedAt", "recoveredAt"], "measurements": ["state", "measuredAt", "band", "gate", "silentSince", "allowedPpm"]}


# Who calls whom in the practice shop, so the live view of the simulation shows it.
LINKS = [("practice-gateway", "practice-catalog"), ("practice-gateway", "practice-orders")]


LOOK = 10          # seconds between looks at the targets and the rules


class Stop(Exception):
    """Why it cannot run, in one line. It is the last line written, and the Simulation page shows it."""


class Marsad:
    """That Marsad, over loopback, signed in as its administrator."""

    def __init__(self, url: str):
        self.url = url
        # Its cookie is marked "only over HTTPS". This never leaves the machine, so it is sent over HTTP too.
        self._open = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar(DefaultCookiePolicy(secure_protocols=("http", "https", "ws", "wss")))))

    def ready(self) -> bool:
        try:
            return self._open.open(self.url + "/health/ready", timeout=2).read() == b"ready"
        except OSError:
            return False

    def get(self, path: str):
        return json.loads(self._open.open(Request(f"{self.url}/api/v1/{path}"), timeout=30).read())

    def post(self, path: str, body: dict, refused_ok: bool = False):
        headers = {"Content-Type": "application/json", "X-ACC": "console", "Idempotency-Key": str(uuid.uuid4())}
        try:
            raw = self._open.open(Request(f"{self.url}/api/v1/{path}", data=json.dumps(body).encode(), headers=headers), timeout=30).read()
            return json.loads(raw) if raw else None
        except HTTPError as e:
            if refused_ok:
                return None
            try:
                code = json.loads(e.read()).get("code")
            except ValueError:
                code = None
            raise Stop(f"The watching Marsad refused {path} ({e.code} {code}).") from None


def command(api: list[str], connection: str, *arguments: str, given: str = "") -> subprocess.CompletedProcess:
    """A command of the Marsad program on its database."""
    return subprocess.run([*api, *arguments], input=given, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                          env=dict(os.environ, ConnectionStrings__Owner=connection))


def new_password(api: list[str], connection: str) -> str:
    """A starting password for its administrator: of a new database, or of one whose password this account does not know."""
    start = "start-" + secrets.token_hex(6)
    if command(api, connection, "--first-admin", given=start + "\n").returncode == 0:
        return start
    again = command(api, connection, "--restore-admin", "admin")
    if again.returncode != 0 or "shown this once: " not in again.stdout:
        raise Stop("The administrator of the watching Marsad could not be made: " + ((again.stderr or again.stdout).strip().splitlines() or ["no reason given"])[-1][:200])
    return again.stdout.split("shown this once: ", 1)[1].splitlines()[0].strip()


def sign_in(marsad: Marsad, vault: Vault, start: str | None) -> None:
    if start is None:
        if marsad.post("signin", {"username": "admin", "password": vault.secret("admin")}, refused_ok=True) != {"next": "full"}:
            vault.drop("admin")          # the next start makes a new one
            raise Stop("The administrator's password of the watching Marsad was changed. It gets a new one at the next start.")
        return
    word = "simulation " + secrets.token_hex(12)
    marsad.post("signin", {"username": "admin", "password": start})
    marsad.post("signin/password", {"password": word})
    vault.put("admin", {}, word, "setup")


def viewer(marsad: Marsad, url: str, folder: Path) -> None:
    """The account the simulation window looks with. Marsad reads its password from this folder; nobody types it, and it can change nothing here
    that the window does not refuse first."""
    file, people = folder / "viewer.json", marsad.get("people")
    there = next((p for p in (people["people"] if isinstance(people, dict) else people) if p["username"] == "viewer"), None)
    if there and file.exists():
        try:
            known = json.loads(file.read_text(encoding="utf-8"))
            if Marsad(url).post("signin", known, refused_ok=True) == {"next": "full"}:
                return
        except ValueError:
            pass
    made = marsad.post(f"people/{there['id']}/password", {"revision": there["revision"]}) if there else marsad.post("people", {"username": "viewer", "name": "Simulation window", "roles": ["Operator"], "allSystems": True})
    word, browser = "glass kettle " + secrets.token_hex(12), Marsad(url)
    browser.post("signin", {"username": "viewer", "password": made["password"]})
    browser.post("signin/password", {"password": word})
    part = file.with_suffix(".part")
    part.write_text(json.dumps({"username": "viewer", "password": word}), encoding="utf-8")
    os.replace(part, file)


def set_up(marsad: Marsad, services: list[str], indices: list[str], links: list[tuple], elastic: dict | None) -> str:
    """The targets' services, the log connection, and what the engine may read. Returns the engine's new key."""
    board = marsad.get("board")
    if SYSTEM not in [s["id"] for s in board["systems"]]:
        marsad.post("systems", {"id": SYSTEM, "ar": "أهداف المحاكاة", "en": "Simulation targets"})
    retired = {x["id"]: x["revision"] for x in marsad.get("retired")["services"]}
    for s in services:
        if s in retired:
            marsad.post(f"services/{s}/restore", {"revision": retired[s]})
        elif s not in [x["id"] for x in board["services"]]:
            marsad.post("services", {"id": s, "ar": s, "en": s, "team": "المحاكاة", "teamEn": "Simulation", "kind": "Microservice", "tier": 2, "classification": "Internal",
                                     "targetPpm": 995000, "parent": None, "system": SYSTEM, "environment": "test"})
    linked = {(x["from"], x["to"]) for x in board["links"]}
    for caller, called in links:
        if (caller, called) not in linked:
            marsad.post("links", {"from": caller, "to": called})
    if elastic:
        saved = {c["id"]: c for c in marsad.get("connections")["connections"]}.get("simulation")
        value = {"title": "Simulation logs", "address": elastic["Address"], "sign": "user", "user": elastic["User"], "fingerprint": elastic.get("Fingerprint"), "index": ",".join(indices),
                 "events": None, "fields": FIELDS, "failFrom": 500, "filter": None, "probe": "Health Check", "lagSeconds": 30, "silenceSeconds": 120, "services": [{"id": s, "as": s} for s in services]}
        try:
            password = Path(elastic["PasswordFile"]).read_text(encoding="utf-8").strip()
        except OSError:
            raise Stop("The password for the simulation logs cannot be read. Run Marsad's installer again.") from None
        marsad.post("connections/simulation", {"on": True, "revision": saved["revision"] if saved else 0, "secret": password, "value": value})
    else:
        print("No Elasticsearch is set for the simulation logs, so nothing is measured here.", flush=True)
    # A target that is gone takes its services out of the picture. Their history stays, and they come back with it.
    for old in marsad.get("board")["services"]:
        if old["id"] not in services:
            marsad.post(f"services/{old['id']}/retire", {"revision": old["revision"]}, refused_ok=True)
    before = {e["name"]: e for e in marsad.get("admin/config")}.get("agent:" + AGENT)
    key = marsad.post("admin/config/agent:" + AGENT, {"value": {}, "secret": None, "on": True, "newKey": True, "revision": before["revision"] if before else 0})["key"]
    for g in marsad.get("grants")["grants"]:
        if g["workload"] == AGENT and g["state"] == "active":
            marsad.post(f"grants/{g['id']}/revoke", {})
    for tool, shown in WANTED.items():
        for s in services:
            marsad.post("grants", {"workload": AGENT, "tool": tool, "version": 1, "serviceId": s, "fields": shown, "minutes": 30 * 1440})
    return key


def start_over(api: list[str], connection: str, mine: dict, indices: list[str], asked: Path) -> None:
    """An administrator asked for it on the page: what was measured and noticed is deleted, with the logs it was read from. Otherwise the same
    failures would be read again and open the same incident. The file goes last, so what was cut short by a restart is done at the next one."""
    done = command(api, connection, "--start-over")
    if done.returncode != 0:
        raise Stop("The simulation could not be started over: " + ((done.stderr or done.stdout).strip().splitlines() or ["no reason given"])[-1][:200])
    reads, writes, left = mine.get("Elastic"), mine.get("Practice"), []
    if reads and writes:
        status, found = ask(reads, "GET", "/" + ",".join(indices) + "/_alias")
        names = sorted(json.loads(found)) if status == 200 else []
        for name in names:
            if not name.startswith(PREFIX):
                continue
            if ask(writes, "DELETE", "/" + name)[0] not in (200, 404):
                left.append(name)
        if status not in (200, 404):
            raise Stop(f"The simulation logs could not be listed ({status}).")
    asked.unlink()
    print("The simulation was started over." + (f" These logs are not Marsad's to delete: {', '.join(left)}." if left else ""), flush=True)


def watched(mine: dict) -> tuple[list[str], list[str]]:
    """The services and log indices of every registered target: the one that came with Marsad and those an administrator added on the page."""
    from .__main__ import call
    try:
        targets = call("Marsad", "GET", "/targets")
    except (SystemExit, OSError, http.client.HTTPException):
        targets = []
    targets = targets or [json.loads(f.read_text(encoding="utf-8")) for f in sorted(Path(mine["Targets"]).glob("*.json"))]
    indices = sorted({t["telemetry"].rstrip("-") + "-*" for t in targets})
    if any(not i.startswith(PREFIX) for i in indices):
        raise Stop(f"A target logs outside {PREFIX}*.")
    return sorted({s for t in targets for s in t["services"]}), indices


def rules_of(file: Path) -> dict:
    """The rules of the Marsad in use that decide what is noticed, as it wrote them beside these settings. This Marsad has to have the same (SIM-FR34)."""
    try:
        found = json.loads(file.read_text(encoding="utf-8"))
        return {k: v for k, v in found.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    except (OSError, ValueError, AttributeError):
        return {}


def follow_rules(marsad: Marsad, wanted: dict) -> list[str]:
    """Sets each rule that differs. Two rules can depend on each other, so what is refused now is tried again after the others."""
    left = []
    for _ in range(4):
        now = {r["name"]: r for r in marsad.get("settings")["rules"]}
        left = [n for n, v in wanted.items() if n in now and abs(now[n]["value"] - v) > 1e-9]
        if not left:
            break
        for n in left:
            marsad.post("settings/" + n, {"value": wanted[n], "reason": "As in the Marsad in use", "revision": now[n]["revision"]}, refused_ok=True)
    return left


def run(settings_file: Path, api_file: Path) -> None:
    settings = json.loads(settings_file.read_text(encoding="utf-8-sig"))
    mine, url, connection = settings.get("Watching") or {}, settings["urls"], settings["ConnectionStrings"]["Marsad"]
    services, indices = watched(mine)
    program = api_file.with_suffix(".exe")
    api = [str(program)] if program.exists() else [shutil.which("dotnet") or "dotnet", str(api_file)]
    asked = settings_file.parent / "start-over.json"
    if asked.exists():
        # Whatever comes of it, that Marsad runs again: one that cannot be emptied still watches. The page says why it could not.
        why = asked.with_name("start-over.failed")
        why.unlink(missing_ok=True)
        try:
            start_over(api, connection, mine, indices, asked)
        except (Stop, OSError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as e:
            asked.unlink(missing_ok=True)
            why.write_text(str(e)[:400] or type(e).__name__, encoding="utf-8")
            print(e, file=sys.stderr, flush=True)
    vault = Vault(settings_file.parent)
    start = new_password(api, connection) if vault.secret("admin") is None else None
    env = {k: v for k, v in os.environ.items() if not k.startswith("SIM_AGENT_")}
    child = subprocess.Popen([*api, "--settings", str(settings_file)], cwd=api_file.parent, env=env)
    try:
        marsad = Marsad(url)
        until = time.time() + 120
        while not marsad.ready():
            if child.poll() is not None:
                raise Stop("The watching Marsad did not start. Its reason is in the lines above, in Marsad's log.")
            if time.time() > until:
                raise Stop("The watching Marsad did not answer within two minutes.")
            time.sleep(0.3)
        sign_in(marsad, vault, start)
        from .__main__ import call
        rules_file, note = settings_file.parent / "rules.json", settings_file.parent / "watched.json"

        def arrange() -> None:
            note.write_text(json.dumps({"services": services, "indices": indices}), encoding="utf-8")        # for the page: what starting over deletes
            key = set_up(marsad, services, indices, [x for x in LINKS if set(x) <= set(services)], mine.get("Elastic"))
            told = call("Marsad", "POST", "/plane", {"address": url, "key": key})
            if told["problem"] or told["missing"]:
                raise Stop(f"The engine cannot read the watching Marsad: {told['problem'] or told['missing']}")
            print(f"The watching Marsad runs on {url} and watches {', '.join(services)}. The engine reads it.", flush=True)

        arrange()
        viewer(marsad, url, settings_file.parent)
        rules = rules_of(rules_file)
        follow_rules(marsad, rules)
        # A target added on the page, and a rule changed in the Marsad in use, reach this one while it runs.
        while True:
            try:
                child.wait(timeout=LOOK)
                raise Stop("The watching Marsad stopped.")
            except subprocess.TimeoutExpired:
                pass
            now, wanted = watched(mine), rules_of(rules_file)
            if now == (services, indices) and wanted == rules:
                continue
            marsad = Marsad(url)            # signed in anew: changes ask for a recent sign-in
            sign_in(marsad, vault, None)
            if now != (services, indices):
                services, indices = now
                arrange()
            if wanted != rules and not follow_rules(marsad, wanted):
                rules = wanted
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--api", type=Path, required=True)
    args = parser.parse_args()
    try:
        run(args.settings.resolve(), args.api.resolve())
        return 0
    except Stop as e:
        print(e, file=sys.stderr, flush=True)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, http.client.HTTPException) as e:
        print(f"The watching Marsad could not be set up: {type(e).__name__} {str(e)[:200]}", file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
