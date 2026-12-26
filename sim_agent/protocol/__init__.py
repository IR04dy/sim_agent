"""The scenario protocol: schema, validation, canonical form and the plain-language summary."""

from .canonical import canonical, canonical_json, digest, to_yaml
from .model import PROTOCOL, Scenario
from .render import Summary, summarize
from .validate import Issue, Result, validate_data, validate_text

__all__ = [
    "PROTOCOL", "Scenario", "Issue", "Result", "Summary",
    "validate_text", "validate_data", "canonical", "canonical_json", "digest", "to_yaml", "summarize",
]
