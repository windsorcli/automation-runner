import asyncio
import json
import logging
from pathlib import Path

import pytest

from automation_runner import devices, triggers
from automation_runner.resolver import Device

STATE = {"type": "binary", "name": "state", "value_on": "ON", "value_off": "OFF", "access": 7}

TUYA = json.dumps(
    [
        {
            "id": "b1",
            "name": "Studio Bulb",
            "area": "Studio",
            "exposes": [
                {
                    "type": "light",
                    "features": [
                        {**STATE, "property": "light_switch"},
                        {
                            "type": "numeric",
                            "name": "brightness",
                            "property": "light_brightness",
                            "value_min": 10,
                            "value_max": 1000,
                            "access": 7,
                        },
                        {
                            "type": "numeric",
                            "name": "color_temp",
                            "property": "light_temp",
                            "value_min": 0,
                            "value_max": 1000,
                            "kelvin_min": 2700,
                            "kelvin_max": 6500,
                            "access": 7,
                        },
                    ],
                }
            ],
        },
        {
            "id": "p1",
            "name": "Studio Plug",
            "area": "Studio",
            "exposes": [{"type": "switch", "features": [{**STATE, "property": "switch_1"}]}],
        },
    ]
)
LUTRON = json.dumps(
    [
        {
            "id": "7",
            "name": "Studio Dimmer",
            "area": "Studio",
            "exposes": [
                {
                    "type": "light",
                    "features": [
                        {**STATE, "property": "power"},
                        {
                            "type": "numeric",
                            "name": "brightness",
                            "property": "brightness",
                            "value_min": 0,
                            "value_max": 100,
                            "access": 7,
                        },
                    ],
                }
            ],
        },
        {"id": "8", "name": "Studio Pico", "area": "Studio", "exposes": []},
        {"id": "9", "name": "Studio Fan", "area": "Studio"},
    ]
)
ZIGBEE = json.dumps(
    [
        {
            "ieee_address": "0x01",
            "friendly_name": "Studio Strip",
            "type": "Router",
            "definition": {
                "exposes": [
                    {
                        "type": "light",
                        "features": [
                            {**STATE, "property": "state"},
                            {
                                "type": "numeric",
                                "name": "brightness",
                                "property": "brightness",
                                "value_min": 0,
                                "value_max": 254,
                            },
                            {
                                "type": "numeric",
                                "name": "color_temp",
                                "property": "color_temp",
                                "value_min": 153,
                                "value_max": 500,
                            },
                            {
                                "type": "composite",
                                "name": "color_xy",
                                "property": "color",
                                "features": [],
                            },
                        ],
                    }
                ]
            },
        },
        {
            "ieee_address": "0x02",
            "friendly_name": "Studio Neon",
            "type": "Router",
            "definition": {
                "exposes": [{"type": "switch", "features": [{**STATE, "property": "state"}]}]
            },
        },
    ]
)
ROOMS = (
    "areas:\n  - area_id: studio\n    name: Studio\n"
    "devices:\n  - device: zigbee2mqtt/0x01\n    area_id: studio\n"
    "  - device: zigbee2mqtt/0x02\n    area_id: studio\n"
)


@pytest.fixture
def sent(tmp_path: Path) -> list[tuple[str, object]]:
    rooms = tmp_path / "rooms.yaml"
    rooms.write_text(ROOMS)
    triggers.current = triggers.Registry(("tuya2mqtt/#", "lutron2mqtt/#", "zigbee2mqtt/#"), rooms)
    for base, raw in (("tuya2mqtt", TUYA), ("lutron2mqtt", LUTRON), ("zigbee2mqtt", ZIGBEE)):
        triggers.current.resolver.update(base, raw.encode())
    messages: list[tuple[str, object]] = []

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        messages.append((topic, payload))
        return True

    triggers.current.publisher = publisher
    return messages


def light(name: str, **values: object) -> bool:
    return asyncio.run(devices.ref(name).light(**values))  # type: ignore[arg-type]


