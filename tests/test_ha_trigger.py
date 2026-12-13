import asyncio
import dataclasses
from pathlib import Path

import pytest

from automation_runner import home_assistant, triggers
from automation_runner.config import Config, HomeAssistantAccess
from automation_runner.ha_connection import StateChange
from automation_runner.triggers import RegistrationError
from automation_runner.worker import Worker
from test_ha_connection import (
    ENTITIES,
    SERVICES,
    Fake,
    arun,
    down,
    make,
    until,
    up,
    write_secret,
)


@pytest.fixture
def fake() -> Fake:
    return Fake()


@pytest.fixture(autouse=True)
def declared() -> None:
    triggers.current = triggers.Registry(None, None, ENTITIES)


def seen(worker: Worker) -> list[tuple[str, str, bool]]:
    result: list[tuple[str, str, bool]] = getattr(worker.module, "seen", [])
    return result


async def noop(event: StateChange) -> None:
    pass


def test_registers_one_entity_or_a_list() -> None:
    home_assistant.on_state("light.hall")(noop)
    home_assistant.on_state(["light.hall", "sensor.temp"])(noop)
    first, second = triggers.current.state_subscriptions
    assert first.entity_ids == {"light.hall"}
    assert second.entity_ids == {"light.hall", "sensor.temp"}
    assert second.handler is noop


@pytest.mark.parametrize("value", ["light.other", ["light.hall", "light.other"], [], [1]])
def test_refuses_an_entity_that_is_not_declared(value: object) -> None:
    with pytest.raises(RegistrationError):
        home_assistant.on_state(value)  # type: ignore[arg-type]
    assert triggers.current.state_subscriptions == []


def test_refuses_a_routine_without_the_connection() -> None:
    triggers.current = triggers.Registry(None, None)
    with pytest.raises(RegistrationError, match="no Home Assistant connection"):
        home_assistant.on_state("light.hall")


def test_refuses_a_handler_that_is_not_async() -> None:
    with pytest.raises(RegistrationError):
        home_assistant.on_state("light.hall")(lambda event: None)  # type: ignore[arg-type,return-value]


@arun
async def test_delivers_live_changes_and_none_on_the_first_connect(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    assert fake.server is not None
    write_secret(tmp_path / "ha", fake.server)
    events: list[StateChange] = []
    connection = make(config, tmp_path)
    connection.on_state = events.append
    task = await up(connection)
    assert events == []
    await fake.push({"c": {"light.hall": {"+": {"s": "on", "lc": 200.0}}}})
    await until(lambda: events)
    event = events[0]
    assert (event.entity_id, event.replayed) == ("light.hall", False)
    assert event.old is not None and event.old.state == "off"
    assert event.new is not None and event.new.state == "on"
    await fake.push({"r": ["sensor.temp"]})
    await until(lambda: len(events) == 2)
    assert events[1].old is not None and events[1].new is None
    await fake.push({"a": {"sensor.temp": {"s": "21", "lc": 300.0}}})
    await until(lambda: len(events) == 3)
    assert events[2].old is None and events[2].new is not None
    await down(connection, task)


@arun
async def test_replays_only_the_entities_that_differ_after_a_reconnect(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    assert fake.server is not None
    write_secret(tmp_path / "ha", fake.server)
    events: list[StateChange] = []
    connection = make(config, tmp_path)
    connection.on_state = events.append
    task = await up(connection)
    fake.first = {
        "a": {
            "light.hall": {"s": "on", "a": {}, "lc": 400.0, "lu": 400.0},
            "sensor.temp": {"s": "20", "a": {}, "lc": 50.0},
        }
    }
    await fake.sockets[-1].close()
    await until(lambda: events)
    await asyncio.sleep(0.1)
    assert [(e.entity_id, e.replayed) for e in events] == [("light.hall", True)]
    assert events[0].old is not None and events[0].old.state == "off"
    assert events[0].new is not None and events[0].new.state == "on"
    await down(connection, task)


@arun
async def test_replays_a_changed_last_changed_with_the_same_state(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    assert fake.server is not None
    write_secret(tmp_path / "ha", fake.server)
    events: list[StateChange] = []
    connection = make(config, tmp_path)
    connection.on_state = events.append
    task = await up(connection)
    fake.first = {
        "a": {
            "light.hall": {"s": "off", "a": {}, "lc": 500.0},
            "sensor.temp": {"s": "20", "a": {}, "lc": 50.0},
        }
    }
    await fake.sockets[-1].close()
    await until(lambda: events)
    assert [e.entity_id for e in events] == ["light.hall"]
    await down(connection, task)


@arun
async def test_the_worker_calls_the_handlers_for_a_change_and_a_replay(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    assert fake.server is not None
    write_secret(tmp_path / "ha", fake.server)
    access = HomeAssistantAccess(SERVICES, ENTITIES)
    configured = dataclasses.replace(
        config, mqtt=None, home_assistant=access, home_assistant_secret_dir=tmp_path / "ha"
    )
    (configured.code_dir / "hall-lights.py").write_text(
        "from automation_runner import home_assistant\n\n"
        "seen = []\n\n"
        "@home_assistant.on_state(['light.hall', 'sensor.temp'])\n"
        "async def changed(event):\n"
        "    seen.append((event.entity_id, event.new.state, event.replayed))\n"
    )
    worker = Worker(configured, "hash")
    task = asyncio.create_task(worker.run())
    await until(lambda: worker.marker.exists())
    await fake.push({"c": {"light.hall": {"+": {"s": "on", "lc": 200.0}}}})
    await until(lambda: seen(worker))
    fake.first = {
        "a": {
            "light.hall": {"s": "off", "a": {}, "lc": 600.0},
            "sensor.temp": {"s": "20", "a": {}, "lc": 50.0},
        }
    }
    await fake.sockets[-1].close()
    await until(lambda: len(seen(worker)) == 2)
    assert seen(worker) == [("light.hall", "on", False), ("light.hall", "off", True)]
    worker.stop()
    async with asyncio.timeout(5):
        await task
