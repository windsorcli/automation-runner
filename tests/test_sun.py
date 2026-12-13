import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from automation_runner import solar, sun, triggers
from automation_runner.config import Config
from automation_runner.location import Location
from automation_runner.testing import Fire, run_routine
from automation_runner.triggers import RegistrationError
from automation_runner.worker import Worker
from test_worker import drive, trace, write

SEATTLE = Location(47.61, -122.33)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "location"
    folder.mkdir()
    (folder / "latitude").write_text("47.61\n")
    (folder / "longitude").write_text("-122.33\n")
    triggers.current.location_dir = folder
    return folder


def close(found: datetime | None, expected: str, minutes: float = 2) -> None:
    assert found is not None
    target = datetime.fromisoformat(expected).replace(tzinfo=UTC)
    assert abs((found - target).total_seconds()) <= minutes * 60


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("dawn", "2026-12-13T15:14"),
        ("sunrise", "2026-12-13T15:49"),
        ("noon", "2026-12-13T20:04"),
        ("sunset", "2026-12-14T00:19"),
        ("dusk", "2026-12-14T00:54"),
    ],
)
def test_events_in_seattle(event: str, expected: str) -> None:
    after = datetime(2026, 12, 13, 12, tzinfo=UTC)
    close(solar.next_event(after, SEATTLE, event), expected, 3)


def test_next_event_is_after_the_moment_and_applies_the_offset() -> None:
    after = datetime(2026, 12, 13, 12, tzinfo=UTC)
    plain = solar.next_event(after, SEATTLE, "sunset")
    early = solar.next_event(after, SEATTLE, "sunset", timedelta(minutes=-30))
    assert plain and early
    assert plain - early == timedelta(minutes=30)
    following = solar.next_event(plain, SEATTLE, "sunset")
    assert following and following > plain


def test_an_offset_can_move_the_event_to_the_next_occurrence() -> None:
    sunset = solar.next_event(datetime(2026, 12, 13, 12, tzinfo=UTC), SEATTLE, "sunset")
    assert sunset
    after = sunset - timedelta(minutes=10)
    later = solar.next_event(after, SEATTLE, "sunset", timedelta(minutes=-30))
    assert later and later > sunset - timedelta(minutes=30) + timedelta(hours=23)


def test_polar_night_has_no_sunrise() -> None:
    pole = Location(80.0, 10.0)
    after = datetime(2026, 12, 13, tzinfo=UTC)
    assert solar.next_event(after, pole, "sunrise", timedelta(0)) is not None
    assert solar.event_time(after.date(), pole, "sunrise") is None
    assert solar.event_time(after.date(), pole, "noon") is not None


def test_no_event_within_the_limit_is_none() -> None:
    assert solar.next_event(datetime(2026, 12, 13, tzinfo=UTC), Location(90, 0), "sunrise") is None


def test_is_up_follows_the_day() -> None:
    assert solar.is_up(datetime(2026, 12, 13, 20, 4, tzinfo=UTC), SEATTLE)
    assert not solar.is_up(datetime(2026, 12, 13, 8, tzinfo=UTC), SEATTLE)
    assert solar.is_up(datetime(2026, 12, 13, 15, 55, tzinfo=UTC), SEATTLE)
    assert not solar.is_up(datetime(2026, 12, 13, 15, 40, tzinfo=UTC), SEATTLE)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("-30m", -1800), ("+1h", 3600), ("90s", 90), ("1.5h", 5400), (timedelta(minutes=5), 300)],
)
def test_offsets(value: str | timedelta, seconds: int) -> None:
    assert sun._offset(value) == timedelta(seconds=seconds)  # noqa: SLF001


@pytest.mark.parametrize("value", ["30", "1d", "m", "--5m", "+6h1s", timedelta(hours=-7), 30])
def test_bad_offsets(value: object) -> None:
    with pytest.raises(RegistrationError):
        sun._offset(value)  # type: ignore[arg-type]  # noqa: SLF001