def test_tuya_brightness_scales_to_the_device_range_and_sends_no_state(
    sent: list[tuple[str, object]],
) -> None:
    assert light("Studio Bulb", brightness=50)
    assert sent == [("tuya2mqtt/b1/light_brightness/set", 500)]


@pytest.mark.parametrize(("percent", "value"), [(1, 10), (100, 1000), (35, 350)])
def test_brightness_is_held_to_the_range_and_one_or_more(
    sent: list[tuple[str, object]], percent: int, value: int
) -> None:
    light("Studio Bulb", brightness=percent)
    assert sent == [("tuya2mqtt/b1/light_brightness/set", value)]


def test_brightness_zero_turns_the_light_off(sent: list[tuple[str, object]]) -> None:
    light("Studio Bulb", brightness=0)
    assert sent == [("tuya2mqtt/b1/light_switch/set", "OFF")]


def test_tuya_messages_go_in_the_order_state_brightness_color_temp(
    sent: list[tuple[str, object]],
) -> None:
    light("Studio Bulb", color_temp=2700, brightness=20)
    assert [topic for topic, _ in sent] == [
        "tuya2mqtt/b1/light_brightness/set",
        "tuya2mqtt/b1/light_temp/set",
    ]
    sent.clear()
    light("Studio Bulb", state="ON", color_temp=6500)
    assert sent == [("tuya2mqtt/b1/light_switch/set", "ON"), ("tuya2mqtt/b1/light_temp/set", 1000)]


@pytest.mark.parametrize(
    ("kelvin", "value"), [(1000, 0), (2700, 0), (4600, 500), (6500, 1000), (10000, 1000)]
)
def test_tuya_color_temp_maps_linearly_and_clamps(
    sent: list[tuple[str, object]], kelvin: int, value: int
) -> None:
    light("Studio Bulb", color_temp=kelvin)
    assert sent == [("tuya2mqtt/b1/light_temp/set", value)]


def test_lutron_dimmer_uses_percent(sent: list[tuple[str, object]]) -> None:
    light("Studio Dimmer", brightness=40)
    assert sent == [("lutron2mqtt/7/brightness/set", 40)]
    sent.clear()
    light("Studio Dimmer", state="OFF")
    assert sent == [("lutron2mqtt/7/power/set", "OFF")]


def test_a_switch_sends_value_on_for_a_brightness(sent: list[tuple[str, object]]) -> None:
    light("Studio Plug", brightness=30)
    light("Studio Plug", brightness=0)
    assert sent == [("tuya2mqtt/p1/switch_1/set", "ON"), ("tuya2mqtt/p1/switch_1/set", "OFF")]


def test_zigbee_gets_one_json_object_with_mireds_and_xy(sent: list[tuple[str, object]]) -> None:
    light("Studio Strip", brightness=50, color_temp=4000, color="#FF0000")
    assert len(sent) == 1
    topic, payload = sent[0]
    assert topic == "zigbee2mqtt/0x01/set"
    assert isinstance(payload, dict)
    assert list(payload) == ["brightness", "color_temp", "color"]
    assert payload["brightness"] == 127
    assert payload["color_temp"] == 250
    assert payload["color"] == {"x": 0.6401, "y": 0.33}


@pytest.mark.parametrize(("kelvin", "mireds"), [(1000, 500), (10000, 153), (5000, 200)])
def test_zigbee_color_temp_is_mireds_held_to_the_range(
    sent: list[tuple[str, object]], kelvin: int, mireds: int
) -> None:
    light("Studio Strip", color_temp=kelvin)
    assert sent == [("zigbee2mqtt/0x01/set", {"color_temp": mireds})]


def test_zigbee_state_and_switch(sent: list[tuple[str, object]]) -> None:
    light("Studio Strip", state="OFF")
    light("Studio Neon", state="ON")
    assert sent == [
        ("zigbee2mqtt/0x01/set", {"state": "OFF"}),
        ("zigbee2mqtt/0x02/set", {"state": "ON"}),
    ]


