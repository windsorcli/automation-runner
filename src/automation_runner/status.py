"""The status message of a routine."""

import json
from collections.abc import Callable

from automation_runner import logs


class Status:
    """State of one worker; an error stays until the worker restarts."""

    def __init__(self, code_sha256: str, version: str) -> None:
        """Start in the `starting` state."""
        self.code_sha256 = code_sha256
        self.version = version
        self.state = "starting"
        self.error: dict[str, str | None] | None = None
        self.on_change: Callable[[], None] = lambda: None

    def running(self) -> None:
        """Record that the routine is ready."""
        if self.state == "starting":
            self.state = "running"
            self.on_change()

    def failed(self, error_class: str) -> None:
        """Record an error by class and handler, never by message."""
        error = {"class": error_class, "handler": logs.handler_name.get()}
        if self.state != "error" or self.error != error:
            self.state = "error"
            self.error = error
            self.on_change()

    def payload(self) -> str:
        """Return the retained JSON message."""
        return json.dumps(
            {
                "state": self.state,
                "error": self.error,
                "code_sha256": self.code_sha256,
                "runtime": "python",
                "version": self.version,
            }
        )
