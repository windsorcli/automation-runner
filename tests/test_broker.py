"""Tests against a real Mosquitto broker.

The tests use the `mosquitto` program, or the image in `AUTOMATION_TEST_BROKER_IMAGE`.
"""

import asyncio
import base64
import dataclasses
import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import aiomqtt
import pytest

from automation_runner import triggers
from automation_runner.config import Config, MqttAccess
from automation_runner.connection import Connection
from automation_runner.status import Status
from automation_runner.worker import Worker

IMAGE = os.environ.get("AUTOMATION_TEST_BROKER_IMAGE")
MOSQUITTO = shutil.which("mosquitto") or shutil.which("mosquitto", path="/usr/sbin")

pytestmark = pytest.mark.skipif(not (IMAGE or MOSQUITTO), reason="no Mosquitto broker")

ACL = """
user automations-hall-lights
topic write automations-hall-lights/#
topic read automations-hall-lights/state/#
topic read sensors/#
topic write lights/#
user admin
topic readwrite #
"""

ROUTINE = """
from automation_runner import mqtt


@mqtt.on("sensors/+/action")
async def dim(event: mqtt.Message) -> None:
    await mqtt.publish("lights/hall/set", {"got": event.payload})
"""


def password_line(user: str, password: str) -> str:
    salt = os.urandom(12)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 101, 64)
    encoded = (base64.b64encode(part).decode() for part in (salt, digest))
    return "{}:$7$101${}${}\n".format(user, *encoded)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture(scope="module")
def tls_port() -> int:
    return free_port()


@pytest.fixture(scope="module")
def broker(
    tmp_path_factory: pytest.TempPathFactory, certificates: Path, tls_port: int
) -> Iterator[int]:
    directory = tmp_path_factory.mktemp("broker")
    port = free_port()
    listen = "1883" if IMAGE else f"{port} 127.0.0.1"
    tls_listen = "8883" if IMAGE else f"{tls_port} 127.0.0.1"
    for name in ("server.crt", "server.key"):
        shutil.copy(certificates / name, directory / name)
    root = "/broker" if IMAGE else str(directory)
    (directory / "passwd").write_text(
        password_line("automations-hall-lights", "pw") + password_line("admin", "pw")
    )
    (directory / "acl").write_text(ACL)
    (directory / "mosquitto.conf").write_text(
        f"allow_anonymous false\npassword_file {root}/passwd\n"
        f"acl_file {root}/acl\nlistener {listen}\n"
        f"listener {tls_listen}\ncertfile {root}/server.crt\nkeyfile {root}/server.key\n"
    )
    for path in (directory, *directory.iterdir()):
        path.chmod(0o755)
    if IMAGE:
        command = ["docker", "run", "--rm", "-p", f"127.0.0.1:{port}:1883"]
        command += ["-p", f"127.0.0.1:{tls_port}:8883"]
        command += ["-v", f"{directory}:/broker", IMAGE, "mosquitto", "-c"]
    else:
        command = [str(MOSQUITTO), "-c"]
    process = subprocess.Popen([*command, f"{root}/mosquitto.conf"])  # noqa: S603
    try:
        wait_for_broker(port)
        yield port
    finally:
        process.terminate()
        process.wait(30)


def admin(port: int) -> aiomqtt.Client:
    return aiomqtt.Client(
        "127.0.0.1",
        port,
        username="admin",
        password="pw",  # noqa: S106
        protocol=aiomqtt.ProtocolVersion.V5,
    )


def discard_session(port: int, identifier: str) -> aiomqtt.Client:
    return aiomqtt.Client(
        "127.0.0.1",
        port,
        username="admin",
        password="pw",  # noqa: S106
        identifier=identifier,
        protocol=aiomqtt.ProtocolVersion.V5,
        clean_start=True,
    )


def wait_for_broker(port: int) -> None:
    async def connect() -> None:
        async with admin(port):
            pass

    end = time.monotonic() + 30
    while True:
        try:
            asyncio.run(connect())
            return
        except aiomqtt.MqttError:
            assert time.monotonic() < end
            time.sleep(0.2)


@pytest.fixture
def routine(config: Config, broker: int) -> Config:
    config.secret_dir.mkdir()
    secret = {"host": "127.0.0.1", "port": str(broker), "password": "pw"}
    secret["username"] = config.identity
    for name, value in secret.items():
        (config.secret_dir / name).write_text(value)
    (config.code_dir / f"{config.routine}.py").write_text(ROUTINE)
    access = MqttAccess(("sensors/#", "sensors/+/action"), ("lights/#",))
    return dataclasses.replace(config, mqtt=access)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(15):
        while not condition():
            await asyncio.sleep(0.02)


