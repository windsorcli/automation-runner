import json
from datetime import datetime

from automation_runner import logs
from automation_runner.status import Status


def message(status: Status) -> dict[str, object]:
    result: dict[str, object] = json.loads(status.payload())
    return result


def test_a_new_status_has_no_error() -> None:
    assert message(Status("abc", "1"))["last_error"] is None


def test_a_failed_handler_sets_the_error_and_the_last_error() -> None:
    status = Status("abc", "1")
    token = logs.handler_name.set("tick")
    try:
        status.failed("KeyError")
    finally:
        logs.handler_name.reset(token)
    body = message(status)
    assert body["state"] == "error"
    assert body["error"] == {"class": "KeyError", "handler": "tick"}
    last = body["last_error"]
    assert isinstance(last, dict)
    assert (last["class"], last["handler"]) == ("KeyError", "tick")
    assert datetime.fromisoformat(str(last["time"])).tzinfo


def test_a_successful_handler_keeps_the_last_error_and_clears_the_state() -> None:
    status = Status("abc", "1")
    status.running()
    token = logs.handler_name.set("tick")
    try:
        status.failed("KeyError")
    finally:
        logs.handler_name.reset(token)
    status.succeeded()
    body = message(status)
    assert body["state"] == "running"
    assert body["error"] is None
    assert isinstance(body["last_error"], dict)


def test_recovery_before_the_routine_is_ready_returns_to_starting() -> None:
    status = Status("abc", "1")
    token = logs.handler_name.set("setup")
    try:
        status.failed("KeyError")
    finally:
        logs.handler_name.reset(token)
    status.succeeded()
    assert status.state == "starting"


def test_a_success_does_not_clear_an_error_outside_a_handler() -> None:
    status = Status("abc", "1")
    status.running()
    status.failed("SubscriptionRefused")
    status.succeeded()
    assert status.state == "error"


def test_a_restart_starts_without_a_last_error() -> None:
    body = message(Status("abc", "1", "unresponsive"))
    assert body["restart"] == "unresponsive"
    assert body["last_error"] is None
