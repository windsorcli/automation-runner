import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from automation_runner import config as configuration
from automation_runner import home_assistant, triggers
from automation_runner.config import Config, ConfigError, HomeAssistantAccess, MqttAccess
from automation_runner.connection import Delivery
from automation_runner.ha_events import HomeAssistantEvent, parse
from automation_runner.triggers import RegistrationError
from automation_runner.worker import Worker
from test_worker import until, write

TOPIC = "homeassistant-events/tag_scanned"
FIRED = "2026-12-13T20:00:00.123456+00:00"


def payload(**changes: Any) -> bytes:
    body: dict[str, Any] = {
        "event_type": "tag_scanned",
        "data": {"tag_id": "front-door", "device_id": "abc"},
        "origin": "LOCAL",
        "time_fired": FIRED,
    }
    return json.dumps({**body, **changes}).encode()


@pytest.fixture
def events_config(config: Config) -> Config:
    return dataclasses.replace(
        config,
        mqtt=MqttAccess(("homeassistant-events/tag_scanned",), ()),
        home_assistant=HomeAssistantAccess(frozenset(), frozenset(), frozenset({"tag_scanned"})),
    )


async def noop(event: HomeAssistantEvent) -> None:
    pass


def declare(*events: str, subscribe: tuple[str, ...] = (TOPIC,)) -> None:
    triggers.current = triggers.Registry(subscribe, None, frozenset(), frozenset(events))


def test_registers_a_subscription_on_the_relay_topic() -> None:
    declare("tag_scanned")
    assert home_assistant.on_event("tag_scanned", tag_id="x")(noop) is noop
    (subscription,) = triggers.current.subscriptions
    assert subscription.topic_filter == TOPIC
    assert not subscription.retained


def test_refuses_an_event_type_that_is_not_declared() -> None:
    declare("other")
    with pytest.raises(RegistrationError, match="connections.home-assistant.events"):
        home_assistant.on_event("tag_scanned")
    assert triggers.current.subscriptions == []


def test_refuses_a_routine_without_the_connection() -> None:
    triggers.current = triggers.Registry(("a/#",))
    with pytest.raises(RegistrationError, match="no Home Assistant connection"):
        home_assistant.on_event("tag_scanned")


def test_refuses_an_event_type_without_a_subscribe_filter() -> None:
    declare("tag_scanned", subscribe=("other/#",))
    with pytest.raises(RegistrationError, match="connections.mqtt.subscribe"):
        home_assistant.on_event("tag_scanned")


def test_refuses_a_handler_that_is_not_async() -> None:
    declare("tag_scanned")
    with pytest.raises(RegistrationError):
        home_assistant.on_event("tag_scanned")(lambda event: None)  # type: ignore[arg-type,return-value]


def test_parses_a_relayed_event() -> None:
    event = parse(json.loads(payload()))
    assert event == HomeAssistantEvent(
        "tag_scanned",
        {"tag_id": "front-door", "device_id": "abc"},
        "LOCAL",
        datetime(2026, 12, 13, 20, 0, 0, 123456, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    "body",
    [
        "text",
        [],
        {},
        {"event_type": "t", "data": [], "origin": "LOCAL", "time_fired": FIRED},
        {"event_type": "t", "data": {}, "origin": "SIDEWAYS", "time_fired": FIRED},
        {"event_type": "t", "data": {}, "origin": "LOCAL", "time_fired": "yesterday"},
        {"event_type": "t", "data": {}, "origin": "LOCAL", "time_fired": "2026-12-13T20:00:00"},
        {"event_type": "t", "data": {}, "origin": "LOCAL", "time_fired": 5},
    ],
)
def test_refuses_a_payload_that_is_not_an_event(body: object) -> None:
    assert parse(body) is None


def run_events(config: Config, code: str, deliveries: list[tuple[str, bytes]]) -> list[str]:
    write(config, code)
    seen: list[str] = []

    async def run() -> Worker:
        worker = Worker(config, "hash")
        assert worker.connection
        acked: list[int] = []
        worker.connection.ack = lambda delivery: acked.append(delivery.mid)  # type: ignore[method-assign]
        worker.connection.connected.set()
        worker.connection.run = worker.connection._closing.wait  # type: ignore[assignment,method-assign]
        task = asyncio.create_task(worker.run())
        await until(lambda: worker.started)
        session = worker.connection.session
        for mid, (topic, raw) in enumerate(deliveries, 1):
            worker._deliver(Delivery(topic, raw, session, 1, mid))
        await until(lambda: len(acked) == len(deliveries))
        worker.stop()
        await task
        return worker

    worker = asyncio.run(run())
    seen.extend(getattr(worker.module, "seen", []))
    return seen


ROUTINE = """
from automation_runner import home_assistant

seen = []

@home_assistant.on_event("tag_scanned", tag_id="front-door")
async def scanned(event):
    seen.append(event.data["device_id"] + ":" + event.origin + ":" + str(event.time_fired.tzinfo))
"""


def test_calls_the_handler_when_the_data_matches(events_config: Config) -> None:
    seen = run_events(events_config, ROUTINE, [(TOPIC, payload())])
    assert seen == ["abc:LOCAL:UTC"]


def test_skips_an_event_with_other_data(events_config: Config) -> None:
    other = payload(data={"tag_id": "back-door", "device_id": "abc"})
    missing = payload(data={"device_id": "abc"})
    assert run_events(events_config, ROUTINE, [(TOPIC, other), (TOPIC, missing)]) == []


def test_skips_a_payload_that_is_not_an_event(
    events_config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    deliveries = [(TOPIC, b"ON"), (TOPIC, b"{}"), (TOPIC, payload(event_type="other"))]
    assert run_events(events_config, ROUTINE, deliveries) == []
    assert TOPIC in caplog.text
    assert "front-door" not in caplog.text


def test_a_routine_with_events_and_no_entities_opens_no_home_assistant_connection(
    events_config: Config,
) -> None:
    write(events_config, ROUTINE)
    assert Worker(events_config, "hash").home_assistant is None


def test_a_routine_with_entities_keeps_the_connection(events_config: Config) -> None:
    access = HomeAssistantAccess(
        frozenset(), frozenset({"light.porch"}), frozenset({"tag_scanned"})
    )
    assert Worker(dataclasses.replace(events_config, home_assistant=access), "hash").home_assistant


@pytest.mark.parametrize(
    ("value", "events"),
    [
        ('{"events": ["tag_scanned", "zha_event"]}', {"tag_scanned", "zha_event"}),
        ('{"entities": ["light.a"]}', set()),
    ],
)
def test_reads_events_from_the_environment(value: str, events: set[str]) -> None:
    env = {"AUTOMATION_ROUTINE": "garage", "AUTOMATION_HOME_ASSISTANT": value}
    access = configuration.load(env).home_assistant
    assert access is not None
    assert access.events == events


@pytest.mark.parametrize(
    "events",
    [
        ["state_changed"],
        ["call_service"],
        ["Tag"],
        ["a-b"],
        [1],
        "tag",
        [f"e{n}" for n in range(17)],
    ],
)
def test_refuses_events_that_are_not_allowed(events: object) -> None:
    env = {
        "AUTOMATION_ROUTINE": "garage",
        "AUTOMATION_HOME_ASSISTANT": json.dumps({"events": events}),
    }
    with pytest.raises(ConfigError):
        configuration.load(env)
