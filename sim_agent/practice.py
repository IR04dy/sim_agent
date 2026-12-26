"""The practice shop: three small services on this machine that exist only to be tested. Nothing behind them is real.

    python -m sim_agent.practice --port 5460 [--settings FILE]

practice-gateway answers the requests, asks practice-catalog for products and practice-orders for orders. It holds 120 requests a second. Above
that it answers 503, so an overload is a real failure here. A shop nobody visits would look like a dead one, so it has a few visitors of its
own, about two a second.

FILE is the settings file of the Marsad that watches simulations. With its section Watching.Practice (Address, User, PasswordFile, Fingerprint) each
request is written to that Elasticsearch, in the shape Marsad reads, into marsad-sim-requests-standin-* and nowhere else: the only place
its account may write. The operational Marsad never reads there. Without it the shop works and writes nothing.
"""

import argparse
import asyncio
import base64
import hashlib
import hmac
import http.client
import json
import os
import random
import secrets
import ssl
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn

HOLDS = 120             # answers a second
PRODUCTS = 40
VISITORS = 2            # requests of its own, a second
INDEX = "marsad-sim-requests-standin-"
KEEP_DAYS = 14
WAITING = 20_000        # records kept in memory while Elasticsearch does not answer
SLOWEST = 3000          # milliseconds an administrator may add to every answer
GATEWAY, CATALOG, ORDERS = "practice-gateway", "practice-catalog", "practice-orders"


def ask(to: dict, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
    """One request to the Elasticsearch of the simulation logs, with the account and the certificate the settings name."""
    at = urlsplit(to["Address"])
    password = Path(to["PasswordFile"]).read_text(encoding="utf-8").strip()
    # Known by its certificate's fingerprint, and by nothing else. Checked before the password is sent.
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    link = http.client.HTTPSConnection(at.hostname, at.port, timeout=10, context=context)
    try:
        link.connect()
        if hashlib.sha256(link.sock.getpeercert(True)).hexdigest().upper() != to["Fingerprint"].upper():
            raise OSError("another certificate answers")
        link.request(method, path, body, {"Content-Type": "application/x-ndjson", "Authorization": "Basic " + base64.b64encode(f"{to['User']}:{password}".encode()).decode()})
        answer = link.getresponse()
        return answer.status, answer.read()
    finally:
        link.close()


class Logs:
    """Writes the records in the background, every two seconds. A request never waits for its log."""

    def __init__(self, to: dict | None):
        self._to, self._waiting, self._said, self._cleaned = to, deque(maxlen=WAITING), None, None
        if to:
            threading.Thread(target=self._work, daemon=True).start()

    def add(self, service: str, endpoint: str, status: int, ms: float, trace: str, client: str, code: str | None = None) -> None:
        if self._to:
            self._waiting.append({"@timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"), "service": {"name": service}, "system": "practice",
                                  "environment": "test", "level": "error" if status >= 500 else "warn" if status >= 400 else "info", "http": {"response": {"status_code": status}},
                                  "endpoint": endpoint, "ms": round(ms), "traceId": trace, "client": client, "code": code, "msg": f"{endpoint} answered {status}"})

    def _work(self) -> None:
        while True:
            time.sleep(2)
            batch = [self._waiting.popleft() for _ in range(min(len(self._waiting), 5000))]
            if not batch:
                continue
            try:
                lines = "".join(json.dumps({"create": {"_index": INDEX + r["@timestamp"][:10].replace("-", ".")}}) + "\n" + json.dumps(r) + "\n" for r in batch)
                status, said = ask(self._to, "POST", "/_bulk", lines.encode("utf-8"))
                if status != 200 or json.loads(said).get("errors"):
                    raise OSError(f"Elasticsearch refused the records ({status})")
                self._tell(None)
                self._clean()
            except (OSError, ValueError, http.client.HTTPException) as e:
                self._waiting.extendleft(reversed(batch[-(WAITING - len(self._waiting)):] if len(self._waiting) < WAITING else []))
                self._tell(f"The practice shop's logs wait: {str(e)[:160]}")

    def _tell(self, what: str | None) -> None:
        if what != self._said:
            print(what or "The practice shop's logs are written.", file=sys.stderr if what else sys.stdout, flush=True)
        self._said = what

    def _clean(self) -> None:
        """Once a day the days before the last two weeks are removed, each by its full name."""
        today = datetime.now(timezone.utc).date()
        if self._cleaned == today:
            return
        for back in range(KEEP_DAYS + 1, KEEP_DAYS + 40):
            ask(self._to, "DELETE", f"/{INDEX}{(today - timedelta(days=back)).strftime('%Y.%m.%d')}?ignore_unavailable=true")
        self._cleaned = today


def control_key(home: str | Path) -> str:
    """What the engine shows this shop to change how it behaves. Made from the engine's key, so a request of a scenario cannot know it."""
    return hashlib.sha256(("practice." + (Path(home) / "control.key").read_text(encoding="ascii").strip()).encode()).hexdigest()


