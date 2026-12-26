"""One normal form for a scenario, its digest, and its YAML for people.

Two documents that say the same thing ("120s" or "2m", an assertion as a line or spelled out, keys in
another order, a default written or left out) have the same canonical form and so the same digest.
The digest is what an approval is bound to.
"""

import hashlib
import json

import yaml

from .model import Scenario


def canonical(scenario: Scenario) -> dict:
    return scenario.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_defaults=True)


def canonical_json(scenario: Scenario) -> str:
    return json.dumps(canonical(scenario), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(scenario: Scenario) -> str:
    return hashlib.sha256(canonical_json(scenario).encode("utf-8")).hexdigest()


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):   # the reader refuses aliases, so never write one
        return True


def to_yaml(scenario: Scenario) -> str:
    """The scenario in the schema's own section order, assertions spelled out."""
    return yaml.dump(canonical(scenario), Dumper=_Dumper, sort_keys=False, allow_unicode=True, default_flow_style=False, width=110)
