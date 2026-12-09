from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from automation_runner.schedule import Cron

CHICAGO = ZoneInfo("America/Chicago")
PLAIN = ZoneInfo("UTC")


def after(expression: str, start: datetime, zone: ZoneInfo = PLAIN) -> str:
    return Cron.parse(expression).next_after(start, zone).strftime("%Y-%m-%d %H:%M %z")


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("* * * * *", "2026-03-01 10:08"),
        ("*/15 * * * *", "2026-03-01 10:15"),
        ("0 23 * * *", "2026-03-01 23:00"),
        ("30 6 * * 1-5", "2026-03-02 06:30"),
        ("0 0 * * 7", "2026-03-08 00:00"),
        ("0 0 1,15 * *", "2026-03-15 00:00"),
        ("0 0 13 * 5", "2026-03-06 00:00"),
        ("0 0 29 2 *", "2028-02-29 00:00"),
    ],
)
def test_next_run(expression: str, expected: str) -> None:
    start = datetime(2026, 3, 1, 10, 7, 30, tzinfo=UTC)
    assert after(expression, start) == f"{expected} +0000"


def test_uses_the_time_zone() -> None:
    start = datetime(2026, 3, 1, 12, tzinfo=UTC)
    assert after("0 23 * * *", start, CHICAGO) == "2026-03-01 23:00 -0600"


def test_skips_a_time_that_does_not_exist() -> None:
    start = datetime(2026, 3, 8, 0, tzinfo=CHICAGO)
    assert after("30 2 * * *", start, CHICAGO) == "2026-03-09 02:30 -0500"


def test_runs_a_repeated_time_once() -> None:
    first = datetime(2026, 11, 1, 1, 30, tzinfo=CHICAGO)
    assert after("30 1 * * *", first, CHICAGO) == "2026-11-02 01:30 -0600"


def test_hourly_job_runs_in_both_repeated_hours() -> None:
    first = datetime(2026, 11, 1, 1, 30, tzinfo=CHICAGO)
    assert after("30 * * * *", first, CHICAGO) == "2026-11-01 01:30 -0600"


@pytest.mark.parametrize(
    "expression", ["* * * *", "60 * * * *", "*/0 * * * *", "5-1 * * * *", "0 0 30 2 *", "a * * * *"]
)
def test_refuses_a_bad_expression(expression: str) -> None:
    with pytest.raises(ValueError):
        Cron.parse(expression)
