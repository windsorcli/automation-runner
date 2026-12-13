import json
import logging
import os
from pathlib import Path

import pytest

from automation_runner.resolver import (
    Device,
    DeviceError,
    Resolver,
    RoomsError,
    parse_rooms,
    slug,
)

SUBSCRIBE = ("tuya2mqtt/#", "lutron2mqtt/#")

TUYA = [
    {"id": "bf12ab", "name": "Kitchen Plug", "ip": "10.0.0.5"},
    {"id": "bf99cd", "name": "Desk Lamp"},
]
LUTRON = [
    {"id": "12", "type": "PICO", "name": "Loft Pico", "area": "Loft"},
    {"id": "13", "type": "DIMMER", "name": "Hall Dimmer", "area": "Main Hall"},
    {"id": "14", "type": "DIMMER", "name": "Desk Lamp", "area": "Office"},
]

ROOMS = """
floors:
  - floor_id: upstairs
    name: Upstairs
areas:
  - area_id: loft
    name: Loft
    floor_id: upstairs
  - area_id: kitchen
    name: Kitchen
labels:
  - label_id: night_light
    name: Night light
devices:
  - device: tuya2mqtt/Kitchen Plug
    name_by_user: Coffee Maker
    area_id: kitchen
    labels: [night_light]
  - device: lutron2mqtt/Hall Dimmer
    area_id: null
  - identifier: zigbee2mqtt/0x00158d
    name_by_user: Ignored
"""


def _resolver(rooms: Path | None = None) -> Resolver:
    resolver = Resolver(SUBSCRIBE, rooms)
    resolver.update("tuya2mqtt", json.dumps(TUYA).encode())
    resolver.update("lutron2mqtt", json.dumps(LUTRON).encode())
    return resolver


@pytest.fixture
def rooms(tmp_path: Path) -> Path:
    path = tmp_path / "rooms.yaml"
    path.write_text(ROOMS)
    return path


def test_joins_the_bridge_lists_and_the_rooms_file(rooms: Path) -> None:
    devices = {device.key: device for device in _resolver(rooms).devices()}
    assert devices["tuya2mqtt/Kitchen Plug"] == Device(
        "tuya2mqtt", "bf12ab", "Kitchen Plug", "Coffee Maker", "kitchen", None, ("night_light",)
    )
    assert devices["lutron2mqtt/Loft Pico"].area_id == "loft"
    assert devices["lutron2mqtt/Loft Pico"].floor_id == "upstairs"
    assert devices["lutron2mqtt/Desk Lamp"].area_id == "office"


def test_area_null_clears_the_bridge_area(rooms: Path) -> None:
    device = _resolver(rooms).resolve("lutron2mqtt/Hall Dimmer")
    assert device.area_id is None


def test_a_bridge_area_with_no_rooms_entry_is_slugged() -> None:
    assert _resolver().resolve("Hall Dimmer").area_id == "main_hall"
    assert slug("  Main   Hall! ") == "main_hall"


@pytest.mark.parametrize(
    "name", ["Coffee Maker", "coffee maker", "tuya2mqtt/kitchen plug", "Kitchen Plug"]
)
def test_matches_a_name_without_case(rooms: Path, name: str) -> None:
    assert _resolver(rooms).resolve(name).id == "bf12ab"


def test_a_device_key_with_spaces_matches(rooms: Path) -> None:
    assert _resolver(rooms).resolve("lutron2mqtt/Loft Pico").id == "12"


def test_more_than_one_match_names_the_devices(rooms: Path) -> None:
    with pytest.raises(DeviceError, match="more than one") as error:
        _resolver(rooms).resolve("Desk Lamp")
    assert "lutron2mqtt/Desk Lamp" in str(error.value)
    assert "tuya2mqtt/Desk Lamp" in str(error.value)


def test_an_area_picks_one_of_two_matches(rooms: Path) -> None:
    assert _resolver(rooms).resolve("Desk Lamp", area="office").bridge == "lutron2mqtt"
    assert _resolver(rooms).resolve("Loft Pico", area="Loft").id == "12"


def test_no_match_lists_the_known_devices(rooms: Path) -> None:
    with pytest.raises(DeviceError, match="matches no device") as error:
        _resolver(rooms).resolve("Porch Light")
    assert "lutron2mqtt/Loft Pico" in str(error.value)


