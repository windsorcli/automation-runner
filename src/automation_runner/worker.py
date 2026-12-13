"""The process that runs the routine."""

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

from automation_runner import config as configuration
from automation_runner import controls, logs, mqtt, topics, triggers, waits
from automation_runner.config import Config, HttpAccess
from automation_runner.connection import Connection, Delivery
from automation_runner.ha_connection import HomeAssistantConnection, StateChange
from automation_runner.http_connection import Session
from automation_runner.state import Store
from automation_runner.status import Status
from automation_runner.weather_connection import Service

HEARTBEAT_SECONDS = 1.0
DEVICE_LIST_WAIT_SECONDS = 30.0
HANDLER_STOP_SECONDS = 10.0
STATE_QUIET_SECONDS = 1.0
STATE_LOAD_SECONDS = 10.0
TEARDOWN_SECONDS = 8.0
_MAX_WAITING = 1000
_MAX_SETUP_RETRY_SECONDS = 60.0

logger = logging.getLogger("runtime")


@dataclass(frozen=True)
class Tick:
    """A due timer."""

    timer: triggers.Timer
    event: triggers.TimeEvent


@dataclass(frozen=True)
class Wake:
    """Makes an idle dispatcher continue a handler whose wait ended."""


Item = Delivery | Tick | StateChange | waits.TimerTick | Wake


def parse_payload(raw: bytes) -> Any:
    """Return parsed JSON when the bytes are JSON, else a string."""
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return raw.decode(errors="replace")


def load_entry(config: Config) -> ModuleType:
    """Import `<routine>.py` from the code directory."""
    path = config.code_dir / f"{config.routine}.py"
    if not path.is_file():
        raise FileNotFoundError(f"entry file {path} does not exist")
    # Cached bytecode can hide a change of the same size within one second.
    sys.dont_write_bytecode = True
    # Appended, so a code file cannot hide the standard library.
    sys.path.append(str(config.code_dir))
    name = f"routine_{config.routine.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    triggers.current.imported = True
    for hook in ("setup", "teardown"):
        if hasattr(module, hook):
            triggers.check_handler(getattr(module, hook))
    return module


