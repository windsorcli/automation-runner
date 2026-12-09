"""Five-field cron expressions."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo

_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_SEARCH_LIMIT = timedelta(days=366 * 5)


def _parse_field(text: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        span, slash, step_text = part.partition("/")
        step = int(step_text) if slash else 1
        if span == "*":
            start, end = low, high
        else:
            first, dash, last = span.partition("-")
            start = int(first)
            end = int(last) if dash else (high if slash else start)
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"cron field out of range: {text!r}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    """A parsed cron expression."""

    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]

    @classmethod
    def parse(cls, expression: str) -> "Cron":
        """Parse `minute hour day month weekday`, with numbers, `*`, `,`, `-` and `/`."""
        fields = expression.split()
        if len(fields) != 5:
            raise ValueError(f"cron expression needs five fields: {expression!r}")
        minutes, hours, days, months, weekdays = (
            _parse_field(text, low, high) for text, (low, high) in zip(fields, _RANGES, strict=True)
        )
        # Sunday is both 0 and 7.
        weekdays = frozenset(day % 7 for day in weekdays)
        parsed = cls(expression, minutes, hours, days, months, weekdays)
        parsed.next_after(datetime(2000, 1, 1, tzinfo=UTC), UTC)
        return parsed

    def _day_matches(self, moment: datetime) -> bool:
        if moment.month not in self.months:
            return False
        day = moment.day in self.days
        weekday = moment.isoweekday() % 7 in self.weekdays
        fields = self.expression.split()
        # When both day fields are restricted, either one is enough.
        if not fields[2].startswith("*") and not fields[4].startswith("*"):
            return day or weekday
        return day and weekday

    def next_after(self, after: datetime, zone: tzinfo) -> datetime:
        """Return the first matching minute after `after`, in `zone`."""
        moment = after.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = moment + _SEARCH_LIMIT
        every_hour = self.expression.split()[1].startswith("*")
        while moment < limit:
            local = moment.astimezone(zone)
            if not self._day_matches(local) or local.hour not in self.hours:
                moment += timedelta(minutes=60 - local.minute)
                continue
            # A repeated wall-clock time runs once, unless the hour field is `*`.
            if local.minute in self.minutes and (every_hour or not local.fold):
                return local
            moment += timedelta(minutes=1)
        raise ValueError(f"cron expression never matches: {self.expression!r}")