async def collect(client: aiomqtt.Client, into: list[tuple[str, Any]]) -> None:
    async for message in client.messages:
        assert isinstance(message.payload, bytes)
        into.append((str(message.topic), json.loads(message.payload)))


def test_reacts_reports_status_and_loses_no_message_on_reload(routine: Config, broker: int) -> None:
    async def run() -> None:
        seen: list[tuple[str, Any]] = []

        def replies() -> list[Any]:
            return [payload["got"] for topic, payload in seen if topic == "lights/hall/set"]

        def states() -> list[str]:
            return [payload["state"] for topic, payload in seen if topic.endswith("/status")]

        async with admin(broker) as observer:
            await observer.subscribe("lights/#", qos=1)
            await observer.subscribe("automations-hall-lights/status", qos=1)
            listening = asyncio.create_task(collect(observer, seen))

            first = Worker(routine, "hash-1")
            running = asyncio.create_task(first.run())
            await until(lambda: first.marker.exists() and "running" in states())
            await observer.publish("sensors/hall/action", "1", qos=1)
            await until(lambda: replies() == [1])
            first.stop()
            await running

            # The broker holds this message for the persistent session.
            await observer.publish("sensors/hall/action", "2", qos=1)

            second = Worker(routine, "hash-2")
            running = asyncio.create_task(second.run())
            await until(lambda: replies() == [1, 2])
            await observer.publish("sensors/hall/action", "3", qos=1)
            await until(lambda: len(replies()) >= 3)
            await asyncio.sleep(0.5)
            second.stop()
            await running
            listening.cancel()

        # Two declared filters match each message, and the handler runs once.
        assert replies() == [1, 2, 3]
        assert second.status.state == "running"

    asyncio.run(run())


def test_waits_for_the_secret(routine: Config) -> None:
    async def run() -> None:
        password = routine.secret_dir / "password"
        password.unlink()
        worker = Worker(routine, "hash")
        running = asyncio.create_task(worker.run())
        await asyncio.sleep(0.5)
        assert not worker.marker.exists()
        password.write_text("pw")
        await until(worker.marker.exists)
        worker.stop()
        await running

    asyncio.run(run())


def test_a_routine_that_does_not_load_builds_no_backlog(routine: Config, broker: int) -> None:
    entry = routine.code_dir / f"{routine.routine}.py"

    async def run() -> None:
        seen: list[tuple[str, Any]] = []

        def states() -> list[str]:
            return [payload["state"] for topic, payload in seen if topic.endswith("/status")]

        def replies() -> list[Any]:
            return [payload["got"] for topic, payload in seen if topic == "lights/hall/set"]

        async with admin(broker) as observer:
            await observer.subscribe("lights/#", qos=1)
            await observer.subscribe("automations-hall-lights/status", qos=1)
            listening = asyncio.create_task(collect(observer, seen))

            entry.write_text("def broken(:")
            broken = Worker(routine, "bad")
            running = asyncio.create_task(broken.run())
            await until(lambda: "error" in states())
            # More than the broker sends without an acknowledgement.
            for number in range(30):
                await observer.publish("sensors/hall/action", str(number), qos=1)
            await asyncio.sleep(1)
            broken.stop()
            await running
            await until(lambda: states()[-1] == "offline")

            entry.write_text(ROUTINE)
            fixed = Worker(routine, "good")
            running = asyncio.create_task(fixed.run())
            await until(fixed.marker.exists)
            await observer.publish("sensors/hall/action", "99", qos=1)
            await until(lambda: 99 in replies())
            fixed.stop()
            await running
            listening.cancel()

        assert replies() == [99]

    asyncio.run(run())


def test_skips_retained_messages_unless_a_handler_asks(routine: Config, broker: int) -> None:
    entry = routine.code_dir / f"{routine.routine}.py"
    entry.write_text(
        ROUTINE
        + """

@mqtt.on("sensors/+/action", retained=True)
async def state(event: mqtt.Message) -> None:
    await mqtt.publish("lights/hall/state", {"got": event.payload, "retained": event.retained})
"""
    )

    async def run() -> None:
        seen: list[tuple[str, Any]] = []

        async with admin(broker) as observer:
            await observer.publish("sensors/porch/action", "5", qos=1, retain=True)
            # A session from an earlier test would also queue it as a new message.
            async with discard_session(broker, routine.identity):
                pass
            await observer.subscribe("lights/#", qos=1)
            listening = asyncio.create_task(collect(observer, seen))
            worker = Worker(routine, "hash")
            running = asyncio.create_task(worker.run())
            await until(lambda: seen)
            await asyncio.sleep(0.5)
            worker.stop()
            await running
            listening.cancel()
            await observer.publish("sensors/porch/action", b"", qos=1, retain=True)

        assert seen == [("lights/hall/state", {"got": 5, "retained": True})]

    asyncio.run(run())