def test_white_maps_to_the_white_point(sent: list[tuple[str, object]]) -> None:
    light("Studio Strip", color="#FFFFFF")
    light("Studio Strip", color="#000000")
    assert sent[0][1] == {"color": {"x": 0.3127, "y": 0.329}}
    assert sent[1][1] == {"color": {"x": 0.3127, "y": 0.329}}


def test_a_value_with_no_feature_is_skipped_at_debug(
    sent: list[tuple[str, object]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="runtime")
    assert light("Studio Plug", color_temp=3000, color="#00FF00", state="ON")
    assert sent == [("tuya2mqtt/p1/switch_1/set", "ON")]
    assert "no color_temp feature" in caplog.text
    assert "no color_xy feature" in caplog.text
    sent.clear()
    assert light("Studio Dimmer", color="#00FF00")
    assert sent == []


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"state": "on"},
        {"brightness": -1},
        {"brightness": 101},
        {"brightness": True},
        {"brightness": "50"},
        {"color_temp": 999},
        {"color_temp": 10001},
        {"color": "red"},
        {"color": "#FFF"},
        {"state": "OFF", "brightness": 1},
        {"state": "ON", "brightness": 0},
    ],
)
def test_a_bad_request_raises_before_any_message(
    sent: list[tuple[str, object]], values: dict[str, object]
) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        light("Studio Bulb", **values)
    group = devices.in_area("Studio")
    with pytest.raises(ValueError):  # noqa: PT011
        asyncio.run(group.light(**values))  # type: ignore[arg-type]
    assert sent == []


def test_off_with_brightness_zero_is_allowed(sent: list[tuple[str, object]]) -> None:
    light("Studio Bulb", state="OFF", brightness=0)
    assert sent == [("tuya2mqtt/b1/light_switch/set", "OFF")]


@pytest.mark.parametrize("name", ["Studio Pico", "Studio Fan"])
def test_a_ref_with_no_light_or_switch_expose_raises_with_the_key(
    sent: list[tuple[str, object]], name: str
) -> None:
    with pytest.raises(ValueError, match=f"lutron2mqtt/{name}"):
        light(name, state="ON")
    assert sent == []


def test_a_group_sets_a_mixed_room_and_skips_devices_with_no_expose(
    sent: list[tuple[str, object]], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="runtime")
    refused = asyncio.run(devices.in_area("Studio").light(brightness=50))
    assert refused == []
    assert sorted(sent, key=lambda m: m[0]) == [
        ("lutron2mqtt/7/brightness/set", 50),
        ("tuya2mqtt/b1/light_brightness/set", 500),
        ("tuya2mqtt/p1/switch_1/set", "ON"),
        ("zigbee2mqtt/0x01/set", {"brightness": 127}),
        ("zigbee2mqtt/0x02/set", {"state": "ON"}),
    ]
    assert "lutron2mqtt/Studio Pico has no light or switch expose" in caplog.text


def test_a_group_returns_the_members_that_were_refused(tmp_path: Path) -> None:
    triggers.current = triggers.Registry(("tuya2mqtt/#",), None)
    triggers.current.resolver.update("tuya2mqtt", TUYA.encode())

    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        return not topic.startswith("tuya2mqtt/p1/")

    triggers.current.publisher = publisher
    refused = asyncio.run(devices.select(bridge="tuya2mqtt").light(state="ON"))
    assert [d.key for d in refused] == ["tuya2mqtt/Studio Plug"]


def test_a_ref_returns_false_when_a_message_is_refused(sent: list[tuple[str, object]]) -> None:
    async def publisher(topic: str, payload: object, retain: bool) -> bool:
        return False

    triggers.current.publisher = publisher
    assert light("Studio Bulb", state="ON", color_temp=3000) is False


def test_a_bridge_that_has_not_sent_exposes_is_not_a_light() -> None:
    device = Device("tuya2mqtt", "x", "X")
    from automation_runner import light as module

    assert module.plan(device, module.check("ON", None, None, None)) is None
