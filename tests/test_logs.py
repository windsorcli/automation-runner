import io
import json
import logging

from automation_runner import log, logs


def record_error(level: str) -> dict[str, str]:
    stream = io.StringIO()
    logs.configure("hall-lights", level, stream)
    token = logs.handler_name.set("dim")
    try:
        raise ValueError("secret-payload")
    except ValueError:
        log.exception("failed")
    finally:
        logs.handler_name.reset(token)
        logging.getLogger().handlers.clear()
    entry: dict[str, str] = json.loads(stream.getvalue())
    return entry


def test_writes_json_lines_with_the_context() -> None:
    entry = record_error("INFO")
    assert entry["routine"] == "hall-lights"
    assert entry["handler"] == "dim"
    assert entry["level"] == "error"
    assert entry["msg"] == "failed"


def test_leaves_exception_text_out_by_default() -> None:
    entry = record_error("INFO")
    assert "ValueError" in entry["stack"]
    assert "record_error" in entry["stack"]
    # The source line of the raise stays; the formatted message does not.
    assert "ValueError: secret-payload" not in entry["stack"]


def test_keeps_exception_text_at_debug_level() -> None:
    assert "ValueError: secret-payload" in record_error("DEBUG")["stack"]
