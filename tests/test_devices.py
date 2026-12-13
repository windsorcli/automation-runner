import asyncio
import json
import logging
from pathlib import Path

import pytest

from automation_runner import devices, mqtt, triggers
from automation_runner.testing import Message, run_routine

DEVICES = json.dumps([{"id": "12", "name": "Loft Pico", "area": "Loft"}])
TUYA = json.dumps([{"id": "bf12ab", "name": "Kitchen Plug"}])


@pytest.fixture
def registry() -> triggers.Registry:
    triggers.current = triggers.Registry(("lutron2mqtt/#", "tuya2mqtt/#"), None)
    triggers.current.resolver.update("lutron2mqtt", DEVICES.encode())
    triggers.current.resolver.update("tuya2mqtt", TUYA.encode())
    return triggers.current


async def handler(event: mqtt.Message) -> None:
    return None


def test_a_ref_resolves_at_each_use(registry: triggers.Registry) -> None:
    ref = devices.ref("Porch Light")
    with pytest.raises(devices.DeviceError):
        ref.resolve()
    registry.resolver.update(
        "tuya2mqtt", json.dumps([{"id": "p1", "name": "Porch Light"}]).encode()
    )
    assert ref.topic("switch_1") == "tuya2mqtt/p1/switch_1/set"


def test_ref_topic_and_bridge(registry: triggers.Registry) -> None:
    ref = devices.ref("lutron2mqtt/Loft Pico")
    assert ref.bridge == "lutron2mqtt"
    assert devices.ref("Loft Pico").bridge is None
    assert ref.topic("button_1", "state") == "lutron2mqtt/12/button_1/state"
    with pytest.raises(ValueError, match="one topic level"):
        ref.topic("a/b")


def test_ref_publish_sends_to_the_set_topic(registry: triggers.Registry) -> None:
    sent: list[tuple[str, object]] = []

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        sent.append((topic, payload))
        return True

    registry.publisher = publisher
    assert asyncio.run(devices.ref("Kitchen Plug").publish("switch_1", True))
    assert sent == [("tuya2mqtt/bf12ab/switch_1/set", True)]


def test_find_uses_the_registry(registry: triggers.Registry) -> None:
    assert [device.key for device in devices.find(area="loft")] == ["lutron2mqtt/Loft Pico"]


def test_on_registers_a_filter_for_each_covered_bridge(registry: triggers.Registry) -> None:
    devices.on(devices.ref("Loft Pico"), "button_1")(handler)
    assert [s.topic_filter for s in registry.subscriptions] == [
        "tuya2mqtt/+/button_1/state",
        "lutron2mqtt/+/button_1/state",
    ]
    devices.on(devices.ref("lutron2mqtt/Loft Pico"), "button_2", "action")(handler)
    assert registry.subscriptions[-1].topic_filter == "lutron2mqtt/+/button_2/action"
    assert len(registry.device_refs) == 2


def test_on_refuses_an_undeclared_filter() -> None:
    triggers.current = triggers.Registry(("tuya2mqtt/#",), None)
    with pytest.raises(triggers.RegistrationError, match="not in connections.mqtt.subscribe"):
        devices.on(devices.ref("lutron2mqtt/Loft Pico"), "button_1")
    with pytest.raises(triggers.RegistrationError, match="one topic level"):
        devices.on(devices.ref("x"), "a/+")


def test_on_refuses_a_routine_with_no_mqtt() -> None:
    triggers.current = triggers.Registry()
    with pytest.raises(triggers.RegistrationError):
        devices.on(devices.ref("x"), "button_1")


def test_on_calls_the_handler_only_for_the_device(
    registry: triggers.Registry, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []

    async def record(event: mqtt.Message) -> None:
        seen.append(event.topic)

    devices.on(devices.ref("Loft Pico"), "button_1")(record)
    handle = registry.subscriptions[-1].handler

    async def deliver(topic: str) -> None:
        await handle(mqtt.Message(topic, "press", b"press", False))

    asyncio.run(deliver("lutron2mqtt/12/button_1/state"))
    asyncio.run(deliver("lutron2mqtt/99/button_1/state"))
    assert seen == ["lutron2mqtt/12/button_1/state"]
    registry.resolver.update("lutron2mqtt", b"[]")
    with caplog.at_level(logging.ERROR, logger="runtime"):
        asyncio.run(deliver("lutron2mqtt/12/button_1/state"))
    assert seen == ["lutron2mqtt/12/button_1/state"]
    assert "does not resolve" in caplog.text


ROUTINE = """
from automation_runner import devices

pico = devices.ref("Upstairs Pico")


@devices.on(pico, "button_1")
async def pressed(event):
    await devices.ref("tuya2mqtt/Kitchen Plug").publish("switch_1", True)
"""


def test_run_routine_reads_the_bridge_lists_and_the_rooms_file(tmp_path: Path) -> None:
    routine = tmp_path / "loft.py"
    routine.write_text(ROUTINE)
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(
        "devices:\n  - device: lutron2mqtt/Loft Pico\n    name_by_user: Upstairs Pico\n"
    )
    result = run_routine(
        routine,
        [
            Message("lutron2mqtt/bridge/devices", DEVICES, retained=True),
            Message("tuya2mqtt/bridge/devices", TUYA, retained=True),
            Message("lutron2mqtt/12/button_1/state", "press"),
        ],
        subscribe=["lutron2mqtt/#", "tuya2mqtt/#"],
        rooms=rooms,
    )
    assert result.errors == []
    assert [(p.topic, p.payload) for p in result.published] == [
        ("tuya2mqtt/bf12ab/switch_1/set", True)
    ]
