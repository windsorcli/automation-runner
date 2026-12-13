import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from automation_runner import controls, state, triggers
from automation_runner.config import Config
from automation_runner.connection import Delivery, PublishError
from automation_runner.controls import ControlChange, Manager
from automation_runner.state import Store
from automation_runner.testing import Message, run_routine
from automation_runner.triggers import RegistrationError
from automation_runner.worker import Worker

ID = "automations-hall-lights"
PREFIX = f"{ID}/control/"


class Sender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, bool]] = []
        self.error: Exception | None = None

    async def __call__(self, topic: str, data: bytes, retain: bool) -> bool:
        if self.error:
            raise self.error
        self.sent.append((topic, data, retain))
        return True

    def last(self, topic: str) -> bytes | None:
        found = [data for sent, data, _ in self.sent if sent == topic]
        return found[-1] if found else None


def run(call: Any) -> Any:
    return asyncio.run(call)


def declare() -> dict[str, controls.Control]:
    return {
        "delay": controls.number("off_delay", min=1, max=60, default=10, unit="min"),
        "mode": controls.select("mode", options=["auto", "manual"], default="auto"),
        "night": controls.switch("night", default=False),
    }


class Rig:
    def __init__(self, discovery: bool = False) -> None:
        self.sender = Sender()
        self.store = Store(ID, self.sender)
        self.store.loaded = True
        self.changes: list[bool] = []
        self.calls: list[tuple[Any, str, object]] = []
        self.manager = Manager(
            "hall-lights",
            ID,
            "1.2.3",
            discovery,
            self.store,
            self.sender,
            self.changes.append,
        )

    async def call(self, handler: Any, label: str, event: object) -> None:
        self.calls.append((handler, label, event))
        await handler(event)

    def command(self, name: str, payload: bytes | str, retain: bool = False) -> None:
        data = payload if isinstance(payload, bytes) else payload.encode()
        run(self.manager.command(f"{PREFIX}{name}/set", data, retain, self.call))


def test_declarations_check_names_defaults_and_limits() -> None:
    bad: list[Any] = [
        lambda: controls.switch("Bad", default=True),
        lambda: controls.switch("enabled", default=True),
        lambda: controls.switch("x" * 33, default=True),
        lambda: controls.number("n", min=1, max=10, default=11),
        lambda: controls.number("n", min=1, max=10, step=2, default=2),
        lambda: controls.number("n", min=5, max=5, default=5),
        lambda: controls.number("n", min=1, max=10, step=0, default=1),
        lambda: controls.number("n", min=1, max=float("inf"), default=1),
        lambda: controls.select("s", options=[], default="a"),
        lambda: controls.select("s", options=["a", "a"], default="a"),
        lambda: controls.select("s", options=["a"], default="b"),
        lambda: controls.switch("b", default="yes"),  # type: ignore[arg-type]
    ]
    for declaration in bad:
        with pytest.raises(RegistrationError):
            declaration()
    assert triggers.current.controls == []


def test_declarations_refuse_a_duplicate_and_a_seventeenth_control() -> None:
    controls.switch("a", default=True)
    with pytest.raises(RegistrationError):
        controls.switch("a", default=True)
    for index in range(15):
        controls.switch(f"c{index}", default=True)
    with pytest.raises(RegistrationError):
        controls.switch("one_more", default=True)


def test_a_declaration_after_import_raises_runtime_error() -> None:
    triggers.current.imported = True
    with pytest.raises(RuntimeError):
        controls.switch("late", default=True)


def test_value_is_the_default_without_a_runtime() -> None:
    found = declare()
    assert [c.value for c in found.values()] == [10, "auto", False]


def test_on_change_needs_a_declared_control_and_an_async_handler() -> None:
    declared = controls.switch("a", default=True)
    foreign = controls.Control("switch", "other", True)
    with pytest.raises(RegistrationError):
        controls.on_change(foreign)
    with pytest.raises(RegistrationError):

        @controls.on_change(declared)  # type: ignore[arg-type]
        def sync(change: ControlChange) -> None: ...


def test_start_publishes_defaults_as_retained_messages() -> None:
    declare()
    rig = Rig()
    run(rig.manager.start())
    assert rig.sender.last(PREFIX + "enabled") == b"ON"
    assert rig.sender.last(PREFIX + "off_delay") == b"10"
    assert rig.sender.last(PREFIX + "mode") == b"auto"
    assert rig.sender.last(PREFIX + "night") == b"OFF"
    assert all(retain for _, _, retain in rig.sender.sent)


def test_start_takes_stored_values_and_defaults_for_invalid_ones(
    caplog: pytest.LogCaptureFixture,
) -> None:
    declare()
    rig = Rig()
    rig.store.load(f"{ID}/state/control.off_delay", b"30")
    rig.store.load(f"{ID}/state/control.mode", b'"nope"')
    rig.store.load(f"{ID}/state/control.night", b"true")
    rig.store.load(f"{ID}/state/control.enabled", b"false")
    run(rig.manager.start())
    values = {name: c.value for name, c in rig.manager.controls.items()}
    assert values == {"enabled": False, "off_delay": 30, "mode": "auto", "night": True}
    assert rig.changes == [False]
    assert "stored value of control 'mode' is not valid" in caplog.text


