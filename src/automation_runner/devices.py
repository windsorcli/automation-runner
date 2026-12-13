"""Address bridge devices by name instead of by topic ID."""

import functools
import logging
from collections.abc import Callable
from typing import Any

from automation_runner import mqtt, topics, triggers
from automation_runner.resolver import BRIDGES, Device, DeviceError
from automation_runner.triggers import Handler, RegistrationError, Subscription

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


def on(target: DeviceRef, key: str, suffix: str = "state") -> Callable[[Handler], Handler]:
    """Call the handler for messages on `<base>/<id>/<key>/<suffix>` of the device.

    The filter `<base>/+/<key>/<suffix>` must be inside a declared subscribe filter.
    When the ref does not resolve, the runtime logs an error and skips the message.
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
                device = target.resolve()
            except DeviceError as error:
                logger.error("skipped a message: %r does not resolve: %s", target, error)
                return None
            if event.topic.split("/")[:2] != [device.bridge, device.id]:
                return None
            return await handler(event)

        for topic_filter in filters:
            triggers.current.subscriptions.append(Subscription(topic_filter, run))
        triggers.current.device_refs.append(target)
        return handler

    return register


__all__ = ["Device", "DeviceError", "DeviceRef", "find", "on", "ref"]
