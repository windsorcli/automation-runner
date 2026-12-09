"""JSON log lines on stdout."""

import json
import logging
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TextIO

log = logging.getLogger("routine")
handler_name: ContextVar[str | None] = ContextVar("handler_name", default=None)
trigger_name: ContextVar[str | None] = ContextVar("trigger_name", default=None)


def format_exception(error: BaseException, *, with_messages: bool) -> str:
    """Format a stack trace; exception messages can hold payload data."""
    if with_messages:
        return "".join(traceback.format_exception(error))
    parts: list[str] = []
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        frames = "".join(traceback.format_tb(link.__traceback__))
        parts.append(f"{frames}{type(link).__name__}\n")
        link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
    return "caused:\n".join(reversed(parts))


class JsonFormatter(logging.Formatter):
    """Write each record as one JSON object."""

    def __init__(self, routine: str, *, debug: bool) -> None:
        """Take the routine name and whether to include exception messages."""
        super().__init__()
        self.routine = routine
        self.debug = debug

    def format(self, record: logging.LogRecord) -> str:
        """Return the record as a JSON line."""
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "routine": self.routine,
            "handler": handler_name.get(),
            "trigger": trigger_name.get(),
            "msg": record.getMessage(),
        }
        if record.exc_info and record.exc_info[1] is not None:
            entry["stack"] = format_exception(record.exc_info[1], with_messages=self.debug)
        return json.dumps(entry, default=str)


def configure(routine: str, level: str, stream: TextIO | None = None) -> None:
    """Send every logger to stdout as JSON lines."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(routine, debug=level == "DEBUG"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
