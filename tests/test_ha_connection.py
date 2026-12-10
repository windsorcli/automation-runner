import asyncio
import dataclasses
import functools
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import Server, ServerConnection, serve

from automation_runner import config as config_module
from automation_runner.config import Config, HomeAssistantAccess
from automation_runner.ha_connection import (
    CallRefused,
    HomeAssistantConnection,
    HomeAssistantError,
    Secret,
)

TOKEN = "s3cret-token"  # noqa: S105
SERVICES = frozenset({"light.turn_on", "light.turn_off", "weather.get_forecasts"})
ENTITIES = frozenset({"light.hall", "sensor.temp"})
FIRST = {
    "a": {
        "light.hall": {"s": "off", "a": {"brightness": 10, "mode": "x"}, "c": 100.0, "lu": 100.0},
        "sensor.temp": {"s": "20", "a": {}, "lc": 50.0},
    }
}


class Fake:
    """A Home Assistant that records what it receives."""

    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self.tokens: list[str] = []
        self.accept = True
        self.first: dict[str, Any] = FIRST
        self.connections = 0
        self.sockets: list[ServerConnection] = []
        self.server: Server | None = None
        self.handle: Callable[[ServerConnection, dict[str, Any]], Awaitable[None]] = self.answer

    async def answer(self, socket: ServerConnection, message: dict[str, Any]) -> None:
        if message["type"] == "call_service":
            if message["service"] == "fail":
                reply: dict[str, Any] = {"success": False, "error": {"code": "not_found"}}
            else:
                reply = {"success": True, "result": {"response": {"ok": True}}}
            await socket.send(json.dumps({"id": message["id"], "type": "result", **reply}))

    async def serve(self, socket: ServerConnection) -> None:
        self.connections += 1
        self.sockets.append(socket)
        await socket.send(json.dumps({"type": "auth_required"}))
        auth = json.loads(await socket.recv())
        self.tokens.append(auth["access_token"])
        if not self.accept:
            await socket.send(json.dumps({"type": "auth_invalid"}))
            return
        await socket.send(json.dumps({"type": "auth_ok"}))
        async for raw in socket:
            message = json.loads(raw)
            self.received.append(message)
            if message["type"] == "subscribe_entities":
                await socket.send(
                    json.dumps({"id": message["id"], "type": "result", "success": True})
                )
                await socket.send(
                    json.dumps({"id": message["id"], "type": "event", "event": self.first})
                )
            else:
                await self.handle(socket, message)

    async def push(self, event: dict[str, Any]) -> None:
        await self.sockets[-1].send(json.dumps({"id": 1, "type": "event", "event": event}))


@pytest.fixture
def fake() -> Fake:
    return Fake()


def arun(test: Callable[..., Awaitable[None]]) -> Callable[..., None]:
    """Run an async test; start the fake server first when the test uses one."""

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        async def run() -> None:
            state = kwargs.get("fake")
            if state is None:
                await test(*args, **kwargs)
                return
            async with serve(state.serve, "127.0.0.1", 0) as server:
                state.server = server
                await test(*args, **kwargs)

        asyncio.run(run())

    return wrapper


def port(server: Server) -> int:
    return int(next(iter(server.sockets)).getsockname()[1])


def write_secret(directory: Path, server: Server, token: str = TOKEN) -> None:
    directory.mkdir(exist_ok=True)
    (directory / "type").write_text("home-assistant\n")
    (directory / "url").write_text(f"http://127.0.0.1:{port(server)}\n")
    (directory / "token").write_text(token + "\n")


def make(
    config: Config, tmp_path: Path, changes: list[bool] | None = None
) -> HomeAssistantConnection:
    directory = tmp_path / "ha"
    configured = dataclasses.replace(config, home_assistant_secret_dir=directory)
    sink = changes if changes is not None else []
    return HomeAssistantConnection(configured, HomeAssistantAccess(SERVICES, ENTITIES), sink.append)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def up(connection: HomeAssistantConnection) -> asyncio.Task[None]:
    task = asyncio.create_task(connection.run())
    async with asyncio.timeout(5):
        await connection.connected.wait()
    return task


