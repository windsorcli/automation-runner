"""Timers, and waits that let other handlers run."""

import asyncio
import contextlib
import inspect
import math
from collections import deque
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from automation_runner import triggers

MAX_TIMERS = 64
MAX_WAITERS = 64
MAX_TIMER_DELAY = timedelta(days=7)
MAX_WAIT = timedelta(hours=24)

Delay = float | int | timedelta
Condition = Callable[[], object]


class RoutineDisabled(Exception):
    """The routine was disabled while the handler waited."""


@dataclass(frozen=True)
class TimerEvent:
    """The event of a `timer` handler."""

    scheduled_at: datetime


def _seconds(delay: Delay, limit: timedelta, name: str) -> float:
    if isinstance(delay, timedelta):
        seconds = delay.total_seconds()
    elif isinstance(delay, int | float) and not isinstance(delay, bool):
        seconds = float(delay)
    else:
        raise TypeError(f"{name} must be a number of seconds or a timedelta")
    if not math.isfinite(seconds) or not 0 < seconds <= limit.total_seconds():
        raise ValueError(f"{name} must be more than 0 and at most {limit}")
    return seconds


class Timer:
    """A delay that calls its handler once when it ends."""

    def __init__(self, handler: triggers.Handler, registry: triggers.Registry) -> None:
        """Make a stopped timer; `timer` declares it."""
        self.handler = handler
        self._registry = registry
        self._handle: asyncio.TimerHandle | None = None
        self._deadline: float | None = None
        self._due: datetime | None = None
        self._generation = 0

    @property
    def label(self) -> str:
        """Name of the trigger in logs."""
        return f"timer {self.handler.__name__}"

    def start(self, delay: Delay) -> None:
        """Start the timer, or start it again with the new delay."""
        seconds = _seconds(delay, MAX_TIMER_DELAY, "delay")
        loop = asyncio.get_running_loop()
        self.cancel()
        self._deadline = loop.time() + seconds
        self._due = datetime.now(UTC) + timedelta(seconds=seconds)
        self._handle = loop.call_later(seconds, self._fire, self._generation)

    def cancel(self) -> None:
        """Stop the timer; its handler does not run, also when the timer already ended."""
        self._generation += 1
        if self._handle is not None:
            self._handle.cancel()
        self._handle = None
        self._deadline = None
        self._due = None

    @property
    def active(self) -> bool:
        """True from `start` to the call of the handler or to `cancel`."""
        return self._deadline is not None

    @property
    def remaining(self) -> timedelta | None:
        """The time until the timer ends, or None when it is not active."""
        if self._deadline is None:
            return None
        left = self._deadline - asyncio.get_running_loop().time()
        return timedelta(seconds=max(0.0, left))

    def _fire(self, generation: int) -> None:
        self._handle = None
        if self._registry.enqueue is not None:
            self._registry.enqueue(TimerTick(self, generation))

    def take(self, tick: "TimerTick") -> datetime | None:
        """Return the due time and stop the timer, or None when the tick is stale."""
        if tick.generation != self._generation or self._due is None:
            return None
        due = self._due
        self._deadline = None
        self._due = None
        self._generation += 1
        return due


@dataclass(frozen=True)
class TimerTick:
    """A `timer` that ended; a later `start` or `cancel` makes it stale."""

    timer: Timer
    generation: int


def timer(handler: triggers.Handler) -> Timer:
    """Declare a timer with this handler; call `start` to run it once after a delay."""
    registry = triggers.current
    if registry.imported:
        raise RuntimeError("declare timers when the routine is imported")
    triggers.check_handler(handler)
    if len(registry.delay_timers) >= MAX_TIMERS:
        raise triggers.RegistrationError(f"a routine has at most {MAX_TIMERS} timers")
    declared = Timer(handler, registry)
    registry.delay_timers.append(declared)
    return declared


class _Step:
    """One handler call, in its own task, that pauses at each wait."""

    def __init__(self, steps: "Steps") -> None:
        self.steps = steps
        self.task: asyncio.Task[None] | None = None
        self.paused: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def pause(self) -> None:
        if not self.paused.done():
            self.paused.set_result(None)


@dataclass
class _Waiter:
    step: _Step
    condition: Condition | None
    resume: asyncio.Future[bool]
    handle: asyncio.TimerHandle | None = None


_current: ContextVar[_Step | None] = ContextVar("step", default=None)


def _check(condition: Condition) -> bool:
    result = condition()
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("condition must return a bool, not an awaitable")
    return bool(result)


