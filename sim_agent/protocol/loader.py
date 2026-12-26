"""Reads a scenario document, YAML or JSON, into plain data. Strict on purpose.

Refused here, before any schema check: a document over 64 KB, more than one YAML document, a repeated
key (the second "limits" would silently win), a YAML anchor or alias, a key that is not text, a date
(quote it), and a number that is not finite.
"""

import json
import math

import yaml

MAX_DOCUMENT_BYTES = 64 * 1024


class DocumentError(Exception):
    def __init__(self, rule: str, message: str):
        super().__init__(message)
        self.rule, self.message = rule, message


class _Loader(yaml.SafeLoader):
    """YAML limited to what JSON can say: no dates, no repeated keys, text keys only."""


# A plain 2026-12-16 stays text instead of becoming a date object.
_Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _mapping(loader: _Loader, node: yaml.MappingNode) -> dict:
    out: dict = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        line = key_node.start_mark.line + 1
        if not isinstance(key, str):
            raise DocumentError("document.type", f"Line {line}: the key {key!r} must be text. Quote it.")
        if key in out:
            raise DocumentError("document.duplicate_key", f"Line {line}: the key '{key}' appears twice in the same section.")
        out[key] = loader.construct_object(value_node, deep=True)
    return out


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def _no_duplicates(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise DocumentError("document.duplicate_key", f"The key '{key}' appears twice in the same object.")
        out[key] = value
    return out


def _refuse_constant(name: str):
    raise DocumentError("document.type", f"{name} is not a number a scenario can hold.")


def _check(node: object, where: str = "") -> None:
    if isinstance(node, float) and not math.isfinite(node):
        raise DocumentError("document.type", f"{where or 'The document'}: a number must be finite.")
    if isinstance(node, str) and any(0xD800 <= ord(c) <= 0xDFFF for c in node):
        raise DocumentError("document.type", f"{where or 'The document'}: this text holds half of a character.")
    if isinstance(node, dict):
        for key, value in node.items():
            _check(key, where)
            _check(value, f"{where}.{key}" if where else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _check(value, f"{where}[{i}]")
    elif node is not None and not isinstance(node, (str, int, float, bool)):
        raise DocumentError("document.type", f"{where or 'The document'}: {type(node).__name__} is not a value a scenario can hold.")


def read(text: str, kind: str | None = None) -> dict:
    """Parses text into a mapping. kind is "yaml", "json", or None to tell from the first character."""
    try:
        return _read(text, kind)
    except RecursionError:
        raise DocumentError("document.depth", "The document is nested too deeply.") from None
    except ValueError:      # a number of thousands of digits, or text that is not Unicode
        raise DocumentError("document.type", "The document holds a value that cannot be read.") from None


def _read(text: str, kind: str | None) -> dict:
    if not isinstance(text, str):
        raise DocumentError("document.type", "A scenario document is text.")
    if len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise DocumentError("document.size", "A scenario document may be at most 64 KB.")
    kind = kind or ("json" if text.lstrip().startswith("{") else "yaml")
    try:
        if kind == "json":
            data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_refuse_constant)
        else:
            if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text, Loader=_Loader)):
                raise DocumentError("document.alias", "YAML anchors and aliases (& and *) are not accepted. Write the value out.")
            data = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f"Line {mark.line + 1}: " if mark else ""
        raise DocumentError("document.syntax", f"{where}this is not valid YAML ({getattr(e, 'problem', None) or 'syntax error'}).") from None
    except json.JSONDecodeError as e:
        raise DocumentError("document.syntax", f"Line {e.lineno}: this is not valid JSON ({e.msg}).") from None
    if not isinstance(data, dict):
        raise DocumentError("document.type", "A scenario document is one mapping of sections.")
    _check(data)
    return data
