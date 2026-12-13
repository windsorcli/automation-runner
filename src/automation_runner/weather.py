"""Current weather and forecasts from Open-Meteo for the location of the home.

Weather data by Open-Meteo.com (CC BY 4.0). The free API is for non-commercial use.
"""

from automation_runner import triggers, waits
from automation_runner.triggers import RegistrationError
from automation_runner.weather_connection import (
    ATTRIBUTION,
    MAX_DAYS,
    MAX_HOURS,
    Current,
    DailyForecast,
    HourlyForecast,
    Service,
    Unavailable,
)


def _service() -> Service:
    service: Service | None = triggers.current.weather
    name = triggers.current.routine
    if service is None:
        raise RegistrationError(
            f'routine "{name}" imports weather but has no weather connection: '
            'add "weather: {}" under connections in the routine'
        )
    if service.error is not None:
        raise RegistrationError(
            f'routine "{name}" imports weather but has no valid location: {service.error}'
        )
    return service


# Checked when the routine imports the module.
_service()


def _count(value: int, limit: int, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= limit:
        raise ValueError(f"{name} must be a whole number from 1 to {limit}")
    return value


async def current() -> Current:
    """Return the weather now."""
    snapshot = await waits.as_wait(_service().snapshot())
    return snapshot.current


async def hourly(hours: int = 24) -> list[HourlyForecast]:
    """Return the forecast of the next `hours` hours, at most 48."""
    count = _count(hours, MAX_HOURS, "hours")
    snapshot = await waits.as_wait(_service().snapshot())
    return list(snapshot.hourly[:count])


async def forecast(days: int = 3) -> list[DailyForecast]:
    """Return the forecast of `days` days, at most 7. Item 0 is today."""
    count = _count(days, MAX_DAYS, "days")
    snapshot = await waits.as_wait(_service().snapshot())
    return list(snapshot.daily[:count])


__all__ = [
    "ATTRIBUTION",
    "Current",
    "DailyForecast",
    "HourlyForecast",
    "Unavailable",
    "current",
    "forecast",
    "hourly",
]
