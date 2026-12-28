"""One source of the current time: the real clock, or a fixed replay time.

Code that needs "now" takes a clock instead of calling datetime.now(), so a
rehearsal can replay the same day and get the same answer.
"""
from datetime import datetime, timezone


def parse_time(value, field='time'):
    """Read an ISO 8601 time that names its offset. Returns an aware UTC datetime."""
    if not isinstance(value, str):
        raise ValueError(field + ': ISO time with an offset required')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(field + ': ISO time with an offset required') from None
    if parsed.tzinfo is None:
        raise ValueError(field + ': ISO time with an offset required')
    return parsed.astimezone(timezone.utc)


def format_time(value):
    """Fixed-width UTC text, so stored times sort correctly as strings."""
    if value.tzinfo is None:
        raise ValueError('Aware datetime required')
    utc = value.astimezone(timezone.utc).replace(tzinfo=None)
    return utc.isoformat(timespec='microseconds') + 'Z'


class SystemClock:
    mode = 'real'

    def now(self):
        return datetime.now(timezone.utc)


class ReplayClock:
    """Stays at one time until advanced. It never moves backwards."""
    mode = 'replay'

    def __init__(self, start):
        self._now = parse_time(start, 'as_of') if isinstance(start, str) else start.astimezone(timezone.utc)

    def now(self):
        return self._now

    def advance(self, to):
        target = parse_time(to, 'to') if isinstance(to, str) else to.astimezone(timezone.utc)
        if target < self._now:
            raise ValueError('Replay clock cannot move backwards')
        self._now = target
        return self._now
