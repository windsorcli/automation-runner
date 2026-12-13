"""Controls of a routine: numbers, choices, and switches that live on the broker."""

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from automation_runner import triggers
from automation_runner.connection import PublishError
from automation_runner.state import Store
from automation_runner.triggers import Handler, RegistrationError

MAX_CONTROLS = 16
MAX_OPTIONS = 64
MAX_TEXT = 64
RESERVED = "enabled"
_NAME = re.compile(r"[a-z0-9_]{1,32}")
_STORE_PREFIX = "control."
_PUBLISHED = "control.-published"
_DISCOVERY_PREFIX = "homeassistant"
_AVAILABILITY = "{{ 'offline' if value_json.state == 'offline' else 'online' }}"

Sender = Callable[[str, bytes, bool], Awaitable[bool]]
Caller = Callable[..., Awaitable[None]]

logger = logging.getLogger("runtime")


@dataclass(frozen=True)
class ControlChange:
    """The event of an `on_change` handler."""

    name: str
    old: Any
    new: Any


class Control:
    """One setting of a routine; `value` is the current value."""

    def __init__(self, kind: str, name: str, default: Any) -> None:
        """Take the kind (`number`, `select`, or `switch`) and a default that is valid."""
        self.kind = kind
        self.name = name
        self.default = default
        self.handlers: list[Handler] = []
        self.minimum = Decimal(0)
        self.maximum = Decimal(0)
        self.step = Decimal(1)
        self.unit: str | None = None
        self.options: tuple[str, ...] = ()
        self._integral = False
        self._value = default

    @property
    def value(self) -> Any:
        """The current value; the default until the runtime loads the state."""
        return self._value

    def check(self, value: Any) -> Any:
        """Return `value` in its stored type, or raise `ValueError` when it is not valid."""
        if self.kind == "switch":
            if not isinstance(value, bool):
                raise ValueError("a switch is true or false")
            return value
        if self.kind == "select":
            if not isinstance(value, str) or value not in self.options:
                raise ValueError("not one of the options")
            return value
        if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
            raise ValueError("a number is expected")
        number = Decimal(str(value))
        if not number.is_finite() or not self.minimum <= number <= self.maximum:
            raise ValueError("outside the range")
        if (number - self.minimum) % self.step != 0:
            raise ValueError("not a whole number of steps")
        if self._integral and number == number.to_integral_value():
            return int(number)
        return float(number)

    def parse(self, payload: bytes) -> Any:
        """Read a command payload; raises `ValueError` when it is not a valid value."""
        if len(payload) > MAX_TEXT:
            raise ValueError("the payload is too long")
        text = payload.decode("utf-8")
        if self.kind == "switch":
            if text not in ("ON", "OFF"):
                raise ValueError("a switch is ON or OFF")
            return text == "ON"
        if self.kind == "select":
            return self.check(text)
        try:
            return self.check(Decimal(text))
        except InvalidOperation as error:
            raise ValueError("not a number") from error

    def render(self, value: Any) -> str:
        """Return the text of a value on the control topic."""
        if self.kind == "switch":
            return "ON" if value else "OFF"
        if self.kind == "select":
            return str(value)
        return format(Decimal(str(value)), "f")


def _declare(control: Control) -> Control:
    registry = triggers.current
    if registry.imported:
        raise RuntimeError("controls are declared when the routine file is imported")
    if not _NAME.fullmatch(control.name):
        raise RegistrationError("a control name matches [a-z0-9_] and has 1 to 32 characters")
    if control.name == RESERVED:
        raise RegistrationError(f"the control name {RESERVED!r} is reserved")
    if any(other.name == control.name for other in registry.controls):
        raise RegistrationError(f"the control {control.name!r} is declared twice")
    if len(registry.controls) >= MAX_CONTROLS:
        raise RegistrationError(f"a routine has at most {MAX_CONTROLS} controls")
    try:
        control.default = control.check(control.default)
    except ValueError as error:
        raise RegistrationError(f"the default of {control.name!r} is not valid: {error}") from error
    control._value = control.default
    registry.controls.append(control)
    return control


