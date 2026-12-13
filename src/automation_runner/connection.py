"""The MQTT session and the publish rules."""

import asyncio
import contextlib
import json
import logging
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiomqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from automation_runner import topics
from automation_runner.config import Config, MqttAccess
from automation_runner.status import Status

SESSION_EXPIRY_SECONDS = 60
PUBLISH_RATE = 10.0
PUBLISH_BURST = 50
_CONNECT_WAIT_SECONDS = 10.0
_MAX_RETRY_SECONDS = 30.0
_STABLE_SECONDS = 60.0

logger = logging.getLogger("runtime")


class PublishError(Exception):
    """The runtime could not deliver a message to the broker."""


class RateLimiter:
    """A token bucket."""

    def __init__(
        self,
        rate: float = PUBLISH_RATE,
        burst: int = PUBLISH_BURST,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start with a full bucket."""
        self.rate = rate
        self.burst = burst
        self.clock = clock
        self.tokens = float(burst)
        self.updated = clock()

    def allow(self) -> bool:
        """Take one token if there is one."""
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


@dataclass(frozen=True)
class Credentials:
    """The content of the MQTT Secret."""

    host: str
    port: int
    username: str
    password: str

    @classmethod
    def read(cls, directory: Path) -> "Credentials":
        """Read the Secret files."""
        values = {
            name: (directory / name).read_text(encoding="utf-8")
            for name in ("host", "port", "username", "password")
        }
        return cls(values["host"], int(values["port"]), values["username"], values["password"])


def tls_context(ca_file: Path | None) -> ssl.SSLContext:
    """Verify the broker against `ca_file` only, or the public CAs without one."""
    # Errors from the ssl module do not name the file, so read it first.
    if ca_file is not None and not ca_file.read_bytes().strip():
        raise ValueError(f"the CA file {ca_file} is empty")
    return ssl.create_default_context(cafile=ca_file)


@dataclass(frozen=True)
class Delivery:
    """A received message and how to acknowledge it."""

    topic: str
    payload: bytes
    session: int
    qos: int
    mid: int
    duplicate: bool = False
    retain: bool = False


def is_duplicate(
    declared: tuple[str, ...], topic: str, identifiers: list[int], refused: set[int]
) -> bool:
    """Tell whether this is an extra copy of a message from overlapping filters."""
    # The broker sends one copy for each filter; only the first filter's copy counts.
    matching = [
        index
        for index, f in enumerate(declared, 1)
        if index not in refused and topics.matches(f, topic)
    ]
    return len(matching) > 1 and bool(identifiers) and matching[0] not in identifiers


def encode(payload: Any) -> bytes:
    """Turn a payload value into bytes."""
    if isinstance(payload, bytes | bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode()
    return json.dumps(payload, allow_nan=False).encode()


class Connection:
    """One persistent session that reconnects until it is closed."""

    def __init__(
        self,
        config: Config,
        access: MqttAccess,
        status: Status,
        deliver: Callable[[Delivery], None],
        changed: Callable[[bool], None],
    ) -> None:
        """Take the callbacks for received messages and for connect or disconnect."""
        self.config = config
        self.access = access
        self.status = status
        self.deliver = deliver
        self.changed = changed
        self.root = f"{config.identity}/#"
        self.status_topic = f"{config.identity}/status"
        self.state_prefix = f"{config.identity}/state/"
        self.limiter = RateLimiter()
        self.session = 0
        self.connected = asyncio.Event()
        self.subscribing = True
        self.state_subscribed = False
        self.extra_filters: tuple[str, ...] = ()
        self.control_prefix = f"{config.identity}/control/"
        self._client: aiomqtt.Client | None = None
        self._refused: set[int] = set()
        self._closing = asyncio.Event()
        self._status_dirty = asyncio.Event()
        status.on_change = self._status_dirty.set

    async def publish(self, topic: str, payload: Any, retain: bool) -> bool:
        """Apply the publish rules, then send at QoS 1.

        Returns False when a rule refuses the message. Raises `PublishError` when the
        connection is missing or lost, the wait times out, or the broker refuses.
        """
        own = topics.covers(self.root, topic)
        if not topics.is_valid_topic(topic) or not (
            own or any(topics.covers(granted, topic) for granted in self.access.publish)
        ):
            logger.error("publish refused: topic %r is not in connections.mqtt.publish", topic)
            self.status.failed("PublishRefused")
            return False
        if topic.startswith(self.state_prefix):
            logger.error("publish refused: %s is for the state module", self.state_prefix)
            self.status.failed("PublishRefused")
            return False
        if retain and not own:
            logger.error("publish refused: retain is only for %s, not %r", self.root, topic)
            self.status.failed("RetainRefused")
            return False
        return await self._send(topic, encode(payload), retain)

    async def publish_state(self, topic: str, data: bytes, retain: bool) -> bool:
        """Send a message through the rate limit only; the state and controls modules call this."""
        return await self._send(topic, data, retain)

    async def _send(self, topic: str, data: bytes, retain: bool) -> bool:
        if not self.limiter.allow():
            logger.error("message dropped: over the publish rate limit, topic %r", topic)
            self.status.failed("RateLimited")
            return False
        try:
            async with asyncio.timeout(_CONNECT_WAIT_SECONDS):
                await self.connected.wait()
            if self._client is None:
                raise aiomqtt.MqttError("not connected")
            await self._client.publish(topic, data, qos=1, retain=retain)
        except TimeoutError as error:
            raise PublishError(
                f"no broker connection after {_CONNECT_WAIT_SECONDS:g} seconds"
            ) from error
        except aiomqtt.MqttError as error:
            raise PublishError(f"the broker connection failed: {error}") from error
        return True

    def ack(self, delivery: Delivery) -> None:
        """Acknowledge a message, if its connection is still the current one."""
        if self._client is not None and delivery.session == self.session and delivery.qos:
            self._client._client.ack(delivery.mid, delivery.qos)

    def close(self) -> None:
        """Disconnect and stop reconnecting; the broker keeps the session."""
        self._closing.set()

    def _new_client(self) -> aiomqtt.Client:
        credentials = Credentials.read(self.config.secret_dir)
        properties = Properties(PacketTypes.CONNECT)  # type: ignore[no-untyped-call]
        properties.SessionExpiryInterval = SESSION_EXPIRY_SECONDS
        client = aiomqtt.Client(
            credentials.host,
            self.config.mqtt_port or credentials.port,
            tls_context=tls_context(self.config.mqtt_ca_file) if self.config.mqtt_tls else None,
            username=credentials.username,
            password=credentials.password,
            identifier=self.config.identity,
            protocol=aiomqtt.ProtocolVersion.V5,
            clean_start=False,
            properties=properties,
            keepalive=30,
            # The broker sends this when the connection ends without a disconnect.
            will=aiomqtt.Will(self.status_topic, self.status.offline(), qos=1, retain=True),
        )
        # Unacknowledged messages come again after a reload, so none is lost.
        client._client.manual_ack_set(True)
        return client

    async def _publish_status(self, client: aiomqtt.Client) -> None:
        while True:
            await self._status_dirty.wait()
            self._status_dirty.clear()
            await client.publish(self.status_topic, self.status.payload(), qos=1, retain=True)

    async def _publish_offline(
        self, client: aiomqtt.Client, tasks: list[asyncio.Task[None]]
    ) -> None:
        # A clean disconnect discards the will.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(aiomqtt.MqttError):
            await client.publish(self.status_topic, self.status.offline(), qos=1, retain=True)

    async def _subscribe(self, client: aiomqtt.Client) -> None:
        self._refused = set()
        for index, topic_filter in enumerate(self.access.subscribe, 1):
            properties = Properties(PacketTypes.SUBSCRIBE)  # type: ignore[no-untyped-call]
            properties.SubscriptionIdentifier = index
            codes = await client.subscribe(topic_filter, qos=1, properties=properties)
            if any(getattr(code, "value", code) >= 128 for code in codes):
                self._refused.add(index)
                logger.error("the broker refused the subscription to %r", topic_filter)
                self.status.failed("SubscriptionRefused")
        codes = await client.subscribe(f"{self.state_prefix}#", qos=1)
        self.state_subscribed = not any(getattr(code, "value", code) >= 128 for code in codes)
        if not self.state_subscribed:
            logger.error("the broker refused the subscription to the state topics")
            self.status.failed("SubscriptionRefused")
        for topic_filter in self.extra_filters:
            codes = await client.subscribe(topic_filter, qos=1)
            if any(getattr(code, "value", code) >= 128 for code in codes):
                logger.error("the broker refused the subscription to %r", topic_filter)
                self.status.failed("SubscriptionRefused")

    async def _receive(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            topic = str(message.topic)
            payload = message.payload if isinstance(message.payload, bytes) else b""
            identifiers = getattr(message.properties, "SubscriptionIdentifier", [])
            internal = topic.startswith((self.state_prefix, self.control_prefix))
            duplicate = not internal and is_duplicate(
                self.access.subscribe, topic, identifiers, self._refused
            )
            self.deliver(
                Delivery(
                    topic,
                    payload,
                    self.session,
                    message.qos,
                    message.mid,
                    duplicate,
                    message.retain,
                )
            )

    async def _serve(self, client: aiomqtt.Client) -> None:
        self.session += 1
        self._client = client
        self._status_dirty.set()
        tasks = [
            asyncio.create_task(self._receive(client)),
            asyncio.create_task(self._publish_status(client)),
        ]
        closing = asyncio.create_task(self._closing.wait())
        try:
            await self._subscribe(client)
            self.connected.set()
            self.changed(True)
            logger.info("connected to the broker")
            done, _ = await asyncio.wait([*tasks, closing], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if closing in done:
                await self._publish_offline(client, tasks)
        finally:
            self.connected.clear()
            self.changed(False)
            for task in [*tasks, closing]:
                task.cancel()
            await asyncio.gather(*tasks, closing, return_exceptions=True)

    async def run(self) -> None:
        """Keep the session up until `close` is called."""
        delay = 1.0
        while not self._closing.is_set():
            connected_at: float | None = None
            try:
                async with self._new_client() as client:
                    connected_at = time.monotonic()
                    await self._serve(client)
            except FileNotFoundError as error:
                logger.warning("waiting for a mounted file: %s is missing", error.filename)
            except (aiomqtt.MqttError, OSError, ValueError) as error:
                logger.warning("MQTT connection failed: %s", error)
            finally:
                self._client = None
            if connected_at is not None and time.monotonic() - connected_at >= _STABLE_SECONDS:
                delay = 1.0
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._closing.wait()
            delay = min(delay * 2, _MAX_RETRY_SECONDS)
