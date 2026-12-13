"""Open-Meteo requests of a routine, with a cache of the last result."""

import logging
import time
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from automation_runner.config import Config, HttpHost
from automation_runner.http_connection import HTTPError, Session
from automation_runner.location import Location, read

HOST = "api.open-meteo.com"
URL = httpx.URL(f"https://{HOST}/v1/forecast")
ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0)"
FRESH_SECONDS = 15 * 60
STALE_SECONDS = 3 * 60 * 60
RETRY_SECONDS = 5 * 60
MAX_HOURS = 48
MAX_DAYS = 7

_CURRENT = (
    "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,cloud_cover,"
    "wind_speed_10m,wind_gusts_10m,wind_direction_10m,pressure_msl,weather_code,is_day"
)
_HOURLY = (
    "temperature_2m,precipitation,precipitation_probability,cloud_cover,wind_speed_10m,weather_code"
)
_DAILY = (
    "temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,"
    "wind_speed_10m_max,weather_code,sunrise,sunset"
)

logger = logging.getLogger("runtime")


class Unavailable(Exception):
    """The API failed and the module has no result that is at most 3 hours old."""


@dataclass(frozen=True)
class Current:
    """The weather now."""

    time: datetime
    temperature_c: float | None
    apparent_temperature_c: float | None
    humidity_pct: float | None
    precipitation_mm: float | None
    cloud_cover_pct: float | None
    wind_speed_ms: float | None
    wind_gust_ms: float | None
    wind_direction_deg: float | None
    pressure_hpa: float | None
    weather_code: int | None
    is_day: bool
    fetched_at: datetime
    stale: bool = False
    attribution: str = ATTRIBUTION


@dataclass(frozen=True)
class HourlyForecast:
    """The forecast for one hour."""

    time: datetime
    temperature_c: float | None
    precipitation_mm: float | None
    precipitation_probability_pct: float | None
    cloud_cover_pct: float | None
    wind_speed_ms: float | None
    weather_code: int | None
    fetched_at: datetime
    stale: bool = False
    attribution: str = ATTRIBUTION


@dataclass(frozen=True)
class DailyForecast:
    """The forecast for one day."""

    date: date
    temperature_max_c: float | None
    temperature_min_c: float | None
    precipitation_mm: float | None
    precipitation_probability_pct: float | None
    wind_speed_max_ms: float | None
    weather_code: int | None
    sunrise: datetime | None
    sunset: datetime | None
    fetched_at: datetime
    stale: bool = False
    attribution: str = ATTRIBUTION


@dataclass(frozen=True)
class Snapshot:
    """All three parts of one response."""

    current: Current
    hourly: tuple[HourlyForecast, ...]
    daily: tuple[DailyForecast, ...]

    def marked_stale(self) -> "Snapshot":
        """Return a copy with `stale` set on each item."""
        return Snapshot(
            replace(self.current, stale=True),
            tuple(replace(item, stale=True) for item in self.hourly),
            tuple(replace(item, stale=True) for item in self.daily),
        )


def _moment(text: str | None, zone: ZoneInfo) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text).replace(tzinfo=zone)


def _column(block: dict[str, Any], name: str, index: int) -> Any:
    return block[name][index]


