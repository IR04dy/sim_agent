"""The engine's own HTTP sender: precondition checks, teardown steps and the stress pattern.

It acts only as an outside client of the target. Every request goes through Origin.join at send time,
so no path or value can take it elsewhere, and a redirect is never followed: the answer is recorded as
it came. Proxy settings from the environment are ignored.
"""

import asyncio
import threading
import time
from collections import Counter
from dataclasses import dataclass

import httpx

from ..guardrails.scope import Origin

USER_AGENT = "marsad-sim-agent/0.1"
STRESS_IN_FLIGHT = 20       # stress requests at once; the rest are skipped and counted
SLOW_BODY = 100             # bytes of a slow send


@dataclass(frozen=True)
class Outcome:
    at: float
    ms: float
    status: int | None = None
    error: str | None = None

    @property
    def answered(self) -> bool:
        return self.status is not None


def _kind(e: Exception) -> str:
    if isinstance(e, httpx.TimeoutException):
        return "timeout"
    if isinstance(e, httpx.ConnectError):
        return "refused"
    return type(e).__name__


class Sender:
    def __init__(self, origin: Origin, timeout: float = 10.0, headers: dict | None = None):
        self.origin, self._deadline = origin, timeout
        self._client = httpx.Client(follow_redirects=False, trust_env=False, timeout=timeout, headers={"user-agent": USER_AGENT, **(headers or {})})

    def send(self, method: str, path: str, query: dict | None = None, json_body: object = None, headers: dict | None = None,
             halt: threading.Event | None = None) -> Outcome:
        """One request. Returns by the deadline or when halt is set, even if the target answers a byte at a time.
        Only the status is used: the body of the answer is not read."""
        url = self.origin.join(path)     # raises ScopeError before anything is sent
        started, clock = time.time(), time.perf_counter()
        box: list = []

        def work() -> None:
            try:
                with self._client.stream(method, url, params=query or None, json=json_body, headers=headers) as response:
                    box.append(Outcome(started, round((time.perf_counter() - clock) * 1000, 1), status=response.status_code))
            except Exception as e:
                box.append(Outcome(started, round((time.perf_counter() - clock) * 1000, 1), error=_kind(e)))

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        while thread.is_alive() and not box:
            if halt is not None and halt.is_set():
                return Outcome(started, round((time.perf_counter() - clock) * 1000, 1), error="stopped")
            if time.perf_counter() - clock > self._deadline:
                return Outcome(started, round((time.perf_counter() - clock) * 1000, 1), error="timeout")
            thread.join(0.05)
        return box[0]

    def close(self) -> None:
        self._client.close()


def padded_body(size: int) -> bytes:
    """A JSON body of exactly this many bytes."""
    frame = b'{"padding":""}'
    return frame[:-2] + b"x" * max(0, size - len(frame)) + frame[-2:] if size >= len(frame) else b"x" * size


class Stress(threading.Thread):
    """One stress pattern, sent to one call at a steady rate for a time, beside the load executor.

    large-payload: a body of `size` bytes. slow-send: a small body kept on its way for `hold` seconds, a byte at a time."""

    def __init__(self, origin: Origin, method: str, path: str, rate: float, seconds: float, size: int | None = None, hold: float | None = None, delay: float = 0.0,
                 timeout: float = 30.0, headers: dict | None = None):
        super().__init__(daemon=True)
        self._url = origin.join(path)
        self.pattern = "slow-send" if hold else "large-payload"
        self._method, self._body, self._hold = method, padded_body(size or SLOW_BODY), hold
        self._headers, timeout = headers or {}, timeout + (hold or 0)
        self._rate, self._seconds, self._delay, self._timeout = rate, seconds, delay, timeout
        self._halt = threading.Event()
        self.sent = self.skipped = 0
        self.statuses: Counter = Counter()
        self.errors: Counter = Counter()
        self.times: list[float] = []
        self.first_at = self.last_at = None

    def run(self) -> None:
        asyncio.run(self._main())

    def stop(self) -> None:
        self._halt.set()

    async def _one(self, client: httpx.AsyncClient) -> None:
        clock = time.perf_counter()
        try:
            async with asyncio.timeout(self._timeout):
                content = self._slowly() if self._hold else self._body
                async with client.stream(self._method, self._url, content=content, headers={"content-type": "application/json", "content-length": str(len(self._body))}) as response:
                    self.statuses[response.status_code] += 1
        except TimeoutError:
            self.errors["timeout"] += 1
        except httpx.HTTPError as e:
            self.errors[_kind(e)] += 1
        self.times.append(round((time.perf_counter() - clock) * 1000, 1))

    async def _slowly(self):
        for i in range(len(self._body)):
            yield self._body[i:i + 1]
            await asyncio.sleep(self._hold / len(self._body))

    async def _main(self) -> None:
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=self._timeout, headers={"user-agent": USER_AGENT, **self._headers},
                                     limits=httpx.Limits(max_connections=STRESS_IN_FLIGHT + 1)) as client:
            begin = time.monotonic() + self._delay
            tasks: set = set()
            n = 0
            while not self._halt.is_set():
                due = begin + n / self._rate
                if due - begin >= self._seconds:
                    break
                wait = due - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(min(wait, 0.2))
                    continue
                n += 1
                if len(tasks) >= STRESS_IN_FLIGHT:
                    self.skipped += 1
                    continue
                now = time.time()
                self.first_at = self.first_at or now
                self.last_at = now
                self.sent += 1
                task = asyncio.create_task(self._one(client))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            if self._halt.is_set():
                for task in tasks:
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    def result(self) -> dict:
        times = sorted(self.times)
        def at(share: float):
            return times[min(len(times) - 1, int(share * len(times)))] if times else None
        return {"pattern": self.pattern, "bytes": len(self._body), "hold_seconds": self._hold, "sent": self.sent, "skipped": self.skipped,
                "statuses": {str(k): v for k, v in sorted(self.statuses.items())}, "errors": dict(self.errors),
                "first_at": self.first_at, "last_at": self.last_at, "response_ms": {"p50": at(0.5), "p95": at(0.95), "max": times[-1] if times else None}}
