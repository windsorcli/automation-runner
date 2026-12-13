import asyncio
import contextlib
import json
import ssl
import types
from pathlib import Path
from typing import Any

import aiomqtt
import pytest

from automation_runner.config import Config, MqttAccess
from automation_runner.connection import (
    Connection,
    Credentials,
    PublishError,
    RateLimiter,
    encode,
    is_duplicate,
    tls_context,
)
from automation_runner.status import Status


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, bool]] = []

    async def publish(self, topic: str, data: bytes, qos: int, retain: bool) -> None:
        assert qos == 1
        self.sent.append((topic, data, retain))


def publish(config: Config, *calls: tuple[str, Any, bool]) -> tuple[list[bool], FakeClient, Status]:
    async def run() -> tuple[list[bool], FakeClient, Status]:
        assert config.mqtt
        status = Status("hash", "1.2.3")
        connection = Connection(config, config.mqtt, status, lambda _: None, lambda _: None)
        client = FakeClient()
        connection._client = client  # type: ignore[assignment]
        connection.connected.set()
        return [await connection.publish(*call) for call in calls], client, status

    return asyncio.run(run())


def test_publishes_declared_and_own_topics(config: Config) -> None:
    results, client, status = publish(
        config,
        ("lights/hall/set", {"state": "OFF"}, False),
        ("automations-hall-lights/last", "now", True),
    )
    assert results == [True, True]
    assert client.sent == [
        ("lights/hall/set", b'{"state": "OFF"}', False),
        ("automations-hall-lights/last", b"now", True),
    ]
    assert status.state == "starting"


@pytest.mark.parametrize(
    ("topic", "retain", "error"),
    [
        ("doors/front/set", False, "PublishRefused"),
        ("lights/+/set", False, "PublishRefused"),
        ("automations-other/x", False, "PublishRefused"),
        ("lights/hall/set", True, "RetainRefused"),
        ("automations-hall-lights/state/scene", True, "PublishRefused"),
        ("automations-hall-lights/state/scene", False, "PublishRefused"),
    ],
)
def test_refuses_a_publish(config: Config, topic: str, retain: bool, error: str) -> None:
    results, client, status = publish(config, (topic, "x", retain))
    assert results == [False]
    assert client.sent == []
    assert status.error == {"class": error, "handler": None}


def test_publish_state_sends_a_retained_message_under_the_state_root(config: Config) -> None:
    async def run() -> tuple[bool, FakeClient]:
        assert config.mqtt
        connection = Connection(
            config, config.mqtt, Status("hash", "1"), lambda _: None, lambda _: None
        )
        client = FakeClient()
        connection._client = client  # type: ignore[assignment]
        connection.connected.set()
        return await connection.publish_state("automations-hall-lights/state/k", b"1", True), client

    sent, client = asyncio.run(run())
    assert sent
    assert client.sent == [("automations-hall-lights/state/k", b"1", True)]


def test_publish_state_uses_the_rate_limit(config: Config) -> None:
    async def run() -> list[bool]:
        assert config.mqtt
        status = Status("hash", "1")
        connection = Connection(config, config.mqtt, status, lambda _: None, lambda _: None)
        client = FakeClient()
        connection._client = client  # type: ignore[assignment]
        connection.connected.set()
        connection.limiter = RateLimiter(rate=0, burst=1)
        topic = "automations-hall-lights/state/k"
        results = [await connection.publish_state(topic, b"1", True) for _ in range(2)]
        assert status.error == {"class": "RateLimited", "handler": None}
        return results

    assert asyncio.run(run()) == [True, False]


def test_drops_messages_over_the_rate_limit(config: Config) -> None:
    results, client, status = publish(config, *[("lights/a/set", "x", False)] * 51)
    assert results == [True] * 50 + [False]
    assert len(client.sent) == 50
    assert status.error == {"class": "RateLimited", "handler": None}


class FailingClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def publish(self, topic: str, data: bytes, qos: int, retain: bool) -> None:
        raise self.error


def connection_with(config: Config, client: object | None, connected: bool) -> Connection:
    assert config.mqtt
    connection = Connection(
        config, config.mqtt, Status("hash", "1.2.3"), lambda _: None, lambda _: None
    )
    connection._client = client  # type: ignore[assignment]
    if connected:
        connection.connected.set()
    return connection


