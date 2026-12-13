import json
from pathlib import Path

import pytest

from automation_runner import __main__ as entry
from automation_runner import triggers
from automation_runner.testing import Fire, Message, run_routine

ROUTINE = """
from automation_runner import cron, mqtt


@mqtt.on("sensors/#")
async def relay(event):
    await mqtt.publish("lights/hall/set", {"seen": event.payload})


@cron("0 23 * * *")
async def off(event):
    await mqtt.publish("lights/hall/set", {"state": "OFF"})
    await mqtt.publish("other/topic", "x")
    await mqtt.publish("automations-hall/state", "x", retain=True)


@mqtt.on("sensors/bad")
async def broken(event):
    raise ValueError("boom")
"""


@pytest.fixture
def routine(tmp_path: Path) -> Path:
    path = tmp_path / "hall.py"
    path.write_text(ROUTINE)
    return path


def test_message_reaches_handler_and_records_publish(routine: Path) -> None:
    result = run_routine(routine, [Message("sensors/a", '{"t": 1}')])
    assert [(p.topic, p.payload, p.accepted) for p in result.published] == [
        ("lights/hall/set", {"seen": {"t": 1}}, True)
    ]
    assert result.errors == []


def test_fire_runs_timer_handler(routine: Path) -> None:
    result = run_routine(routine, [Fire("off")])
    assert [p.topic for p in result.published] == [
        "lights/hall/set",
        "other/topic",
        "automations-hall/state",
    ]


def test_publish_filters_refuse_foreign_topic_and_retain(routine: Path) -> None:
    result = run_routine(routine, [Fire("off")], publish=["lights/#"])
    assert [p.accepted for p in result.published] == [True, False, True]
    result = run_routine(routine, [Fire("off")], publish=["lights/#", "other/#"])
    assert [p.accepted for p in result.published] == [True, True, True]


def test_handler_error_is_collected(routine: Path) -> None:
    result = run_routine(routine, [Message("sensors/bad", "1")])
    assert [type(e) for e in result.errors] == [ValueError]


def test_unknown_fire_name_raises(routine: Path) -> None:
    with pytest.raises(LookupError):
        run_routine(routine, [Fire("nope")])


def test_subscribe_filter_limits_routine(routine: Path) -> None:
    with pytest.raises(triggers.RegistrationError):
        run_routine(routine, [], subscribe=["other/#"])


def test_run_restores_registry(routine: Path) -> None:
    before = triggers.current
    run_routine(routine, [])
    assert triggers.current is before


def test_cli_prints_publishes(routine: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = entry.main(["test", str(routine), "--message", "sensors/a", "7"])
    assert code == 0
    line = json.loads(capsys.readouterr().out)
    assert line == {"topic": "lights/hall/set", "payload": {"seen": 7}, "retain": False}


def test_cli_exit_codes(routine: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert entry.main(["test", str(routine), "--message", "sensors/bad", "1"]) == 1
    assert entry.main(["test", str(routine), "--fire", "nope"]) == 2
    assert entry.main(["test", str(routine.with_name("missing.py"))]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_marks_refused(routine: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry.main(["test", str(routine), "--fire", "off", "--publish", "lights/#"])
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [x.get("refused", False) for x in lines] == [False, True, False]


def test_cli_bad_time_zone(
    routine: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TZ", "Not/AZone")
    assert entry.main(["test", str(routine)]) == 2
    assert "error:" in capsys.readouterr().err


STATE_ROUTINE = """
from automation_runner import cron, mqtt, state


@cron("0 23 * * *")
async def save(event):
    await state.set("seen", {"n": 1})
    await mqtt.publish("automations-hall/state/seen", "x", retain=True)
    await mqtt.publish("lights/hall/set", state.get("seen"))
"""


def test_state_calls_work_in_a_test_run(tmp_path: Path) -> None:
    path = tmp_path / "hall.py"
    path.write_text(STATE_ROUTINE)
    result = run_routine(path, [Fire("save")])
    assert result.errors == []
    assert [(p.topic, p.retain, p.accepted) for p in result.published] == [
        ("automations-hall/state/seen", True, True),
        ("automations-hall/state/seen", True, False),
        ("lights/hall/set", False, True),
    ]
    assert result.published[2].payload == {"n": 1}
