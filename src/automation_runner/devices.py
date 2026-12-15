"""Address bridge devices by name instead of by topic ID."""

import functools
import json
import logging
from collections.abc import Callable
from typing import Any

from automation_runner import light, mqtt, topics, triggers
from automation_runner.connection import PublishError
from automation_runner.resolver import BRIDGES, ZIGBEE, Device, DeviceError
from automation_runner.triggers import Handler, RegistrationError, Subscription

MAX_MEMBERS = 50

logger = logging.getLogger("runtime")


def _level(value: str, what: str) -> str:
    if not value or any(c in value for c in "/+#\0"):
        raise ValueError(f"{what} must be one topic level: {value!r}")
    return value


def _send(device: Device, key: str, payload: Any) -> tuple[str, Any]:
    """Return the topic and the payload that set `key` of the device."""
    if device.bridge == ZIGBEE:
        return f"{ZIGBEE}/{device.id}/set", {key: payload}
    return f"{device.bridge}/{device.id}/{key}/set", payload


def _messages(device: Device, steps: list[tuple[str, Any]]) -> list[tuple[str, Any]]:
    """Return the messages for `(property, value)` steps: one JSON object for Zigbee2MQTT."""
    if device.bridge == ZIGBEE:
        return [(f"{ZIGBEE}/{device.id}/set", dict(steps))] if steps else []
    return [(f"{device.bridge}/{device.id}/{key}/set", value) for key, value in steps]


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
        """Return `<base>/<id>/<key>/<suffix>`; a Zigbee device has `<base>/<id>/<suffix>`."""
        device = self.resolve()
        _level(key, "key")
        _level(suffix, "suffix")
        if device.bridge == ZIGBEE:
            return f"{ZIGBEE}/{device.id}/{suffix}"
        return f"{device.bridge}/{device.id}/{key}/{suffix}"

    async def publish(self, key: str, payload: Any) -> bool:
        """Send `payload` to the `set` topic of `key` with `mqtt.publish`.

        A Zigbee device gets the JSON object `{key: payload}` on `<base>/<id>/set`.
        """
        _level(key, "key")
        return await mqtt.publish(*_send(self.resolve(), key, payload))

    async def light(
        self,
        *,
        state: str | None = None,
        brightness: float | None = None,
        color_temp: float | None = None,
        color: str | None = None,
    ) -> bool:
        """Set the light or switch of the device from its `exposes`; see `DeviceGroup.light`.

        Raises `ValueError` for a bad request, or for a device with no light or switch
        expose. Returns False when a publish rule refused or dropped a message.
        """
        request = light.check(state, brightness, color_temp, color)
        device = self.resolve()
        steps = light.plan(device, request)
        if steps is None:
            raise ValueError(f"{device.key} has no light or switch expose")
        sent = [await mqtt.publish(*message) for message in _messages(device, steps)]
        return all(sent)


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
            (
                d
                for d in self.devices()
                if (
                    topic == f"{ZIGBEE}/{d.name}"
                    if d.bridge == ZIGBEE
                    else parts[:2] == [d.bridge, d.id]
                )
            ),
            None,
        )

    async def publish(self, key: str, payload: Any) -> list[Device]:
        """Send `payload` to the `set` topic of `key` of each member.

        Returns the members whose message a publish rule refused or dropped. A group
        of more than 50 members raises `ValueError` before it sends. Raises
        `PublishError` after the last member when the broker did not take a message.
        """
        _level(key, "key")
        return await self._send_each(key, lambda device: [_send(device, key, payload)])

    async def light(
        self,
        *,
        state: str | None = None,
        brightness: float | None = None,
        color_temp: float | None = None,
        color: str | None = None,
    ) -> list[Device]:
        """Set the light or switch of each member from its `exposes`.

        `state` is `ON` or `OFF`. `brightness` is a percent: 0 turns the light off, and
        1 to 100 turns it on at that level, so a brightness of 1 or more sends no state.
        `color_temp` is Kelvin, 1000 to 10000. `color` is `#RRGGBB`. A bad value raises
        `ValueError` before any message. A value that a device has no feature for is
        skipped, and so is a member with no light or switch expose.

        Zigbee2MQTT gets one JSON object; the other bridges get one message for each
        property, in the order state, brightness, color_temp. Returns the members whose
        message a publish rule refused or dropped, as `publish` does.
        """
        request = light.check(state, brightness, color_temp, color)

        def messages(device: Device) -> list[tuple[str, Any]]:
            steps = light.plan(device, request)
            if steps is None:
                logger.debug("%s has no light or switch expose; skipped", device.key)
                return []
            return _messages(device, steps)

        return await self._send_each("light", messages)

    async def _send_each(
        self, what: str, messages: Callable[[Device], list[tuple[str, Any]]]
    ) -> list[Device]:
        members = self.devices()
        if len(members) > MAX_MEMBERS:
            raise ValueError(
                f"{self!r} has {len(members)} members; the limit is {MAX_MEMBERS}. Split the group."
            )
        if not members:
            logger.warning("%r has no members; nothing sent to %s", self, what)
            return []
        refused: list[Device] = []
        failed: list[Device] = []
        for device in members:
            try:
                results = [await mqtt.publish(*message) for message in messages(device)]
                if not all(results):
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