def _decimal(name: str, field: str, value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RegistrationError(f"{field} of {name!r} must be a number")
    if not math.isfinite(value):
        raise RegistrationError(f"{field} of {name!r} must be finite")
    return Decimal(str(value))


def number(  # noqa: PLR0913
    name: str,
    *,
    min: float,  # noqa: A002
    max: float,  # noqa: A002
    step: float = 1,
    default: float,
    unit: str | None = None,
) -> Control:
    """Declare a number from `min` to `max` in whole steps; call it when the file is imported."""
    control = Control("number", name, default)
    control.minimum = _decimal(name, "min", min)
    control.maximum = _decimal(name, "max", max)
    control.step = _decimal(name, "step", step)
    if control.minimum >= control.maximum or control.step <= 0:
        raise RegistrationError(f"{name!r} needs min below max and a step above 0")
    if unit is not None and (not isinstance(unit, str) or len(unit) > MAX_TEXT):
        raise RegistrationError(f"the unit of {name!r} must be a short string")
    control.unit = unit
    control._integral = all(isinstance(value, int) for value in (min, max, step))
    return _declare(control)


def select(name: str, *, options: list[str], default: str) -> Control:
    """Declare a choice from a list of strings; call it when the file is imported."""
    valid = (
        isinstance(options, list | tuple)
        and 0 < len(options) <= MAX_OPTIONS
        and all(isinstance(item, str) and 0 < len(item) <= MAX_TEXT for item in options)
        and len(set(options)) == len(options)
    )
    if not valid:
        raise RegistrationError(f"the options of {name!r} are 1 to {MAX_OPTIONS} different strings")
    control = Control("select", name, default)
    control.options = tuple(options)
    return _declare(control)


def switch(name: str, *, default: bool) -> Control:
    """Declare a boolean; call it when the file is imported."""
    return _declare(Control("switch", name, default))


def on_change(control: Control) -> Callable[[Handler], Handler]:
    """Call the handler with a `ControlChange` after the value of `control` changes."""
    if control not in triggers.current.controls:
        raise RegistrationError("on_change needs a control that this routine declared")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)
        control.handlers.append(handler)
        return handler

    return register