async def down(connection: HomeAssistantConnection, task: asyncio.Task[None]) -> None:
    connection.close()
    async with asyncio.timeout(5):
        await task


def env(**values: str) -> dict[str, str]:
    return {"AUTOMATION_ROUTINE": "hall-lights", **values}


def test_reads_the_home_assistant_access() -> None:
    access = {"services": ["light.turn_on"], "entities": ["light.hall"]}
    loaded = config_module.load(env(AUTOMATION_HOME_ASSISTANT=json.dumps(access)))
    assert loaded.home_assistant == HomeAssistantAccess(
        frozenset({"light.turn_on"}), frozenset({"light.hall"})
    )
    assert config_module.load(env()).home_assistant is None
    assert config_module.load(env()).home_assistant_secret_dir == Path(
        "/etc/automation/home-assistant"
    )


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        json.dumps({"services": [1]}),
        json.dumps({"services": ["Light.turn_on"]}),
        json.dumps({"services": ["light"]}),
        json.dumps({"entities": ["light.hall", "bad"]}),
        json.dumps({"services": [f"a.s{i}" for i in range(65)]}),
        json.dumps({"entities": [f"a.e{i}" for i in range(257)]}),
    ],
)
def test_refuses_a_bad_home_assistant_access(value: str) -> None:
    with pytest.raises(config_module.ConfigError):
        config_module.load(env(AUTOMATION_HOME_ASSISTANT=value))


def test_the_secret_gives_a_websocket_url(tmp_path: Path) -> None:
    for name, text in (
        ("type", "home-assistant"),
        ("url", "https://ha.local:8123/"),
        ("token", "t\n"),
    ):
        (tmp_path / name).write_text(text)
    secret = Secret.read(tmp_path)
    assert secret.token == "t"  # noqa: S105
    assert secret.websocket_url == "wss://ha.local:8123/api/websocket"
    assert Secret("http://ha:8123", "t").websocket_url == "ws://ha:8123/api/websocket"
    with pytest.raises(ValueError, match="http"):
        _ = Secret("ftp://ha", "t").websocket_url
    (tmp_path / "type").write_text("mqtt")
    with pytest.raises(ValueError, match="type"):
        Secret.read(tmp_path)


