"""The Home Assistant connection of a routine."""

from typing import Any

from automation_runner import triggers
from automation_runner.ha_connection import CallRefused, HomeAssistantError, State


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


__all__ = ["CallRefused", "HomeAssistantError", "State", "call", "state"]