def test_bad_event(home: Path) -> None:
    with pytest.raises(RegistrationError, match="sunrise"):
        sun.on("midnight")


def test_on_registers_a_timer(home: Path) -> None:
    @sun.on("sunset", offset="-30m")
    async def porch(event: sun.SunEvent) -> None: ...

    (timer,) = triggers.current.timers
    assert timer.handler is porch
    assert timer.sun and timer.sun.event == "sunset"
    assert timer.sun.offset == timedelta(minutes=-30)
    assert timer.label == "sun sunset -1 day, 23:30:00"


def test_on_refuses_a_sync_handler(home: Path) -> None:
    with pytest.raises(RegistrationError, match="async"):

        @sun.on("sunrise")  # type: ignore[arg-type]
        def porch(event: sun.SunEvent) -> None: ...


def test_without_a_location(tmp_path: Path) -> None:
    triggers.current.location_dir = tmp_path / "missing"
    with pytest.raises(RegistrationError, match="location"):
        sun.on("sunrise")
    with pytest.raises(RuntimeError, match="location"):
        sun.next("sunrise")
    with pytest.raises(RuntimeError, match="location"):
        sun.is_up()


def test_a_location_out_of_range(home: Path) -> None:
    (home / "latitude").write_text("91")
    with pytest.raises(RegistrationError, match="-90 to 90"):
        sun.on("sunrise")


def test_next_and_is_up_use_the_zone(home: Path) -> None:
    from zoneinfo import ZoneInfo

    triggers.current.zone = ZoneInfo("America/Los_Angeles")
    found = sun.next("sunset")
    assert found and found.utcoffset() in (timedelta(hours=-8), timedelta(hours=-7))
    assert found > datetime.now(UTC)
    assert isinstance(sun.is_up(), bool)


def test_a_routine_without_sun_needs_no_location(tmp_path: Path) -> None:
    routine = tmp_path / "plain.py"
    routine.write_text("from automation_runner import every\n")
    assert run_routine(routine, []).errors == []


def test_test_command_fires_a_sun_handler(tmp_path: Path, home: Path) -> None:
    routine = tmp_path / "porch.py"
    routine.write_text(
        "from automation_runner import sun, mqtt\n"
        "@sun.on('sunset')\n"
        "async def porch(event):\n"
        "    assert event.event == 'sunset'\n"
        "    await mqtt.publish('lights/porch/set', 'ON')\n"
    )
    result = run_routine(routine, [Fire("porch")], location=home)
    assert result.errors == []
    assert [p.topic for p in result.published][:1] == ["lights/porch/set"]


def test_worker_runs_a_sun_handler(
    local_config: Config, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = dataclasses.replace(local_config, location_dir=home)
    calls: list[datetime] = []

    def soon(after: datetime, *_: object) -> datetime | None:
        calls.append(after)
        return datetime.now(UTC) + timedelta(seconds=0.2) if len(calls) == 1 else None

    monkeypatch.setattr(solar, "next_event", soon)
    write(
        config,
        "from automation_runner import sun\n"
        "from pathlib import Path\n"
        "@sun.on('sunrise')\n"
        "async def up(event):\n"
        "    assert event.event == 'sunrise' and event.scheduled_at.tzinfo\n"
        "    (Path(__file__).parent.parent / 'trace').write_text('up\\n')\n",
    )
    drive(config, lambda worker: "up" in trace(config))
    assert trace(config) == ["up"]


def test_worker_logs_an_event_that_never_occurs(
    local_config: Config,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = dataclasses.replace(local_config, location_dir=home)
    monkeypatch.setattr(solar, "next_event", lambda *_: None)
    write(
        config,
        "from automation_runner import sun\n@sun.on('sunrise')\nasync def up(event): ...\n",
    )

    def logged(worker: Worker) -> bool:
        return "does not occur" in caplog.text

    drive(config, logged)
