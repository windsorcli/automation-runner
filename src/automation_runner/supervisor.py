"""The container main process: it runs the worker and reloads changed code."""

import ast
import hashlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from automation_runner import config as configuration
from automation_runner import logs

CHECK_SECONDS = 10.0
STOP_SECONDS = 20.0
UNRESPONSIVE_SECONDS = 30.0
_MAX_RETRY_SECONDS = 60.0
_STABLE_SECONDS = 60.0

logger = logging.getLogger("runtime")


def _imports(path: Path) -> set[str]:
    """Return the top-level module names that a file imports."""
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.partition(".")[0])
    return names


def code_files(directory: Path, routine: str) -> list[Path]:
    """Return the entry file of a routine and the files it imports, directly or not."""
    entry = directory / f"{routine}.py"
    if not entry.is_file():
        return []
    found = {entry}
    queue = [entry]
    while queue:
        for name in _imports(queue.pop()):
            helper = directory / f"{name}.py"
            if helper not in found and helper.is_file():
                found.add(helper)
                queue.append(helper)
    return sorted(found)


def code_hash(directory: Path, routine: str) -> str:
    """Hash the names and content of the files that the routine uses."""
    digest = hashlib.sha256()
    for path in code_files(directory, routine):
        content = path.read_bytes()
        digest.update(f"{path.name}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()


def start_worker(code_sha256: str, restart_cause: str = "") -> subprocess.Popen[bytes]:
    """Start a worker process for the current code."""
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "automation_runner", "worker"],
        env={
            **os.environ,
            "AUTOMATION_CODE_SHA256": code_sha256,
            "AUTOMATION_RESTART_CAUSE": restart_cause,
        },
    )


class Supervisor:
    """Keep one worker running on the current code."""

    def __init__(
        self,
        code_dir: Path,
        routine: str,
        marker: Path,
        heartbeat: Path,
        start: Callable[[str, str], "subprocess.Popen[bytes]"] = start_worker,
        check_seconds: float = CHECK_SECONDS,
        unresponsive_seconds: float = UNRESPONSIVE_SECONDS,
    ) -> None:
        """Take the code directory, the routine, the readiness marker, and the heartbeat file."""
        self.code_dir = code_dir
        self.routine = routine
        self.marker = marker
        self.heartbeat = heartbeat
        self.start = start
        self.check_seconds = check_seconds
        self.unresponsive_seconds = unresponsive_seconds
        self.stopping = False

    def stop(self, *_: object) -> None:
        """Ask the supervisor to stop the worker and exit."""
        # A plain flag: a signal handler must not take a lock.
        self.stopping = True

    def _pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self.stopping and (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 0.5))

    def _stop_worker(self, worker: "subprocess.Popen[bytes]") -> None:
        self.marker.unlink(missing_ok=True)
        worker.terminate()
        try:
            worker.wait(STOP_SECONDS)
        except subprocess.TimeoutExpired:
            logger.error("the worker did not stop in %s s", STOP_SECONDS)
            worker.kill()
            worker.wait()

    def _beat_time(self) -> int | None:
        try:
            return self.heartbeat.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def run(self) -> None:
        """Run until `stop` is called."""
        delay = 1.0
        cause = ""
        while not self.stopping:
            self.marker.unlink(missing_ok=True)
            self.heartbeat.unlink(missing_ok=True)
            current = code_hash(self.code_dir, self.routine)
            worker = self.start(current, cause)
            cause = ""
            started = checked = time.monotonic()
            # The change of the file time is the signal; the clock of the file system is not read.
            beat, beat_seen = self._beat_time(), started
            changed = unresponsive = False
            while not (changed or unresponsive or self.stopping):
                self._pause(min(0.5, self.check_seconds))
                if worker.poll() is not None:
                    break
                if (now_beat := self._beat_time()) != beat:
                    beat, beat_seen = now_beat, time.monotonic()
                elif time.monotonic() - beat_seen >= self.unresponsive_seconds:
                    unresponsive = True
                    continue
                if time.monotonic() - checked >= self.check_seconds:
                    checked = time.monotonic()
                    changed = code_hash(self.code_dir, self.routine) != current
            if unresponsive:
                logger.error(
                    "the worker did not respond for %s s: restarting it", self.unresponsive_seconds
                )
                self.marker.unlink(missing_ok=True)
                # A blocked event loop cannot run its handler for SIGTERM.
                worker.kill()
                worker.wait()
                cause = "unresponsive"
                delay = 1.0
                continue
            if changed or self.stopping:
                if changed:
                    logger.info("the code of the routine changed: restarting the worker")
                self._stop_worker(worker)
                delay = 1.0
                continue
            self.marker.unlink(missing_ok=True)
            if time.monotonic() - started >= _STABLE_SECONDS:
                delay = 1.0
            logger.error("the worker exited with code %s", worker.returncode)
            self._pause(delay)
            delay = min(delay * 2, _MAX_RETRY_SECONDS)


def main() -> int:
    """Check the settings, then supervise until SIGTERM."""
    try:
        config = configuration.load()
    except configuration.ConfigError as error:
        logs.configure(os.environ.get("AUTOMATION_ROUTINE", ""), "INFO")
        logger.error("%s", error)
        return 1
    logs.configure(config.routine, config.log_level)
    supervisor = Supervisor(
        config.code_dir,
        config.routine,
        configuration.ready_marker(),
        configuration.heartbeat_file(),
    )
    signal.signal(signal.SIGTERM, supervisor.stop)
    signal.signal(signal.SIGINT, supervisor.stop)
    supervisor.run()
    return 0
