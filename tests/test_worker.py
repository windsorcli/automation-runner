import asyncio
from collections.abc import Callable

import pytest

from automation_runner import worker as worker_module
from automation_runner.config import Config
from automation_runner.connection import Delivery
from automation_runner.worker import Worker, parse_payload

ROUTINE = """
import asyncio
from pathlib import Path

from automation_runner import every, mqtt

TRACE = Path(__file__).parent.parent / "trace"


def note(text):
    with TRACE.open("a") as file:
        file.write(text + "\\n")


async def setup():
    note("setup")


async def teardown():
    note("teardown")
"""


def trace(config: Config) -> list[str]:
    path = config.code_dir.parent / "trace"
    return path.read_text().split() if path.exists() else []


def write(config: Config, code: str) -> None:
    (config.code_dir / f"{config.routine}.py").write_text(code)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def drive(config: Config, condition: Callable[[Worker], object]) -> Worker:
    async def run() -> Worker:
        worker = Worker(config, "hash")
        task = asyncio.create_task(worker.run())
        await until(lambda: condition(worker))
        worker.stop()
        async with asyncio.timeout(5):
            await task
        return worker

    return asyncio.run(run())


def test_runs_setup_timers_and_teardown(local_config: Config) -> None:
    write(
        local_config,
        ROUTINE
        + """
@every(seconds=1)
async def tick(event):
    assert event.scheduled_at.tzinfo
    note("tick")
""",
    )
    ready: list[bool] = []

    def ticked(worker: Worker) -> bool:
        ready.append(worker.marker.exists())
        return "tick" in trace(local_config)

    worker = drive(local_config, ticked)
    assert trace(local_config) == ["setup", "tick", "teardown"]
    assert worker.status.state == "running"
    assert ready[-1]
    assert not worker.marker.exists()


@pytest.mark.parametrize(
    ("code", "error"),
    [
        (None, "FileNotFoundError"),
        ("def broken(:", "SyntaxError"),
        ("import sys\nsys.exit(1)", "SystemExit"),
        ("from automation_runner import mqtt\nmqtt.on('other/x')", "RegistrationError"),
        ("def setup():\n    pass", "RegistrationError"),
    ],
)
def test_stays_up_when_the_routine_does_not_load(
    local_config: Config, code: str | None, error: str
) -> None:
    if code is not None:
        write(local_config, code)
    worker = drive(local_config, lambda w: w.status.state == "error")
    assert worker.status.error == {"class": error, "handler": None}
    assert not worker.marker.exists()


def test_is_not_ready_when_setup_raises(local_config: Config) -> None:
    write(local_config, "async def setup():\n    raise KeyError('x')")
    worker = drive(local_config, lambda w: w.status.state == "error")
    assert worker.status.error == {"class": "KeyError", "handler": "setup"}
    assert not worker.marker.exists()


def test_runs_setup_again_after_it_raises(local_config: Config) -> None:
    write(
        local_config,
        """
calls = []

async def setup():
    calls.append(1)
    if len(calls) == 1:
        raise KeyError("x")
""",
    )
    worker = drive(local_config, lambda worker: worker.started)
    assert worker.status.state == "running"
    assert worker.status.error is None
    assert worker.status.last_error
    assert worker.status.last_error["handler"] == "setup"


def test_returns_to_running_when_a_handler_succeeds_after_an_error(local_config: Config) -> None:
    write(
        local_config,
        ROUTINE
        + """
@every(seconds=1)
async def tick(event):
    note("tick")
    if len(TRACE.read_text().split()) == 2:
        raise KeyError("x")
""",
    )
    worker = drive(local_config, lambda w: trace(local_config).count("tick") >= 3)
    assert worker.status.state == "running"
    assert worker.status.error is None
    assert worker.status.last_error
    assert worker.status.last_error["class"] == "KeyError"
    assert worker.status.last_error["handler"] == "tick"


def test_stops_a_handler_that_does_not_return(
    local_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker_module, "HANDLER_STOP_SECONDS", 0.1)
    write(
        local_config,
        ROUTINE
        + """
@every(seconds=1)
async def stuck(event):
    note("stuck")
    await asyncio.sleep(60)
""",
    )
    drive(local_config, lambda w: "stuck" in trace(local_config))
    assert trace(local_config) == ["setup", "stuck", "teardown"]


def test_handles_messages_one_at_a_time_and_keeps_going(config: Config) -> None:
    write(
        config,
        ROUTINE
        + """
@mqtt.on("sensors/#")
async def first(event):
    note("start:" + event.topic)
    await asyncio.sleep(0.01)
    note("end:" + event.topic)


@mqtt.on("sensors/a")
async def second(event):
    if event.payload["bad"]:
        await asyncio.sleep(0)
        raise asyncio.CancelledError
""",
    )

    async def run() -> tuple[Worker, list[int]]:
        worker = Worker(config, "hash")
        assert worker.connection
        acked: list[int] = []
        worker.connection.ack = lambda delivery: acked.append(delivery.mid)  # type: ignore[method-assign]
        worker.connection.connected.set()
        worker.connection.run = worker.connection._closing.wait  # type: ignore[assignment,method-assign]
        task = asyncio.create_task(worker.run())
        session = worker.connection.session
        for mid, topic in enumerate(["sensors/a", "sensors/b"], 1):
            worker._deliver(Delivery(topic, b'{"bad": true}', session, 1, mid))
        worker._deliver(Delivery("sensors/old", b"x", session - 1, 1, 3))
        worker._deliver(Delivery("sensors/copy", b"x", session, 1, 4, duplicate=True))
        await until(lambda: 4 in acked)
        worker.stop()
        await task
        return worker, acked

    worker, acked = asyncio.run(run())
    assert trace(config) == [
        "setup",
        "start:sensors/a",
        "end:sensors/a",
        "start:sensors/b",
        "end:sensors/b",
        "teardown",
    ]
    assert acked == [1, 2, 4]
    assert worker.status.last_error
    assert worker.status.last_error["class"] == "CancelledError"
    assert worker.status.last_error["handler"] == "second"


@pytest.mark.parametrize(
    ("raw", "payload"),
    [(b'{"a": 1}', {"a": 1}), (b"3", 3), (b"ON", "ON"), (b"\xff", "�")],
)
def test_parses_payloads(raw: bytes, payload: object) -> None:
    assert parse_payload(raw) == payload


def test_code_files_do_not_hide_the_standard_library(local_config: Config) -> None:
    (local_config.code_dir / "json.py").write_text("raise RuntimeError")
    (local_config.code_dir / "helper_of_hall.py").write_text("VALUE = 1")
    write(local_config, "import json\nimport helper_of_hall\njson.dumps(helper_of_hall.VALUE)")
    assert drive(local_config, lambda w: w.started).status.state == "running"
