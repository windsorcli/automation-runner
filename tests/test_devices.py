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


ROOMS = """
floors:
  - {floor_id: ground, name: Ground floor}
areas:
  - {area_id: kitchen, name: Kitchen, floor_id: ground}
  - {area_id: loft, name: Loft}
labels:
  - {label_id: night_light, name: Night light}
devices:
  - {device: tuya2mqtt/Kitchen Plug, area_id: kitchen, labels: [night_light]}
  - {device: tuya2mqtt/Counter Lamp, area_id: kitchen}
"""


@pytest.fixture
def grouped(tmp_path: Path) -> triggers.Registry:
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(ROOMS)
    registry = triggers.Registry(("lutron2mqtt/#", "tuya2mqtt/#"), rooms)
    tuya = [{"id": "p1", "name": "Kitchen Plug"}, {"id": "p2", "name": "Counter Lamp"}]
    registry.resolver.update("tuya2mqtt", json.dumps(tuya).encode())
    registry.resolver.update("lutron2mqtt", DEVICES.encode())
    triggers.current = registry
    return registry


def keys(group: devices.DeviceGroup) -> list[str]:
    return [device.key for device in group.devices()]


def test_groups_select_by_area_floor_and_label(grouped: triggers.Registry) -> None:
    both = ["tuya2mqtt/Kitchen Plug", "tuya2mqtt/Counter Lamp"]
    assert keys(devices.in_area("kitchen")) == both
    assert keys(devices.in_area("KITCHEN")) == both
    assert keys(devices.on_floor("Ground floor")) == both
    assert keys(devices.with_label("Night light")) == ["tuya2mqtt/Kitchen Plug"]
    assert keys(devices.select(floor="ground", label="night_light")) == ["tuya2mqtt/Kitchen Plug"]
    assert keys(devices.select(bridge="lutron2mqtt", area="loft")) == ["lutron2mqtt/Loft Pico"]
    assert keys(devices.select(bridge="tuya2mqtt", area="loft")) == []


def test_a_group_resolves_at_each_use(grouped: triggers.Registry) -> None:
    group = devices.in_area("kitchen")
    assert len(group.devices()) == 2
    tuya = [{"id": "p3", "name": "Counter Lamp"}]
    grouped.resolver.update("tuya2mqtt", json.dumps(tuya).encode())
    assert keys(group) == ["tuya2mqtt/Counter Lamp"]


def test_an_unknown_name_is_an_error(grouped: triggers.Registry) -> None:
    with pytest.raises(triggers.RegistrationError, match="no area 'cellar'"):
        devices.in_area("cellar")
    with pytest.raises(ValueError, match="no floor 'attic'"):
        devices.on_floor("attic")
    with pytest.raises(ValueError, match="no label 'x'"):
        devices.with_label("x")
    with pytest.raises(ValueError, match="unknown bridge"):
        devices.select(bridge="zigbee")
    with pytest.raises(triggers.RegistrationError, match="needs an area"):
        devices.select()


def test_a_name_that_leaves_the_rooms_file_raises_at_use(
    grouped: triggers.Registry, tmp_path: Path
) -> None:
    group = devices.with_label("night_light")
    (tmp_path / "rooms.yaml").write_text("floors: []\nlabels: []\n")
    with pytest.raises(ValueError, match="no label"):
        group.devices()


def test_member_finds_the_device_of_a_topic(grouped: triggers.Registry) -> None:
    group = devices.in_area("kitchen")
    member = group.member("tuya2mqtt/p2/switch_1/state")
    assert member is not None and member.name == "Counter Lamp"
    assert group.member("tuya2mqtt/zz/switch_1/state") is None
    assert group.member("lutron2mqtt/12/button_1/state") is None


def collect(
    registry: triggers.Registry, refuse: frozenset[str] = frozenset()
) -> list[tuple[str, object]]:
    sent: list[tuple[str, object]] = []

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        if topic in refuse:
            return False
        if topic.startswith("down/"):
            raise mqtt.PublishError("down")
        sent.append((topic, payload))
        return True

    registry.publisher = publisher
    return sent


def test_publish_sends_to_each_member_in_order(grouped: triggers.Registry) -> None:
    sent = collect(grouped)
    assert asyncio.run(devices.in_area("kitchen").publish("switch_1", True)) == []
    assert sent == [
        ("tuya2mqtt/p1/switch_1/set", True),
        ("tuya2mqtt/p2/switch_1/set", True),
    ]


def test_publish_returns_the_refused_members(grouped: triggers.Registry) -> None:
    sent = collect(grouped, frozenset({"tuya2mqtt/p1/switch_1/set"}))
    refused = asyncio.run(devices.in_area("kitchen").publish("switch_1", 1))
    assert [d.name for d in refused] == ["Kitchen Plug"]
    assert [t for t, _ in sent] == ["tuya2mqtt/p2/switch_1/set"]


