"""The one way to the model: POST /scenario on the TSS AI Gateway running beside the engine.

Loopback only, no proxy, no redirect. The engine holds the gateway's key, never the model's.
"""

import hashlib
import json
import time
from urllib.parse import urlsplit

import httpx

LIMITS = {"request": 2_000, "previous": 8_000, "errors": 3_000}     # as in the gateway's scenario.py
MAX_ANSWER = 512 * 1024
# When the gateway does not take the connection, it may be starting again (Marsad restarts it within seconds). Nothing was sent, so
# trying again asks nothing twice.
AGAIN = (1, 2, 3)


class Unavailable(Exception):
    """No answer that could be used, for a reason another attempt would not change. code is a short word."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Gateway:
    def __init__(self, url: str, key: str, timeout: float = 150):
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1") or parts.path not in ("", "/") or parts.query or parts.username:
            raise ValueError("The gateway's address must be http on this machine, such as http://127.0.0.1:5441.")
        if len(key) < 16:
            raise ValueError("The gateway's key is missing or too short.")
        self._sleep = time.sleep
        self._known: tuple = (-60.0, None)
        self._client = httpx.Client(base_url=url, headers={"X-Gateway-Key": key}, timeout=httpx.Timeout(timeout, connect=5), trust_env=False, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    def model(self) -> str | None:
        """The model that writes now, by the name the gateway knows it under. None when it cannot be asked."""
        at, name = self._known
        if time.monotonic() - at > 10:
            try:
                name = (self._client.get("/metrics", timeout=3).json().get("scenario") or {}).get("local_model")
            except (httpx.HTTPError, ValueError, AttributeError, RecursionError):
                name = None
            self._known = (time.monotonic(), str(name)[:120] if name else None)
        return self._known[1]

    def ask(self, actor: str, brief: str, request: str, previous: str = "", errors: str = "") -> dict:
        """{"object": {...}} for a complete object, or {"code": "invalid_..."} for a reply worth correcting. Both carry model,
        instruction and digest. The person's name does not go out: the gateway gets a stand-in for its quota."""
        body = {"actor": hashlib.sha256(actor.strip().casefold().encode("utf-8")).hexdigest()[:16], "brief": brief, "request": request}
        if errors:
            body["errors"] = errors
            if previous:
                body["previous"] = previous
        for attempt in range(len(AGAIN) + 1):
            try:
                with self._client.stream("POST", "/scenario", json=body) as answer:
                    raw = b""
                    for chunk in answer.iter_bytes():
                        raw += chunk
                        if len(raw) > MAX_ANSWER:
                            raise Unavailable("provider_oversize")
                    status = answer.status_code
                break
            except httpx.ConnectError:
                if attempt == len(AGAIN):
                    raise Unavailable("gateway_unavailable") from None
                self._sleep(AGAIN[attempt])
            except httpx.HTTPError:
                raise Unavailable("gateway_unavailable") from None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise Unavailable("gateway_reply") from None
        data = data if isinstance(data, dict) else {}
        code = data.get("code")
        if status == 200 and isinstance(data.get("object"), dict):
            return data
        if status == 502 and isinstance(code, str) and code.startswith("invalid_") and code != "invalid_reply_shape":
            return data
        if status in (401, 404):
            code = "gateway_setup"
        raise Unavailable(code if isinstance(code, str) and len(code) < 60 and code.replace("_", "").isalnum() else "gateway_reply")
