"""Find bridge devices by name, from `<base>/bridge/devices` and the rooms file."""

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from automation_runner import topics

BRIDGES = ("tuya2mqtt", "lutron2mqtt", "zigbee2mqtt")
ZIGBEE = "zigbee2mqtt"
ROOMS_FILE = Path("/etc/automation/rooms/rooms.yaml")
_ID = re.compile(r"[a-z0-9_]+")
_MAX_LISTED = 20

logger = logging.getLogger("runtime")


class DeviceError(LookupError):
    """A name matches no device, or more than one."""


class RoomsError(ValueError):
    """The rooms file is not valid."""


@dataclass(frozen=True)
class Device:
    """A bridge device, with the names and the place that the rooms file gives it."""

    bridge: str
    id: str
    name: str
    name_by_user: str | None = None
    area_id: str | None = None
    floor_id: str | None = None
    labels: tuple[str, ...] = ()
    exposes: tuple[Any, ...] = field(default=(), compare=False)

    @property
    def key(self) -> str:
        """The device key, `<bridge>/<name>`."""
        return f"{self.bridge}/{self.name}"

    @property
    def keys(self) -> tuple[str, ...]:
        """Each device key that matches the device; a Zigbee device also has `<bridge>/<id>`."""
        return (self.key, f"{self.bridge}/{self.id}") if self.bridge == ZIGBEE else (self.key,)


@dataclass(frozen=True)
class _BridgeDevice:
    id: str
    name: str
    area: str | None
    exposes: tuple[Any, ...] = ()


@dataclass(frozen=True)
class _Entry:
    name_by_user: str | None
    has_area: bool
    area_id: str | None
    labels: tuple[str, ...]


@dataclass(frozen=True)
class Rooms:
    """The parts of the rooms file that the resolver uses."""

    floors: Mapping[str, str | None]
    areas: Mapping[str, tuple[str | None, str | None]]
    labels: Mapping[str, str | None]
    devices: Mapping[str, _Entry]

    @classmethod
    def empty(cls) -> "Rooms":
        """Return rooms with no items."""
        return cls({}, {}, {}, {})


def slug(text: str) -> str:
    """Turn an area name from a bridge into an area ID."""
    return re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")