def test_publish_raises_without_a_connection(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("automation_runner.connection._CONNECT_WAIT_SECONDS", 0.01)
    connection = connection_with(config, None, connected=False)
    with pytest.raises(PublishError, match="no broker connection"):
        asyncio.run(connection.publish("lights/a/set", "x", False))


def test_publish_raises_when_the_connection_is_gone(config: Config) -> None:
    connection = connection_with(config, None, connected=True)
    with pytest.raises(PublishError, match="connection failed"):
        asyncio.run(connection.publish("lights/a/set", "x", False))


def test_publish_raises_when_the_connection_is_lost(config: Config) -> None:
    client = FailingClient(aiomqtt.MqttError("connection lost"))
    connection = connection_with(config, client, connected=True)
    with pytest.raises(PublishError, match="connection lost"):
        asyncio.run(connection.publish("lights/a/set", "x", False))


def test_publish_raises_when_the_broker_refuses(config: Config) -> None:
    client = FailingClient(aiomqtt.MqttCodeError(135, "Could not publish message"))
    connection = connection_with(config, client, connected=True)
    with pytest.raises(PublishError, match="135"):
        asyncio.run(connection.publish("lights/a/set", "x", False))


def test_rate_limiter_refills() -> None:
    now = [0.0]
    limiter = RateLimiter(rate=10, burst=2, clock=lambda: now[0])
    assert [limiter.allow(), limiter.allow(), limiter.allow()] == [True, True, False]
    now[0] = 0.1
    assert [limiter.allow(), limiter.allow()] == [True, False]


def test_encodes_values() -> None:
    assert encode(b"\x00") == b"\x00"
    assert encode("é") == "é".encode()
    assert json.loads(encode([1, None])) == [1, None]


def test_a_state_message_is_never_a_duplicate(config: Config) -> None:
    async def run() -> list[bool]:
        assert config.mqtt
        seen: list[bool] = []
        connection = Connection(
            config,
            config.mqtt,
            Status("hash", "1"),
            lambda d: seen.append(d.duplicate),
            lambda _: None,
        )
        connection.access = MqttAccess(
            ("automations-hall-lights/#", "automations-hall-lights/+/+"), ()
        )
        topic = "automations-hall-lights/state/k"
        message = types.SimpleNamespace(
            topic=topic,
            payload=b"1",
            qos=1,
            mid=1,
            retain=True,
            properties=types.SimpleNamespace(SubscriptionIdentifier=[2]),
        )

        class Client:
            @property
            def messages(self) -> Any:
                async def gen() -> Any:
                    yield message

                return gen()

        await connection._receive(Client())  # type: ignore[arg-type]
        return seen

    assert asyncio.run(run()) == [False]


def test_counts_one_copy_of_an_overlapping_message() -> None:
    declared = ("a/#", "a/+")
    assert not is_duplicate(declared, "a/1", [1], set())
    assert is_duplicate(declared, "a/1", [2], set())
    assert not is_duplicate(declared, "a/1/2", [2], set())
    assert not is_duplicate(declared, "a/1", [], set())
    assert not is_duplicate(declared, "a/1", [2], {1})


def test_reads_the_secret_files(tmp_path: Path) -> None:
    for name, value in {"host": "broker", "port": "1883", "username": "u", "password": "p"}.items():
        (tmp_path / name).write_text(value)
    assert Credentials.read(tmp_path) == Credentials("broker", 1883, "u", "p")


def test_a_session_that_fails_at_once_does_not_reset_the_backoff(config: Config) -> None:
    async def run() -> int:
        assert config.mqtt
        connection = Connection(
            config, config.mqtt, Status("hash", "1"), lambda _: None, lambda _: None
        )
        attempts = 0

        async def serve(client: object) -> None:
            nonlocal attempts
            attempts += 1
            raise aiomqtt.MqttError("subscribe failed")

        connection._new_client = lambda: contextlib.nullcontext()  # type: ignore
        connection._serve = serve  # type: ignore[method-assign]
        running = asyncio.create_task(connection.run())
        # Attempts at 0 s and 1 s; the next one is at 3 s.
        await asyncio.sleep(2.5)
        connection.close()
        await running
        return attempts

    assert asyncio.run(run()) == 2


def test_status_holds_the_error_class_only() -> None:
    status = Status("abc", "1.2.3")
    status.failed("KeyError")
    status.running()
    body = json.loads(status.payload())
    assert body.pop("last_error")["class"] == "KeyError"
    assert body == {
        "state": "error",
        "error": {"class": "KeyError", "handler": None},
        "restart": None,
        "code_sha256": "abc",
        "runtime": "python",
        "version": "1.2.3",
    }


def test_trusts_only_the_given_ca(certificates: Path) -> None:
    context = tls_context(certificates / "ca.crt")
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname
    assert [ca["subject"] for ca in context.get_ca_certs()] == [((("commonName", "ca"),),)]


def test_refuses_a_missing_or_empty_ca_file(tmp_path: Path) -> None:
    path = tmp_path / "ca.crt"
    with pytest.raises(FileNotFoundError) as missing:
        tls_context(path)
    assert missing.value.filename == str(path)
    path.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        tls_context(path)
