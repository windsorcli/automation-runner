import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

import pytest

from automation_runner import triggers, waits
from automation_runner.config import Config
from automation_runner.connection import Delivery
from automation_runner.testing import Fire, Message, run_routine
from automation_runner.worker import Worker

HEADER = """
import asyncio
from datetime import timedelta
from pathlib import Path

from automation_runner import mqtt, sleep, timer, wait_for

TRACE = Path(__file__).parent.parent / "trace"
flags = {}


def note(text):
    with TRACE.open("a") as file:
        file.write(text + "\\n")
"""


def trace(config: Config) -> list[str]:
    path = config.code_dir.parent / "trace"
    return path.read_text().split() if path.exists() else []


async def until(condition: Callable[[], object], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


Script = Callable[[Worker, Callable[[str], None]], Awaitable[None]]


def drive(config: Config, code: str, script: Script) -> Worker:
    """Run the routine with a fake connection; `script` sends messages and waits."""
    (config.code_dir / f"{config.routine}.py").write_text(HEADER + code)

    async def run() -> Worker:
        worker = Worker(config, "hash")
        connection = worker.connection
        assert connection
        connection.ack = lambda delivery: None  # type: ignore[method-assign]
        connection.connected.set()
        connection.run = connection._closing.wait  # type: ignore[assignment,method-assign]
        task = asyncio.create_task(worker.run())
        await until(lambda: worker.started)
        mids = iter(range(1, 1000))

        def send(topic: str) -> None:
            worker._deliver(Delivery(topic, b"1", connection.session, 1, next(mids)))

        await script(worker, send)
        worker.stop()
        async with asyncio.timeout(5):
            await task
        return worker

    return asyncio.run(run())


def test_a_waiting_handler_lets_other_handlers_run_and_continues_first(config: Config) -> None:
    code = """
@mqtt.on("sensors/a")
async def first(message):
    note("first:start")
    ok = await wait_for(lambda: flags.get("b"), timeout=5)
    note(f"first:end:{ok}")


@mqtt.on("sensors/b")
async def second(message):
    note("second:start")
    # An await that is not a wait does not let another step run.
    await asyncio.sleep(0.05)
    flags["b"] = True
    note("second:end")


@mqtt.on("sensors/c")
async def third(message):
    note("third")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        for topic in ("sensors/a", "sensors/b", "sensors/c"):
            send(topic)
        await until(lambda: "third" in trace(config))

    drive(config, code, script)
    assert trace(config) == [
        "first:start",
        "second:start",
        "second:end",
        "first:end:True",
        "third",
    ]


def test_conditions_are_checked_after_an_item_that_matches_no_handler(config: Config) -> None:
    code = """
@mqtt.on("sensors/a")
async def first(message):
    flags["count"] = 0
    def seen():
        flags["count"] += 1
        return flags["count"] >= 3
    note(f"waited:{await wait_for(seen, timeout=5)}")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        await until(lambda: worker.steps.waiters)
        send("sensors/none")
        send("sensors/none")
        await until(lambda: trace(config))

    drive(config, code, script)
    assert trace(config) == ["waited:True"]


def test_wait_for_returns_false_after_the_timeout_and_sleep_ends(config: Config) -> None:
    code = """
@mqtt.on("sensors/a")
async def first(message):
    note(f"waited:{await wait_for(lambda: False, timeout=0.1)}")
    await sleep(timedelta(milliseconds=50))
    note("slept")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        await until(lambda: "slept" in trace(config))

    drive(config, code, script)
    assert trace(config) == ["waited:False", "slept"]


def test_a_condition_that_raises_raises_in_the_handler(config: Config) -> None:
    code = """
@mqtt.on("sensors/a")
async def first(message):
    def broken():
        if flags.get("b"):
            raise KeyError("x")
        return False
    try:
        await wait_for(broken, timeout=5)
    except KeyError:
        note("raised")


@mqtt.on("sensors/b")
async def second(message):
    flags["b"] = True
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        send("sensors/b")
        await until(lambda: trace(config))

    drive(config, code, script)
    assert trace(config) == ["raised"]


def test_a_timer_runs_once_and_starts_again_with_the_new_delay(config: Config) -> None:
    code = """
@timer
async def off(event):
    assert event.scheduled_at.tzinfo
    note(f"off:{off.active}")


@mqtt.on("sensors/a")
async def moved(message):
    off.start(0.2)
    assert off.active and off.remaining <= timedelta(seconds=0.2)
    note("moved")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        await asyncio.sleep(0.1)
        send("sensors/a")
        await until(lambda: "off:False" in trace(config))
        await asyncio.sleep(0.3)

    drive(config, code, script)
    assert trace(config) == ["moved", "moved", "off:False"]


def test_a_cancelled_timer_does_not_run_also_when_it_already_ended(config: Config) -> None:
    code = """
@timer
async def off(event):
    note("off")


@mqtt.on("sensors/a")
async def moved(message):
    off.start(0.01)
    # The timer ends here, and its tick waits in the queue.
    await asyncio.sleep(0.1)
    off.cancel()
    off.cancel()
    note(f"cancelled:{off.active}:{off.remaining}")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        await until(lambda: trace(config))
        await asyncio.sleep(0.1)

    drive(config, code, script)
    assert trace(config) == ["cancelled:False:None"]


def test_disable_cancels_timers_and_raises_in_waiting_handlers(
    config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    code = """
from automation_runner import RoutineDisabled

@timer
async def off(event):
    note("off")


@mqtt.on("sensors/a")
async def first(message):
    off.start(0.2)
    try:
        await sleep(10)
    except RoutineDisabled:
        note("disabled")
        raise
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        await until(lambda: worker.steps.waiters)
        worker.disable()
        await until(lambda: trace(config))
        await asyncio.sleep(0.3)

    with caplog.at_level(logging.INFO, logger="runtime"):
        worker = drive(config, code, script)
    assert trace(config) == ["disabled"]
    assert worker.status.last_error is None
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_stop_cancels_each_wait_and_runs_its_finally_block(config: Config) -> None:
    code = """
@mqtt.on("sensors/+")
async def first(message):
    try:
        await sleep(60)
    finally:
        note("finally:" + message.topic)
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/a")
        send("sensors/b")
        await until(lambda: len(worker.steps.waiters) == 2)

    worker = drive(config, code, script)
    assert sorted(trace(config)) == ["finally:sensors/a", "finally:sensors/b"]
    assert worker.status.last_error is None


def test_at_most_64_handlers_wait(config: Config) -> None:
    code = """
@mqtt.on("sensors/+")
async def first(message):
    try:
        await sleep(60)
    except RuntimeError:
        note("refused")
"""

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        for _ in range(waits.MAX_WAITERS + 1):
            send("sensors/a")
        await until(lambda: trace(config))
        assert len(worker.steps.waiters) == waits.MAX_WAITERS

    drive(config, code, script)
    assert trace(config) == ["refused"]


def test_a_wait_in_setup_raises(local_config: Config) -> None:
    (local_config.code_dir / f"{local_config.routine}.py").write_text(
        "from automation_runner import sleep\n\nasync def setup():\n    await sleep(1)\n"
    )

    async def run() -> Worker:
        worker = Worker(local_config, "hash")
        task = asyncio.create_task(worker.run())
        await until(lambda: worker.status.last_error)
        worker.stop()
        await task
        return worker

    worker = asyncio.run(run())
    assert worker.status.last_error
    assert worker.status.last_error["class"] == "RuntimeError"


async def _handler(event: object) -> None:
    pass


def test_a_routine_has_at_most_64_timers() -> None:
    for _ in range(waits.MAX_TIMERS):
        waits.timer(_handler)
    with pytest.raises(triggers.RegistrationError, match="64"):
        waits.timer(_handler)


def test_a_timer_declared_after_import_raises() -> None:
    triggers.current.imported = True
    with pytest.raises(RuntimeError, match="imported"):
        waits.timer(_handler)


def test_a_timer_handler_must_be_async() -> None:
    with pytest.raises(triggers.RegistrationError):
        waits.timer(lambda event: None)  # type: ignore[arg-type,return-value]


@pytest.mark.parametrize(
    ("delay", "error"),
    [
        (0, ValueError),
        (-1, ValueError),
        (float("nan"), ValueError),
        (timedelta(days=7, seconds=1), ValueError),
        (True, TypeError),
        ("5", TypeError),
    ],
)
def test_start_refuses_a_bad_delay(delay: object, error: type[Exception]) -> None:
    declared = waits.timer(_handler)

    async def run() -> None:
        declared.start(delay)  # type: ignore[arg-type]

    with pytest.raises(error):
        asyncio.run(run())
    assert not declared.active


def test_wait_calls_check_their_arguments() -> None:
    async def condition() -> bool:
        return True

    async def run() -> None:
        with pytest.raises(TypeError):
            await waits.wait_for(condition, timeout=1)
        with pytest.raises(ValueError, match="at most"):
            await waits.sleep(timedelta(hours=24, seconds=1))
        with pytest.raises(RuntimeError, match="only valid in a handler"):
            await waits.sleep(1)

    asyncio.run(run())


def test_a_true_condition_returns_at_once_and_an_awaitable_raises() -> None:
    async def run() -> None:
        steps = waits.Steps(lambda: None)
        outcomes: list[object] = []

        async def handler() -> None:
            outcomes.append(await waits.wait_for(lambda: 1, timeout=1))
            try:
                await waits.wait_for(lambda: asyncio.sleep(0), timeout=1)
            except TypeError as error:
                outcomes.append(type(error))

        await steps.run(handler())
        assert not steps.waiters

        assert outcomes == [True, TypeError]

    asyncio.run(run())


def test_the_test_harness_checks_conditions_after_each_event(tmp_path: Path) -> None:
    routine = tmp_path / "garage.py"
    routine.write_text(
        """
from automation_runner import mqtt, sleep, timer, wait_for

state = {}


@timer
async def remind(event):
    await mqtt.publish("alerts/garage", "reminder")


@mqtt.on("garage/contact")
async def contact(message):
    state["door"] = message.payload


@mqtt.on("garage/open")
async def open_door(message):
    await mqtt.publish("garage/control", "open")
    opened = await wait_for(lambda: state.get("door") == "open", timeout=30)
    await mqtt.publish("alerts/garage", "opened" if opened else "stuck")


@mqtt.on("garage/never")
async def never(message):
    try:
        await sleep(60)
    finally:
        await mqtt.publish("alerts/garage", "cancelled")
"""
    )
    result = run_routine(
        routine,
        [
            Message("garage/open", "go"),
            Message("garage/contact", "open"),
            Fire("remind"),
            Message("garage/never", "x"),
        ],
    )
    assert result.errors == []
    assert [item.payload for item in result.published] == [
        "open",
        "opened",
        "reminder",
        "cancelled",
    ]