def _zigbee_filter(declared: tuple[str, ...]) -> str | None:
    for wanted in (f"{ZIGBEE}/#", f"{ZIGBEE}/+"):
        if any(topics.covers(granted, wanted) for granted in declared):
            return wanted
    return None


def _same_value(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def on(
    target: DeviceRef | DeviceGroup, key: str, suffix: str = "state"
) -> Callable[[Handler], Handler]:
    """Call the handler for messages on `<base>/<id>/<key>/<suffix>` of the device or group.

    The filter `<base>/+/<key>/<suffix>` must be inside a declared subscribe filter.
    When the ref does not resolve, the runtime logs an error and skips the message.
    For a group, the handler runs when the device of the topic is a member.

    A Zigbee device has one state topic, `zigbee2mqtt/<friendly_name>`, with a JSON object.
    The handler gets the value of `key` as `payload` and the whole message as `raw`. It runs when
    the value differs from the last one seen for the device, or on each message for `action`.
    """
    declared = triggers.current.declared
    if declared is None:
        raise RegistrationError("the routine has no MQTT connection")
    try:
        _level(key, "key")
        _level(suffix, "suffix")
    except ValueError as error:
        raise RegistrationError(str(error)) from error
    bases: tuple[str, ...] = (target.bridge,) if target.bridge else BRIDGES
    if ZIGBEE in bases and suffix != "state":
        if target.bridge == ZIGBEE:
            raise RegistrationError("a Zigbee2MQTT device has only the suffix 'state'")
        bases = tuple(base for base in bases if base != ZIGBEE)
    filters = [
        f"{base}/+/{key}/{suffix}"
        for base in bases
        if base != ZIGBEE
        and any(topics.covers(granted, f"{base}/+/{key}/{suffix}") for granted in declared)
    ]
    zigbee = _zigbee_filter(declared) if ZIGBEE in bases else None
    if zigbee == f"{ZIGBEE}/+":
        logger.warning(
            "the filter %s does not match a Zigbee2MQTT name with a '/'; declare %s/#",
            zigbee,
            ZIGBEE,
        )
    if not filters and zigbee is None:
        wanted = " or ".join(
            f"{ZIGBEE}/#" if base == ZIGBEE else f"{base}/+/{key}/{suffix}" for base in bases
        )
        raise RegistrationError(f"filter {wanted} is not in connections.mqtt.subscribe")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)
        last: dict[str, Any] = {}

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

        @functools.wraps(handler)
        async def run_zigbee(event: mqtt.Message) -> object:
            if event.topic.startswith(f"{ZIGBEE}/bridge/"):
                return None
            try:
                if isinstance(target, DeviceGroup):
                    device = target.member(event.topic)
                else:
                    device = target.resolve()
            except (DeviceError, ValueError) as error:
                logger.error("skipped a message: %r does not resolve: %s", target, error)
                return None
            if (
                device is None
                or device.bridge != ZIGBEE
                or event.topic != f"{ZIGBEE}/{device.name}"
            ):
                return None
            message = event.payload
            if not isinstance(message, dict) or key not in message:
                return None
            value = message[key]
            if key == "action":
                if value in ("", None):
                    return None
            else:
                if device.id in last and _same_value(last[device.id], value):
                    return None
                last[device.id] = value
            return await handler(mqtt.Message(event.topic, value, event.raw, event.retained))

        for topic_filter in filters:
            triggers.current.subscriptions.append(Subscription(topic_filter, run))
        if zigbee is not None:
            triggers.current.subscriptions.append(Subscription(zigbee, run_zigbee))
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
