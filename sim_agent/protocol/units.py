"""Unit values of the scenario protocol.

A value with a unit is always written as text with its unit ("5/s", "2m", "1500ms", "1%", "512KB").
A bare number is refused, so nobody has to guess the unit. Each value is stored in one normal
spelling, which is what makes "120s" and "2m" the same scenario.
"""

import re

from pydantic_core import PydanticCustomError

MAX_RATE = 100_000.0          # requests a second. The engine and the target set far lower ceilings.
MAX_DURATION = 7 * 24 * 3600  # seconds
MAX_TIME_MS = 600_000
MAX_SIZE = 16 * 1024 * 1024   # bytes

_RATE = re.compile(r"^(\d{1,6}(?:\.\d{1,3})?)\s?/\s?s$")
_DURATION = re.compile(r"^(\d{1,6})\s?(s|m|h)$")
_TIME = re.compile(r"^(?:(\d{1,7})\s?ms|(\d{1,4}(?:\.\d{1,3})?)\s?s)$")
_PERCENT = re.compile(r"^(\d{1,3}(?:\.\d{1,3})?)\s?%$")
_SIZE = re.compile(r"^(\d{1,8})\s?(B|KB|MB)$")


def _text(value: object, rule: str, example: str) -> str:
    if not isinstance(value, str):
        raise PydanticCustomError(rule, "Write this as text with its unit, for example {example}.", {"example": example})
    return value.strip()


def _number(n: float) -> str:
    return str(int(n)) if n == int(n) else f"{n:.3f}".rstrip("0")


# ── Rate: requests a second ──────────────────────────────────────────
def rate_value(text: str) -> float:
    return float(text[:-2])


def format_rate(per_second: float) -> str:
    return _number(per_second) + "/s"


def rate(value: object) -> str:
    text = _text(value, "rate.format", "5/s")
    m = _RATE.match(text)
    if not m:
        raise PydanticCustomError("rate.format", "A rate is requests a second, written like 5/s or 0.5/s.")
    n = float(m.group(1))
    if not 0 < n <= MAX_RATE:
        raise PydanticCustomError("rate.range", "A rate must be above 0/s and at most {max}/s.", {"max": int(MAX_RATE)})
    return format_rate(n)


# ── Duration: whole seconds, minutes or hours ────────────────────────
def duration_seconds(text: str) -> int:
    return int(text[:-1]) * {"s": 1, "m": 60, "h": 3600}[text[-1]]


def format_duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def duration(value: object) -> str:
    text = _text(value, "duration.format", "90s")
    m = _DURATION.match(text)
    if not m:
        raise PydanticCustomError("duration.format", "A duration is a whole number of seconds, minutes or hours, written like 90s, 2m or 1h.")
    seconds = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]
    if not 0 < seconds <= MAX_DURATION:
        raise PydanticCustomError("duration.range", "A duration must be at least 1s and at most 7 days.")
    return format_duration(seconds)


# ── Time: a response time threshold, kept in milliseconds ────────────
def time_ms(text: str) -> int:
    return int(text[:-2])


def time(value: object) -> str:
    text = _text(value, "time.format", "1500ms")
    m = _TIME.match(text)
    if not m:
        raise PydanticCustomError("time.format", "A response time is written like 1500ms or 1.5s.")
    ms = int(m.group(1)) if m.group(1) else round(float(m.group(2)) * 1000)
    if not 0 < ms <= MAX_TIME_MS:
        raise PydanticCustomError("time.range", "A response time must be above 0 and at most 10 minutes.")
    return f"{ms}ms"


# ── Percentage ───────────────────────────────────────────────────────
def percent_value(text: str) -> float:
    return float(text[:-1])


def percent(value: object) -> str:
    text = _text(value, "percent.format", "1%")
    m = _PERCENT.match(text)
    if not m or float(m.group(1)) > 100:
        raise PydanticCustomError("percent.format", "A percentage is written like 1% or 99.5%, from 0% to 100%.")
    return _number(float(m.group(1))) + "%"


# ── Size of a payload ────────────────────────────────────────────────
def size_bytes(text: str) -> int:
    m = _SIZE.match(text)
    return int(m.group(1)) * {"B": 1, "KB": 1024, "MB": 1024 * 1024}[m.group(2)]


def size(value: object) -> str:
    text = _text(value, "size.format", "512KB")
    m = _SIZE.match(text)
    if not m:
        raise PydanticCustomError("size.format", "A size is written like 800B, 512KB or 2MB.")
    n = size_bytes(text)
    if not 0 < n <= MAX_SIZE:
        raise PydanticCustomError("size.range", "A size must be above 0 and at most 16MB.")
    for unit, factor in (("MB", 1024 * 1024), ("KB", 1024)):
        if n % factor == 0:
            return f"{n // factor}{unit}"
    return f"{n}B"
