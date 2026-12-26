"""The engine's own configuration: hard maximums, who may approve, and addresses that are never a target.

Read once at start from engine.json in the engine's data folder, if the owner put one there. No call on
the control interface, no scenario and no model reply can change it. An unknown key stops the engine:
a misspelled limit must not be silently ignored.

    {"max_arrivals": 500, "max_duration": 3600, "max_requests": 2000000, "max_in_flight": 1000,
     "second_person_for": [], "approval_minutes": 30, "protected_ports": [5188, ...], "keep_days": 180}

Every run needs an approval. One person may ask for a run and approve it (OD-4, the owner, 2026-12-17). A site
that wants a different person to approve some runs lists them: "second_person_for": ["overload", "stress", "mutation"].
"""

import json
from dataclasses import dataclass
from pathlib import Path

from ..engine.limits import ENGINE_MAX, HARD, Limits

CATEGORIES = ("overload", "stress", "mutation")
# On this machine these belong to the operational plane or to shared services: Marsad and its gateway, the
# monitored shop and both control pages, both Elasticsearch servers, the models, the other gateways, the databases, the
# simulation Marsad, and the engine itself.
PROTECTED_PORTS = (5188, 5189, 5197, 5198, 5300, 5301, 5302, 5303, 5310, 5330, 5420, 5440, 5441, 9200, 9300, 9243, 9343, 7461, 8000, 8001, 4000, 4100, 1433, 5432)


@dataclass(frozen=True)
class Settings:
    engine_max: Limits = ENGINE_MAX
    hard: Limits = HARD                          # no rule of Marsad goes above this; engine.json, where the owner put one, is the last word
    second_person_for: frozenset = frozenset()   # OD-4: one person is enough
    approval_minutes: int = 30
    protected_ports: frozenset = frozenset(PROTECTED_PORTS)
    keep_days: int = 180                                    # ten-second windows, readings of Marsad and run folders


def load(folder: str | Path) -> Settings:
    path = Path(folder) / "engine.json"
    if not path.exists():
        return Settings()
    data = json.loads(path.read_text(encoding="utf-8"))
    numbers = ("max_arrivals", "max_duration", "max_requests", "max_in_flight", "approval_minutes", "keep_days")
    unknown = set(data) - set(numbers) - {"second_person_for", "protected_ports"}
    if unknown:
        raise ValueError(f"engine.json: unknown setting {sorted(unknown)}")
    for key in numbers:
        if key in data and (isinstance(data[key], bool) or not isinstance(data[key], (int, float)) or data[key] <= 0):
            raise ValueError(f"engine.json: {key} must be a number above 0")
    if set(data.get("second_person_for", [])) - set(CATEGORIES):
        raise ValueError(f"engine.json: second_person_for takes {CATEGORIES}")
    limits = Limits(float(data.get("max_arrivals", ENGINE_MAX.max_arrivals)), int(data.get("max_duration", ENGINE_MAX.max_duration)),
                    int(data.get("max_requests", ENGINE_MAX.max_requests)), int(data.get("max_in_flight", ENGINE_MAX.max_in_flight)))
    # Protected ports can be added to, never taken away.
    named = set(data) & {"max_arrivals", "max_duration", "max_requests", "max_in_flight"}
    hard = Limits(*(getattr(limits if k in named else HARD, k) for k in ("max_arrivals", "max_duration", "max_requests", "max_in_flight")))
    return Settings(limits, hard, frozenset(data.get("second_person_for", [])), int(data.get("approval_minutes", 30)),
                    frozenset(PROTECTED_PORTS) | frozenset(int(p) for p in data.get("protected_ports", [])), int(data.get("keep_days", 180)))
