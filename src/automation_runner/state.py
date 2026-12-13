"""Routine state in retained MQTT messages."""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from automation_runner import triggers
from automation_runner.connection import PublishError

MAX_VALUE_BYTES = 16 * 1024
MAX_KEYS = 256
MAX_TOTAL_BYTES = 256 * 1024
CONTROL_PREFIX = "control."
_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")

Sender = Callable[[str, bytes, bool], Awaitable[bool]]

logger = logging.getLogger("runtime")


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


class Store:
    """The state of one routine: a copy in memory of its retained messages."""

    def __init__(self, identity: str, send: Sender) -> None:
        """Start empty and not loaded; `send` publishes through the publish rules."""
        self.prefix = f"{identity}/state/"
        self.send = send
        self.loaded = False
        self.unavailable = False
        self.last_load_message = 0.0
        self._values: dict[str, Any] = {}
        self._sizes: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def owns(self, topic: str) -> bool:
        """Tell whether a topic is a state key of this routine."""
        return topic.startswith(self.prefix)

    def load(self, topic: str, payload: bytes) -> None:
        """Take one retained message into the copy; skip and log one that does not fit."""
        key = topic.removeprefix(self.prefix)
        try:
            if not _KEY.fullmatch(key):
                raise ValueError("not a key")
            if not payload:
                return
            self._check(key, len(payload))
            value = json.loads(payload.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as error:
            logger.warning("state key %r not loaded: %s", key, type(error).__name__)
            return
        self._values[key] = value
        self._sizes[key] = len(payload)

    def _check(self, key: str, size: int) -> None:
        if size > MAX_VALUE_BYTES:
            raise ValueError(f"the value of {key!r} is above {MAX_VALUE_BYTES} bytes")
        if key not in self._values and len(self._values) >= MAX_KEYS:
            raise ValueError(f"there are already {MAX_KEYS} keys")
        if sum(self._sizes.values()) - self._sizes.get(key, 0) + size > MAX_TOTAL_BYTES:
            raise ValueError(f"the values are above {MAX_TOTAL_BYTES} bytes in total")

    def _ready(self) -> None:
        if self.unavailable:
            raise RuntimeError("state is not available: the broker refused the subscription")
        if not self.loaded:
            raise RuntimeError("state is not available before the runtime calls setup")

    @staticmethod
    def _valid_key(key: str) -> None:
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("a state key matches [A-Za-z0-9_.-] and has 1 to 64 characters")

    async def _write(self, key: str, payload: bytes) -> None:
        if not await self.send(self.prefix + key, payload, True):
            raise PublishError("the publish rules refused the state message")

    def get(self, key: str, default: Any = None) -> Any:
        """Return a copy of the value of `key`, or `default`."""
        self._ready()
        if key not in self._values:
            return default
        return json.loads(json.dumps(self._values[key]))

    def keys(self) -> list[str]:
        """Return the sorted keys."""
        self._ready()
        return sorted(self._values)

    async def set(self, key: str, value: Any) -> None:
        """Store a JSON value, in memory after the broker acknowledges it."""
        self._ready()
        self._valid_key(key)
        try:
            payload = json.dumps(value, allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError) as error:
            raise ValueError(f"the value of {key!r} is not a JSON value") from error
        async with self._lock:
            self._check(key, len(payload))
            await self._write(key, payload)
            self._values[key] = json.loads(payload)
            self._sizes[key] = len(payload)

    async def delete(self, key: str) -> None:
        """Remove `key`; do nothing when it does not exist."""
        self._ready()
        self._valid_key(key)
        async with self._lock:
            if key not in self._values:
                return
            await self._write(key, b"")
            del self._values[key]
            del self._sizes[key]


def _store() -> Store:
    store: Store | None = triggers.current.state
    if store is None:
        raise RuntimeError("state needs a routine with an MQTT connection")
    return store


def _user_key(key: str) -> None:
    if isinstance(key, str) and key.startswith(CONTROL_PREFIX):
        raise ValueError(f"keys that start with {CONTROL_PREFIX!r} are for the controls module")


def get(key: str, default: Any = None) -> Any:
    """Return a copy of the value of `key`, or `default` when the key does not exist."""
    _user_key(key)
    return _store().get(key, default)


async def set(key: str, value: Any) -> None:  # noqa: A001
    """Store a JSON value for `key`; raises `PublishError` when the broker does not take it."""
    _user_key(key)
    await _store().set(key, value)


async def delete(key: str) -> None:
    """Remove `key`; does nothing when the key does not exist."""
    _user_key(key)
    await _store().delete(key)


def keys() -> list[str]:
    """Return a sorted list of the keys."""
    return [key for key in _store().keys() if not key.startswith(CONTROL_PREFIX)]


__all__ = ["PublishError", "delete", "get", "keys", "set"]
