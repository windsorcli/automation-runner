import asyncio
import dataclasses
import functools
import importlib
import logging
import sys
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from automation_runner import location, triggers
from automation_runner.config import Config, HttpAccess
from automation_runner.http_connection import Session
from automation_runner.triggers import RegistrationError
from automation_runner.weather_connection import Service, Unavailable

Handler = Callable[[httpx.Request], httpx.Response]


def arun(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return wrapper


def body() -> dict[str, Any]:
    return {
        "current": {
            "time": "2026-12-13T15:00",
            "temperature_2m": 4.5,
            "apparent_temperature": 1.0,
            "relative_humidity_2m": 80,
            "precipitation": 0.2,
            "cloud_cover": 90,
            "wind_speed_10m": 3.4,
            "wind_gusts_10m": 8.0,
            "wind_direction_10m": 200,
            "pressure_msl": 1011.2,
            "weather_code": 61,
            "is_day": 1,
        },
        "hourly": {
            "time": [f"2026-12-13T{hour:02d}:00" for hour in range(15, 24)],
            "temperature_2m": [float(hour) for hour in range(9)],
            "precipitation": [0.0] * 9,
            "precipitation_probability": [None] + [10] * 8,
            "cloud_cover": [50] * 9,
            "wind_speed_10m": [2.0] * 9,
            "weather_code": [3] * 9,
        },
        "daily": {
            "time": [f"2026-12-{day}" for day in range(13, 20)],
            "temperature_2m_max": [6.0] * 7,
            "temperature_2m_min": [1.0] * 7,
            "precipitation_sum": [7.5] + [0.0] * 6,
            "precipitation_probability_max": [90] + [5] * 6,
            "wind_speed_10m_max": [9.0] * 7,
            "weather_code": [63] + [1] * 6,
            "sunrise": ["2026-12-13T07:45"] * 7,
            "sunset": ["2026-12-13T16:20"] * 7,
        },
    }


@pytest.fixture
def home(config: Config, tmp_path: Path) -> Config:
    folder = tmp_path / "location"
    folder.mkdir()
    (folder / "latitude").write_text("47.6097\n")
    (folder / "longitude").write_text("-122.3331\n")
    return dataclasses.replace(config, weather=True, location_dir=folder)


def connect(home: Config, handler: Handler) -> tuple[Service, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    session = Session(HttpAccess(()), home.http_secret_dir, httpx.MockTransport(record))
    triggers.current.http_session = session
    service = Service(session, home)
    triggers.current.weather = service
    triggers.current.routine = home.routine
    return service, seen


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=body())


@pytest.fixture
def weather(home: Config) -> Iterator[Callable[[Handler], tuple[Service, list[httpx.Request]]]]:
    def make(handler: Handler = ok) -> tuple[Service, list[httpx.Request]]:
        return connect(home, handler)

    yield make
    sys.modules.pop("automation_runner.weather", None)


def load() -> ModuleType:
    sys.modules.pop("automation_runner.weather", None)
    return importlib.import_module("automation_runner.weather")


def test_import_needs_the_weather_connection(home: Config) -> None:
    triggers.current.routine = "blinds"
    with pytest.raises(RegistrationError) as error:
        load()
    assert str(error.value) == (
        'routine "blinds" imports weather but has no weather connection: '
        'add "weather: {}" under connections in the routine'
    )


def test_import_needs_a_valid_location(home: Config, tmp_path: Path) -> None:
    (home.location_dir / "latitude").write_text("91")
    triggers.current.weather = Service(Session(HttpAccess(()), tmp_path), home)
    triggers.current.routine = "blinds"
    with pytest.raises(RegistrationError, match="no valid location"):
        load()
    sys.modules.pop("automation_runner.weather", None)


@arun
async def test_current_reads_the_values_in_metric_units(weather: Any) -> None:
    _, seen = weather()
    module = load()
    now = await module.current()
    assert now.temperature_c == 4.5
    assert now.wind_speed_ms == 3.4
    assert now.is_day is True
    assert now.weather_code == 61
    assert now.time.isoformat() == "2026-12-13T15:00:00+00:00"
    assert now.stale is False
    assert now.attribution == "Weather data by Open-Meteo.com (CC BY 4.0)"
    assert now.fetched_at.tzinfo is not None
    assert len(seen) == 1


@arun
async def test_the_request_rounds_the_location_and_sends_the_zone(weather: Any) -> None:
    _, seen = weather()
    await load().current()
    query = seen[0].url.params
    assert seen[0].url.host == "api.open-meteo.com"
    assert seen[0].url.path == "/v1/forecast"
    assert query["latitude"] == "47.61"
    assert query["longitude"] == "-122.33"
    assert query["timezone"] == "UTC"
    assert query["wind_speed_unit"] == "ms"


@arun
async def test_one_request_serves_all_three_calls(weather: Any) -> None:
    _, seen = weather()
    module = load()
    await module.current()
    hours = await module.hourly(hours=3)
    days = await module.forecast(days=2)
    assert len(seen) == 1
    assert [item.temperature_c for item in hours] == [0.0, 1.0, 2.0]
    assert hours[0].precipitation_probability_pct is None
    assert len(days) == 2
    assert days[0].date.isoformat() == "2026-12-13"
    assert days[0].precipitation_mm == 7.5
    assert days[0].sunrise is not None and days[0].sunrise.hour == 7


@arun
async def test_a_result_older_than_15_minutes_is_fetched_again(weather: Any) -> None:
    service, seen = weather()
    module = load()
    await module.current()
    service._fetched -= 16 * 60  # noqa: SLF001
    await module.current()
    assert len(seen) == 2


@arun
async def test_a_failure_returns_the_stale_result_and_waits_5_minutes(
    weather: Any, caplog: pytest.LogCaptureFixture
) -> None:
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if state["fail"] else ok(request)

    service, seen = weather(handler)
    module = load()
    await module.current()
    service._fetched -= 16 * 60  # noqa: SLF001
    state["fail"] = True
    with caplog.at_level(logging.WARNING, logger="runtime"):
        stale = await module.current()
        again = await module.current()
    assert stale.stale is True
    assert again.stale is True
    assert len(seen) == 2
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "weather request failed: StatusError"
    ]
    service._retry_at = time.monotonic() - 1  # noqa: SLF001
    state["fail"] = False
    fresh = await module.current()
    assert fresh.stale is False
    assert len(seen) == 3