@arun
async def test_connects_after_the_first_state_message(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    state, server = fake, fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    changes: list[bool] = []
    connection = make(config, tmp_path, changes)
    task = await up(connection)
    assert state.tokens == [TOKEN]
    subscribe = state.received[0]
    assert subscribe["type"] == "subscribe_entities"
    assert subscribe["entity_ids"] == ["light.hall", "sensor.temp"]
    assert changes == [True]
    light = connection.state("light.hall")
    assert light is not None
    assert light.state == "off"
    assert light.attributes["brightness"] == 10
    assert light.last_changed.timestamp() == 100.0
    sensor = connection.state("sensor.temp")
    assert sensor is not None
    assert sensor.last_updated == sensor.last_changed
    await down(connection, task)
    assert changes == [True, False]
    assert not connection.connected.is_set()


@arun
async def test_applies_compact_changes_and_removals(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    state, server = fake, fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    task = await up(connection)
    await state.push(
        {
            "c": {
                "light.hall": {
                    "+": {"s": "on", "a": {"brightness": 200}, "lc": 200.0},
                    "-": {"a": ["mode"]},
                },
                "sensor.temp": {"+": {"lu": 70.0}},
            }
        }
    )
    await until(lambda: connection.states["light.hall"].state == "on")
    light = connection.states["light.hall"]
    assert light.attributes == {"brightness": 200}
    assert light.last_changed.timestamp() == 200.0
    assert light.last_updated.timestamp() == 200.0
    assert connection.states["sensor.temp"].last_changed.timestamp() == 50.0
    assert connection.states["sensor.temp"].last_updated.timestamp() == 70.0
    await state.push({"r": ["sensor.temp"]})
    await until(lambda: connection.state("sensor.temp") is None)
    await down(connection, task)


@arun
async def test_state_refuses_an_undeclared_entity(config: Config, tmp_path: Path) -> None:
    with pytest.raises(HomeAssistantError, match="entities"):
        make(config, tmp_path).state("light.other")


@arun
async def test_calls_a_service(config: Config, tmp_path: Path, fake: Fake) -> None:
    state, server = fake, fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    task = await up(connection)
    assert await connection.call("light.turn_on", "light.hall", {"brightness": 5}) is None
    sent = state.received[-1]
    assert sent["domain"] == "light"
    assert sent["service"] == "turn_on"
    assert sent["service_data"] == {"brightness": 5}
    assert sent["target"] == {"entity_id": ["light.hall"]}
    assert sent["return_response"] is False
    assert await connection.call("weather.get_forecasts", response=True) == {"ok": True}
    assert "target" not in state.received[-1]
    await connection.call("light.turn_off", ["light.hall", "sensor.temp"])
    assert state.received[-1]["target"] == {"entity_id": ["light.hall", "sensor.temp"]}
    await down(connection, task)


@pytest.mark.parametrize(
    ("service", "entity", "data"),
    [
        ("lock.unlock", None, None),
        ("light.turn_on", "light.other", None),
        ("light.turn_on", ["light.hall", "light.other"], None),
        ("light.turn_on", [], None),
        ("light.turn_on", 5, None),
        ("light.turn_on", "light.hall", {"area_id": "kitchen"}),
        ("light.turn_on", "light.hall", {"device_id": "d"}),
        ("light.turn_on", "light.hall", {"floor_id": "f"}),
        ("light.turn_on", "light.hall", {"label_id": "l"}),
        ("light.turn_on", None, {"entity_id": "light.other"}),
        ("light.turn_on", None, {"area_id": ["a"]}),
    ],
)
@arun
async def test_refuses_a_call_the_rules_forbid(
    config: Config, tmp_path: Path, service: str, entity: Any, data: Any
) -> None:
    connection = make(config, tmp_path)
    with pytest.raises(CallRefused):
        await connection.call(service, entity, data)


@arun
async def test_limits_the_call_rate(config: Config, tmp_path: Path, fake: Fake) -> None:
    server = fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    task = await up(connection)
    for _ in range(50):
        await connection.call("light.turn_on", "light.hall")
    with pytest.raises(CallRefused, match="rate"):
        await connection.call("light.turn_on", "light.hall")
    await down(connection, task)


@arun
async def test_reports_the_error_code_only(config: Config, tmp_path: Path, fake: Fake) -> None:
    server = fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    connection.access = HomeAssistantAccess(SERVICES | {"light.fail"}, ENTITIES)
    task = await up(connection)
    with pytest.raises(HomeAssistantError, match="not_found"):
        await connection.call("light.fail")
    await down(connection, task)


@arun
async def test_a_call_fails_when_the_connection_ends(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    state, server = fake, fake.server
    assert server is not None

    async def hang(socket: ServerConnection, message: dict[str, Any]) -> None:
        await socket.close()

    state.handle = hang
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    task = await up(connection)
    with pytest.raises(HomeAssistantError):
        await connection.call("light.turn_on", "light.hall")
    await down(connection, task)


@arun
async def test_does_not_connect_with_a_refused_token(
    config: Config, tmp_path: Path, fake: Fake, caplog: pytest.LogCaptureFixture
) -> None:
    state, server = fake, fake.server
    assert server is not None
    state.accept = False
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    with caplog.at_level(logging.INFO, logger="runtime"):
        task = asyncio.create_task(connection.run())
        await until(lambda: state.connections >= 1 and "refused the token" in caplog.text)
        await down(connection, task)
    assert not connection.connected.is_set()
    assert TOKEN not in caplog.text


@arun
async def test_reads_the_secret_again_on_each_connect(
    config: Config, tmp_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, server = fake, fake.server
    assert server is not None
    monkeypatch.setattr("automation_runner.ha_connection._MAX_RETRY_SECONDS", 0.05)
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    task = await up(connection)
    write_secret(tmp_path / "ha", server, "rotated")
    await state.sockets[-1].close()
    await until(lambda: state.tokens == [TOKEN, "rotated"] and connection.connected.is_set())
    await down(connection, task)


@arun
async def test_waits_for_a_missing_secret(
    config: Config, tmp_path: Path, fake: Fake, caplog: pytest.LogCaptureFixture
) -> None:
    server = fake.server
    assert server is not None
    connection = make(config, tmp_path)
    with caplog.at_level(logging.INFO, logger="runtime"):
        task = asyncio.create_task(connection.run())
        await until(lambda: "waiting for a mounted file" in caplog.text)
        write_secret(tmp_path / "ha", server)
        async with asyncio.timeout(5):
            await connection.connected.wait()
        await down(connection, task)


@arun
async def test_logs_no_token_state_or_response(
    config: Config, tmp_path: Path, fake: Fake, caplog: pytest.LogCaptureFixture
) -> None:
    server = fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    connection = make(config, tmp_path)
    with caplog.at_level(logging.INFO, logger="runtime"):
        task = await up(connection)
        await connection.call("weather.get_forecasts", response=True)
        await down(connection, task)
    for text in (TOKEN, "brightness", "ok"):
        assert f"{text}" not in caplog.text.replace("connected to Home Assistant", "")


@arun
async def test_the_worker_is_ready_and_a_routine_calls_a_service(
    config: Config, tmp_path: Path, fake: Fake
) -> None:
    from automation_runner.worker import Worker

    server = fake.server
    assert server is not None
    write_secret(tmp_path / "ha", server)
    access = HomeAssistantAccess(SERVICES, ENTITIES)
    configured = dataclasses.replace(
        config, mqtt=None, home_assistant=access, home_assistant_secret_dir=tmp_path / "ha"
    )
    (configured.code_dir / "hall-lights.py").write_text(
        "from automation_runner import home_assistant\n\n"
        "async def setup():\n"
        "    await home_assistant.call('light.turn_on', 'light.hall')\n"
        "    assert home_assistant.state('light.hall').state == 'off'\n"
    )
    worker = Worker(configured, "hash")
    task = asyncio.create_task(worker.run())
    await until(lambda: worker.marker.exists())
    assert worker.status.state == "running"
    assert fake.received[-1]["service"] == "turn_on"
    await fake.sockets[-1].close()
    await until(lambda: not worker.marker.exists())
    worker.stop()
    async with asyncio.timeout(5):
        await task


def test_a_state_does_not_share_attributes_with_the_cache() -> None:
    from automation_runner.ha_connection import _apply_change, _from_wire

    compact = _from_wire({"s": "on", "a": {"nested": {"x": 1}}, "lc": 1.0})
    held = compact.expand()
    held.attributes["nested"]["x"] = 2
    _apply_change(compact, {"+": {"a": {"y": 1}}})
    assert held.attributes == {"nested": {"x": 2}}
    assert compact.expand().attributes == {"nested": {"x": 1}, "y": 1}


def test_knows_which_hosts_are_private() -> None:
    from automation_runner.ha_connection import _is_private_host

    for url in (
        "http://home-assistant.home-assistant.svc:8123",
        "http://10.0.0.5:8123",
        "http://ha:8123",
    ):
        assert _is_private_host(url)
    for url in ("http://8.8.8.8:8123", "http://ha.example.com"):
        assert not _is_private_host(url)


@arun
async def test_warns_about_an_unencrypted_token_to_a_public_host(
    config: Config,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("automation_runner.ha_connection._CONNECT_WAIT_SECONDS", 0.05)
    directory = tmp_path / "ha"
    directory.mkdir()
    (directory / "type").write_text("home-assistant")
    (directory / "url").write_text("http://8.8.8.8:1")
    (directory / "token").write_text(TOKEN)
    connection = make(config, tmp_path)
    with caplog.at_level(logging.WARNING, logger="runtime"):
        task = asyncio.create_task(connection.run())
        await until(lambda: "not encrypted" in caplog.text)
        await down(connection, task)
    assert TOKEN not in caplog.text
