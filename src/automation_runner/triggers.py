"""Registration of handlers and timers."""

import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

from automation_runner.location import Location
from automation_runner.resolver import ROOMS_FILE, Resolver
from automation_runner.schedule import Cron
from automation_runner.solar import SunSchedule

Handler = Callable[[Any], Awaitable[object]]
Publisher = Callable[[str, Any, bool], Awaitable[bool]]


class RegistrationError(Exception):
    """A routine registers a handler that the runtime cannot run."""


@dataclass(frozen=True)
class TimeEvent:
    """The event of an interval or cron trigger."""

    scheduled_at: datetime


@dataclass(frozen=True)
class SunEvent(TimeEvent):
    """The event of a sun trigger; `scheduled_at` is the sun event plus the offset."""

    event: str


@dataclass(frozen=True)
class Subscription:
    """A handler for MQTT messages."""

    topic_filter: str
    handler: Handler
    retained: bool = False


@dataclass(frozen=True)
class StateSubscription:
    """A handler for state changes of Home Assistant entities."""

    entity_ids: frozenset[str]
    handler: Handler

    @property
    def label(self) -> str:
        """Name of the trigger in logs."""
        return "home-assistant " + ",".join(sorted(self.entity_ids))


@dataclass(frozen=True)
class Timer:
    """A handler for an interval, a cron expression, or a sun event."""

    handler: Handler
    seconds: float | None = None
    cron: Cron | None = None
    sun: SunSchedule | None = None

    @property
    def label(self) -> str:
        """Name of the trigger in logs."""
        if self.sun:
            return self.sun.label
        return f"cron {self.cron.expression}" if self.cron else f"every {self.seconds}s"


class Registry:
    """What one worker knows about its routine."""

    def __init__(
        self,
        subscribe: tuple[str, ...] | None = None,
        rooms_file: Path | None = ROOMS_FILE,
        entities: frozenset[str] | None = None,
        events: frozenset[str] | None = None,
    ) -> None:
        """Take the declared subscribe filters and entities, or None without that connection."""
        self.resolver = Resolver(subscribe, rooms_file)
        self.device_refs: list[Any] = []
        self.home_assistant_session: Any = None
        self.http_session: Any = None
        self.weather: Any = None
        self.location_dir = Path("/etc/automation/location")
        self.zone: tzinfo = UTC
        self.location: Location | None = None
        self.routine = ""
        self.declared = subscribe
        self.declared_entities = entities
        self.declared_events = events
        self.state_subscriptions: list[StateSubscription] = []
        self.subscriptions: list[Subscription] = []
        self.timers: list[Timer] = []
        self.delay_timers: list[Any] = []
        self.enqueue: Callable[[Any], None] | None = None
        self.imported = False
        self.publisher: Publisher | None = None
        self.state: Any = None
        self.controls: list[Any] = []


current = Registry()


def check_handler(handler: Handler) -> None:
    """Refuse a handler that is not an async function."""
    if not inspect.iscoroutinefunction(handler):
        raise RegistrationError(f"handler {handler.__name__} must be an async function")


def every(*, seconds: float) -> Callable[[Handler], Handler]:
    """Call the handler at a fixed interval."""
    if not math.isfinite(seconds) or seconds < 1:
        raise RegistrationError("every() needs seconds of at least 1")

    def register(handler: Handler) -> Handler:
        check_handler(handler)
        current.timers.append(Timer(handler, seconds=seconds))
        return handler

    return register


def cron(expression: str) -> Callable[[Handler], Handler]:
    """Call the handler on a five-field cron expression, in the zone of `TZ`."""
    try:
        parsed = Cron.parse(expression)
    except ValueError as error:
        raise RegistrationError(str(error)) from error

    def register(handler: Handler) -> Handler:
        check_handler(handler)
        current.timers.append(Timer(handler, cron=parsed))
        return handler

    return register
