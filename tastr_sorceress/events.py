"""Reading the events another program sends while it works: one JSON object per line.

The convention (docs/sidecars.md), for a sidecar and for any tool a plugin runs: UTF-8, at most MAX_LINE bytes a line, each
an object with `event`:

    {"event": "progress", "phase": "convert", "message": "converting", "percent": 40}
    {"event": "log", "level": "info", "message": "Tagged by fingerprint."}
    {"event": "warning", "code": "degraded_tags", "detail": "No service recognized the song."}
    {"event": "result", "path": "out.flac", "ext": "flac"}
    {"event": "error", "reason": "unavailable", "detail": "The video is private."}

`progress` may come any number of times: `ProgressLog` thins them for the job's log. `log` is a line for that log which isn't
thinned (`EventLog` stops at MAX_LOG_LINES). `warning` is a doubt about a file that can still be used, and `candidate` one find
of a sidecar's source. `result` or `error` comes once, last. Unknown events and fields are ignored, and so is a line that
isn't JSON.

Nothing here trusts the other side: texts are cut and put on one line, and numbers are checked.
"""

from __future__ import annotations

import json
import logging
import math
import time
from typing import Any, Callable, Iterator

from .plugins import REASONS

MAX_LINE = 64 * 1024
MESSAGE = 300
DETAIL = 500
LOG_EVERY_S = 10.0
LOG_EVERY_PERCENT = 25.0
LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
MAX_LOG_LINES = 200  # `log` events passed on from one call


def one_line(value: Any, limit: int) -> str:
    """A text on one line, without control characters and at most `limit` long; "" for anything but a text."""
    if not isinstance(value, str):
        return ""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())[:limit].strip()


def number(value: Any) -> float | None:
    """A real number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def parse_event(line: bytes) -> dict[str, Any] | None:
    """One line as an event with checked fields, or None for a line to ignore. A `result` and a `candidate` keep all of their
    fields as they are: whoever asked for them knows what belongs there, and checks it."""
    try:
        raw = json.loads(line.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    kind = raw.get("event")
    if kind == "progress":
        event: dict[str, Any] = {"event": kind, "message": one_line(raw.get("message"), MESSAGE)
                                 or one_line(raw.get("phase"), MESSAGE) or "working"}
        percent = number(raw.get("percent"))
        if percent is not None:
            event["percent"] = max(0.0, min(100.0, percent))
        return event
    if kind == "warning":  # the pipeline checks the code, as it does for every plugin's warning
        return {"event": kind, "code": raw.get("code"), "detail": raw.get("detail")}
    if kind == "log":
        message, level = one_line(raw.get("message"), DETAIL), raw.get("level")
        if not message:
            return None
        return {"event": kind, "level": level if isinstance(level, str) and level in LEVELS else "info", "message": message}
    if kind in ("result", "candidate"):
        return raw
    if kind == "error":
        reason = raw.get("reason")
        return {"event": kind, "reason": reason if isinstance(reason, str) and reason in REASONS else "error",
                "detail": one_line(raw.get("detail"), DETAIL)}
    return None


class LineReader:
    """Cuts a stream of bytes into lines. A line longer than MAX_LINE is dropped, so the other side can't fill the memory."""

    def __init__(self) -> None:
        self._rest = b""
        self._skipping = False  # inside a line that is too long

    def feed(self, data: bytes) -> Iterator[bytes]:
        """The lines that `data` completes."""
        *lines, rest = (self._rest + data).split(b"\n")
        for line in lines:
            skip, self._skipping = self._skipping, False
            if not skip and len(line) <= MAX_LINE:
                yield line
        if len(rest) > MAX_LINE:
            self._skipping = True
        self._rest = b"" if self._skipping else rest


class EventLog:
    """Passes the `progress` and `log` events of one call on to a plugin's logger."""

    def __init__(self, log: logging.Logger):
        self.log = log
        self.progress = ProgressLog(log)
        self._lines = 0

    def __call__(self, event: dict[str, Any]) -> None:
        if event["event"] == "progress":
            self.progress(event)
            return
        self._lines += 1
        if self._lines <= MAX_LOG_LINES:
            self.log.log(LEVELS[event["level"]], "%s", event["message"])
        elif self._lines == MAX_LOG_LINES + 1:
            self.log.info("more than %d lines; leaving out the rest", MAX_LOG_LINES)


class ProgressLog:
    """Passes `progress` events on to a plugin's logger without flooding the job's log on the site: the first one, then one
    at most every LOG_EVERY_S seconds or LOG_EVERY_PERCENT percent."""

    def __init__(self, log: logging.Logger, *, clock: Callable[[], float] = time.monotonic):
        self.log, self.clock = log, clock
        self._at: float | None = None
        self._percent = 0.0

    def __call__(self, event: dict[str, Any]) -> None:
        now, percent = self.clock(), event.get("percent")
        due = (self._at is None or now - self._at >= LOG_EVERY_S
               or (percent is not None and percent - self._percent >= LOG_EVERY_PERCENT))
        if not due:
            self.log.debug("%s", event["message"])
            return
        self._at = now
        if percent is not None:
            self._percent = percent
        self.log.info("%s%s", event["message"], "" if percent is None else f" ({percent:.0f}%)")