def parse(body: Any, zone: ZoneInfo, fetched_at: datetime) -> Snapshot:
    """Build a `Snapshot` from the JSON of Open-Meteo, or raise `ValueError` or `KeyError`."""
    now = body["current"]
    when = _moment(now["time"], zone)
    if when is None:
        raise ValueError("the response has no current time")
    current = Current(
        time=when,
        temperature_c=now["temperature_2m"],
        apparent_temperature_c=now["apparent_temperature"],
        humidity_pct=now["relative_humidity_2m"],
        precipitation_mm=now["precipitation"],
        cloud_cover_pct=now["cloud_cover"],
        wind_speed_ms=now["wind_speed_10m"],
        wind_gust_ms=now["wind_gusts_10m"],
        wind_direction_deg=now["wind_direction_10m"],
        pressure_hpa=now["pressure_msl"],
        weather_code=now["weather_code"],
        is_day=bool(now["is_day"]),
        fetched_at=fetched_at,
    )
    block = body["hourly"]
    hourly = []
    for index, text in enumerate(block["time"]):
        hour = _moment(text, zone)
        if hour is None:
            raise ValueError("the response has an hour with no time")
        hourly.append(
            HourlyForecast(
                time=hour,
                temperature_c=_column(block, "temperature_2m", index),
                precipitation_mm=_column(block, "precipitation", index),
                precipitation_probability_pct=_column(block, "precipitation_probability", index),
                cloud_cover_pct=_column(block, "cloud_cover", index),
                wind_speed_ms=_column(block, "wind_speed_10m", index),
                weather_code=_column(block, "weather_code", index),
                fetched_at=fetched_at,
            )
        )
    block = body["daily"]
    daily = [
        DailyForecast(
            date=date.fromisoformat(text),
            temperature_max_c=_column(block, "temperature_2m_max", index),
            temperature_min_c=_column(block, "temperature_2m_min", index),
            precipitation_mm=_column(block, "precipitation_sum", index),
            precipitation_probability_pct=_column(block, "precipitation_probability_max", index),
            wind_speed_max_ms=_column(block, "wind_speed_10m_max", index),
            weather_code=_column(block, "weather_code", index),
            sunrise=_moment(_column(block, "sunrise", index), zone),
            sunset=_moment(_column(block, "sunset", index), zone),
            fetched_at=fetched_at,
        )
        for index, text in enumerate(block["time"])
    ]
    return Snapshot(current, tuple(hourly), tuple(daily))


class Service:
    """The weather of one routine: one request for all parts, kept for 15 minutes."""

    def __init__(self, session: Session, config: Config) -> None:
        """Take the HTTP session and read the location; a bad location sets `error`."""
        self.session = session
        self.zone = config.zone
        self.routine = config.routine
        self.location_dir = config.location_dir
        self.location: Location | None = None
        self.error: str | None = None
        self._load()
        self._snapshot: Snapshot | None = None
        self._fetched = 0.0
        self._retry_at = 0.0

    def _load(self) -> None:
        try:
            self.location = read(self.location_dir)
            self.error = None
        except ValueError as error:
            self.error = str(error)

    def _age(self) -> float:
        return time.monotonic() - self._fetched

    def _params(self, location: Location) -> dict[str, Any]:
        return {
            "latitude": f"{location.latitude:.2f}",
            "longitude": f"{location.longitude:.2f}",
            "timezone": str(self.zone),
            "wind_speed_unit": "ms",
            "forecast_days": MAX_DAYS,
            "forecast_hours": MAX_HOURS,
            "current": _CURRENT,
            "hourly": _HOURLY,
            "daily": _DAILY,
        }

    async def _fetch(self, location: Location) -> Snapshot:
        response = await self.session.request(
            "GET",
            URL,
            HttpHost(HOST),
            params=self._params(location),
            json=None,
            content=None,
            headers=None,
            timeout=10.0,
        )
        response.raise_for_status()
        return parse(response.json(), self.zone, datetime.now(self.zone))

    def _fallback(self) -> Snapshot:
        if self._snapshot is not None and self._age() <= STALE_SECONDS:
            return self._snapshot.marked_stale()
        raise Unavailable(f"{HOST} is not reachable and the routine has no result of the last 3 h")

    async def snapshot(self) -> Snapshot:
        """Return the cached result, a new one, or the stale one after a failure."""
        if self._snapshot is not None and self._age() < FRESH_SECONDS:
            return self._snapshot
        self._load()
        if self.location is None:
            raise Unavailable(self.error or "the routine has no location")
        if time.monotonic() < self._retry_at:
            return self._fallback()
        try:
            snapshot = await self._fetch(self.location)
        except (HTTPError, KeyError, IndexError, TypeError, ValueError) as error:
            self._retry_at = time.monotonic() + RETRY_SECONDS
            logger.warning("weather request failed: %s", type(error).__name__)
            return self._fallback()
        self._snapshot = snapshot
        self._fetched = time.monotonic()
        return snapshot