class Manager:
    """The runtime side of the controls of one routine."""

    def __init__(
        self,
        routine: str,
        identity: str,
        version: str,
        discovery: bool,
        store: Store,
        send: Sender,
        on_enabled: Callable[[bool], None],
    ) -> None:
        """Take the declared controls; `on_enabled` hears each change of the switch."""
        self.identity = identity
        self.routine = routine
        self.version = version
        self.discovery = discovery
        self.store = store
        self.send = send
        self.on_enabled = on_enabled
        self.prefix = f"{identity}/control/"
        self.status_topic = f"{identity}/status"
        self.discovery_topic = f"{_DISCOVERY_PREFIX}/device/{identity}/config"
        self.enabled = Control("switch", RESERVED, True)
        self.declared: list[Control] = list(triggers.current.controls)
        self.controls = {control.name: control for control in [self.enabled, *self.declared]}

    @property
    def filters(self) -> list[str]:
        """The topic filters that the runtime subscribes to for the controls."""
        found = [f"{self.prefix}+/set"]
        if self.discovery:
            found.append(f"{_DISCOVERY_PREFIX}/status")
        return found

    def owns(self, topic: str) -> bool:
        """Tell whether a topic is a command topic of this routine."""
        return topic.startswith(self.prefix) and topic.endswith("/set")

    def is_status(self, topic: str) -> bool:
        """Tell whether a topic is the status topic of Home Assistant."""
        return self.discovery and topic == f"{_DISCOVERY_PREFIX}/status"

    async def start(self) -> None:
        """Take the stored values, publish them, and publish the discovery message."""
        try:
            self._load()
            await self._remove_stale()
            for control in self.controls.values():
                await self._publish_value(control)
            if self.discovery:
                await self.publish_discovery()
        except (PublishError, RuntimeError) as error:
            logger.warning("the controls did not start: %s", error)
        if not self.enabled.value:
            self.on_enabled(False)

    def _load(self) -> None:
        if self.store.unavailable:
            logger.warning("control values are not stored: the state is not available")
            return
        for control in self.controls.values():
            key = _STORE_PREFIX + control.name
            stored = self.store.get(key, None)
            if stored is None:
                continue
            try:
                control._value = control.check(stored)
            except ValueError:
                logger.warning("the stored value of control %r is not valid", control.name)

    async def _remove_stale(self) -> None:
        if self.store.unavailable:
            return
        stale = {
            key.removeprefix(_STORE_PREFIX)
            for key in self.store.keys()
            if key.startswith(_STORE_PREFIX) and key != _PUBLISHED
        } - set(self.controls)
        for name in sorted(stale):
            await self.store.delete(_STORE_PREFIX + name)
            await self.send(self.prefix + name, b"", True)

    async def _publish_value(self, control: Control) -> None:
        await self.send(self.prefix + control.name, control.render(control.value).encode(), True)

    def _component(self, control: Control) -> dict[str, Any]:
        topic = self.prefix + control.name
        component: dict[str, Any] = {
            "platform": control.kind,
            "name": control.name.replace("_", " ").capitalize(),
            "unique_id": f"{self.identity}_{control.name}",
            "entity_category": "config",
            "state_topic": topic,
            "command_topic": f"{topic}/set",
            "availability_topic": self.status_topic,
            "availability_template": _AVAILABILITY,
            "payload_available": "online",
            "payload_not_available": "offline",
        }
        if control.kind == "switch":
            component.update(payload_on="ON", payload_off="OFF")
        elif control.kind == "select":
            component["options"] = list(control.options)
        else:
            component.update(
                min=float(control.minimum),
                max=float(control.maximum),
                step=float(control.step),
                mode="box",
            )
            if control.unit:
                component["unit_of_measurement"] = control.unit
        return component

    def discovery_payload(self, published: dict[str, str]) -> dict[str, Any]:
        """Build the device message, with a removal entry for each name that is gone."""
        components: dict[str, Any] = {
            "status": {
                "platform": "sensor",
                "name": "Status",
                "unique_id": f"{self.identity}_status",
                "entity_category": "diagnostic",
                "state_topic": self.status_topic,
                "value_template": "{{ value_json.state }}",
                "json_attributes_topic": self.status_topic,
            }
        }
        for control in self.controls.values():
            components[control.name] = self._component(control)
        for name, platform in published.items():
            if name not in components:
                components[name] = {"platform": platform}
        return {
            "device": {
                "identifiers": [self.identity],
                "name": self.routine,
                "sw_version": self.version,
            },
            "origin": {"name": "automation-runner", "sw_version": self.version},
            "components": components,
        }

    def _published(self) -> dict[str, str]:
        if self.store.unavailable:
            return {}
        stored = self.store.get(_PUBLISHED, {})
        if not isinstance(stored, dict):
            return {}
        return {k: v for k, v in stored.items() if isinstance(k, str) and isinstance(v, str)}

    async def publish_discovery(self) -> None:
        """Send the device message; it is not retained, and Home Assistant asks for it again."""
        published = self._published()
        payload = self.discovery_payload(published)
        await self.send(self.discovery_topic, json.dumps(payload).encode(), False)
        names = {
            name: component["platform"]
            for name, component in payload["components"].items()
            if name in self.controls or name == "status"
        }
        if names != published and not self.store.unavailable:
            await self.store.set(_PUBLISHED, names)

    async def rediscover(self) -> None:
        """Send the device message again, as Home Assistant has just started."""
        try:
            await self.publish_discovery()
        except (PublishError, RuntimeError) as error:
            logger.warning("the discovery message was not sent: %s", error)

    async def command(self, topic: str, payload: bytes, retain: bool, call: Caller) -> None:
        """Apply a command: store it, publish it, and call the `on_change` handlers."""
        name = topic.removeprefix(self.prefix).removesuffix("/set")
        control = self.controls.get(name)
        if retain or control is None:
            return
        try:
            value = control.parse(payload)
        except ValueError as error:
            logger.warning("control %r refused a value: %s", name, error)
            await self._republish(control)
            return
        old = control.value
        if value == old:
            await self._republish(control)
            return
        try:
            await self.store.set(_STORE_PREFIX + name, value)
            control._value = value
            await self._publish_value(control)
        except (PublishError, RuntimeError, ValueError) as error:
            logger.warning("control %r was not changed: %s", name, error)
            return
        if control is self.enabled:
            self.on_enabled(value)
        for handler in list(control.handlers):
            await call(handler, f"control {name}", ControlChange(name, old, value))

    async def _republish(self, control: Control) -> None:
        try:
            await self._publish_value(control)
        except PublishError as error:
            logger.warning("control %r was not published: %s", control.name, error)
