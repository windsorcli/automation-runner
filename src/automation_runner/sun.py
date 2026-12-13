"""Triggers and queries for dawn, sunrise, noon, sunset and dusk at the location of the home."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from automation_runner import location as locations
from automation_runner import solar, triggers
from automation_runner.location import Location
from automation_runner.triggers import Handler, RegistrationError, SunEvent

MAX_OFFSET = timedelta(hours=6)
_OFFSET = re.compile(r"([+-]?)(\d+(?:\.\d+)?)([smh])")
_UNITS = {"s": 1, "m": 60, "h": 3600}


def _offset(value: timedelta | str | None) -> timedelta:
    if value is None:
        return timedelta(0)
    if isinstance(value, str):
        match = _OFFSET.fullmatch(value)
        if match is None:
            raise RegistrationError(f'sun offset {value!r} must look like "-30m", "+1h" or "90s"')
        sign, number, unit = match.groups()
        value = timedelta(seconds=float(number) * _UNITS[unit] * (-1 if sign == "-" else 1))
    elif not isinstance(value, timedelta):
        raise RegistrationError('sun offset must be a timedelta or a string such as "-30m"')
    if abs(value) > MAX_OFFSET:
        raise RegistrationError("sun offset must be at most 6 hours")
    return value


def _event(name: str) -> str:
    if name not in solar.EVENTS:
        raise RegistrationError(f"sun event {name!r} must be one of {', '.join(solar.EVENTS)}")
    return name


def _location() -> Location:
    registry = triggers.current
    if registry.location is None:
        registry.location = locations.read(registry.location_dir)
    return registry.location


def on(event: str, offset: timedelta | str | None = None) -> Callable[[Handler], Handler]:
    """Call the handler each day at the sun event plus the offset."""
    name = _event(event)
    shift = _offset(offset)
    try:
        place = _location()
    except ValueError as error:
        raise RegistrationError(f"sun.on needs a valid location: {error}") from error

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)
        triggers.current.timers.append(
            triggers.Timer(handler, sun=solar.SunSchedule(name, shift, place))
        )
        return handler

    return register


def next(event: str, offset: timedelta | str | None = None) -> datetime | None:  # noqa: A001
    """Return the next time of the event, in the zone of `TZ`, or None within 366 days."""
    name = _event(event)
    shift = _offset(offset)
    try:
        place = _location()
    except ValueError as error:
        raise RuntimeError(f"sun.next needs a valid location: {error}") from error
    found = solar.next_event(datetime.now(UTC), place, name, shift)
    return found.astimezone(triggers.current.zone) if found else None


def is_up() -> bool:
    """Return True when the center of the sun is above the horizon now."""
    try:
        place = _location()
    except ValueError as error:
        raise RuntimeError(f"sun.is_up needs a valid location: {error}") from error
    return solar.is_up(datetime.now(UTC), place)


__all__ = ["SunEvent", "is_up", "next", "on"]
