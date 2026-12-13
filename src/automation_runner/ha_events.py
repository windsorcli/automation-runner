"""The Home Assistant event trigger: events that Home Assistant relays to MQTT."""

import functools
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from automation_runner import topics, triggers
from automation_runner.triggers import Handler, RegistrationError, Subscription

RELAY_ROOT = "homeassistant-events"
EVENT_TYPE = re.compile(r"[a-z0-9_]{1,64}")
REFUSED_TYPES = frozenset({"state_changed", "call_service"})
MAX_EVENT_TYPES = 16
_ORIGINS = ("LOCAL", "REMOTE")

logger = logging.getLogger("runtime")


@dataclass(frozen=True)
class HomeAssistantEvent:
    """The event of a Home Assistant event trigger."""

    event_type: str
    data: dict[str, Any]
    origin: str
    time_fired: datetime


def relay_filter(event_type: str) -> str:
    """Return the MQTT topic where Home Assistant relays an event type."""
    return f"{RELAY_ROOT}/{event_type}"


def parse(payload: object) -> HomeAssistantEvent | None:
    """Return the event of a relayed payload, or None when the payload is not valid."""
    if not isinstance(payload, dict):
        return None
    event_type, data, origin = payload.get("event_type"), payload.get("data"), payload.get("origin")
    fired = payload.get("time_fired")
    if not (isinstance(event_type, str) and isinstance(data, dict) and origin in _ORIGINS):
        return None
    if not isinstance(fired, str):
        return None
    try:
        time_fired = datetime.fromisoformat(fired)
    except ValueError:
        return None
    if time_fired.tzinfo is None:
        return None
    return HomeAssistantEvent(event_type, data, origin, time_fired)


def on_event(event_type: str, **match: Any) -> Callable[[Handler], Handler]:
    """Call the handler for each relayed event of one type.

    The type must be in `connections.home-assistant.events`. Each keyword argument must
    equal the item of the event `data` with the same key, else the handler is not called.
    A message that is not a valid event goes to no handler.
    """
    declared = triggers.current.declared_events
    if declared is None:
        raise RegistrationError("the routine has no Home Assistant connection")
    if not isinstance(event_type, str) or event_type not in declared:
        raise RegistrationError(f"{event_type!r} is not in connections.home-assistant.events")
    topic = relay_filter(event_type)
    subscribed = triggers.current.declared
    if subscribed is None or not any(topics.covers(granted, topic) for granted in subscribed):
        raise RegistrationError(f"filter {topic!r} is not in connections.mqtt.subscribe")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)

        @functools.wraps(handler)
        async def deliver(message: Any) -> object:
            event = parse(message.payload)
            if event is None or event.event_type != event_type:
                logger.warning("dropped a message that is not a Home Assistant event: %s", topic)
                return None
            if any(
                key not in event.data or event.data[key] != value for key, value in match.items()
            ):
                return None
            return await handler(event)

        triggers.current.subscriptions.append(Subscription(topic, deliver))
        return handler

    return register