def test_the_broker_reports_a_lost_worker_as_offline(routine: Config, broker: int) -> None:
    async def run() -> None:
        seen: list[tuple[str, Any]] = []

        def states() -> list[str]:
            return [payload["state"] for _, payload in seen]

        async with admin(broker) as observer:
            await observer.subscribe("automations-hall-lights/status", qos=1)
            listening = asyncio.create_task(collect(observer, seen))
            worker = Worker(routine, "hash")
            running = asyncio.create_task(worker.run())
            await until(lambda: worker.marker.exists() and "running" in states())
            seen.clear()
            # Close the socket without an MQTT disconnect, as a killed pod does.
            assert worker.connection and worker.connection._client
            sock = worker.connection._client._client.socket()
            assert isinstance(sock, socket.socket)
            sock.shutdown(socket.SHUT_RDWR)
            await until(lambda: "offline" in states())
            await until(lambda: states()[-1] == "running")
            worker.stop()
            await running
            listening.cancel()

    asyncio.run(run())


def test_connects_over_tls_when_the_ca_appears(
    routine: Config, certificates: Path, tls_port: int, tmp_path: Path
) -> None:
    ca_file = tmp_path / "ca.crt"
    # The Secret keeps the plain port, and the setting replaces it.
    secure = dataclasses.replace(routine, mqtt_tls=True, mqtt_ca_file=ca_file, mqtt_port=tls_port)

    async def run() -> None:
        worker = Worker(secure, "hash")
        running = asyncio.create_task(worker.run())
        await asyncio.sleep(0.5)
        assert not worker.marker.exists()
        shutil.copy(certificates / "ca.crt", ca_file)
        await until(worker.marker.exists)
        worker.stop()
        await running

    asyncio.run(run())


@pytest.mark.parametrize(
    ("host", "ca"),
    [("127.0.0.1", "other-ca.crt"), ("127.0.0.1", None), ("localhost", "ca.crt")],
)
def test_refuses_a_broker_it_cannot_verify(
    routine: Config, certificates: Path, tls_port: int, host: str, ca: str | None
) -> None:
    (routine.secret_dir / "host").write_text(host)
    ca_file = certificates / ca if ca else None
    secure = dataclasses.replace(routine, mqtt_tls=True, mqtt_ca_file=ca_file, mqtt_port=tls_port)
    assert secure.mqtt
    connection = Connection(
        secure, secure.mqtt, Status("hash", "1"), lambda _: None, lambda _: None
    )

    async def run() -> None:
        with pytest.raises(aiomqtt.MqttError, match="CERTIFICATE_VERIFY_FAILED"):
            async with connection._new_client():
                pass

    asyncio.run(run())


STATE_ROUTINE = """
from automation_runner import mqtt, state


async def setup():
    await mqtt.publish("lights/hall/loaded", {"keys": state.keys(), "scene": state.get("scene")})


@mqtt.on("sensors/+/action")
async def save(event: mqtt.Message) -> None:
    await state.set("scene", event.payload)
    await state.set("gone", 1)
    await state.delete("gone")
"""


def test_state_survives_a_reload(routine: Config, broker: int) -> None:
    (routine.code_dir / f"{routine.routine}.py").write_text(STATE_ROUTINE)
    topic = "automations-hall-lights/state/scene"

    async def run() -> None:
        seen: list[tuple[str, Any]] = []

        def loaded() -> list[Any]:
            return [payload for t, payload in seen if t == "lights/hall/loaded"]

        async with admin(broker) as observer:
            await observer.publish(topic, b"", qos=1, retain=True)
            await observer.subscribe("lights/#", qos=1)
            listening = asyncio.create_task(collect(observer, seen))

            first = Worker(routine, "hash-1")
            running = asyncio.create_task(first.run())
            await until(first.marker.exists)
            assert loaded() == [{"keys": [], "scene": None}]
            await observer.publish("sensors/hall/action", '{"on": [1, 2]}', qos=1)
            store = triggers.current.state
            assert store
            await until(lambda: store.keys() == ["scene"])
            first.stop()
            await running

            second = Worker(routine, "hash-2")
            running = asyncio.create_task(second.run())
            await until(second.marker.exists)
            second.stop()
            await running
            listening.cancel()
            await observer.publish(topic, b"", qos=1, retain=True)

        assert loaded()[1] == {"keys": ["scene"], "scene": {"on": [1, 2]}}

    asyncio.run(run())