def test_publish_raises_after_the_last_member_when_the_broker_fails(
    grouped: triggers.Registry,
) -> None:
    sent: list[str] = []

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        if "/p1/" in topic:
            raise mqtt.PublishError("down")
        sent.append(topic)
        return True

    grouped.publisher = publisher
    with pytest.raises(mqtt.PublishError, match="tuya2mqtt/Kitchen Plug"):
        asyncio.run(devices.in_area("kitchen").publish("switch_1", 1))
    assert sent == ["tuya2mqtt/p2/switch_1/set"]


def test_an_empty_group_sends_nothing_and_warns(
    grouped: triggers.Registry, caplog: pytest.LogCaptureFixture
) -> None:
    sent = collect(grouped)
    with caplog.at_level(logging.WARNING, logger="runtime"):
        assert (
            asyncio.run(devices.select(bridge="tuya2mqtt", area="loft").publish("switch_1", 1))
            == []
        )
    assert sent == []
    assert "no members" in caplog.text


def test_a_group_of_more_than_50_members_does_not_send(grouped: triggers.Registry) -> None:
    sent = collect(grouped)
    many = [{"id": str(n), "name": f"Plug {n}", "area": "Kitchen"} for n in range(51)]
    grouped.resolver.update("tuya2mqtt", json.dumps(many).encode())
    with pytest.raises(ValueError, match="limit is 50"):
        asyncio.run(devices.in_area("kitchen").publish("switch_1", 1))
    assert sent == []
    grouped.resolver.update("tuya2mqtt", json.dumps(many[:50]).encode())
    asyncio.run(devices.in_area("kitchen").publish("switch_1", 1))
    assert len(sent) == 50


def test_publish_refuses_a_key_that_is_not_one_level(grouped: triggers.Registry) -> None:
    with pytest.raises(ValueError, match="one topic level"):
        asyncio.run(devices.in_area("kitchen").publish("a/b", 1))


def test_on_a_group_calls_the_handler_for_members_only(
    grouped: triggers.Registry, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []

    async def record(event: mqtt.Message) -> None:
        seen.append(event.topic)

    group = devices.in_area("kitchen")
    devices.on(group, "switch_1")(record)
    assert [s.topic_filter for s in grouped.subscriptions] == [
        "tuya2mqtt/+/switch_1/state",
        "lutron2mqtt/+/switch_1/state",
    ]
    assert grouped.device_refs == [group]
    handle = grouped.subscriptions[0].handler

    async def deliver(topic: str) -> None:
        await handle(mqtt.Message(topic, "on", b"on", False))

    asyncio.run(deliver("tuya2mqtt/p1/switch_1/state"))
    asyncio.run(deliver("tuya2mqtt/other/switch_1/state"))
    grouped.resolver.update(
        "tuya2mqtt", json.dumps([{"id": "p9", "name": "Counter Lamp"}]).encode()
    )
    asyncio.run(deliver("tuya2mqtt/p9/switch_1/state"))
    assert seen == ["tuya2mqtt/p1/switch_1/state", "tuya2mqtt/p9/switch_1/state"]


def test_on_a_group_uses_only_the_bridge_of_the_group(grouped: triggers.Registry) -> None:
    devices.on(devices.select(bridge="lutron2mqtt", area="loft"), "button_1")(handler)
    assert [s.topic_filter for s in grouped.subscriptions] == ["lutron2mqtt/+/button_1/state"]


def test_on_a_group_logs_when_the_name_leaves_the_rooms_file(
    grouped: triggers.Registry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    devices.on(devices.in_area("kitchen"), "switch_1")(handler)
    (tmp_path / "rooms.yaml").write_text("floors: []\n")
    handle = grouped.subscriptions[0].handler

    async def deliver() -> None:
        await handle(mqtt.Message("tuya2mqtt/p1/switch_1/state", 1, b"1"))

    with caplog.at_level(logging.ERROR, logger="runtime"):
        asyncio.run(deliver())
    assert "does not resolve" in caplog.text


GROUP_ROUTINE = """
from automation_runner import devices

kitchen = devices.in_area("Kitchen")


@devices.on(kitchen, "switch_1")
async def changed(event):
    await kitchen.publish("brightness", 60)
"""


def test_run_routine_runs_a_group_with_no_home_assistant(tmp_path: Path) -> None:
    routine = tmp_path / "kitchen.py"
    routine.write_text(GROUP_ROUTINE)
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(ROOMS)
    tuya = json.dumps([{"id": "p1", "name": "Kitchen Plug"}, {"id": "p2", "name": "Counter Lamp"}])
    result = run_routine(
        routine,
        [
            Message("tuya2mqtt/bridge/devices", tuya, retained=True),
            Message("tuya2mqtt/p1/switch_1/state", "true"),
        ],
        rooms=rooms,
    )
    assert not result.errors
    assert [p.topic for p in result.published] == [
        "tuya2mqtt/p1/brightness/set",
        "tuya2mqtt/p2/brightness/set",
    ]
