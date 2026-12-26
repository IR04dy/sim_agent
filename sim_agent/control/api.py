"""The control interface: the service over HTTP, on loopback, every call signed.

The signature is the scheme of Marsad's Shared/Signing.cs (HMAC-SHA256 over "source.X-Time." and the
message, 300 seconds), with the source "sim-console". The message covers the whole request, so no part
of it can be changed or sent twice:

    METHOD \\n path?query \\n X-Actor \\n X-Roles \\n X-Auth-Time \\n X-Nonce \\n sha256(body)

X-Actor is the person's name, percent-encoded. X-Roles is comma-separated. X-Auth-Time is when the person
last signed in, in seconds. Whoever holds the key speaks for the console, so the key is the trust boundary:
it is made at first start, in the engine's data folder, readable by this account.
"""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote, unquote

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..engine import compare
from .service import Actor, Refused, Service

SOURCE, WINDOW_SECONDS, MAX_BODY = "sim-console", 300, 128 * 1024
KNOWN_ROLES = frozenset({"Reader", "Operator", "Governor", "Admin"})
_NONCE = re.compile(r"^[A-Za-z0-9-]{16,64}\Z")


def key(home: str | Path) -> str:
    path = Path(home) / "control.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    value = path.read_text(encoding="ascii").strip()
    if len(value) < 32:
        raise ValueError("control.key is too short. Delete it and start again.")
    return value


def sign(secret: str, stamp: str, method: str, target: str, actor: str, roles: str, auth_time: str, nonce: str, body: bytes) -> str:
    message = "\n".join([method, target, actor, roles, auth_time, nonce, hashlib.sha256(body).hexdigest()]).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), f"{SOURCE}.{stamp}.".encode("utf-8") + message, hashlib.sha256).hexdigest()


def headers(secret: str, method: str, target: str, actor: str, roles: str, auth_time: float, body: bytes) -> dict:
    stamp, nonce, name, at = str(int(time.time())), secrets.token_hex(16), quote(actor, safe=""), str(int(auth_time))
    return {"X-Time": stamp, "X-Nonce": nonce, "X-Actor": name, "X-Roles": roles, "X-Auth-Time": at,
            "X-Signature": sign(secret, stamp, method, target, name, roles, at, nonce, body), "Content-Type": "application/json"}


class Gate:
    """Decides who is asking. Nothing behind it runs for a request that does not pass."""

    def __init__(self, secret: str):
        self._secret, self._seen, self._order = secret, set(), deque()
        self._started, self._lock = int(time.time()), threading.Lock()

    def check(self, request: Request, body: bytes) -> Actor:
        h = request.headers
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raw = request.scope.get("raw_path")
        if raw:
            target = raw.decode("latin-1") + (f"?{request.url.query}" if request.url.query else "")
        stamp, nonce = h.get("x-time", ""), h.get("x-nonce", "")
        given = h.get("x-signature", "")
        expected = sign(self._secret, stamp, request.method, target, h.get("x-actor", ""), h.get("x-roles", ""), h.get("x-auth-time", ""), nonce, body)
        if not hmac.compare_digest(expected.encode(), given.lower().encode("utf-8", "replace")):
            raise Refused(401, "signature", "The request is not signed with the engine's key.")
        now = time.time()
        # Nonces live in memory, so a request signed before this start could be a repeat of one seen before it.
        if not stamp.isdigit() or abs(now - int(stamp)) > WINDOW_SECONDS or int(stamp) < self._started:
            raise Refused(401, "time", "The request is too old, or its clock is wrong.")
        if not _NONCE.match(nonce):
            raise Refused(401, "nonce", "The request carries no usable nonce.")
        with self._lock:
            while self._order and self._order[0][0] < now - 2 * WINDOW_SECONDS:
                self._seen.discard(self._order.popleft()[1])
            if nonce in self._seen:
                raise Refused(401, "replay", "This request was already received.")
            self._seen.add(nonce)
            self._order.append((now, nonce))
        name = " ".join(unquote(h.get("x-actor", "")).split())
        roles = frozenset(r for r in h.get("x-roles", "").split(",") if r in KNOWN_ROLES)
        if not 2 <= len(name) <= 100 or not name.isprintable() or name.casefold() in ("engine", "unsigned"):
            raise Refused(401, "actor", "The request names no person.")
        at = h.get("x-auth-time", "")
        return Actor(name, roles, float(at) if at.isdigit() else 0.0)