class Steps:
    """Run handler calls one step at a time; a wait ends a step."""

    def __init__(self, wake: Callable[[], None]) -> None:
        """Take a function that makes an idle dispatcher look at `ready` again."""
        self.wake = wake
        self.waiters: list[_Waiter] = []
        self.ready: deque[tuple[_Waiter, bool | BaseException]] = deque()
        self.live: set[_Step] = set()
        self.closed = False

    async def run(self, call: Coroutine[Any, Any, object]) -> None:
        """Run a handler call until it ends or waits."""
        step = _Step(self)

        async def body() -> None:
            _current.set(step)
            try:
                await call
            finally:
                self.live.discard(step)
                step.pause()

        step.task = asyncio.create_task(body())
        self.live.add(step)
        await self._follow(step)

    async def resume_next(self) -> None:
        """Continue the first handler whose wait ended, until it ends or waits again."""
        waiter, outcome = self.ready.popleft()
        if waiter.resume.done():
            return
        step = waiter.step
        step.paused = asyncio.get_running_loop().create_future()
        if isinstance(outcome, BaseException):
            waiter.resume.set_exception(outcome)
        else:
            waiter.resume.set_result(outcome)
        await self._follow(step)

    async def _follow(self, step: _Step) -> None:
        assert step.task is not None  # noqa: S101
        try:
            await step.paused
        except asyncio.CancelledError:
            step.task.cancel()
            raise
        # An exception that the handler wrapper does not catch stops the runtime.
        if step.task.done() and not step.task.cancelled() and step.task.exception():
            raise step.task.exception()  # type: ignore[misc]

    def check(self) -> None:
        """Call the condition of each waiter; end each wait whose condition is true or raises."""
        for waiter in list(self.waiters):
            if waiter.condition is None:
                continue
            try:
                done: bool | BaseException = _check(waiter.condition)
            except Exception as error:  # noqa: BLE001
                done = error
            if done is not False:
                self._end(waiter, done)

    def _end(self, waiter: _Waiter, outcome: bool | BaseException) -> None:
        if waiter not in self.waiters:
            return
        self.waiters.remove(waiter)
        if waiter.handle is not None:
            waiter.handle.cancel()
        self.ready.append((waiter, outcome))
        self.wake()

    def disable(self) -> None:
        """End each wait with `RoutineDisabled`."""
        for waiter in list(self.waiters):
            self._end(waiter, RoutineDisabled())

    async def wait(self, step: _Step, condition: Condition | None, seconds: float) -> bool:
        """Pause the step until the condition is true or the time ends."""
        if self.closed:
            raise asyncio.CancelledError
        if condition is not None and _check(condition):
            return True
        if len(self.waiters) + len(self.ready) >= MAX_WAITERS:
            raise RuntimeError(f"at most {MAX_WAITERS} handlers can wait at one time")
        loop = asyncio.get_running_loop()
        waiter = _Waiter(step, condition, loop.create_future())
        waiter.handle = loop.call_later(seconds, self._end, waiter, False)
        self.waiters.append(waiter)
        step.pause()
        try:
            return await waiter.resume
        finally:
            if waiter in self.waiters:
                self.waiters.remove(waiter)
            if waiter.handle is not None:
                waiter.handle.cancel()

    async def aside[T](self, step: _Step, call: Coroutine[Any, Any, T]) -> T:
        """Pause the step while `call` runs in its own task, and return its result."""
        if self.closed:
            call.close()
            raise asyncio.CancelledError
        if len(self.waiters) + len(self.ready) >= MAX_WAITERS:
            call.close()
            raise RuntimeError(f"at most {MAX_WAITERS} handlers can wait at one time")
        task = asyncio.create_task(call)
        waiter = _Waiter(step, None, asyncio.get_running_loop().create_future())
        self.waiters.append(waiter)
        task.add_done_callback(lambda _: self._end(waiter, True))
        step.pause()
        try:
            await waiter.resume
        finally:
            if waiter in self.waiters:
                self.waiters.remove(waiter)
            task.cancel()
            # Marks an error of a call that ended after the wait as retrieved.
            if task.done() and not task.cancelled():
                task.exception()
        return task.result()

    async def close(self, seconds: float) -> None:
        """Cancel each waiting handler, one at a time, within `seconds` in all."""
        self.closed = True
        self.ready.clear()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                for step in list(self.live):
                    if step.task is not None and not step.task.done():
                        step.task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await step.task
        for step in list(self.live):
            if step.task is not None:
                step.task.cancel()


def _step() -> _Step:
    step = _current.get()
    if step is None:
        raise RuntimeError("a wait is only valid in a handler")
    return step


async def as_wait[T](call: Coroutine[Any, Any, T]) -> T:
    """Await `call` as a wait in a handler, so other handlers run; else await it at once."""
    step = _current.get()
    if step is None:
        return await call
    return await step.steps.aside(step, call)


async def wait_for(condition: Condition, *, timeout: Delay) -> bool:
    """Wait until `condition()` is true and return True, or return False after `timeout`."""
    if inspect.iscoroutinefunction(condition):
        raise TypeError("condition must be a plain function, not an async function")
    if not callable(condition):
        raise TypeError("condition must be a function with no arguments")
    seconds = _seconds(timeout, MAX_WAIT, "timeout")
    step = _step()
    return await step.steps.wait(step, condition, seconds)


async def sleep(delay: Delay) -> None:
    """Wait for `delay`; other handlers run in the meantime."""
    seconds = _seconds(delay, MAX_WAIT, "delay")
    step = _step()
    await step.steps.wait(step, None, seconds)