class Worker:
    """Run the handlers of one routine, one at a time."""

    def __init__(self, config: Config, code_sha256: str) -> None:
        """Prepare an empty registry; `run` imports the routine."""
        self.config = config
        self.status = Status(
            code_sha256, config.version, os.environ.get("AUTOMATION_RESTART_CAUSE") or None
        )
        self.queue: asyncio.Queue[Item] = asyncio.Queue()
        self.steps = waits.Steps(self._wake)
        self.stopping = asyncio.Event()
        self.marker = configuration.ready_marker()
        self.heartbeat = configuration.heartbeat_file()
        self.module: ModuleType | None = None
        self.started = False
        self.busy = False
        self.pending: set[triggers.Timer] = set()
        self.connection: Connection | None = None
        self.home_assistant: HomeAssistantConnection | None = None
        self.http: Session | None = None
        self.controls: controls.Manager | None = None
        if config.mqtt:
            self.connection = Connection(
                config, config.mqtt, self.status, self._deliver, lambda _: self._update_ready()
            )
        triggers.current = triggers.Registry(
            config.mqtt.subscribe if config.mqtt else None,
            config.rooms_file,
            config.home_assistant.entities if config.home_assistant else None,
            config.home_assistant.events if config.home_assistant else None,
        )
        if self.connection:
            triggers.current.publisher = self.connection.publish
            triggers.current.state = Store(config.identity, self.connection.publish_state)
            self.controls = controls.Manager(
                config.routine,
                config.identity,
                config.version,
                config.discovery,
                triggers.current.state,
                self.connection.publish_state,
                self._enable,
            )
            self.connection.extra_filters = tuple(self.controls.filters)
        if config.home_assistant and config.home_assistant.connects:
            self.home_assistant = HomeAssistantConnection(
                config,
                config.home_assistant,
                lambda _: self._update_ready(),
                on_state=self.queue.put_nowait,
            )
            triggers.current.home_assistant_session = self.home_assistant
        if config.http or config.weather:
            self.http = Session(config.http or HttpAccess(()), config.http_secret_dir)
            triggers.current.http_session = self.http
        if config.weather and self.http:
            triggers.current.weather = Service(self.http, config)
        triggers.current.routine = config.routine
        triggers.current.location_dir = config.location_dir
        triggers.current.zone = config.zone
        triggers.current.enqueue = self.queue.put_nowait

    def stop(self) -> None:
        """Ask the worker to run `teardown` and exit."""
        self.stopping.set()

    def disable(self) -> None:
        """Cancel each timer, and end each wait with `RoutineDisabled`."""
        for declared in triggers.current.delay_timers:
            declared.cancel()
        self.steps.disable()

    def _enable(self, enabled: bool) -> None:
        self.status.disable(not enabled)
        if not enabled:
            self.disable()

    @property
    def _dropping(self) -> bool:
        return self.controls is not None and not self.controls.enabled.value

    def _wake(self) -> None:
        # A dispatcher with items in the queue looks at the ended waits before the next item.
        if self.queue.empty():
            self.queue.put_nowait(Wake())

    def _update_ready(self) -> None:
        connected = (self.connection is None or self.connection.connected.is_set()) and (
            self.home_assistant is None or self.home_assistant.connected.is_set()
        )
        if self.started and connected and not self.stopping.is_set():
            self.marker.parent.mkdir(parents=True, exist_ok=True)
            self.marker.touch()
            self.status.running()
        else:
            self.marker.unlink(missing_ok=True)

    def _deliver(self, delivery: Delivery) -> None:
        store: Store | None = triggers.current.state
        if store is not None and store.owns(delivery.topic):
            if not store.loaded:
                store.load(delivery.topic, delivery.payload)
                store.last_load_message = time.monotonic()
            if self.connection:
                self.connection.ack(delivery)
            return
        resolver = triggers.current.resolver
        bridge = resolver.bridge_of(delivery.topic)
        if bridge is not None:
            resolver.update(bridge, delivery.payload)
        if delivery.qos == 0 and self.queue.qsize() >= _MAX_WAITING:
            logger.warning("handlers are too slow: dropped a QoS 0 message")
            return
        self.queue.put_nowait(delivery)

    async def _call(
        self, function: Callable[..., Awaitable[object]], trigger: str, *args: object
    ) -> bool:
        handler = logs.handler_name.set(function.__name__)
        source = logs.trigger_name.set(trigger)
        try:
            await function(*args)
            self.status.succeeded()
            return True
        except waits.RoutineDisabled:
            logger.info("%s stopped: the routine is disabled", function.__name__)
            return False
        except (Exception, asyncio.CancelledError) as error:
            # A cancel of this task passes; one from inside the handler is its error.
            task = asyncio.current_task()
            if isinstance(error, asyncio.CancelledError) and task and task.cancelling():
                raise
            logger.error("%s raised %s", function.__name__, type(error).__name__, exc_info=error)
            self.status.failed(type(error).__name__)
            return False
        finally:
            logs.handler_name.reset(handler)
            logs.trigger_name.reset(source)

    async def _step(
        self, function: Callable[..., Awaitable[object]], trigger: str, *args: object
    ) -> None:
        await self.steps.run(self._call(function, trigger, *args))

    async def _handle(self, item: Delivery | Tick | StateChange | waits.TimerTick) -> bool:
        """Call the handlers of an item; return False for an item that is not handled."""
        if self._dropping and isinstance(item, StateChange | Tick | waits.TimerTick):
            if isinstance(item, Tick):
                self.pending.discard(item.timer)
            return True
        if isinstance(item, StateChange):
            for state_subscription in triggers.current.state_subscriptions:
                if item.entity_id in state_subscription.entity_ids:
                    await self._step(state_subscription.handler, state_subscription.label, item)
            return True
        if isinstance(item, Tick):
            self.pending.discard(item.timer)
            await self._step(item.timer.handler, item.timer.label, item.event)
            return True
        if isinstance(item, waits.TimerTick):
            due = item.timer.take(item)
            if due is None:
                return False
            event = waits.TimerEvent(due.astimezone(self.config.zone))
            await self._step(item.timer.handler, item.timer.label, event)
            return True
        # The broker sends an old connection's unacknowledged messages again.
        if self.connection is None or item.session != self.connection.session:
            return True
        if self.controls is not None:
            if self.controls.owns(item.topic):
                await self.controls.command(item.topic, item.payload, item.retain, self._step)
                self.connection.ack(item)
                return True
            if self.controls.is_status(item.topic) and item.payload == b"online":
                await self.controls.rediscover()
            if self._dropping:
                self.connection.ack(item)
                return True
        matching = [
            subscription
            for subscription in triggers.current.subscriptions
            if not item.duplicate
            and (subscription.retained or not item.retain)
            and topics.matches(subscription.topic_filter, item.topic)
        ]
        if matching:
            payload = parse_payload(item.payload)
            message = mqtt.Message(item.topic, payload, item.payload, item.retain)
            for subscription in matching:
                await self._step(subscription.handler, f"mqtt {subscription.topic_filter}", message)
        self.connection.ack(item)
        return True

    async def _timer(self, timer: triggers.Timer) -> None:
        zone = self.config.zone
        due = datetime.now(UTC)
        while True:
            now = datetime.now(UTC)
            if timer.sun:
                found = timer.sun.next_after(max(now, due))
                if found is None:
                    logger.error("%s does not occur in the next 366 days", timer.label)
                    return
                due = found
            elif timer.cron:
                due = timer.cron.next_after(max(now, due), zone)
            else:
                step = timedelta(seconds=timer.seconds or 0)
                # Missed intervals are skipped, not run late.
                due += step * max(1, (now - due) // step + 1)
            while (wait := (due - datetime.now(UTC)).total_seconds()) > 0:
                await asyncio.sleep(min(wait, 30.0))
            if timer not in self.pending:
                self.pending.add(timer)
                local = due.astimezone(zone)
                event = (
                    triggers.SunEvent(local, timer.sun.event)
                    if timer.sun
                    else triggers.TimeEvent(local)
                )
                self.queue.put_nowait(Tick(timer, event))

    async def _discard(self, seconds: float | None = None) -> None:
        # Acknowledged, so a routine that cannot run builds no backlog.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                while True:
                    item = await self.queue.get()
                    if self.connection and isinstance(item, Delivery):
                        self.connection.ack(item)

    async def _beat(self) -> None:
        # Only an event loop that is free to run this task keeps the file fresh.
        self.heartbeat.parent.mkdir(parents=True, exist_ok=True)
        while True:
            self.heartbeat.touch()
            await asyncio.sleep(HEARTBEAT_SECONDS)

    async def _check_refs(self) -> None:
        refs = triggers.current.device_refs
        if not refs:
            return
        resolver = triggers.current.resolver
        resolver.warn_unreadable()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(DEVICE_LIST_WAIT_SECONDS):
                while not resolver.complete:
                    await asyncio.sleep(0.1)
        for ref in refs:
            try:
                ref.resolve()
            except (LookupError, ValueError) as error:
                logger.error("%r does not resolve: %s", ref, error)

    async def _load_state(self) -> None:
        store: Store | None = triggers.current.state
        if store is None:
            return
        if self.connection and not self.connection.state_subscribed:
            # No load is possible, and a write could replace the stored values.
            store.unavailable = True
            return
        started = time.monotonic()
        store.last_load_message = started
        while True:
            now = time.monotonic()
            if now - started >= STATE_LOAD_SECONDS:
                logger.warning("the state load did not end quietly in %s s", STATE_LOAD_SECONDS)
                break
            if now - store.last_load_message >= STATE_QUIET_SECONDS:
                break
            await asyncio.sleep(0.05)
        store.loaded = True

    async def _set_up(self, setup: Callable[[], Awaitable[object]]) -> None:
        delay = 1.0
        while True:
            self.busy = True
            ok = await self._call(setup, "setup")
            self.busy = False
            if ok:
                return
            await self._discard(delay)
            delay = min(delay * 2, _MAX_SETUP_RETRY_SECONDS)

    async def _dispatch(self) -> None:
        try:
            module = load_entry(self.config)
        except (Exception, SystemExit) as error:
            # No message was handled yet, so the exception text holds no payload.
            logger.error(
                "the routine does not load: %s: %s", type(error).__name__, error, exc_info=error
            )
            self.status.failed(type(error).__name__)
            await self._discard()
            return
        if self.connection:
            await self.connection.connected.wait()
            await self._load_state()
            if self.controls:
                await self.controls.start()
        if self.home_assistant:
            await self.home_assistant.connected.wait()
        setup = getattr(module, "setup", None)
        if setup:
            await self._set_up(setup)
        self.module = module
        self.started = True
        self._update_ready()
        timers = [asyncio.create_task(self._timer(timer)) for timer in triggers.current.timers]
        timers.append(asyncio.create_task(self._check_refs()))
        try:
            while not self.stopping.is_set():
                if self.steps.ready:
                    self.busy = True
                    await self.steps.resume_next()
                    self.busy = False
                    continue
                item = await self.queue.get()
                if isinstance(item, Wake):
                    continue
                self.busy = True
                if await self._handle(item):
                    self.steps.check()
                self.busy = False
        finally:
            for task in timers:
                task.cancel()
            for declared in triggers.current.delay_timers:
                declared.cancel()

    async def _stop_dispatch(self, dispatch: asyncio.Task[None]) -> None:
        # An idle dispatcher stops at once; a running handler gets time to return.
        if not self.busy:
            dispatch.cancel()
        done, _ = await asyncio.wait([dispatch], timeout=HANDLER_STOP_SECONDS)
        if not done:
            logger.error("a handler did not return in %s s", HANDLER_STOP_SECONDS)
            dispatch.cancel()
            await asyncio.wait([dispatch], timeout=1)

    async def _teardown(self) -> None:
        teardown = getattr(self.module, "teardown", None)
        if teardown is None:
            return
        try:
            async with asyncio.timeout(TEARDOWN_SECONDS):
                await self._call(teardown, "teardown")
        except TimeoutError:
            logger.error("teardown did not return in %s s", TEARDOWN_SECONDS)

    def _stop_on_failure(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception():
            self.stop()

    async def run(self) -> None:
        """Run until `stop` is called, or raise when the runtime itself fails."""
        self.marker.unlink(missing_ok=True)
        tasks = [asyncio.create_task(self._dispatch())]
        if self.connection:
            tasks.append(asyncio.create_task(self.connection.run()))
        if self.home_assistant:
            tasks.append(asyncio.create_task(self.home_assistant.run()))
        for task in tasks:
            task.add_done_callback(self._stop_on_failure)
        beat = asyncio.create_task(self._beat())
        await self.stopping.wait()
        beat.cancel()
        self.marker.unlink(missing_ok=True)
        await self._stop_dispatch(tasks[0])
        await self.steps.close(HANDLER_STOP_SECONDS)
        await self._teardown()
        if self.connection:
            self.connection.close()
        if self.home_assistant:
            self.home_assistant.close()
        if self.http:
            await self.http.aclose()
        for task in tasks:
            if task.done() and not task.cancelled():
                task.result()
        await asyncio.gather(*tasks[1:])


async def _run(config: Config) -> None:
    worker = Worker(config, os.environ.get("AUTOMATION_CODE_SHA256", ""))
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, worker.stop)
    await worker.run()


def main() -> int:
    """Run one worker process."""
    config = configuration.load()
    logs.configure(config.routine, config.log_level)
    asyncio.run(_run(config))
    return 0
