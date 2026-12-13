import asyncio
import json
import logging
from typing import Any

import pytest

from automation_runner import state, triggers
from automation_runner.connection import PublishError
from automation_runner.state import Store

PREFIX = "automations-hall-lights/state/"


class Sender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, bool]] = []
        self.error: Exception | None = None
        self.accept = True

    async def __call__(self, topic: str, data: bytes, retain: bool) -> bool:
        if self.error:
            raise self.error
        if self.accept:
            self.sent.append((topic, data, retain))
        return self.accept


@pytest.fixture
def sender() -> Sender:
    return Sender()


@pytest.fixture
def store(sender: Sender) -> Store:
    store = Store("automations-hall-lights", sender)
    store.loaded = True
    triggers.current.state = store
    return store


def run(call: Any) -> Any:
    return asyncio.run(call)


def test_set_sends_a_retained_message_and_get_returns_a_copy(store: Store, sender: Sender) -> None:
    run(state.set("scene", {"lights": [1, 2]}))
    assert sender.sent == [(PREFIX + "scene", b'{"lights": [1, 2]}', True)]
    copy = state.get("scene")
    copy["lights"].append(3)
    assert state.get("scene") == {"lights": [1, 2]}


def test_get_returns_the_default_and_none_is_a_value(store: Store) -> None:
    assert state.get("missing") is None
    assert state.get("missing", 5) == 5
    run(state.set("empty", None))
    assert state.get("empty", 1) is None
    assert state.keys() == ["empty"]


def test_keys_are_sorted(store: Store) -> None:
    for key in ("b", "a.1", "c-2"):
        run(state.set(key, 1))
    assert state.keys() == ["a.1", "b", "c-2"]


def test_delete_sends_an_empty_retained_message(store: Store, sender: Sender) -> None:
    run(state.set("k", 1))
    run(state.delete("k"))
    assert sender.sent[-1] == (PREFIX + "k", b"", True)
    assert state.get("k", "gone") == "gone"


def test_delete_of_a_missing_key_sends_nothing(store: Store, sender: Sender) -> None:
    run(state.delete("k"))
    assert sender.sent == []


@pytest.mark.parametrize("key", ["", "a/b", "a b", "a" * 65, "é", "+", "#"])
def test_refuses_a_bad_key(store: Store, sender: Sender, key: str) -> None:
    with pytest.raises(ValueError, match="state key"):
        run(state.set(key, 1))
    with pytest.raises(ValueError, match="state key"):
        run(state.delete(key))
    assert sender.sent == []


def test_accepts_the_longest_key(store: Store) -> None:
    run(state.set("a" * 64, 1))
    assert state.keys() == ["a" * 64]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1, 2}, b"x", object()])
def test_refuses_a_value_that_is_not_json(store: Store, sender: Sender, value: object) -> None:
    with pytest.raises(ValueError, match="not a JSON value"):
        run(state.set("k", value))
    assert sender.sent == []


def test_refuses_a_value_above_the_size_limit(store: Store, sender: Sender) -> None:
    run(state.set("fits", "x" * (state.MAX_VALUE_BYTES - 2)))
    with pytest.raises(ValueError, match="above"):
        run(state.set("big", "x" * state.MAX_VALUE_BYTES))
    assert len(sender.sent) == 1


def test_refuses_a_key_above_the_count_limit(store: Store, sender: Sender) -> None:
    for number in range(state.MAX_KEYS):
        store.load(f"{PREFIX}k{number}", b"1")
    run(state.set("k0", 2))
    with pytest.raises(ValueError, match="keys"):
        run(state.set("one-more", 1))
    assert len(sender.sent) == 1


def test_refuses_a_value_above_the_total_limit(store: Store, sender: Sender) -> None:
    big = json.dumps("x" * (state.MAX_VALUE_BYTES - 2)).encode()
    for number in range(state.MAX_TOTAL_BYTES // len(big)):
        store.load(f"{PREFIX}k{number}", big)
    with pytest.raises(ValueError, match="in total"):
        run(state.set("more", "x" * 2000))
    # A smaller value for an existing key frees room.
    run(state.set("k0", 1))


def test_keeps_the_old_value_when_the_broker_does_not_take_the_message(
    store: Store, sender: Sender
) -> None:
    run(state.set("k", 1))
    sender.error = PublishError("no broker")
    with pytest.raises(PublishError):
        run(state.set("k", 2))
    with pytest.raises(PublishError):
        run(state.delete("k"))
    assert state.get("k") == 1


def test_raises_when_the_publish_rules_refuse(store: Store, sender: Sender) -> None:
    sender.accept = False
    with pytest.raises(PublishError, match="refused"):
        run(state.set("k", 1))
    assert state.keys() == []


@pytest.mark.parametrize("call", [lambda: state.get("k"), lambda: state.keys()])
def test_reads_raise_before_the_load_ends(sender: Sender, call: Any) -> None:
    triggers.current.state = Store("automations-hall-lights", sender)
    with pytest.raises(RuntimeError, match="before the runtime calls setup"):
        call()


def test_writes_raise_before_the_load_ends(sender: Sender) -> None:
    triggers.current.state = Store("automations-hall-lights", sender)
    with pytest.raises(RuntimeError, match="before the runtime calls setup"):
        run(state.set("k", 1))
    with pytest.raises(RuntimeError, match="before the runtime calls setup"):
        run(state.delete("k"))


def test_every_call_raises_without_an_mqtt_connection() -> None:
    triggers.current.state = None
    for call in (lambda: state.get("k"), state.keys):
        with pytest.raises(RuntimeError, match="MQTT connection"):
            call()
    with pytest.raises(RuntimeError, match="MQTT connection"):
        run(state.set("k", 1))
    with pytest.raises(RuntimeError, match="MQTT connection"):
        run(state.delete("k"))


def test_load_takes_valid_messages(sender: Sender) -> None:
    store = Store("automations-hall-lights", sender)
    store.load(PREFIX + "a", b'{"x": [1, null]}')
    store.load(PREFIX + "b", b"null")
    store.loaded = True
    assert store.keys() == ["a", "b"]
    assert store.get("a") == {"x": [1, None]}


def test_load_skips_a_bad_message_and_logs_the_key_and_class(
    sender: Sender, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store("automations-hall-lights", sender)
    marker = "do-not-log"
    with caplog.at_level(logging.WARNING, logger="runtime"):
        store.load(PREFIX + "utf", b"\xff\xfe")
        store.load(PREFIX + "json", b"{" + marker.encode())
        store.load(PREFIX + "nan", b"NaN")
        store.load(PREFIX + "big", b'"' + b"x" * state.MAX_VALUE_BYTES + b'"')
        store.load(PREFIX + "bad/key", b"1")
        store.load(PREFIX + "ok", b"1")
    store.loaded = True
    assert store.keys() == ["ok"]
    assert "'utf'" in caplog.text
    assert "UnicodeDecodeError" in caplog.text
    assert "JSONDecodeError" in caplog.text
    assert marker not in caplog.text


def test_load_stops_at_the_key_limit(sender: Sender) -> None:
    store = Store("automations-hall-lights", sender)
    for number in range(state.MAX_KEYS + 5):
        store.load(f"{PREFIX}k{number}", b"1")
    store.loaded = True
    assert len(store.keys()) == state.MAX_KEYS


def test_owns_only_topics_under_the_prefix(sender: Sender) -> None:
    store = Store("automations-hall-lights", sender)
    assert store.owns(PREFIX + "k")
    assert not store.owns("automations-hall-lights/status")
    assert not store.owns("automations-hall-lights/state")
