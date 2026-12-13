"""Address bridge devices by name instead of by topic ID."""

import functools
import logging
from collections.abc import Callable
from typing import Any

from automation_runner import mqtt, topics, triggers
from automation_runner.connection import PublishError
from automation_runner.resolver import BRIDGES, Device, DeviceError
from automation_runner.triggers import Handler, RegistrationError, Subscription

MAX_MEMBERS = 50

logger = logging.getLogger("runtime")


def _level(value: str, what: str) -> str:
    if not value or any(c in value for c in "/+#\0"):
        raise ValueError(f"{what} must be one topic level: {value!r}")
    return value


class DeviceRef:
    """A device name that resolves at each use, so a new pairing needs no restart."""

    def __init__(self, name: str, area: str | None = None) -> None:
        """Take a name_by_user, a device key, or a bridge name, and an optional area."""
        if not name:
            raise ValueError("a device ref needs a name")
        self.name = name
        self.area = area

    def __repr__(self) -> str:
        """Show the name and the area."""
        area = f", area={self.area!r}" if self.area is not None else ""
        return f"DeviceRef({self.name!r}{area})"

    @property
    def bridge(self) -> str | None:
        """Return the bridge that a device key names, or None for other names."""
        base = self.name.split("/", 1)[0]
        return base if "/" in self.name and base in BRIDGES else None

    def resolve(self) -> Device:
        """Return the device, or raise `DeviceError` for no match or more than one."""
        return triggers.current.resolver.resolve(self.name, self.area)

    def topic(self, key: str, suffix: str = "set") -> str:
        """Return `<base>/<id>/<key>/<suffix>` for the device."""
        device = self.resolve()
        return f"{device.bridge}/{device.id}/{_level(key, 'key')}/{_level(suffix, 'suffix')}"

    async def publish(self, key: str, payload: Any) -> bool:
        """Send `payload` to the `set` topic of `key` with `mqtt.publish`."""
        return await mqtt.publish(self.topic(key), payload)


def ref(name: str, area: str | None = None) -> DeviceRef:
    """Return a ref to a device; the name resolves at each use, not now."""
    return DeviceRef(name, area)


def find(
    area: str | None = None,
    floor: str | None = None,
    label: str | None = None,
    bridge: str | None = None,
) -> list[Device]:
    """Return each device that matches every filter that is given.

    An area, floor, or label matches its ID or its name, without case.
    """
    return triggers.current.resolver.find(area, floor, label, bridge)


class GroupError(RegistrationError, ValueError):
    """A group names an area, floor, label, or bridge that does not exist, or no filter."""


class DeviceGroup:
    """The devices of an area, floor, or label; it resolves at each use."""

    def __init__(
        self,
        area: str | None = None,
        floor: str | None = None,
        label: str | None = None,
        bridge: str | None = None,
    ) -> None:
        """Take the filters; each given name must be in the rooms file."""
        if area is None and floor is None and label is None and bridge is None:
            raise GroupError("a device group needs an area, floor, label, or bridge")
        if bridge is not None and bridge not in BRIDGES:
            raise GroupError(f"unknown bridge {bridge!r}; use one of {', '.join(BRIDGES)}")
        self.area = area
        self.floor = floor
        self.label = label
        self.bridge = bridge
        self._check_names()

    def __repr__(self) -> str:
        """Show the filters that are given."""
        given = {
            "area": self.area,
            "floor": self.floor,
            "label": self.label,
            "bridge": self.bridge,
        }
        return "DeviceGroup(" + ", ".join(f"{k}={v!r}" for k, v in given.items() if v) + ")"

    def _check_names(self) -> None:
        missing = triggers.current.resolver.unknown_names(self.area, self.floor, self.label)
        if missing:
            raise GroupError(f"the rooms file has no {', '.join(missing)}")

    def devices(self) -> list[Device]:
        """Return the members, in the order of the resolver."""
        self._check_names()
        return triggers.current.resolver.find(self.area, self.floor, self.label, self.bridge)

    resolve = devices

    def member(self, topic: str) -> Device | None:
        """Return the member that `topic` addresses, or None."""
        parts = topic.split("/")
        return next(
            (d for d in self.devices() if parts[:2] == [d.bridge, d.id]),
            None,
        )

    async def publish(self, key: str, payload: Any) -> list[Device]:
        """Send `payload` to the `set` topic of `key` of each member.

        Returns the members whose message a publish rule refused or dropped. A group
        of more than 50 members raises `ValueError` before it sends. Raises
        `PublishError` after the last member when the broker did not take a message.
        """
        _level(key, "key")
        members = self.devices()
        if len(members) > MAX_MEMBERS:
            raise ValueError(
                f"{self!r} has {len(members)} members; the limit is {MAX_MEMBERS}. Split the group."
            )
        if not members:
            logger.warning("%r has no members; nothing sent to %s", self, key)
            return []
        refused: list[Device] = []
        failed: list[Device] = []
        for device in members:
            try:
                if not await mqtt.publish(f"{device.bridge}/{device.id}/{key}/set", payload):
                    refused.append(device)
            except PublishError:
                failed.append(device)
        if failed:
            raise PublishError(
                "the runtime could not deliver the message to: "
                + ", ".join(device.key for device in failed)
            )
        return refused


