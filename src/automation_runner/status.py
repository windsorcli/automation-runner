"""The status message of a routine."""

import json
from collections.abc import Callable
from datetime import UTC, datetime

from automation_runner import logs


class Status:
    """State of one worker; `error` stays until a handler succeeds, `last_error` until restart."""

    def __init__(self, code_sha256: str, version: str, restart: str | None = None) -> None:
        """Start in the `starting` state; `restart` is the cause of this start, if any."""
        self.code_sha256 = code_sha256
        self.version = version
        self.restart = restart
        self.state = "starting"
        self.ready = False
        self.is_disabled = False
        self.error: dict[str, str | None] | None = None
        self.last_error: dict[str, str | None] | None = None
        self.on_change: Callable[[], None] = lambda: None

    def running(self) -> None:
        """Record that the routine is ready."""
        self.ready = True
        if self.state == "starting":
            self.state = "running"
            self.on_change()

    def succeeded(self) -> None:
        """Clear the error of a failed handler run; connection errors stay."""
        if self.state == "error" and self.error and self.error["handler"]:
            self.state = "running" if self.ready else "starting"
            self.error = None
            self.on_change()

    def failed(self, error_class: str) -> None:
        """Record an error by class and handler, never by message."""
        error = {"class": error_class, "handler": logs.handler_name.get()}
        changed = self.state != "error" or self.error != error
        self.state = "error"
        self.error = error
        self.last_error = {**error, "time": datetime.now(UTC).isoformat(timespec="seconds")}
        if changed:
            self.on_change()

    def disable(self, disabled: bool) -> None:
        """Report `disabled` while the switch `enabled` is off, unless the state is `error`."""
        if disabled != self.is_disabled:
            self.is_disabled = disabled
            self.on_change()

    def offline(self) -> str:
        """Return the message for a worker that is no longer connected."""
        return self.payload("offline")

    def payload(self, state: str | None = None) -> str:
        """Return the retained JSON message."""
        shown = "disabled" if self.is_disabled and self.state != "error" else self.state
        return json.dumps(
            {
                "state": state or shown,
                "error": self.error,
                "last_error": self.last_error,
                "restart": self.restart,
                "code_sha256": self.code_sha256,
                "runtime": "python",
                "version": self.version,
            }
        )
