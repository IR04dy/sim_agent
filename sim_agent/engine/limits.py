"""The caps on a run: the lowest of the engine's hard maximum, the target's ceiling and the scenario's own limits.

The engine's hard maximum is here, in the engine's own code and configuration. Nothing a scenario,
a console or the model sends can raise it.
"""

from dataclasses import asdict, dataclass

from ..protocol import units
from ..protocol.model import Scenario


@dataclass(frozen=True)
class Limits:
    max_arrivals: float      # requests a second
    max_duration: int        # seconds of load
    max_requests: int        # in all
    max_in_flight: int       # at once

    def to_dict(self) -> dict:
        return asdict(self)


# The usual values (OD-5). Four rules of Marsad set them (story D), up to HARD, which nothing a console sends can raise.
# The S0 trial held 2,000 requests a second against the stand-in.
ENGINE_MAX = Limits(max_arrivals=500.0, max_duration=3600, max_requests=2_000_000, max_in_flight=1000)
HARD = Limits(max_arrivals=2000.0, max_duration=14_400, max_requests=10_000_000, max_in_flight=5000)


def lowest(*parts: Limits) -> Limits:
    return Limits(*(min(getattr(p, k) for p in parts) for k in ("max_arrivals", "max_duration", "max_requests", "max_in_flight")))


def effective(scenario: Scenario, ceiling: Limits | None = None, engine: Limits = ENGINE_MAX) -> Limits:
    own = scenario.limits
    asked = Limits(
        units.rate_value(own.max_arrivals), units.duration_seconds(own.max_duration),
        own.max_requests if own.max_requests is not None else engine.max_requests,
        own.max_in_flight if own.max_in_flight is not None else engine.max_in_flight)
    parts = [engine, asked] + ([ceiling] if ceiling else [])
    return Limits(
        min(p.max_arrivals for p in parts), min(p.max_duration for p in parts),
        min(p.max_requests for p in parts), min(p.max_in_flight for p in parts))
