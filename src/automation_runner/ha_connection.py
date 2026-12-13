"""The Home Assistant WebSocket session and the call rules."""

import asyncio
import contextlib
import copy
import ipaddress
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import websockets
from websockets.asyncio.client import ClientConnection

from automation_runner.config import Config, HomeAssistantAccess
from automation_runner.connection import RateLimiter

CALL_RATE = 10.0
CALL_BURST = 50
_CONNECT_WAIT_SECONDS = 10.0
_RESPONSE_SECONDS = 30.0
_MAX_RETRY_SECONDS = 30.0
_STABLE_SECONDS = 60.0
_SUBSCRIPTION_ID = 1
_TARGET_KEYS = ("entity_id", "area_id", "device_id", "floor_id", "label_id")

logger = logging.getLogger("runtime")


class HomeAssistantError(Exception):
    """A Home Assistant call could not run."""


class CallRefused(HomeAssistantError):  # noqa: N818
    """A rule of the connection refused a call."""


@dataclass(frozen=True)
class State:
    """The state of one entity."""

    state: str
    attributes: dict[str, Any]
    last_changed: datetime
    last_updated: datetime


@dataclass(frozen=True)
class StateChange:
    """The event of a Home Assistant state trigger.

    `old` is None for a new entity and `new` is None for a removed one. `replayed` is
    true when the change comes from a reconnect and sums up the whole gap.
    """

    entity_id: str
    old: State | None
    new: State | None
    replayed: bool = False


@dataclass
class _Compact:
    """An entity as Home Assistant sends it, with timestamps as in the wire format."""

    state: str
    attributes: dict[str, Any]
    changed: float | None
    updated: float | None

    def expand(self) -> State:
        changed = self.changed if self.changed is not None else self.updated
        updated = self.updated if self.updated is not None else self.changed
        return State(
            self.state,
            copy.deepcopy(self.attributes),
            datetime.fromtimestamp(changed or 0.0, UTC),
            datetime.fromtimestamp(updated or 0.0, UTC),
        )


def _from_wire(entity: dict[str, Any]) -> _Compact:
    return _Compact(
        str(entity.get("s", "")), dict(entity.get("a") or {}), entity.get("lc"), entity.get("lu")
    )


def _apply_change(compact: _Compact, change: dict[str, Any]) -> None:
    added = change.get("+") or {}
    removed = change.get("-") or {}
    if "s" in added:
        compact.state = str(added["s"])
    if "a" in added:
        compact.attributes.update(added["a"])
    for name in removed.get("a") or []:
        compact.attributes.pop(name, None)
    if "lc" in added:
        compact.changed = added["lc"]
        compact.updated = None
    if "lu" in added:
        compact.updated = added["lu"]


@dataclass(frozen=True)
class Secret:
    """The content of the Home Assistant Secret."""

    url: str
    token: str

    @classmethod
    def read(cls, directory: Path) -> "Secret":
        """Read the Secret files."""
        values = {
            name: (directory / name).read_text(encoding="utf-8").strip()
            for name in ("type", "url", "token")
        }
        if values["type"] != "home-assistant":
            raise ValueError("the Secret type is not home-assistant")
        return cls(values["url"], values["token"])

    @property
    def websocket_url(self) -> str:
        """The WebSocket endpoint that belongs to `url`."""
        base = self.url.rstrip("/")
        for plain, socket in (("https://", "wss://"), ("http://", "ws://")):
            if base.startswith(plain):
                return f"{socket}{base.removeprefix(plain)}/api/websocket"
        raise ValueError("the Secret url must start with http:// or https://")


