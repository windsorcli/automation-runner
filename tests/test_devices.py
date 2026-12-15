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


ZIGBEE_LIST = json.dumps(
    [
        {"ieee_address": "0x00", "friendly_name": "Coordinator", "type": "Coordinator"},
        {
            "ieee_address": "0x00124b0023b88a5b",
            "friendly_name": "Studio Neon",
            "type": "Router",
            "definition": {"exposes": [{"type": "switch", "features": []}]},
        },
        {"ieee_address": "0x02", "friendly_name": "Off", "type": "EndDevice", "disabled": True},
        {"ieee_address": "0x03", "type": "EndDevice"},
        {"friendly_name": "Nothing", "type": "EndDevice"},
    ]
)


@pytest.fixture
def zigbee(tmp_path: Path) -> triggers.Registry:
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(
        "areas:\n  - area_id: studio\n    name: Studio\n"
        "labels:\n  - label_id: neon\n    name: Neon\n"
        "devices:\n  - device: zigbee2mqtt/0x00124b0023b88a5b\n"
        "    name_by_user: Neon plug\n    area_id: studio\n    labels: [neon]\n"
    )
    triggers.current = triggers.Registry(("zigbee2mqtt/#",), rooms)
    triggers.current.resolver.update("zigbee2mqtt", ZIGBEE_LIST.encode())
    return triggers.current


def sink(registry: triggers.Registry) -> list[tuple[str, object]]:
    sent: list[tuple[str, object]] = []

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        sent.append((topic, payload))
        return True

    registry.publisher = publisher
    return sent


def test_zigbee_discovery_skips_coordinator_disabled_and_incomplete(
    zigbee: triggers.Registry,
) -> None:
    found = devices.find(bridge="zigbee2mqtt")
    assert [(d.id, d.name) for d in found] == [("0x00124b0023b88a5b", "Studio Neon")]
    assert found[0].exposes == ({"type": "switch", "features": []},)
    assert found[0].area_id == "studio"


@pytest.mark.parametrize(
    "name",
    ["Studio Neon", "zigbee2mqtt/Studio Neon", "zigbee2mqtt/0x00124b0023b88a5b", "Neon plug"],
)
def test_a_zigbee_device_matches_both_keys(zigbee: triggers.Registry, name: str) -> None:
    assert devices.ref(name).resolve().id == "0x00124b0023b88a5b"


def test_a_rename_keeps_the_ieee_key_and_drops_the_old_name(zigbee: triggers.Registry) -> None:
    renamed = [{"ieee_address": "0x00124b0023b88a5b", "friendly_name": "Neon Sign"}]
    zigbee.resolver.update("zigbee2mqtt", json.dumps(renamed).encode())
    assert devices.ref("zigbee2mqtt/0x00124b0023b88a5b").resolve().name == "Neon Sign"
    assert devices.ref("Neon plug").resolve().area_id == "studio"
    with pytest.raises(devices.DeviceError):
        devices.ref("Studio Neon").resolve()


def test_both_keys_in_the_rooms_file_use_the_ieee_entry_and_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(
        "areas:\n  - area_id: studio\n    name: Studio\n  - area_id: loft\n    name: Loft\n"
        "devices:\n  - device: zigbee2mqtt/Studio Neon\n    area_id: loft\n"
        "  - device: zigbee2mqtt/0x00124b0023b88a5b\n    area_id: studio\n"
    )
    triggers.current = triggers.Registry(("zigbee2mqtt/#",), rooms)
    triggers.current.resolver.update("zigbee2mqtt", ZIGBEE_LIST.encode())
    with caplog.at_level(logging.WARNING, logger="runtime"):
        assert devices.ref("Studio Neon").resolve().area_id == "studio"
        devices.find()
    assert caplog.text.count("using the entry with the IEEE key") == 1
    assert "zigbee2mqtt/Studio Neon" in caplog.text


def test_zigbee_topic_and_publish(zigbee: triggers.Registry) -> None:
    sent = sink(zigbee)
    ref = devices.ref("Neon plug")
    assert ref.topic("state") == "zigbee2mqtt/0x00124b0023b88a5b/set"
    assert ref.topic("state", "get") == "zigbee2mqtt/0x00124b0023b88a5b/get"
    assert asyncio.run(ref.publish("state", "ON"))
    assert sent == [("zigbee2mqtt/0x00124b0023b88a5b/set", {"state": "ON"})]


def test_group_publish_sends_one_message_for_each_zigbee_member(
    zigbee: triggers.Registry,
) -> None:
    sent = sink(zigbee)
    zigbee.resolver.update(
        "zigbee2mqtt",
        json.dumps(
            [
                {"ieee_address": "0x01", "friendly_name": "Studio/Lamp"},
                {"ieee_address": "0x00124b0023b88a5b", "friendly_name": "Studio Neon"},
            ]
        ).encode(),
    )
    group = devices.select(area="studio")
    assert asyncio.run(group.publish("state", "OFF")) == []
    assert sent == [("zigbee2mqtt/0x00124b0023b88a5b/set", {"state": "OFF"})]
    assert group.member("zigbee2mqtt/Studio Neon") is not None
    assert group.member("zigbee2mqtt/0x00124b0023b88a5b") is None


