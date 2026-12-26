"""When a scheduled scenario is due. A due time makes a pending run, which waits for a person and sends nothing (SIM-FR48).

Times are this machine's local times. A due time that passed while the engine was off is recorded as missed, once:
a whole night of missed hours is one line, not many.
"""

from datetime import datetime, timedelta

EVERY = ("hour", "day", "week")
MIN_WINDOW, MAX_WINDOW = 10, 24 * 60


def next_due(every: str, at_time: str, weekday: int | None, after: float) -> float:
    """The first due time later than `after`. An hourly schedule uses only the minute of at_time. weekday: Monday is 0."""
    hour, minute = (int(x) for x in at_time.split(":"))
    now = datetime.fromtimestamp(after)
    if every == "hour":
        due, step = now.replace(minute=minute, second=0, microsecond=0), timedelta(hours=1)
    else:
        due, step = now.replace(hour=hour, minute=minute, second=0, microsecond=0), timedelta(days=1)
        if every == "week":
            due, step = due + timedelta(days=(weekday - due.weekday()) % 7), timedelta(days=7)
    while due.timestamp() <= after:
        due += step
    return due.timestamp()


def problem(every: object, at_time: object, weekday: object, window: object) -> str | None:
    if every not in EVERY:
        return "every is hour, day or week."
    try:
        datetime.strptime(str(at_time), "%H:%M")
    except ValueError:
        return "at is a time of day, written 02:30."
    if len(str(at_time)) != 5:
        return "at is a time of day, written 02:30."
    if (every == "week") != (isinstance(weekday, int) and not isinstance(weekday, bool) and 0 <= weekday <= 6):
        return "weekday is 0 for Monday to 6 for Sunday, and only for a weekly schedule."
    longest = 60 if every == "hour" else MAX_WINDOW
    if isinstance(window, bool) or not isinstance(window, int) or not MIN_WINDOW <= window <= longest:
        return f"window is how many minutes a person has to approve it: {MIN_WINDOW} to {longest}."
    return None
