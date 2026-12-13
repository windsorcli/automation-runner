"""Run a routine on this machine with a fake MQTT connection."""

import argparse
import asyncio
import json
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from automation_runner import controls, logs, mqtt, topics, triggers, waits
from automation_runner.config import Config, ConfigError, MqttAccess
from automation_runner.connection import encode
from automation_runner.state import Store
from automation_runner.worker import load_entry, parse_payload


@dataclass(frozen=True)
class Message:
    """A test event: an MQTT message that arrives at the routine."""

    topic: str
    payload: str | bytes
    retained: bool = False


@dataclass(frozen=True)
class Fire:
    """A test event: a fire of the interval, cron, or timer handler with this function name."""

    handler: str


@dataclass(frozen=True)
class Published:
    """A message that the routine published."""

    topic: str
    raw: bytes
    retain: bool
    accepted: bool

    @property
    def payload(self) -> Any:
        """The parsed payload, as a handler would get it."""
        return parse_payload(self.raw)


@dataclass
class Result:
    """What a test run did."""

    published: list[Published] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)


class Recorder:
    """Stands in for the broker connection and keeps every publish."""

    def __init__(self, identity: str, publish: tuple[str, ...] | None, result: Result) -> None:
        """Check publishes against `publish`, or accept any valid topic when it is None."""
        self.identity = identity
        self.allowed = publish
        self.result = result

    async def publish(self, topic: str, payload: Any, retain: bool) -> bool:
        """Record the message and tell whether the real runtime would send it."""
        own = topics.covers(self.identity, topic) or topics.covers(f"{self.identity}/#", topic)
        accepted = topics.is_valid_topic(topic) and (
            self.allowed is None or own or any(topics.covers(g, topic) for g in self.allowed)
        )
        if retain and not own and self.allowed is not None:
            accepted = False
        if topic.startswith(f"{self.identity}/state/"):
            accepted = False
        self.result.published.append(Published(topic, encode(payload), retain, accepted))
        return accepted

    async def publish_state(self, topic: str, data: bytes, retain: bool) -> bool:
        """Record a message from the state module."""
        self.result.published.append(Published(topic, data, retain, True))
        return True


async def _call(function: Any, result: Result, *args: object) -> None:
    try:
        await function(*args)
    except Exception as error:  # noqa: BLE001
        result.errors.append(error)


async def _run(config: Config, events: Sequence[Message | Fire], result: Result) -> None:
    module = load_entry(config)
    if triggers.current.state:
        triggers.current.state.loaded = True
    steps = waits.Steps(lambda: None)
    manager = controls.Manager(
        config.routine,
        config.identity,
        config.version,
        False,
        triggers.current.state,
        _ignore,
        lambda enabled: None if enabled else _disable(steps),
    )
    await manager.start()
    manager.send = triggers.current.state.send
    setup = getattr(module, "setup", None)
    if setup:
        await _call(setup, result)
    for event in events:
        await _deliver(config, event, steps, result, manager)
        steps.check()
        while steps.ready:
            await steps.resume_next()
    await steps.close(10.0)
    teardown = getattr(module, "teardown", None)
    if teardown:
        await _call(teardown, result)


async def _ignore(topic: str, data: bytes, retain: bool) -> bool:
    return True


def _disable(steps: waits.Steps) -> None:
    for declared in triggers.current.delay_timers:
        declared.cancel()
    steps.disable()


def _time_event(timer: triggers.Timer, now: datetime) -> triggers.TimeEvent:
    return triggers.SunEvent(now, timer.sun.event) if timer.sun else triggers.TimeEvent(now)


async def _deliver(
    config: Config,
    event: Message | Fire,
    steps: waits.Steps,
    result: Result,
    manager: controls.Manager,
) -> None:
    if isinstance(event, Message) and manager.owns(event.topic):
        data = event.payload if isinstance(event.payload, bytes) else event.payload.encode()

        async def call(handler: Any, _label: str, change: object) -> None:
            await steps.run(_call(handler, result, change))

        await manager.command(event.topic, data, event.retained, call)
        return
    if not manager.enabled.value:
        return
    if isinstance(event, Fire):
        now = datetime.now(config.zone)
        handlers: list[tuple[Any, object]] = [
            (t.handler, _time_event(t, now))
            for t in triggers.current.timers
            if t.handler.__name__ == event.handler
        ]
        handlers += [
            (t.handler, waits.TimerEvent(now))
            for t in triggers.current.delay_timers
            if t.handler.__name__ == event.handler
        ]
        if not handlers:
            raise LookupError(f"no every(), cron(), or timer handler named {event.handler!r}")
        for handler, tick in handlers:
            await steps.run(_call(handler, result, tick))
        return
    raw = event.payload if isinstance(event.payload, bytes) else event.payload.encode()
    bridge = triggers.current.resolver.bridge_of(event.topic)
    if bridge is not None:
        triggers.current.resolver.update(bridge, raw)
    message = mqtt.Message(event.topic, parse_payload(raw), raw, event.retained)
    for subscription in list(triggers.current.subscriptions):
        if topics.matches(subscription.topic_filter, event.topic) and (
            subscription.retained or not event.retained
        ):
            await steps.run(_call(subscription.handler, result, message))


