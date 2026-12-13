"""Sun events from the NOAA solar equations, with the standard library only."""

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from automation_runner.location import Location

SEARCH_DAYS = 366
_HORIZON = -0.833
_CIVIL = -6.0
_PASSES = 3

# Elevation of the sun, and whether the event is before noon.
_EVENTS: dict[str, tuple[float, bool] | None] = {
    "dawn": (_CIVIL, True),
    "sunrise": (_HORIZON, True),
    "noon": None,
    "sunset": (_HORIZON, False),
    "dusk": (_CIVIL, False),
}
EVENTS = tuple(_EVENTS)


@dataclass(frozen=True)
class SunSchedule:
    """A sun event at a place, moved by an offset."""

    event: str
    offset: timedelta
    location: Location

    @property
    def label(self) -> str:
        """Name of the trigger in logs."""
        return f"sun {self.event}" + (f" {self.offset}" if self.offset else "")

    def next_after(self, after: datetime) -> datetime | None:
        """Return the first time after `after`, or None when none occurs within 366 days."""
        return next_event(after, self.location, self.event, self.offset)


def _position(julian_century: float) -> tuple[float, float]:
    """Return the equation of time in minutes and the declination in radians."""
    t = julian_century
    mean_longitude = math.radians((280.46646 + t * (36000.76983 + t * 0.0003032)) % 360)
    anomaly = math.radians(357.52911 + t * (35999.05029 - 0.0001537 * t))
    eccentricity = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    center = (
        math.sin(anomaly) * (1.914602 - t * (0.004817 + 0.000014 * t))
        + math.sin(2 * anomaly) * (0.019993 - 0.000101 * t)
        + math.sin(3 * anomaly) * 0.000289
    )
    true_longitude = math.degrees(mean_longitude) + center
    omega = math.radians(125.04 - 1934.136 * t)
    apparent = math.radians(true_longitude - 0.00569 - 0.00478 * math.sin(omega))
    obliquity = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    corrected = math.radians(obliquity + 0.00256 * math.cos(omega))
    declination = math.asin(math.sin(corrected) * math.sin(apparent))
    y = math.tan(corrected / 2) ** 2
    equation = 4 * math.degrees(
        y * math.sin(2 * mean_longitude)
        - 2 * eccentricity * math.sin(anomaly)
        + 4 * eccentricity * y * math.sin(anomaly) * math.cos(2 * mean_longitude)
        - 0.5 * y * y * math.sin(4 * mean_longitude)
        - 1.25 * eccentricity**2 * math.sin(2 * anomaly)
    )
    return equation, declination


def _century(day: date, minutes: float) -> float:
    # The ordinal of 0001-01-01 is 1; its Julian day at 00:00 UTC is 1721425.5.
    julian_day = day.toordinal() + 1721424.5 + minutes / 1440
    return (julian_day - 2451545) / 36525


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def event_time(day: date, location: Location, event: str) -> datetime | None:
    """Return the UTC time of `event` on `day` at `location`, or None when it does not occur.

    `day` is the day of the solar noon at the longitude, so the time can fall on a
    neighboring UTC date.
    """
    rule = _EVENTS[event]
    latitude = math.radians(location.latitude)
    minutes = 720 - 4 * location.longitude
    for _ in range(_PASSES):
        equation, declination = _position(_century(day, minutes))
        noon = 720 - 4 * location.longitude - equation
        if rule is None:
            minutes = noon
            continue
        elevation, rising = rule
        cosine = (
            math.sin(math.radians(elevation)) - math.sin(latitude) * math.sin(declination)
        ) / (math.cos(latitude) * math.cos(declination))
        if not -1 <= cosine <= 1:
            return None
        angle = math.degrees(math.acos(cosine))
        minutes = noon - 4 * angle if rising else noon + 4 * angle
    return _midnight(day) + timedelta(minutes=minutes)


def next_event(
    after: datetime, location: Location, event: str, offset: timedelta = timedelta(0)
) -> datetime | None:
    """Return the first time of `event` plus `offset` after `after`, in UTC."""
    after = after.astimezone(UTC)
    first = (after - offset).date() - timedelta(days=1)
    for step in range(SEARCH_DAYS + 3):
        found = event_time(first + timedelta(days=step), location, event)
        if found is None:
            continue
        found += offset
        if found > after:
            return found if found - after <= timedelta(days=SEARCH_DAYS) else None
    return None


def is_up(moment: datetime, location: Location) -> bool:
    """Return True when the center of the sun is above the horizon of sunrise and sunset."""
    moment = moment.astimezone(UTC)
    minutes = moment.hour * 60 + moment.minute + moment.second / 60
    equation, declination = _position(_century(moment.date(), minutes))
    solar_minutes = minutes + equation + 4 * location.longitude
    hour_angle = math.radians(solar_minutes / 4 - 180)
    latitude = math.radians(location.latitude)
    sine = math.sin(latitude) * math.sin(declination) + math.cos(latitude) * math.cos(
        declination
    ) * math.cos(hour_angle)
    return math.degrees(math.asin(max(-1.0, min(1.0, sine)))) > _HORIZON
