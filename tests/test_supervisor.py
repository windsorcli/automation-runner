import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from automation_runner.status import Status
from automation_runner.supervisor import Supervisor, code_hash

SOURCE = str(Path(__file__).parent.parent / "src")


def routine(code_dir: Path, version: str) -> str:
    return f"""
from pathlib import Path

TRACE = Path({str(code_dir.parent / "trace")!r})


async def setup():
    with TRACE.open("a") as file:
        file.write("setup-{version}\\n")


async def teardown():
    with TRACE.open("a") as file:
        file.write("teardown-{version}\\n")
"""


def wait_for(condition: Callable[[], bool], seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.05)


def test_hash_follows_the_files_of_the_routine(tmp_path: Path) -> None:
    empty = code_hash(tmp_path, "a")
    (tmp_path / "a.py").write_text("import helper\nimport os.path\n")
    (tmp_path / "helper.py").write_text("from deep import x\n")
    (tmp_path / "deep.py").write_text("x = 1")
    (tmp_path / "other.py").write_text("import deep\n")
    (tmp_path / "..data").write_text("ignored")
    one = code_hash(tmp_path, "a")
    assert one != empty
    assert code_hash(tmp_path / "missing", "a") == empty
    (tmp_path / "other.py").write_text("changed")
    assert code_hash(tmp_path, "a") == one
    assert code_hash(tmp_path, "other") != code_hash(tmp_path, "a")
    (tmp_path / "deep.py").write_text("x = 2")
    assert code_hash(tmp_path, "a") != one


def test_hash_sees_a_helper_that_appears_or_is_imported_late(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def setup():\n    import late\n")
    one = code_hash(tmp_path, "a")
    (tmp_path / "late.py").write_text("1")
    assert code_hash(tmp_path, "a") != one


def test_hash_survives_a_file_that_does_not_parse(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("import helper\n")
    (tmp_path / "helper.py").write_text("def (:\n")
    broken = code_hash(tmp_path, "a")
    (tmp_path / "helper.py").write_text("x = 1\n")
    assert code_hash(tmp_path, "a") != broken


def test_reloads_on_a_change_and_stops_on_sigterm(tmp_path: Path) -> None:
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    entry = code_dir / "demo.py"
    entry.write_text(routine(code_dir, "1"))
    marker = tmp_path / "run" / "ready"
    trace = tmp_path / "trace"
    env = {
        **os.environ,
        "PYTHONPATH": SOURCE,
        "AUTOMATION_ROUTINE": "demo",
        "AUTOMATION_CODE_DIR": str(code_dir),
        "AUTOMATION_RUN_DIR": str(marker.parent),
    }
    env.pop("AUTOMATION_MQTT", None)

    def lines() -> list[str]:
        return trace.read_text().split() if trace.exists() else []

    def ready() -> int:
        command = [sys.executable, "-m", "automation_runner", "ready"]
        return subprocess.run(command, env=env, check=False).returncode  # noqa: S603

    assert ready() == 1
    process = subprocess.Popen([sys.executable, "-m", "automation_runner"], env=env)
    try:
        wait_for(lambda: marker.exists())
        assert ready() == 0
        entry.write_text(routine(code_dir, "2"))
        wait_for(lambda: "setup-2" in lines())
        wait_for(lambda: marker.exists())
        process.terminate()
        assert process.wait(30) == 0
    finally:
        process.kill()
    assert lines() == ["setup-1", "teardown-1", "setup-2", "teardown-2"]
    assert not marker.exists()


BLOCKING_ROUTINE = """
import time
from pathlib import Path

TRACE = Path({trace!r})


async def setup():
    with TRACE.open("a") as file:
        file.write("setup\\n")
    if len(TRACE.read_text().split()) == 1:
        time.sleep(600)
"""


def test_restarts_a_worker_whose_event_loop_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    trace = tmp_path / "trace"
    (code_dir / "demo.py").write_text(BLOCKING_ROUTINE.format(trace=str(trace)))
    run_dir = tmp_path / "run"
    for name, value in {
        "PYTHONPATH": SOURCE,
        "AUTOMATION_ROUTINE": "demo",
        "AUTOMATION_CODE_DIR": str(code_dir),
        "AUTOMATION_RUN_DIR": str(run_dir),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AUTOMATION_MQTT", raising=False)
    marker = run_dir / "ready"
    supervisor = Supervisor(code_dir, "demo", marker, run_dir / "heartbeat", unresponsive_seconds=4)
    thread = threading.Thread(target=supervisor.run)
    with caplog.at_level(logging.ERROR, logger="runtime"):
        thread.start()
        try:
            wait_for(lambda: trace.exists() and len(trace.read_text().split()) == 2)
            wait_for(lambda: marker.exists())
        finally:
            supervisor.stop()
            thread.join(30)
    assert "the worker did not respond for 4 s: restarting it" in caplog.messages
    assert not thread.is_alive()


def test_status_holds_the_restart_cause() -> None:
    assert json.loads(Status("abc", "1", "unresponsive").payload())["restart"] == "unresponsive"
    assert json.loads(Status("abc", "1").payload())["restart"] is None