def in_area(name: str) -> DeviceGroup:
    """Return a group of the devices in the area."""
    return DeviceGroup(area=name)


def on_floor(name: str) -> DeviceGroup:
    """Return a group of the devices in the areas of the floor."""
    return DeviceGroup(floor=name)


def with_label(name: str) -> DeviceGroup:
    """Return a group of the devices with the label."""
    return DeviceGroup(label=name)


def select(
    *,
    area: str | None = None,
    floor: str | None = None,
    label: str | None = None,
    bridge: str | None = None,
) -> DeviceGroup:
    """Return a group of the devices that match each given argument."""
    return DeviceGroup(area, floor, label, bridge)


def on(
    target: DeviceRef | DeviceGroup, key: str, suffix: str = "state"
) -> Callable[[Handler], Handler]:
    """Call the handler for messages on `<base>/<id>/<key>/<suffix>` of the device or group.

    The filter `<base>/+/<key>/<suffix>` must be inside a declared subscribe filter.
    When the ref does not resolve, the runtime logs an error and skips the message.
    For a group, the handler runs when the device of the topic is a member.
    """
    declared = triggers.current.declared
    if declared is None:
        raise RegistrationError("the routine has no MQTT connection")
    try:
        _level(key, "key")
        _level(suffix, "suffix")
    except ValueError as error:
        raise RegistrationError(str(error)) from error
    bases = (target.bridge,) if target.bridge else BRIDGES
    filters = [
        f"{base}/+/{key}/{suffix}"
        for base in bases
        if any(topics.covers(granted, f"{base}/+/{key}/{suffix}") for granted in declared)
    ]
    if not filters:
        wanted = " or ".join(f"{base}/+/{key}/{suffix}" for base in bases)
        raise RegistrationError(f"filter {wanted} is not in connections.mqtt.subscribe")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)

        @functools.wraps(handler)
        async def run(event: mqtt.Message) -> object:
            try:
                if isinstance(target, DeviceGroup):
                    matched = target.member(event.topic) is not None
                else:
                    device = target.resolve()
                    matched = event.topic.split("/")[:2] == [device.bridge, device.id]
            except (DeviceError, ValueError) as error:
                logger.error("skipped a message: %r does not resolve: %s", target, error)
                return None
            return await handler(event) if matched else None

        for topic_filter in filters:
            triggers.current.subscriptions.append(Subscription(topic_filter, run))
        triggers.current.device_refs.append(target)
        return handler

    return register


__all__ = [
    "Device",
    "DeviceError",
    "DeviceGroup",
    "DeviceRef",
    "GroupError",
    "find",
    "in_area",
    "on",
    "on_floor",
    "ref",
    "select",
    "with_label",
]
