"""The container main process: it runs the worker and reloads changed code."""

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
_MAX_RETRY_SECONDS = 60.0
_STABLE_SECONDS = 60.0

logger = logging.getLogger("runtime")


def code_hash(directory: Path) -> str:
    """Hash the names and content of the code files."""
    digest = hashlib.sha256()
    # A ConfigMap mount keeps its internal entries under names that start with `..`.
    paths = sorted(directory.iterdir()) if directory.is_dir() else []
    for path in paths:
        if path.name.startswith("..") or not path.is_file():
            continue
        content = path.read_bytes()
        digest.update(f"{path.name}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()


def start_worker(code_sha256: str) -> subprocess.Popen[bytes]:
    """Start a worker process for the current code."""
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "automation_runner", "worker"],
        env={**os.environ, "AUTOMATION_CODE_SHA256": code_sha256},
    )


class Supervisor:
    """Keep one worker running on the current code."""

    def __init__(
        self,
        code_dir: Path,
        marker: Path,
        start: Callable[[str], "subprocess.Popen[bytes]"] = start_worker,
        check_seconds: float = CHECK_SECONDS,
    ) -> None:
        """Take the directory to watch and the readiness marker to clear."""
        self.code_dir = code_dir
        self.marker = marker
        self.start = start
        self.check_seconds = check_seconds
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

    def run(self) -> None:
        """Run until `stop` is called."""
        delay = 1.0
        while not self.stopping:
            self.marker.unlink(missing_ok=True)
            current = code_hash(self.code_dir)
            worker = self.start(current)
            started = checked = time.monotonic()
            changed = False
            while not (changed or self.stopping):
                self._pause(min(0.5, self.check_seconds))
                if worker.poll() is not None:
                    break
                if time.monotonic() - checked >= self.check_seconds:
                    checked = time.monotonic()
                    changed = code_hash(self.code_dir) != current
            if changed or self.stopping:
                if changed:
                    logger.info("the code changed: restarting the worker")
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
    supervisor = Supervisor(config.code_dir, configuration.ready_marker())
    signal.signal(signal.SIGTERM, supervisor.stop)
    signal.signal(signal.SIGINT, supervisor.stop)
    supervisor.run()
    return 0