def test_a_command_stores_publishes_and_calls_the_handlers() -> None:
    found = declare()
    seen: list[ControlChange] = []

    @controls.on_change(found["mode"])
    async def changed(change: ControlChange) -> None:
        seen.append(change)

    rig = Rig()
    run(rig.manager.start())
    rig.sender.sent.clear()
    rig.command("mode", "manual")
    assert found["mode"].value == "manual"
    assert seen == [ControlChange("mode", "auto", "manual")]
    assert rig.sender.sent == [
        (f"{ID}/state/control.mode", b'"manual"', True),
        (PREFIX + "mode", b"manual", True),
    ]
    assert rig.calls[0][1] == "control mode"


def test_numbers_keep_their_type_and_check_range_and_step() -> None:
    found = declare()
    precise = controls.number("level", min=0, max=1, step=0.25, default=0.5)
    rig = Rig()
    run(rig.manager.start())
    rig.command("off_delay", "25")
    assert found["delay"].value == 25
    rig.command("off_delay", "61")
    rig.command("off_delay", "2.5")
    rig.command("off_delay", "NaN")
    rig.command("off_delay", "abc")
    assert found["delay"].value == 25
    assert rig.sender.last(PREFIX + "off_delay") == b"25"
    rig.command("level", "0.75")
    assert precise.value == 0.75
    assert rig.sender.last(PREFIX + "level") == b"0.75"


def test_bad_commands_publish_the_current_value_and_call_no_handler(
    caplog: pytest.LogCaptureFixture,
) -> None:
    found = declare()
    called: list[object] = []

    @controls.on_change(found["night"])
    async def changed(change: ControlChange) -> None:
        called.append(change)

    rig = Rig()
    run(rig.manager.start())
    rig.sender.sent.clear()
    rig.command("night", "on")
    rig.command("night", b"\xff")
    rig.command("night", "ON" * 40)
    assert called == []
    assert rig.sender.sent.count((PREFIX + "night", b"OFF", True)) == 3
    assert "refused a value" in caplog.text


def test_retained_unknown_and_unchanged_commands_do_nothing() -> None:
    found = declare()
    called: list[object] = []

    @controls.on_change(found["night"])
    async def changed(change: ControlChange) -> None:
        called.append(change)

    rig = Rig()
    run(rig.manager.start())
    rig.sender.sent.clear()
    rig.command("night", "ON", retain=True)
    rig.command("missing", "ON")
    assert rig.sender.sent == []
    rig.command("night", "OFF")
    assert called == []
    assert rig.sender.sent == [(PREFIX + "night", b"OFF", True)]


def test_a_failed_write_keeps_the_old_value(caplog: pytest.LogCaptureFixture) -> None:
    found = declare()
    rig = Rig()
    run(rig.manager.start())
    rig.sender.error = PublishError("down")
    rig.command("night", "ON")
    assert found["night"].value is False
    assert "was not changed" in caplog.text


def test_the_switch_enabled_tells_the_runtime() -> None:
    rig = Rig()
    run(rig.manager.start())
    rig.command("enabled", "OFF")
    rig.command("enabled", "ON")
    assert rig.changes == [False, True]
    assert rig.sender.last(PREFIX + "enabled") == b"ON"


def test_start_removes_the_values_of_controls_that_are_gone() -> None:
    declare()
    rig = Rig()
    rig.store.load(f"{ID}/state/control.old", b"1")
    run(rig.manager.start())
    assert (f"{ID}/state/control.old", b"", True) in rig.sender.sent
    assert (PREFIX + "old", b"", True) in rig.sender.sent
    assert "control.old" not in rig.store.keys()


def test_discovery_describes_one_device_with_all_components() -> None:
    declare()
    rig = Rig(discovery=True)
    run(rig.manager.start())
    topic, data, retain = next(m for m in rig.sender.sent if m[0].startswith("homeassistant/"))
    assert topic == f"homeassistant/device/{ID}/config"
    assert retain is False
    message = json.loads(data)
    assert message["device"] == {
        "identifiers": [ID],
        "name": "hall-lights",
        "sw_version": "1.2.3",
    }
    parts = message["components"]
    assert set(parts) == {"status", "enabled", "off_delay", "mode", "night"}
    assert parts["status"]["platform"] == "sensor"
    assert parts["status"]["state_topic"] == f"{ID}/status"
    assert parts["status"]["entity_category"] == "diagnostic"
    assert parts["off_delay"]["platform"] == "number"
    assert parts["off_delay"]["unit_of_measurement"] == "min"
    assert (parts["off_delay"]["min"], parts["off_delay"]["max"]) == (1, 60)
    assert parts["mode"]["options"] == ["auto", "manual"]
    assert parts["night"]["command_topic"] == PREFIX + "night/set"
    assert parts["enabled"]["platform"] == "switch"
    assert parts["enabled"]["unique_id"] == f"{ID}_enabled"
    assert parts["mode"]["entity_category"] == "config"
    assert "availability_topic" not in parts["status"]
    assert parts["mode"]["availability_topic"] == f"{ID}/status"


