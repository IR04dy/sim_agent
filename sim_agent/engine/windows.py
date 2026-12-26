"""Ten-second windows: what was measured, as the load executor reports it for each period.

A window comes from one of two places with the same content. The report file is written when a run
ends and is the exact record. The console prints each period about three seconds after it closes, and
is what remains when a run is stopped or dies before its report exists.

Periods follow the clock's ten-second marks, so the first and the last window of a run are partial.
"""

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

_ENDPOINT = "plugins.metrics-by-endpoint."
_NO_ANSWER = "errors."
TIMEOUTS = ("ETIMEDOUT", "ESOCKETTIMEDOUT")


@dataclass
class Window:
    start_ms: int                      # the clock mark the period starts at
    first_ms: int                      # first and last measurement inside it
    last_ms: int
    arrivals: int = 0                  # virtual users started
    sent: int = 0                      # requests sent
    skipped: int = 0                   # arrivals dropped because the cap on requests in flight was reached
    rate: float = 0.0                  # requests a second: sent over the width of the window
    codes: dict = field(default_factory=dict)      # status -> answers
    errors: dict = field(default_factory=dict)     # kind -> requests with no answer
    response_ms: dict = field(default_factory=dict)
    by_request: dict = field(default_factory=dict)  # request id -> {"codes", "errors", "response_ms"}

    @property
    def mid_ms(self) -> int:
        return (self.first_ms + self.last_ms) // 2

    def to_dict(self) -> dict:
        return asdict(self)


def _summary(s: dict) -> dict:
    return {k: s[k] for k in ("min", "max", "p50", "p95", "p99", "count") if s.get(k) is not None}


def build(start_ms: int, first_ms: int, last_ms: int, counters: dict, summaries: dict) -> Window:
    w = Window(start_ms, first_ms, last_ms)
    w.arrivals = int(counters.get("vusers.created", 0))
    w.sent = int(counters.get("http.requests", 0))
    w.skipped = int(counters.get("vusers.skipped", 0))
    w.response_ms = _summary(summaries.get("http.response_time", {}))
    for key, value in counters.items():
        if key.startswith("http.codes."):
            w.codes[key[11:]] = int(value)
        elif key.startswith(_NO_ANSWER):
            w.errors[key[len(_NO_ANSWER):]] = int(value)
        elif key.startswith(_ENDPOINT):
            name, kind, what = key[len(_ENDPOINT):].split(".", 2) if key.count(".") >= 4 else (None, None, None)
            if kind in ("codes", "errors"):
                w.by_request.setdefault(name, {"codes": {}, "errors": {}, "response_ms": {}})[kind][what] = int(value)
    for key, value in summaries.items():
        if key.startswith(_ENDPOINT + "response_time."):
            name = key[len(_ENDPOINT) + 14:]
            w.by_request.setdefault(name, {"codes": {}, "errors": {}, "response_ms": {}})["response_ms"] = _summary(value)
    # Not the executor's own rate figure: it adds up rounded figures from its threads and overstates a ramp.
    w.rate = round(w.sent / max(1.0, (last_ms - first_ms) / 1000), 1)
    return w


def from_report(report: dict) -> list[Window]:
    out = []
    for period in report.get("intermediate", []):
        counters = period.get("counters") or {}
        if not counters:
            continue
        start = int(period["period"])
        out.append(build(start, int(period.get("firstMetricAt") or start), int(period.get("lastMetricAt") or start + 10_000),
                         counters, period.get("summaries") or {}))
    return out


# ── The console ──────────────────────────────────────────────────────
_PERIOD = re.compile(r"^Metrics for period to: (\d\d):(\d\d):(\d\d)\(([+-])(\d\d)(\d\d)\) \(width: ([\d.]+)s\)")
_LINE = re.compile(r"^(\s*)(\S[^:]*):\s*\.*\s*(\S*)\s*$")
PHASE_STARTED = re.compile(r"^Phase started: (.+) \(index: (\d+), duration: (\d+)s\)")


def _clock(h: str, m: str, s: str, sign: str, oh: str, om: str) -> int:
    """A time of day with its offset, as the moment nearest to now."""
    zone = timezone((1 if sign == "+" else -1) * timedelta(hours=int(oh), minutes=int(om)))
    now = datetime.now(zone)
    moment = now.replace(hour=int(h), minute=int(m), second=int(s), microsecond=0)
    if moment - now > timedelta(hours=12):
        moment -= timedelta(days=1)
    elif now - moment > timedelta(hours=12):
        moment += timedelta(days=1)
    return int(moment.timestamp() * 1000)


class ConsoleReader:
    """Feed it the executor's console lines one at a time. It calls on_window for each period it completes."""

    def __init__(self, on_window=None, on_phase=None):
        self.windows: list[Window] = []
        self._on_window, self._on_phase = on_window, on_phase
        self._open: dict | None = None

    def feed(self, line: str) -> None:
        text = line.rstrip()
        started = PHASE_STARTED.match(text)
        if started and self._on_phase:
            self._on_phase(started.group(1), int(started.group(2)))
        period = _PERIOD.match(text)
        if period:
            self._close()
            end = _clock(*period.groups()[:6])
            self._open = {"end": end, "width": float(period.group(7)), "counters": {}, "summaries": {}, "group": None, "seen": False}
            return
        block = self._open
        if block is None:
            return
        if not text.strip() or set(text.strip()) == {"-"}:
            if block["seen"] and not text.strip():
                self._close()
            return
        m = _LINE.match(text)
        if not m:
            self._close()
            return
        indent, name, value = m.groups()
        block["seen"] = True
        if value == "":
            block["group"] = name            # a summary heading: its figures follow, indented
        elif indent and block["group"]:
            try:
                block["summaries"].setdefault(block["group"], {})[name] = float(value)
            except ValueError:
                pass
        else:
            block["group"] = None
            try:
                block["counters"][name] = float(value)
            except ValueError:          # http.request_rate, written as 20/sec, is not used
                pass

    def _close(self) -> None:
        block, self._open = self._open, None
        if not block or not block["counters"]:
            return
        for summary in block["summaries"].values():
            if "median" in summary:
                summary.setdefault("p50", summary["median"])
        end = block["end"]
        start = (end - 1) // 10_000 * 10_000
        window = build(start, int(end - block["width"] * 1000), end, block["counters"], block["summaries"])
        self.windows.append(window)
        if self._on_window:
            self._on_window(window)

    def finish(self) -> list[Window]:
        self._open = None      # a block cut off in the middle would understate what was sent
        return self.windows
