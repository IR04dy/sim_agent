"""The counting target: a stand-in system that records every request it receives.

Tests and trials point the engine at this instead of a real system. It answers on loopback only.

    python tests/standin.py --port 5460 --second 5461

Two listeners run in one process. The second is "somewhere else": a request that reaches it shows that
a redirect was followed or an address escaped the target. Each keeps its own counts.

What it serves (everything is counted, the control paths excepted):

    any path                200 {"ok": true}; a POST answers 201 with an id
    /slow?ms=N              waits N milliseconds first
    /missing                404        /reject   422        /boom   500
    /redirect               302 to the second listener
    GET  /_standin/stats    what was received
    POST /_standin/reset    forget it, and set behaviour: {"fail_above": 120, "slow_ms": 0}

    GET /shop/products/{id}, POST /shop/orders   check their input when "strict" is set: a wrong one is answered 4xx, and an order
                            whose quantity is "break_on" is answered 500

With "expect_header": [name, value] a request without it is answered 401. With fail_above set, a request that arrives in a second which already holds that many answers 503.
"""

import argparse
import asyncio
import json
import time
from collections import Counter
from urllib.parse import parse_qs

import uvicorn

KEEP = 400   # the first requests are kept whole, for checks on order and content


class Standin:
    def __init__(self, name: str, elsewhere: str | None = None):
        self.name, self.elsewhere = name, elsewhere
        self.reset({})

    def reset(self, behaviour: dict) -> None:
        self.fail_above = behaviour.get("fail_above")
        self.body_secret = behaviour.get("body_secret")
        self.strict, self.break_on = bool(behaviour.get("strict")), behaviour.get("break_on")
        self.expect_header = behaviour.get("expect_header")
        self.slow_ms = int(behaviour.get("slow_ms") or 0)
        self.total = 0
        self.by_second: Counter = Counter()
        self.by_tenth: Counter = Counter()
        self.by_path: Counter = Counter()
        self.by_status: Counter = Counter()
        self.agents: Counter = Counter()
        self.clients: set = set()
        self.first: list = []
        self.in_flight = self.max_in_flight = 0
        self.first_at = self.last_at = None

    def check(self, path: str, body: bytes) -> int | None:
        if path.startswith("/shop/products/"):
            given = path.rsplit("/", 1)[1]
            return None if given.isdigit() and 1 <= int(given) <= 40 else 404
        try:
            quantity = json.loads(body).get("quantity")
        except (ValueError, AttributeError):
            return 400
        if self.break_on is not None and quantity == self.break_on:
            return 500
        return None if type(quantity) is int and 1 <= quantity <= 10 else 422

    def stats(self) -> dict:
        seconds = sorted(self.by_second)
        return {
            "name": self.name, "total": self.total, "first_at": self.first_at, "last_at": self.last_at,
            "by_second": [[s, self.by_second[s]] for s in seconds],
            "by_tenth": [[t, self.by_tenth[t]] for t in sorted(self.by_tenth)],
            "by_path": dict(self.by_path), "by_status": {str(k): v for k, v in self.by_status.items()},
            "agents": dict(self.agents), "connections": len(self.clients), "max_in_flight": self.max_in_flight, "first": self.first,
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        path, method = scope["path"], scope["method"]
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break

        async def answer(status: int, payload: object, headers: list | None = None):
            data = json.dumps(payload).encode()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())] + (headers or [])})
            await send({"type": "http.response.body", "body": data})

        if path == "/_standin/stats":
            return await answer(200, self.stats())
        if path == "/_standin/reset":
            self.reset(json.loads(body or b"{}"))
            return await answer(200, {"reset": True})

        now = time.time()
        second = int(now)
        self.total += 1
        self.by_second[second] += 1
        self.by_tenth[int(now * 10)] += 1
        self.by_path[f"{method} {path}"] += 1
        self.first_at = self.first_at or now
        self.last_at = now
        headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        self.agents[headers.get("user-agent", "")] += 1
        if scope.get("client"):
            self.clients.add(tuple(scope["client"]))   # one entry for each connection the caller opened
        if len(self.first) < KEEP:
            self.first.append({"t": round(now, 3), "method": method, "path": path, "query": scope["query_string"].decode(),
                               "body": body[:2000].decode("utf-8", "replace"), "bytes": len(body)})
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            query = parse_qs(scope["query_string"].decode())
            wait = self.slow_ms + (int(query["ms"][0]) if path == "/slow" and "ms" in query else 0)
            if wait:
                await asyncio.sleep(wait / 1000)
            if self.fail_above is not None and self.by_second[second] > self.fail_above:
                status, payload, extra = 503, {"code": "overloaded"}, None
            elif self.expect_header and headers.get(self.expect_header[0]) != self.expect_header[1]:
                status, payload, extra = 401, {"code": "sign_in"}, None
            elif self.strict and path.startswith("/shop/") and (wrong := self.check(path, body)):
                status, payload, extra = wrong, {"code": "wrong"}, None
            elif path == "/redirect" and self.elsewhere:
                status, payload, extra = 302, {"moved": True}, [(b"location", (self.elsewhere + "/landed").encode())]
            elif path == "/missing":
                status, payload, extra = 404, {"code": "not_found"}, None
            elif path == "/reject":
                status, payload, extra = 422, {"code": "rejected"}, None
            elif path == "/boom":
                status, payload, extra = 500, {"code": "failed"}, None
            elif method == "POST":
                status, payload, extra = 201, {"id": self.total}, None
            else:
                status, payload, extra = 200, {"ok": True}, None
            if self.body_secret:
                payload = {**payload, "secret": self.body_secret}
            self.by_status[status] += 1
            await answer(status, payload, extra)
        finally:
            self.in_flight -= 1


async def serve(port: int, second: int) -> None:
    other = Standin("second")
    target = Standin("target", elsewhere=f"http://127.0.0.1:{second}")
    servers = [
        uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=p, log_level="warning", access_log=False))
        for app, p in ((target, port), (other, second))
    ]
    await asyncio.gather(*(server.serve() for server in servers))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="The counting target for simulation agent tests.")
    parser.add_argument("--port", type=int, default=5460)
    parser.add_argument("--second", type=int, default=5461)
    arguments = parser.parse_args()
    asyncio.run(serve(arguments.port, arguments.second))