@arun
async def test_a_result_older_than_3_hours_raises_unavailable(weather: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    service, _ = weather(ok)
    module = load()
    await module.current()
    service._fetched -= 3 * 3600 + 1  # noqa: SLF001
    triggers.current.http_session._transport = httpx.MockTransport(handler)  # noqa: SLF001
    triggers.current.http_session._client = None  # noqa: SLF001
    with pytest.raises(module.Unavailable):
        await module.current()


@arun
async def test_no_result_and_a_failure_raise_unavailable(weather: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"current": {}})

    weather(handler)
    with pytest.raises(Exception, match="not reachable") as error:
        await load().forecast()
    assert type(error.value).__name__ == "Unavailable"


@arun
async def test_a_bad_count_raises_value_error(weather: Any) -> None:
    weather()
    module = load()
    with pytest.raises(ValueError, match="hours"):
        await module.hourly(hours=49)
    with pytest.raises(ValueError, match="days"):
        await module.forecast(days=0)


@arun
async def test_the_log_has_no_query_string(weather: Any, caplog: pytest.LogCaptureFixture) -> None:
    weather()
    with caplog.at_level(logging.INFO, logger="runtime"):
        await load().current()
    text = " ".join(record.getMessage() for record in caplog.records)
    assert "http GET api.open-meteo.com 200" in text
    assert "47.61" not in text


def test_location_reads_decimal_degrees(tmp_path: Path) -> None:
    (tmp_path / "latitude").write_text("-33.87\n")
    (tmp_path / "longitude").write_text("151.21")
    assert location.read(tmp_path) == location.Location(-33.87, 151.21)


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [("91", "0"), ("0", "181"), ("north", "0"), ("nan", "0"), ("0", "")],
)
def test_location_rejects_a_bad_value(tmp_path: Path, latitude: str, longitude: str) -> None:
    (tmp_path / "latitude").write_text(latitude)
    (tmp_path / "longitude").write_text(longitude)
    with pytest.raises(ValueError, match="latitude|longitude"):
        location.read(tmp_path)


def test_location_needs_both_files(tmp_path: Path) -> None:
    (tmp_path / "latitude").write_text("10")
    with pytest.raises(ValueError, match="not readable"):
        location.read(tmp_path)


@arun
async def test_a_location_that_appears_later_is_read_at_the_next_request(
    home: Config, tmp_path: Path
) -> None:
    empty = tmp_path / "later"
    empty.mkdir()
    service, seen = connect(dataclasses.replace(home, location_dir=empty), ok)
    assert service.error is not None
    with pytest.raises(Unavailable):
        await service.snapshot()
    (empty / "latitude").write_text("10.126")
    (empty / "longitude").write_text("20")
    await service.snapshot()
    assert seen[0].url.params["latitude"] == "10.13"
    assert service.error is None