def deliver_all(handle: object, messages: list[tuple[str, object]]) -> None:
    async def go() -> None:
        for topic, payload in messages:
            raw = json.dumps(payload).encode()
            await handle(mqtt.Message(topic, payload, raw, False))  # type: ignore[operator]

    asyncio.run(go())


def test_on_zigbee_runs_the_handler_when_the_value_changes(zigbee: triggers.Registry) -> None:
    seen: list[tuple[object, bytes]] = []

    async def record(event: mqtt.Message) -> None:
        seen.append((event.payload, event.raw))

    devices.on(devices.ref("Neon plug"), "state")(record)
    assert [s.topic_filter for s in zigbee.subscriptions] == ["zigbee2mqtt/#"]
    topic = "zigbee2mqtt/Studio Neon"
    deliver_all(
        zigbee.subscriptions[-1].handler,
        [
            (topic, {"state": "ON", "linkquality": 1}),
            (topic, {"state": "ON", "linkquality": 2}),
            (topic, {"linkquality": 3}),
            ("zigbee2mqtt/Other", {"state": "OFF"}),
            ("zigbee2mqtt/bridge/state", {"state": "online"}),
            (topic + "/set", {"state": "OFF"}),
            (topic, {"state": "OFF"}),
            (topic, {"state": "ON"}),
        ],
    )
    assert [payload for payload, _ in seen] == ["ON", "OFF", "ON"]
    assert json.loads(seen[0][1]) == {"state": "ON", "linkquality": 1}


def test_on_zigbee_action_runs_for_each_message_that_has_it(zigbee: triggers.Registry) -> None:
    seen: list[object] = []

    async def record(event: mqtt.Message) -> None:
        seen.append(event.payload)

    devices.on(devices.select(label="neon"), "action")(record)
    topic = "zigbee2mqtt/Studio Neon"
    deliver_all(
        zigbee.subscriptions[-1].handler,
        [
            (topic, {"action": "single"}),
            (topic, {"action": "single"}),
            (topic, {"action": ""}),
            (topic, {"state": "ON"}),
            (topic, {"action": "double"}),
        ],
    )
    assert seen == ["single", "single", "double"]


def test_on_zigbee_uses_the_plus_filter_when_only_that_is_declared(
    zigbee: triggers.Registry, caplog: pytest.LogCaptureFixture
) -> None:
    triggers.current = triggers.Registry(("zigbee2mqtt/+",), None)
    with caplog.at_level(logging.WARNING, logger="runtime"):
        devices.on(devices.ref("zigbee2mqtt/Studio Neon"), "state")(handler)
    assert "does not match a Zigbee2MQTT name with a '/'" in caplog.text
    assert [s.topic_filter for s in triggers.current.subscriptions] == ["zigbee2mqtt/+"]


def test_on_zigbee_refuses_another_suffix_for_an_explicit_ref(zigbee: triggers.Registry) -> None:
    with pytest.raises(triggers.RegistrationError, match="suffix"):
        devices.on(devices.ref("zigbee2mqtt/Studio Neon"), "state", "action")
    with pytest.raises(triggers.RegistrationError, match="suffix"):
        devices.on(devices.select(bridge="zigbee2mqtt"), "state", "action")


def test_on_zigbee_with_another_suffix_skips_zigbee_for_a_plain_name(
    registry: triggers.Registry,
) -> None:
    triggers.current = triggers.Registry(("zigbee2mqtt/#", "lutron2mqtt/#"), None)
    devices.on(devices.ref("Loft Pico"), "button_1", "action")(handler)
    assert [s.topic_filter for s in triggers.current.subscriptions] == [
        "lutron2mqtt/+/button_1/action"
    ]


def test_on_an_undeclared_zigbee_filter_is_refused() -> None:
    triggers.current = triggers.Registry(("tuya2mqtt/#",), None)
    with pytest.raises(triggers.RegistrationError, match="zigbee2mqtt/#"):
        devices.on(devices.ref("zigbee2mqtt/Studio Neon"), "state")


def test_run_routine_reads_the_zigbee_list(tmp_path: Path) -> None:
    routine = tmp_path / "r.py"
    routine.write_text(
        "from automation_runner import devices\n"
        "plug = devices.ref('zigbee2mqtt/Studio Neon')\n"
        "@devices.on(plug, 'state')\n"
        "async def changed(event):\n"
        "    await plug.publish('state', 'OFF')\n"
    )
    result = run_routine(
        routine,
        [
            Message("zigbee2mqtt/bridge/devices", ZIGBEE_LIST),
            Message("zigbee2mqtt/Studio Neon", '{"state": "ON"}'),
        ],
        subscribe=("zigbee2mqtt/#",),
        publish=("zigbee2mqtt/+/set",),
    )
    assert [(m.topic, m.payload) for m in result.published] == [
        ("zigbee2mqtt/0x00124b0023b88a5b/set", {"state": "OFF"})
    ]
