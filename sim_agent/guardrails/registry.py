"""What may be registered as a target. The registry is the allowlist: nothing runs without an entry."""

import ipaddress
import re
import socket
from dataclasses import dataclass, field

from ..engine.limits import Limits
from ..protocol.validate import Issue
from .scope import Origin, ScopeError
from .settings import CATEGORIES, Settings

_SLUG = re.compile(r"^[a-z][a-z0-9-]{1,63}\Z")
_TELEMETRY = re.compile(r"^marsad-sim-[a-z0-9-]{1,80}\Z")      # one index prefix: no comma, no wildcard
_PATH = re.compile(r"^/[A-Za-z0-9/_\-.{}~]{0,200}\Z")
KEYS = {"id", "base_url", "environment", "ceiling", "ordinary_arrivals", "unlocks", "services", "telemetry", "endpoints"}
CEILING_KEYS = {"max_arrivals", "max_duration", "max_requests", "max_in_flight"}


@dataclass(frozen=True)
class Target:
    """The external face of a registered system. A value left out means no, not yes."""
    id: str
    base_url: str
    environment: str
    ceiling: Limits | None = None
    ordinary_arrivals: float = 0.0          # above this rate a scenario is an overload
    unlocks: frozenset = frozenset()
    services: tuple = ()
    telemetry: str = ""
    endpoints: tuple = ()
    revision: int = 0
    credentials: dict = field(default_factory=dict, compare=False)      # name -> the header it goes into. Never the value. Not part of the registration.


def addresses(host: str) -> list:
    """Every address a host name leads to. This also undoes spellings such as 127.1 or 2130706433."""
    try:
        return [ipaddress.ip_address(item[4][0].split("%")[0]) for item in socket.getaddrinfo(host, None)]
    except (OSError, ValueError, UnicodeError):
        return []


def _own_addresses() -> set:
    return {a for a in addresses(socket.gethostname())}


def check_address(origin: Origin, settings: Settings) -> list[Issue]:
    """Run at registration, at planning and again at the start, because a name can come to lead elsewhere."""
    found = [getattr(a, "ipv4_mapped", None) or a for a in addresses(origin.host)]
    if not found:
        return [Issue("base_url", "target.unresolved", f"The host {origin.host} leads to no address.")]
    own = _own_addresses()
    if origin.port in settings.protected_ports and any(a.is_loopback or a.is_unspecified or a in own for a in found):
        return [Issue("base_url", "target.protected", f"Port {origin.port} on this machine belongs to the operational systems or to a shared service. It can never be a target.")]
    if any(a.is_link_local or a.is_multicast or a.is_reserved for a in found if not a.is_loopback and a not in own):
        return [Issue("base_url", "target.address", f"{origin.host} is not the address of a system that can be a target.")]
    return []


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e12


def read(data: dict, settings: Settings) -> tuple[Target | None, list[Issue]]:
    issues: list[Issue] = []

    def bad(path: str, rule: str, message: str, *values) -> None:
        issues.append(Issue(path, rule, message, values))

    for key in sorted(set(data) - KEYS):
        bad(key, "unknown_key", f"'{key}' is not part of a registration.")
    for key in sorted(KEYS - {"unlocks", "endpoints"} - set(data)):
        bad(key, "required", f"'{key}' is required.")
    if issues:
        return None, issues

    if not isinstance(data["id"], str) or not _SLUG.match(data["id"]):
        bad("id", "name.format", "An identifier is 2 to 64 lower-case letters, digits or hyphens, starting with a letter.")
    if data["environment"] == "production":
        bad("environment", "target.production", "A production system cannot be registered.")
    elif data["environment"] not in ("test", "staging"):
        bad("environment", "closed_list", "The environment is test or staging.")
    origin = None
    try:
        origin = Origin(str(data["base_url"]))
        issues += check_address(origin, settings)
    except (ScopeError, ValueError) as e:
        bad("base_url", "target.address", str(e))

    ceiling, top = data["ceiling"], settings.engine_max
    limits = None
    if not isinstance(ceiling, dict) or set(ceiling) != CEILING_KEYS or not all(_number(v) for v in ceiling.values()):
        bad("ceiling", "target.ceiling", f"A ceiling gives a number above 0 for each of: {', '.join(sorted(CEILING_KEYS))}.")
    else:
        limits = Limits(float(ceiling["max_arrivals"]), int(ceiling["max_duration"]), int(ceiling["max_requests"]), int(ceiling["max_in_flight"]))
        for key in sorted(CEILING_KEYS):
            if getattr(limits, key) > getattr(top, key):
                bad(f"ceiling.{key}", "target.above_engine", f"The engine's hard maximum is {getattr(top, key):g}. A target's ceiling cannot be above it.", f"{getattr(top, key):g}")
    ordinary = data["ordinary_arrivals"]
    if not _number(ordinary) or (limits and ordinary > limits.max_arrivals):
        bad("ordinary_arrivals", "target.ordinary", "ordinary_arrivals is the highest everyday rate, above 0 and not above the ceiling. Above it a scenario is an overload.")
    unlocks = data.get("unlocks", [])
    if not isinstance(unlocks, list) or any(u not in CATEGORIES for u in unlocks):
        bad("unlocks", "closed_list", f"unlocks is a list taken from: {', '.join(CATEGORIES)}.")
        unlocks = []
    services = data["services"]
    if not isinstance(services, list) or not 1 <= len(services) <= 20 or not all(isinstance(s, str) and _SLUG.match(s) for s in services):
        bad("services", "target.services", "services lists 1 to 20 catalog identifiers in the simulation Marsad.")
        services = []
    if not isinstance(data["telemetry"], str) or not _TELEMETRY.match(data["telemetry"]):
        bad("telemetry", "target.telemetry", "The target's request logs must go to an index that starts with marsad-sim-. Any other index can be read by the operational Marsad.")
    endpoints = data.get("endpoints", [])
    if not isinstance(endpoints, list) or len(endpoints) > 200 or not all(
            isinstance(e, dict) and set(e) <= {"method", "path", "note"} and e.get("method") in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
            and isinstance(e.get("path"), str) and _PATH.match(e["path"]) and isinstance(e.get("note", ""), str) and len(e.get("note", "")) <= 200 for e in endpoints):
        bad("endpoints", "target.endpoints", "endpoints is a list of up to 200 entries with method, path and an optional note.")
        endpoints = []
    if issues:
        return None, issues
    return Target(data["id"], origin.url, data["environment"], limits, float(ordinary), frozenset(unlocks), tuple(services), data["telemetry"], tuple(endpoints)), []


def to_data(t: Target) -> dict:
    return {"id": t.id, "base_url": t.base_url, "environment": t.environment, "ceiling": t.ceiling.to_dict(), "ordinary_arrivals": t.ordinary_arrivals,
            "unlocks": sorted(t.unlocks), "services": list(t.services), "telemetry": t.telemetry, "endpoints": list(t.endpoints)}


def from_data(data: dict, revision: int, credentials: dict | None = None) -> Target:
    return Target(data["id"], data["base_url"], data["environment"], Limits(**data["ceiling"]), data["ordinary_arrivals"], frozenset(data["unlocks"]),
                  tuple(data["services"]), data["telemetry"], tuple(data["endpoints"]), revision, credentials or {})