def _items(document: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    items = document.get(key) or []
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise RoomsError(f"{key} must be a list of mappings")
    return items


def _text(item: Mapping[str, Any], key: str, where: str, *, required: bool = False) -> str | None:
    value = item.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value:
        raise RoomsError(f"{where}: {key} must be a string")
    return value


def _id(item: Mapping[str, Any], key: str, where: str, *, required: bool = False) -> str | None:
    value = _text(item, key, where, required=required)
    if value is not None and not _ID.fullmatch(value):
        raise RoomsError(f"{where}: {key} {value!r} must match ^[a-z0-9_]+$")
    return value


def _labels(item: Mapping[str, Any], where: str) -> tuple[str, ...]:
    values = item.get("labels") or []
    if not isinstance(values, list):
        raise RoomsError(f"{where}: labels must be a list")
    return tuple(_id({"label": value}, "label", where, required=True) or "" for value in values)


def parse_rooms(text: str) -> Rooms:
    """Read the floors, areas, labels, and device entries of a rooms file."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise RoomsError(f"not valid YAML: {error}") from error
    if document is None:
        return Rooms.empty()
    if not isinstance(document, dict):
        raise RoomsError("the file must be a mapping")
    floors = {
        _id(item, "floor_id", "floor", required=True) or "": _text(item, "name", "floor")
        for item in _items(document, "floors")
    }
    areas: dict[str, tuple[str | None, str | None]] = {}
    for item in _items(document, "areas"):
        area_id = _id(item, "area_id", "area", required=True) or ""
        areas[area_id] = (_text(item, "name", area_id), _id(item, "floor_id", area_id))
    labels = {
        _id(item, "label_id", "label", required=True) or "": _text(item, "name", "label")
        for item in _items(document, "labels")
    }
    devices: dict[str, _Entry] = {}
    names: set[str] = set()
    for item in _items(document, "devices"):
        if ("device" in item) == ("identifier" in item):
            raise RoomsError("each device entry needs one of device or identifier")
        if "identifier" in item:
            continue
        key = _text(item, "device", "device", required=True) or ""
        if key.casefold() in devices:
            raise RoomsError(f"device {key!r} is in the file more than one time")
        name = _text(item, "name_by_user", key)
        if name is not None:
            if name.casefold() in names:
                raise RoomsError(f"two devices have the name_by_user {name!r}")
            names.add(name.casefold())
        devices[key.casefold()] = _Entry(
            name, "area_id" in item, _id(item, "area_id", key), _labels(item, key)
        )
    return Rooms(floors, areas, labels, devices)


def _parse_zigbee(items: list[Any]) -> list[_BridgeDevice]:
    found = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") == "Coordinator" or item.get("disabled"):
            continue
        ieee, name = item.get("ieee_address"), item.get("friendly_name")
        if not ieee or not name:
            continue
        definition = item.get("definition")
        exposes = definition.get("exposes") if isinstance(definition, dict) else None
        found.append(
            _BridgeDevice(
                str(ieee), str(name), None, tuple(exposes) if isinstance(exposes, list) else ()
            )
        )
    return found


def parse_bridge_devices(raw: bytes, base: str = "") -> list[_BridgeDevice]:
    """Read the JSON list of `<base>/bridge/devices`."""
    items = json.loads(raw)
    if not isinstance(items, list):
        raise ValueError("the device list is not a JSON list")
    if base == ZIGBEE:
        return _parse_zigbee(items)
    found = []
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None or not item.get("name"):
            continue
        area = item.get("area")
        exposes = item.get("exposes")
        found.append(
            _BridgeDevice(
                str(item["id"]),
                str(item["name"]),
                str(area) if area else None,
                tuple(exposes) if isinstance(exposes, list) else (),
            )
        )
    return found


def _same(text: str | None, value: str) -> bool:
    return text is not None and text.casefold() == value.casefold()


def _listed(devices: Iterable[Device]) -> str:
    keys = sorted(device.key for device in devices)
    more = f" and {len(keys) - _MAX_LISTED} more" if len(keys) > _MAX_LISTED else ""
    return ", ".join(keys[:_MAX_LISTED]) + more if keys else "none"


class Resolver:
    """Join the bridge device lists to the rooms file, and match names."""

    def __init__(
        self, subscribe: tuple[str, ...] | None = None, rooms_file: Path | None = ROOMS_FILE
    ) -> None:
        """Take the declared subscribe filters, and the rooms file or None."""
        self.readable = tuple(
            base
            for base in BRIDGES
            if any(topics.covers(f, self.topic(base)) for f in subscribe or ())
        )
        self.rooms_file = rooms_file
        self.rooms = Rooms.empty()
        self.lists: dict[str, list[_BridgeDevice]] = {}
        self._stamp: tuple[int, int, int] | None = None
        self._warned = False
        self._double_keys: set[tuple[str, str]] = set()

    @staticmethod
    def topic(base: str) -> str:
        """Return the device list topic of a bridge."""
        return f"{base}/bridge/devices"

    def bridge_of(self, topic: str) -> str | None:
        """Return the bridge whose device list arrives on `topic`, if any."""
        return next((base for base in self.readable if topic == self.topic(base)), None)

    @property
    def complete(self) -> bool:
        """Tell whether each readable bridge has sent its device list."""
        return all(base in self.lists for base in self.readable)

    def update(self, base: str, raw: bytes) -> None:
        """Take a new device list of a bridge; keep the old list when it is not valid."""
        try:
            self.lists[base] = parse_bridge_devices(raw, base)
        except (ValueError, RecursionError):
            logger.warning("the device list of %s is not valid JSON; keeping the last list", base)

    def warn_unreadable(self) -> None:
        """Log one time each bridge whose device list the routine cannot read."""
        if self._warned:
            return
        self._warned = True
        for base in BRIDGES:
            if base not in self.readable:
                logger.warning(
                    "skipping devices of %s: add %s to connections.mqtt.subscribe",
                    base,
                    self.topic(base),
                )

    def _load_rooms(self) -> None:
        # A ConfigMap update swaps a symlink, so the stat of the target changes.
        if self.rooms_file is None:
            return
        try:
            info = os.stat(self.rooms_file)
        except FileNotFoundError:
            if self._stamp is not None:
                logger.info("the rooms file %s is gone", self.rooms_file)
            self._stamp, self.rooms = None, Rooms.empty()
            return
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            self.rooms = parse_rooms(self.rooms_file.read_text(encoding="utf-8"))
        except (OSError, RoomsError) as error:
            logger.error("the rooms file %s is not used: %s", self.rooms_file, error)
            return
        logger.info("read the rooms file %s", self.rooms_file)

    def _entry(self, base: str, item: _BridgeDevice) -> _Entry | None:
        by_name = self.rooms.devices.get(f"{base}/{item.name}".casefold())
        if base != ZIGBEE:
            return by_name
        by_id = self.rooms.devices.get(f"{base}/{item.id}".casefold())
        if by_id is not None and by_name is not None and (base, item.id) not in self._double_keys:
            self._double_keys.add((base, item.id))
            logger.warning(
                "the rooms file has entries for %s/%s and %s/%s; using the entry with the IEEE key",
                base,
                item.id,
                base,
                item.name,
            )
        return by_id if by_id is not None else by_name

    def _join(self, base: str, item: _BridgeDevice) -> Device:
        entry = self._entry(base, item)
        area_id = slug(item.area) if item.area else None
        if area_id is not None:
            area_id = next(
                (
                    key
                    for key, (name, _) in self.rooms.areas.items()
                    if _same(name, item.area or "")
                ),
                area_id,
            )
        if entry is not None and entry.has_area:
            area_id = entry.area_id
        floor_id = self.rooms.areas.get(area_id or "", (None, None))[1]
        return Device(
            base,
            item.id,
            item.name,
            entry.name_by_user if entry else None,
            area_id,
            floor_id,
            entry.labels if entry else (),
            item.exposes,
        )

    def devices(self) -> list[Device]:
        """Return each known device, with the rooms file applied."""
        self.warn_unreadable()
        self._load_rooms()
        return [self._join(base, item) for base in self.lists for item in self.lists[base]]

    def _area_matches(self, device: Device, area: str) -> bool:
        name = self.rooms.areas.get(device.area_id or "", (None, None))[0]
        return _same(device.area_id, area) or _same(name, area)

    def resolve(self, name: str, area: str | None = None) -> Device:
        """Return the one device that `name` matches, or raise `DeviceError`."""
        known = self.devices()
        found = [
            device
            for device in known
            if _same(device.name_by_user, name)
            or any(_same(key, name) for key in device.keys)
            or _same(device.name, name)
        ]
        if area is not None:
            found = [device for device in found if self._area_matches(device, area)]
        where = f" in area {area!r}" if area is not None else ""
        if len(found) == 1:
            return found[0]
        if found:
            raise DeviceError(f"{name!r}{where} matches more than one device: {_listed(found)}")
        missing = [base for base in self.readable if base not in self.lists]
        waiting = f"; no device list yet from {', '.join(missing)}" if missing else ""
        raise DeviceError(f"{name!r}{where} matches no device. Known: {_listed(known)}{waiting}")

    def unknown_names(
        self, area: str | None = None, floor: str | None = None, label: str | None = None
    ) -> list[str]:
        """Return a description of each area, floor, or label that the rooms file lacks."""
        self._load_rooms()
        missing = []
        if area is not None and not any(
            _same(key, area) or _same(name, area) for key, (name, _) in self.rooms.areas.items()
        ):
            missing.append(f"area {area!r}")
        if floor is not None and not any(
            _same(key, floor) or _same(name, floor) for key, name in self.rooms.floors.items()
        ):
            missing.append(f"floor {floor!r}")
        if label is not None and not any(
            _same(key, label) or _same(name, label) for key, name in self.rooms.labels.items()
        ):
            missing.append(f"label {label!r}")
        return missing

    def find(
        self,
        area: str | None = None,
        floor: str | None = None,
        label: str | None = None,
        bridge: str | None = None,
    ) -> list[Device]:
        """Return each device that matches every filter that is given."""
        found = []
        for device in self.devices():
            if area is not None and not self._area_matches(device, area):
                continue
            if floor is not None and not (
                _same(device.floor_id, floor)
                or _same(self.rooms.floors.get(device.floor_id or ""), floor)
            ):
                continue
            if label is not None and not any(
                _same(item, label) or _same(self.rooms.labels.get(item), label)
                for item in device.labels
            ):
                continue
            if bridge is not None and device.bridge != bridge:
                continue
            found.append(device)
        return found
