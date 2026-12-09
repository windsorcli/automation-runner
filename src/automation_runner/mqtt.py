"""The MQTT connection of a routine."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from automation_runner import topics, triggers
from automation_runner.connection import PublishError
from automation_runner.triggers import Handler, RegistrationError, Subscription


@dataclass(frozen=True)
class Message:
    """The event of an MQTT trigger."""

    topic: str
    payload: Any
    raw: bytes
    retained: bool = False


def on(topic_filter: str, *, retained: bool = False) -> Callable[[Handler], Handler]:
    """Call the handler for each message that matches the filter.

    The filter must be inside one of the declared subscribe filters. Set
    `retained` to also get the stored messages that arrive on subscribe.
    """
    declared = triggers.current.declared
    if declared is None:
        raise RegistrationError("the routine has no MQTT connection")
    if not topics.is_valid_filter(topic_filter):
        raise RegistrationError(f"not a topic filter: {topic_filter!r}")
    if not any(topics.covers(granted, topic_filter) for granted in declared):
        raise RegistrationError(f"filter {topic_filter!r} is not in connections.mqtt.subscribe")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)
        triggers.current.subscriptions.append(Subscription(topic_filter, handler, retained))
        return handler

    return register


async def publish(topic: str, payload: Any, *, retain: bool = False) -> bool:
    """Publish a message at QoS 1.

    The runtime sends `bytes` and `str` as they are, and other values as JSON.
    Returns False when a publish rule refuses or drops the message. Raises
    `PublishError` when the runtime cannot deliver it to the broker.
    """
    publisher = triggers.current.publisher
    if publisher is None:
        raise RuntimeError("publish() needs a running routine with an MQTT connection")
    return await publisher(topic, payload, retain)


__all__ = ["Message", "PublishError", "on", "publish"]