class Shop:
    def __init__(self, logs: Logs, home: str | None = None):
        self.logs, self.home, self.slow_ms = logs, home, 0
        self.second = self.answered = self.orders = 0

    def _catalog(self, path: str) -> tuple[int, object, str]:
        if path == "/api/products":
            return 200, [{"id": n, "name": f"Product {n}"} for n in range(1, 11)], "GET /products"
        given = path.rsplit("/", 1)[1]
        right = given.isascii() and given.isdigit() and 1 <= int(given) <= PRODUCTS
        return (200, {"id": int(given), "name": f"Product {int(given)}"}, "GET /products/{id}") if right else (404, {"code": "not_found"}, "GET /products/{id}")

    def _order(self, body: bytes) -> tuple[int, object, str]:
        try:
            order = json.loads(body)
            right = type(order["productId"]) is int and 1 <= order["productId"] <= PRODUCTS and type(order["quantity"]) is int and 1 <= order["quantity"] <= 10
        except (ValueError, KeyError, TypeError):
            return 400, {"code": "order"}, "POST /orders"
        if not right:
            return 422, {"code": "order"}, "POST /orders"
        self.orders += 1
        return 201, {"id": self.orders}, "POST /orders"

    async def visit(self, method: str, path: str, body: bytes, client: str, counted: bool = True) -> tuple[int, object]:
        """One request through the shop, and one record for each service it reached."""
        began, trace = time.perf_counter(), secrets.token_hex(16)
        took = lambda since: (time.perf_counter() - since) * 1000
        products = path.startswith("/api/products/") or path == "/api/products"
        endpoint = "GET /api/products" if path == "/api/products" else "GET /api/products/{id}" if products else "POST /api/orders" if path == "/api/orders" else "other"
        if self.slow_ms:
            await asyncio.sleep(self.slow_ms / 1000 * random.uniform(0.8, 1.2))
        now = int(time.time())
        if now != self.second:
            self.second, self.answered = now, 0
        self.answered += counted
        if counted and self.answered > HOLDS:
            self.logs.add(GATEWAY, endpoint, 503, took(began), trace, client, "overloaded")
            return 503, {"code": "overloaded"}
        inner = None
        if (products and method == "GET") or (path == "/api/orders" and method == "POST"):
            await asyncio.sleep(random.uniform(0.004, 0.01))
            since = time.perf_counter()
            await asyncio.sleep(random.uniform(0.008, 0.02) if products else random.uniform(0.015, 0.035))
            status, data, inner = self._catalog(path) if products else self._order(body)
            self.logs.add(CATALOG if products else ORDERS, inner, status, took(since), trace, GATEWAY, data.get("code") if isinstance(data, dict) else None)
        else:
            status, data = 404, {"code": "not_found"}
        self.logs.add(GATEWAY, endpoint, status, took(began), trace, client, data.get("code") if isinstance(data, dict) else None)
        return status, data

    async def visitors(self) -> None:
        while True:
            await asyncio.sleep(random.expovariate(VISITORS))
            kind = random.random()
            if kind < 0.55:
                await self.visit("GET", "/api/products", b"", "practice-web", False)
            elif kind < 0.85:
                await self.visit("GET", f"/api/products/{random.randint(1, PRODUCTS)}", b"", "practice-web", False)
            else:
                await self.visit("POST", "/api/orders", json.dumps({"productId": random.randint(1, PRODUCTS), "quantity": random.randint(1, 3)}).encode(), "practice-web", False)

    def behave(self, scope, body: bytes) -> tuple[int, object]:
        """How slow it is, for the engine alone. It is as quick as usual again after a restart."""
        given = dict(scope["headers"]).get(b"x-practice-key", b"")
        try:
            if self.home is None or not hmac.compare_digest(given, control_key(self.home).encode()):
                return 404, {"code": "not_found"}
            if scope["method"] == "POST":
                slow = json.loads(body)["slow_ms"]
                if type(slow) is not int or not 0 <= slow <= SLOWEST:
                    return 422, {"code": "slow_ms"}
                self.slow_ms = slow
            return 200, {"slow_ms": self.slow_ms}
        except (OSError, ValueError, KeyError, TypeError):
            return 400, {"code": "body"}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            if len(body) < 65_536:
                body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if scope["path"] == "/_practice":
            status, data = self.behave(scope, body)
        else:
            status, data = await self.visit(scope["method"], scope["path"], body, "simulation")
        raw = json.dumps(data).encode()
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]})
        await send({"type": "http.response.body", "body": raw})


async def serve(port: int, to: dict | None) -> None:
    shop = Shop(Logs(to), os.environ.get("SIM_AGENT_HOME"))
    server = uvicorn.Server(uvicorn.Config(shop, host="127.0.0.1", port=port, log_level="warning", access_log=False, server_header=False))
    visitors = asyncio.create_task(shop.visitors())
    try:
        await server.serve()
    finally:
        visitors.cancel()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="The practice shop of the Simulation page.")
    parser.add_argument("--port", type=int, default=5460)
    parser.add_argument("--settings", type=Path)
    args = parser.parse_args()
    found = json.loads(args.settings.read_text(encoding="utf-8-sig")) if args.settings and args.settings.exists() else {}
    asyncio.run(serve(args.port, (found.get("Watching") or {}).get("Practice")))
