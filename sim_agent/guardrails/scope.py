"""Where a request may go: one origin, the registered target's. Default deny.

The pattern is the mapping bot's ScopeValidator, narrowed from a host to a full origin (scheme, host and
port) and to paths. Every address the engine is about to use goes through Origin.join, whether it is
computed before a run for the load executor or built at send time by the engine's own sender.
"""

import ipaddress
from urllib.parse import urlsplit


class ScopeError(Exception):
    """An address that is not on the target."""


class Origin:
    def __init__(self, base_url: str):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ScopeError("A target address is http or https with a host, for example http://127.0.0.1:5320.")
        if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
            raise ScopeError("A target address is an origin only: no path, query, fragment or sign-in in it.")
        self.scheme, self.host = parts.scheme, parts.hostname.lower()
        self.port = parts.port or (443 if parts.scheme == "https" else 80)

    @property
    def url(self) -> str:
        default = (self.scheme == "http" and self.port == 80) or (self.scheme == "https" and self.port == 443)
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}" + ("" if default else f":{self.port}")

    @property
    def is_loopback(self) -> bool:
        if self.host == "localhost":
            return True
        try:
            return ipaddress.ip_address(self.host).is_loopback
        except ValueError:
            return False

    def contains(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False
        return (parts.scheme, (parts.hostname or "").lower(), port) == (self.scheme, self.host, self.port) and not parts.username and not parts.password

    def join(self, path: str) -> str:
        """The full address of a path on the target. Refuses anything that would land elsewhere."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path or any(c.isspace() or ord(c) < 32 for c in path):
            raise ScopeError(f"Not a path on the target: {path!r}")
        url = self.url + path
        if not self.contains(url):
            raise ScopeError(f"This address leaves the target: {url!r}")
        return url