def create(service: Service, secret: str, port: int) -> Starlette:
    gate = Gate(secret)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    unsigned: deque = deque(maxlen=60)

    def fields(body: bytes, *names: str, optional: tuple = ()) -> dict:
        try:
            data = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            raise Refused(400, "body", "The body is not JSON.") from None
        if not isinstance(data, dict) or set(data) - set(names) - set(optional) or set(names) - set(data):
            raise Refused(400, "body", f"The body is an object with: {', '.join(names)}.")
        return data

    def text(data: dict, name: str) -> str:
        if not isinstance(data[name], str):
            raise Refused(400, "body", f"{name} is text.")
        return data[name]

    def whole(data: dict, name: str) -> int:
        if isinstance(data[name], bool) or not isinstance(data[name], int):
            raise Refused(400, "body", f"{name} is a whole number.")
        return data[name]

    def endpoint(work):
        async def handle(request: Request):
            try:
                if request.headers.get("host", "") not in hosts:
                    raise Refused(421, "host", "This interface answers on this machine only.")
                body = b""
                async for chunk in request.stream():
                    body += chunk
                    if len(body) > MAX_BODY:
                        raise Refused(413, "body", "The request is too large.")
                actor = gate.check(request, body)
                return JSONResponse(await run_in_threadpool(work, actor, request.path_params, body))
            except Refused as e:
                if e.status == 401 and (len(unsigned) < 60 or time.time() - unsigned[0] > 60):   # at most 60 a minute, so a flood cannot fill the audit
                    unsigned.append(time.time())
                    await run_in_threadpool(service.store.audit, "unsigned", "refused", "-", {"code": e.code})
                return JSONResponse(e.to_dict(), status_code=e.status)
            except Exception as e:      # a fault in the engine: refused, on record, and nothing about it told to the caller
                await run_in_threadpool(service.store.audit, "engine", "fault", "-", {"path": request.url.path[:200], "kind": type(e).__name__})
                return JSONResponse({"code": "fault", "message": "The engine could not do this. It is recorded in the audit.", "issues": []}, status_code=500)
        return handle

    def save_target(actor, path, body, change=False):
        data = fields(body, "target", *(["revision"] if change else []))
        if not isinstance(data["target"], dict) or (change and data["target"].get("id") != path["id"]):
            raise Refused(400, "body", "target is the registration, with the same id as the address.")
        return service.save_target(actor, data["target"], whole(data, "revision") if change else None)

    def remove_target(actor, path, body):
        service.remove_target(actor, path["id"], whole(fields(body, "revision"), "revision"))
        return {"removed": path["id"]}

    def approve(actor, path, body):
        data = fields(body, "plan", "binding")
        return service.approve(actor, text(data, "plan"), text(data, "binding"))

    def start(actor, path, body):
        data = fields(body, "approval", "scenario", optional=("pending", "console"))
        console = data.get("console")
        if console is not None and (not isinstance(console, dict) or set(console) != {"build", "rules"} or any(not isinstance(v, str) or len(v) > 100 for v in console.values())):
            raise Refused(400, "body", "console holds build and rules.")
        return {"run": service.start(actor, text(data, "approval"), text(data, "scenario"), pending=text(data, "pending") if data.get("pending") is not None else None, console=console)}

    def number(data: dict, name: str, otherwise: float) -> float:
        value = data.get(name, otherwise)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise Refused(400, "body", f"{name} is a number.")
        return float(value)

    def pin(actor, path, body):
        data = fields(body, optional=("time_percent", "rate_points"))
        return service.pin(actor, path["id"], number(data, "time_percent", compare.TIME_PERCENT), number(data, "rate_points", compare.RATE_POINTS))

    def add_schedule(actor, path, body):
        data = fields(body, "scenario", "every", "at", "window", optional=("weekday",))
        return service.add_schedule(actor, text(data, "scenario"), text(data, "every"), text(data, "at"), data.get("weekday"), whole(data, "window"))

    def set_plane(actor, path, body):
        data = fields(body, "address", optional=("key",))
        return service.set_plane(actor, text(data, "address"), text(data, "key").strip() if data.get("key") else None)

    def save_credential(actor, path, body):
        data = fields(body, "name", "header", "value")
        return service.save_credential(actor, path["id"], text(data, "name"), text(data, "header"), text(data, "value"))

    def submit(actor, path, body):
        data = fields(body, "document", optional=("from",))
        return service.submit(actor, text(data, "document"), text(data, "from") if "from" in data else None)

    def draft(actor, path, body):
        data = fields(body, "target", "request")
        return service.begin_draft(actor, text(data, "target"), text(data, "request"))

    def language(data: dict) -> str:
        return "ar" if data.get("lang") == "ar" else "en"

    def from_library(actor, path, body):
        data = fields(body, "test", "values", optional=("source", "weights", "name", "lang"))
        return service.from_library(actor, path["id"], text(data, "test"), data["values"], text({"source": "", **data}, "source"), data.get("weights") or {}, text({"name": "", **data}, "name").strip(), language(data))

    def suggestions(actor, path, body):
        data = fields(body, "target", optional=("request", "lang"))
        return service.begin_suggestions(actor, text(data, "target"), text({"request": "", **data}, "request"), language(data))

    def pause(actor, path, body):
        data = fields(body, "paused")
        if not isinstance(data["paused"], bool):
            raise Refused(400, "body", "paused is true or false.")
        return service.pause(actor, data["paused"])

    def practice(actor, path, body):
        return service.set_practice(actor, whole(fields(body, "slow_ms"), "slow_ms"))

    routes = [
        ("GET", "/state", lambda a, p, b: service.state(a)),
        ("GET", "/targets", lambda a, p, b: service.targets(a)),
        ("POST", "/targets", save_target),
        ("PUT", "/targets/{id}", lambda a, p, b: save_target(a, p, b, True)),
        ("DELETE", "/targets/{id}", remove_target),
        ("POST", "/targets/{id}", lambda a, p, b: save_target(a, p, b, True)),      # the console sends only GET and POST
        ("POST", "/targets/{id}/remove", remove_target),
        ("POST", "/targets/{id}/credentials", save_credential),
        ("POST", "/targets/{id}/credentials/remove", lambda a, p, b: service.remove_credential(a, p["id"], text(fields(b, "name"), "name"))),
        ("GET", "/plane", lambda a, p, b: service.plane(a)),
        ("POST", "/plane", set_plane),
        ("POST", "/plane/remove", lambda a, p, b: service.remove_plane(a)),
        ("GET", "/schedules", lambda a, p, b: service.schedules(a)),
        ("POST", "/schedules", add_schedule),
        ("POST", "/schedules/{id}/end", lambda a, p, b: service.end_schedule(a, p["id"])),
        ("POST", "/runs/{id}/pin", pin),
        ("POST", "/runs/{id}/unpin", lambda a, p, b: service.unpin(a, p["id"])),
        ("GET", "/scenarios", lambda a, p, b: service.scenarios(a)),
        ("GET", "/library/{id}", lambda a, p, b: service.library(a, p["id"])),
        ("POST", "/library/{id}", from_library),
        ("POST", "/suggestions", suggestions),
        ("GET", "/drafts/{id}", lambda a, p, b: service.draft_result(a, p["id"])),
        ("POST", "/drafts", draft),
        ("POST", "/pause", pause),
        ("POST", "/score", lambda a, p, b: service.begin_score(a)),
        ("POST", "/score/stop", lambda a, p, b: service.stop_score(a)),
        ("POST", "/practice", practice),
        ("POST", "/limits", lambda a, p, b: service.set_limits(a, fields(b, *service.LIMITS))),
        ("GET", "/detections", lambda a, p, b: service.detections(a)),
        ("POST", "/scenarios", submit),
        ("GET", "/scenarios/{digest}", lambda a, p, b: service.scenario(a, p["digest"])),
        ("POST", "/scenarios/{digest}/plan", lambda a, p, b: service.plan(a, p["digest"])),
        ("POST", "/approvals", approve),
        ("GET", "/runs", lambda a, p, b: service.runs(a)),
        ("POST", "/runs", start),
        ("GET", "/runs/{id}", lambda a, p, b: service.run(a, p["id"])),
        ("GET", "/runs/{id}/windows", lambda a, p, b: service.windows(a, p["id"])),
        ("POST", "/runs/{id}/stop", lambda a, p, b: service.stop(a, p["id"])),
    ]
    return Starlette(routes=[Route(path, endpoint(work), methods=[method]) for method, path, work in routes])
