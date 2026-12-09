"""The status message of a routine."""

import json
from collections.abc import Callable

from automation_runner import logs


class Status:
    """State of one worker; an error stays until restart or a successful `setup`."""

    def __init__(self, code_sha256: str, version: str, restart: str | None = None) -> None:
        """Start in the `starting` state; `restart` is the cause of this start, if any."""
        self.code_sha256 = code_sha256
        self.version = version
        self.restart = restart
        self.state = "starting"
        self.error: dict[str, str | None] | None = None
        self.on_change: Callable[[], None] = lambda: None

    def running(self) -> None:
        """Record that the routine is ready."""
        if self.state == "starting":
            self.state = "running"
            self.on_change()

    def recovered(self) -> None:
        """Clear an error from a `setup` that later succeeded."""
        self.state, self.error = "starting", None

    def failed(self, error_class: str) -> None:
        """Record an error by class and handler, never by message."""
        error = {"class": error_class, "handler": logs.handler_name.get()}
        if self.state != "error" or self.error != error:
            self.state = "error"
            self.error = error
            self.on_change()

    def offline(self) -> str:
        """Return the message for a worker that is no longer connected."""
        return self.payload("offline")

    def payload(self, state: str | None = None) -> str:
        """Return the retained JSON message."""
        return json.dumps(
            {
                "state": state or self.state,
                "error": self.error,
                "restart": self.restart,
                "code_sha256": self.code_sha256,
                "runtime": "python",
                "version": self.version,
            }
        )
