"""The Home Assistant connection of a routine."""

from collections.abc import Callable
from typing import Any

from automation_runner import triggers
from automation_runner.ha_connection import CallRefused, HomeAssistantError, State, StateChange
from automation_runner.ha_events import HomeAssistantEvent, on_event
from automation_runner.triggers import Handler, RegistrationError, StateSubscription


def _session() -> Any:
    session = triggers.current.home_assistant_session
    if session is None:
        raise RuntimeError("this needs a running routine with a Home Assistant connection")
    return session


def state(entity_id: str) -> State | None:
    """Return the last state of an entity from memory, or None when it has none yet.

    Raises `HomeAssistantError` for an entity that is not in
    `connections.home-assistant.entities`.
    """
    result: State | None = _session().state(entity_id)
    return result


async def call(
    service: str,
    entity_id: str | list[str] | None = None,
    data: dict[str, Any] | None = None,
    response: bool = False,
) -> Any:
    """Call a Home Assistant service.

    The service and each target entity must be declared. A target by area, device,
    floor, or label is refused. Raises `CallRefused` when a rule refuses the call,
    and `HomeAssistantError` when Home Assistant cannot run it. With `response`,
    returns the response of the service.
    """
    return await _session().call(service, entity_id, data, response)


def on_state(entity_id: str | list[str]) -> Callable[[Handler], Handler]:
    """Call the handler for each state change of one entity or a list of entities.

    Each entity must be in `connections.home-assistant.entities`. After a reconnect,
    the handler gets one `StateChange` with `replayed=True` for each entity whose
    state or `last_changed` differs from memory, not each change of the gap. A
    handler SHOULD ignore the states `unavailable` and `unknown`.
    """
    declared = triggers.current.declared_entities
    if declared is None:
        raise RegistrationError("the routine has no Home Assistant connection")
    ids = [entity_id] if isinstance(entity_id, str) else list(entity_id)
    if not ids or not all(isinstance(item, str) for item in ids):
        raise RegistrationError("on_state() needs an entity ID or a list of entity IDs")
    for item in ids:
        if item not in declared:
            raise RegistrationError(f"{item!r} is not in connections.home-assistant.entities")

    def register(handler: Handler) -> Handler:
        triggers.check_handler(handler)
        triggers.current.state_subscriptions.append(StateSubscription(frozenset(ids), handler))
        return handler

    return register


__all__ = [
    "CallRefused",
    "HomeAssistantError",
    "HomeAssistantEvent",
    "State",
    "StateChange",
    "call",
    "on_event",
    "on_state",
    "state",
]