def test_no_match_names_the_bridges_with_no_list_yet() -> None:
    resolver = Resolver(SUBSCRIBE, None)
    resolver.update("tuya2mqtt", json.dumps(TUYA).encode())
    assert not resolver.complete
    with pytest.raises(DeviceError, match="no device list yet from lutron2mqtt"):
        resolver.resolve("Loft Pico")


def test_find_filters_by_area_floor_label_and_bridge(rooms: Path) -> None:
    resolver = _resolver(rooms)
    assert [d.key for d in resolver.find(area="Kitchen")] == ["tuya2mqtt/Kitchen Plug"]
    assert [d.key for d in resolver.find(floor="Upstairs")] == ["lutron2mqtt/Loft Pico"]
    assert [d.key for d in resolver.find(label="night light")] == ["tuya2mqtt/Kitchen Plug"]
    assert len(resolver.find(bridge="lutron2mqtt")) == 3
    assert resolver.find(area="office", bridge="tuya2mqtt") == []


def test_reads_the_rooms_file_again_when_it_changes(rooms: Path) -> None:
    resolver = _resolver(rooms)
    assert resolver.resolve("Coffee Maker").id == "bf12ab"
    replacement = rooms.with_name("next.yaml")
    replacement.write_text(ROOMS.replace("Coffee Maker", "Espresso"))
    os.replace(replacement, rooms)
    assert resolver.resolve("Espresso").id == "bf12ab"
    with pytest.raises(DeviceError):
        resolver.resolve("Coffee Maker")


def test_keeps_the_last_rooms_when_the_file_is_not_valid(
    rooms: Path, caplog: pytest.LogCaptureFixture
) -> None:
    resolver = _resolver(rooms)
    assert resolver.resolve("Coffee Maker").id == "bf12ab"
    rooms.write_text("areas: [1, 2]\n# a longer file\n")
    with caplog.at_level(logging.ERROR, logger="runtime"):
        assert resolver.resolve("Coffee Maker").id == "bf12ab"
    assert "is not used" in caplog.text


def test_a_missing_rooms_file_gives_no_rooms(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path / "missing.yaml")
    assert resolver.resolve("Kitchen Plug").name_by_user is None


def test_keeps_the_last_list_when_a_bridge_sends_bad_json() -> None:
    resolver = _resolver()
    resolver.update("lutron2mqtt", b"{not json")
    assert resolver.resolve("Loft Pico").id == "12"


def test_skips_list_items_with_no_id_or_name() -> None:
    resolver = Resolver(SUBSCRIBE, None)
    resolver.update("tuya2mqtt", json.dumps([{"name": "x"}, {"id": "a"}, "y"]).encode())
    assert resolver.devices() == []


def test_warns_one_time_for_each_unreadable_bridge(caplog: pytest.LogCaptureFixture) -> None:
    resolver = Resolver(("tuya2mqtt/#",), None)
    assert resolver.readable == ("tuya2mqtt",)
    assert resolver.bridge_of("lutron2mqtt/bridge/devices") is None
    with caplog.at_level(logging.WARNING, logger="runtime"):
        resolver.devices()
        resolver.devices()
    assert caplog.text.count("add lutron2mqtt/bridge/devices to connections.mqtt.subscribe") == 1
    assert "tuya2mqtt" not in caplog.text


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- a\n", "must be a mapping"),
        ("areas: x\n", "areas must be a list"),
        ("areas:\n  - area_id: Big Room\n", "must match"),
        ("floors:\n  - name: Up\n", "floor_id must be a string"),
        ("devices:\n  - name_by_user: x\n", "one of device or identifier"),
        ("devices:\n  - device: a/b\n    identifier: c\n", "one of device or identifier"),
        ("devices:\n  - device: a/b\n  - device: A/B\n", "more than one time"),
        (
            "devices:\n  - device: a/b\n    name_by_user: X\n"
            "  - device: a/c\n    name_by_user: x\n",
            "two devices have the name_by_user",
        ),
        ("devices:\n  - device: a/b\n    labels: [Bad Label]\n", "must match"),
        ("a: [\n", "not valid YAML"),
    ],
)
def test_refuses_a_bad_rooms_file(text: str, message: str) -> None:
    with pytest.raises(RoomsError, match=message):
        parse_rooms(text)


def test_an_empty_rooms_file_has_no_items() -> None:
    rooms = parse_rooms("")
    assert (rooms.floors, rooms.areas, rooms.labels, rooms.devices) == ({}, {}, {}, {})