def run_routine(
    routine: Path,
    events: Sequence[Message | Fire],
    *,
    subscribe: Sequence[str] = ("#",),
    publish: Sequence[str] | None = None,
    namespace: str = "automations",
    zone: str = "UTC",
    rooms: Path | None = None,
    location: Path | None = None,
) -> Result:
    """Run `setup`, deliver each event in order, then run `teardown`.

    `subscribe` limits `mqtt.on` filters like the declared subscribe filters of a
    deployment. When `publish` is set, a publish outside it and outside the
    routine's own topics is recorded with `accepted` false and returns False.
    A handler error is collected in `Result.errors` and the run continues.
    A message on `<bridge>/bridge/devices` also updates the device list, and
    `rooms` is the rooms file for `devices` calls, and `location` is the folder with
    the files `latitude` and `longitude` for `sun` calls. A `wait_for` condition is
    checked after each event. A started timer does not run; a `Fire` event
    calls its handler. Each wait that did not end is cancelled before `teardown`.
    """
    routine = routine.resolve()
    try:
        tz = ZoneInfo(zone)
    except (KeyError, ValueError) as error:
        raise ConfigError(f"TZ is not a known time zone: {zone!r}") from error
    config = Config(
        routine=routine.stem,
        mqtt=MqttAccess(tuple(subscribe), tuple(publish or ())),
        code_dir=routine.parent,
        secret_dir=routine.parent,
        zone=tz,
        log_level="INFO",
        version="test",
        namespace=namespace,
    )
    result = Result()
    previous = triggers.current
    triggers.current = triggers.Registry(config.mqtt.subscribe if config.mqtt else None, rooms)
    recorder = Recorder(config.identity, None if publish is None else tuple(publish), result)
    triggers.current.publisher = recorder.publish
    triggers.current.zone = tz
    if location is not None:
        triggers.current.location_dir = location
    triggers.current.state = Store(config.identity, recorder.publish_state)
    try:
        asyncio.run(_run(config, events, result))
    finally:
        triggers.current = previous
    return result


def main(argv: Sequence[str]) -> int:
    """Run a routine file against test events and print what it publishes."""
    parser = argparse.ArgumentParser(
        prog="python -m automation_runner test",
        description="Run a routine with no broker. Prints each publish as a JSON line.",
    )
    parser.add_argument("routine", type=Path, help="the routine file, for example hall-lights.py")
    parser.add_argument(
        "--message",
        nargs=2,
        action="append",
        default=[],
        metavar=("TOPIC", "PAYLOAD"),
        help="deliver an MQTT message; repeat for more",
    )
    parser.add_argument("--fire", action="append", default=[], metavar="HANDLER")
    parser.add_argument("--rooms", type=Path, metavar="FILE", help="the rooms file")
    parser.add_argument(
        "--location",
        type=Path,
        metavar="DIR",
        help="the folder with the files latitude and longitude",
    )
    parser.add_argument("--subscribe", action="append", metavar="FILTER")
    parser.add_argument("--publish", action="append", metavar="FILTER")
    args = parser.parse_args(argv)
    events: list[Message | Fire] = [Message(t, p) for t, p in args.message]
    events += [Fire(name) for name in args.fire]
    logs.configure(args.routine.stem, "DEBUG", sys.stderr)
    logging.getLogger("asyncio").setLevel(logging.INFO)
    try:
        result = run_routine(
            args.routine,
            events,
            subscribe=args.subscribe or ("#",),
            publish=args.publish,
            zone=os.environ.get("TZ") or "UTC",
            rooms=args.rooms,
            location=args.location,
        )
    except (
        ConfigError,
        triggers.RegistrationError,
        LookupError,
        OSError,
        ImportError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for item in result.published:
        line: dict[str, object] = {
            "topic": item.topic,
            "payload": item.payload,
            "retain": item.retain,
        }
        if not item.accepted:
            line["refused"] = True
        print(json.dumps(line))
    for failure in result.errors:
        logs.log.error("handler raised %s", type(failure).__name__, exc_info=failure)
    return 1 if result.errors else 0