def test_discovery_sends_nothing_when_it_is_off() -> None:
    rig = Rig()
    run(rig.manager.start())
    assert not any(topic.startswith("homeassistant/") for topic, _, _ in rig.sender.sent)
    assert rig.manager.filters == [PREFIX + "+/set"]


def test_discovery_publishes_again_when_home_assistant_starts() -> None:
    rig = Rig(discovery=True)
    assert rig.manager.is_status("homeassistant/status")
    assert rig.manager.filters == [PREFIX + "+/set", "homeassistant/status"]
    run(rig.manager.start())
    rig.sender.sent.clear()
    run(rig.manager.rediscover())
    assert [topic for topic, _, _ in rig.sender.sent] == [f"homeassistant/device/{ID}/config"]


def test_discovery_removes_a_component_that_the_code_no_longer_declares() -> None:
    rig = Rig(discovery=True)
    rig.store.load(f"{ID}/state/control.-published", b'{"status":"sensor","gone":"number"}')
    run(rig.manager.start())
    message = json.loads(rig.sender.last(f"homeassistant/device/{ID}/config") or b"")
    assert message["components"]["gone"] == {"platform": "number"}
    assert rig.store.get("control.-published") == {
        "status": "sensor",
        "enabled": "switch",
    }


def test_state_calls_refuse_the_keys_of_the_controls() -> None:
    store = Store(ID, Sender())
    store.loaded = True
    triggers.current.state = store
    store.load(f"{ID}/state/control.mode", b'"auto"')
    store.load(f"{ID}/state/plain", b"1")
    calls: list[Any] = [
        lambda: state.get("control.mode"),
        lambda: run(state.set("control.mode", 1)),
        lambda: run(state.delete("control.mode")),
    ]
    for call in calls:
        with pytest.raises(ValueError, match="controls module"):
            call()
    assert state.keys() == ["plain"]


def test_the_harness_runs_commands_and_stops_handlers_while_disabled(tmp_path: Path) -> None:
    routine = tmp_path / "porch.py"
    routine.write_text(
        """
from automation_runner import controls, mqtt

mode = controls.select("mode", options=["auto", "manual"], default="auto")


@controls.on_change(mode)
async def changed(change):
    await mqtt.publish("out/changed", f"{change.old}>{change.new}")


@mqtt.on("in/#")
async def seen(message):
    await mqtt.publish("out/seen", mode.value)
"""
    )
    result = run_routine(
        routine,
        [
            Message("automations-porch/control/mode/set", "manual"),
            Message("in/a", "x"),
            Message("automations-porch/control/enabled/set", "OFF"),
            Message("in/b", "x"),
            Message("automations-porch/control/enabled/set", "ON"),
            Message("in/c", "x"),
        ],
    )
    assert result.errors == []
    out = [(p.topic, p.payload) for p in result.published if p.topic.startswith("out/")]
    assert out == [("out/changed", "auto>manual"), ("out/seen", "manual"), ("out/seen", "manual")]


def test_status_reports_disabled_until_the_switch_is_on() -> None:
    from automation_runner.status import Status

    status = Status("hash", "1")
    status.running()
    seen: list[int] = []
    status.on_change = lambda: seen.append(1)
    status.disable(True)
    assert json.loads(status.payload())["state"] == "disabled"
    assert json.loads(status.offline())["state"] == "offline"
    status.disable(False)
    assert json.loads(status.payload())["state"] == "running"
    assert seen == [1, 1]


def test_status_keeps_error_while_disabled() -> None:
    from automation_runner.status import Status

    status = Status("hash", "1")
    status.disable(True)
    status.failed("ValueError")
    assert json.loads(status.payload())["state"] == "error"


def test_worker_drops_triggers_while_disabled_and_keeps_the_control_topics(
    config: Config,
) -> None:
    (config.code_dir / "hall-lights.py").write_text(
        "from automation_runner import mqtt\n"
        "@mqtt.on('sensors/#')\n"
        "async def seen(message):\n    raise AssertionError\n"
    )
    worker = Worker(config, "hash")
    sender = Sender()
    assert worker.controls is not None
    worker.controls.send = sender
    worker.controls.store.send = sender
    worker.controls.store.loaded = True
    worker.connection.session = 1  # type: ignore[union-attr]
    from automation_runner import worker as worker_module

    worker_module.load_entry(config)

    def deliver(topic: str, payload: bytes) -> bool:
        return asyncio.run(worker._handle(Delivery(topic, payload, 1, 0, 1)))

    assert deliver(PREFIX + "enabled/set", b"OFF")
    assert worker.status.is_disabled
    assert worker.controls.enabled.value is False
    assert deliver("sensors/a", b"1")
    assert worker.queue.empty()
    assert deliver(PREFIX + "enabled/set", b"ON")
    assert not worker.status.is_disabled