def _is_private_host(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith((".svc", ".cluster.local", ".local", ".internal"))
    return address.is_private or address.is_loopback


class AuthenticationError(Exception):
    """Home Assistant refused the token."""


@dataclass
class HomeAssistantConnection:
    """One WebSocket session that reconnects until it is closed."""

    config: Config
    access: HomeAssistantAccess
    changed: Callable[[bool], None]
    limiter: RateLimiter = field(default_factory=lambda: RateLimiter(CALL_RATE, CALL_BURST))
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    states: dict[str, State] = field(default_factory=dict)
    on_state: Callable[[StateChange], None] | None = None

    def __post_init__(self) -> None:
        """Set up the state that a session changes."""
        self._socket: ClientConnection | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = _SUBSCRIPTION_ID
        self._compact: dict[str, _Compact] = {}
        self._closing = asyncio.Event()
        self._seen = False

    def state(self, entity_id: str) -> State | None:
        """Return the last state from memory. Raises for an entity that is not declared."""
        if entity_id not in self.access.entities:
            raise HomeAssistantError(f"{entity_id!r} is not in connections.home-assistant.entities")
        return self.states.get(entity_id)

    def _check(self, service: str, entity_id: object, data: dict[str, Any] | None) -> list[str]:
        if service not in self.access.services:
            raise CallRefused(f"{service!r} is not in connections.home-assistant.services")
        for key in _TARGET_KEYS:
            if data and key in data:
                raise CallRefused(f"data must not have {key}; use entity_id for the target")
        if entity_id is None:
            return []
        ids = [entity_id] if isinstance(entity_id, str) else entity_id
        if not isinstance(ids, list | tuple) or not ids or not all(isinstance(i, str) for i in ids):
            raise CallRefused("entity_id must be an entity ID or a list of entity IDs")
        for item in ids:
            if item not in self.access.entities:
                raise CallRefused(f"{item!r} is not in connections.home-assistant.entities")
        return list(ids)

    async def call(
        self,
        service: str,
        entity_id: str | list[str] | tuple[str, ...] | None = None,
        data: dict[str, Any] | None = None,
        response: bool = False,
    ) -> Any:
        """Apply the call rules, then call the service.

        Raises `CallRefused` when a rule refuses the call, and `HomeAssistantError`
        when the connection is missing or lost, the wait times out, or Home Assistant
        refuses the call. Returns the service response when `response` is true.
        """
        targets = self._check(service, entity_id, data)
        if not self.limiter.allow():
            raise CallRefused("over the call rate limit")
        domain, _, name = service.partition(".")
        message: dict[str, Any] = {
            "type": "call_service",
            "domain": domain,
            "service": name,
            "service_data": data or {},
            "return_response": response,
        }
        if targets:
            message["target"] = {"entity_id": targets}
        try:
            async with asyncio.timeout(_CONNECT_WAIT_SECONDS):
                await self.connected.wait()
        except TimeoutError as error:
            raise HomeAssistantError(
                f"no Home Assistant connection after {_CONNECT_WAIT_SECONDS:g} seconds"
            ) from error
        socket = self._socket
        if socket is None:
            raise HomeAssistantError("the Home Assistant connection is not up")
        identifier = self._next_id = self._next_id + 1
        waiting: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[identifier] = waiting
        try:
            await socket.send(json.dumps({**message, "id": identifier}))
            async with asyncio.timeout(_RESPONSE_SECONDS):
                result = await waiting
        except TimeoutError as error:
            raise HomeAssistantError(
                f"no answer from Home Assistant after {_RESPONSE_SECONDS:g} seconds"
            ) from error
        except websockets.WebSocketException as error:
            raise HomeAssistantError("the Home Assistant connection failed") from error
        finally:
            self._pending.pop(identifier, None)
        return (result or {}).get("response") if response else None

    def close(self) -> None:
        """Disconnect and stop reconnecting."""
        self._closing.set()

    def _result(self, message: dict[str, Any]) -> None:
        waiting = self._pending.get(message.get("id", -1))
        if waiting is None or waiting.done():
            return
        if message.get("success"):
            waiting.set_result(message.get("result"))
        else:
            code = (message.get("error") or {}).get("code", "unknown")
            waiting.set_exception(HomeAssistantError(f"Home Assistant refused the call: {code}"))

    def _event(self, event: dict[str, Any], first: bool) -> None:
        before = self.states
        if first:
            self._compact = {}
        touched = set(event.get("r") or [])
        for entity_id, entity in (event.get("a") or {}).items():
            if entity_id in self.access.entities:
                self._compact[entity_id] = _from_wire(entity)
                touched.add(entity_id)
        for entity_id, change in (event.get("c") or {}).items():
            if entity_id in self._compact:
                _apply_change(self._compact[entity_id], change)
                touched.add(entity_id)
        for entity_id in event.get("r") or []:
            self._compact.pop(entity_id, None)
        self.states = {entity_id: c.expand() for entity_id, c in self._compact.items()}
        if first:
            # The first session has no memory to compare with.
            if self._seen:
                self._deliver(before, sorted(set(before) | set(self.states)), replayed=True)
            self._seen = True
        else:
            self._deliver(before, sorted(touched), replayed=False)

    def _deliver(self, before: dict[str, State], entity_ids: list[str], replayed: bool) -> None:
        if self.on_state is None:
            return
        for entity_id in entity_ids:
            old, new = before.get(entity_id), self.states.get(entity_id)
            if old is None and new is None:
                continue
            if (
                replayed
                and old
                and new
                and (old.state, old.last_changed)
                == (
                    new.state,
                    new.last_changed,
                )
            ):
                continue
            self.on_state(StateChange(entity_id, old, new, replayed))

    async def _authenticate(self, socket: ClientConnection, token: str) -> None:
        hello = json.loads(await socket.recv())
        if hello.get("type") != "auth_required":
            raise ValueError("Home Assistant did not ask for authentication")
        await socket.send(json.dumps({"type": "auth", "access_token": token}))
        answer = json.loads(await socket.recv())
        if answer.get("type") != "auth_ok":
            raise AuthenticationError("Home Assistant refused the token")

    async def _serve(self, socket: ClientConnection) -> None:
        self._socket = socket
        subscribe = {
            "id": _SUBSCRIPTION_ID,
            "type": "subscribe_entities",
            "entity_ids": sorted(self.access.entities),
        }
        await socket.send(json.dumps(subscribe))
        first = True
        try:
            async for raw in socket:
                message = json.loads(raw)
                kind = message.get("type")
                if kind == "result" and message.get("id") == _SUBSCRIPTION_ID:
                    if not message.get("success"):
                        raise ValueError("Home Assistant refused subscribe_entities")
                elif kind == "result":
                    self._result(message)
                elif kind == "event" and message.get("id") == _SUBSCRIPTION_ID:
                    self._event(message.get("event") or {}, first)
                    if first:
                        first = False
                        self.connected.set()
                        self.changed(True)
                        logger.info("connected to Home Assistant")
        finally:
            self._socket = None
            self.connected.clear()
            self.changed(False)
            for waiting in self._pending.values():
                if not waiting.done():
                    waiting.set_exception(HomeAssistantError("the Home Assistant connection ended"))

    async def _session(self) -> None:
        secret = Secret.read(self.config.home_assistant_secret_dir)
        if secret.websocket_url.startswith("ws://") and not _is_private_host(secret.url):
            logger.warning(
                "the Home Assistant url is http:// to a public host; the token is not encrypted"
            )
        async with websockets.connect(
            secret.websocket_url, open_timeout=_CONNECT_WAIT_SECONDS, max_size=16 * 2**20
        ) as socket:
            await self._authenticate(socket, secret.token)
            serving = asyncio.create_task(self._serve(socket))
            closing = asyncio.create_task(self._closing.wait())
            try:
                await asyncio.wait([serving, closing], return_when=asyncio.FIRST_COMPLETED)
                if serving.done():
                    serving.result()
            finally:
                for task in (serving, closing):
                    task.cancel()
                await asyncio.gather(serving, closing, return_exceptions=True)

    async def run(self) -> None:
        """Keep the session up until `close` is called."""
        delay = 1.0
        while not self._closing.is_set():
            started = time.monotonic()
            try:
                await self._session()
            except FileNotFoundError as error:
                logger.warning("waiting for a mounted file: %s is missing", error.filename)
            except AuthenticationError as error:
                logger.warning("Home Assistant connection failed: %s", error)
            except (websockets.WebSocketException, OSError, ValueError, TimeoutError) as error:
                logger.warning("Home Assistant connection failed: %s", type(error).__name__)
            if time.monotonic() - started >= _STABLE_SECONDS:
                delay = 1.0
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._closing.wait()
            delay = min(delay * 2, _MAX_RETRY_SECONDS)
