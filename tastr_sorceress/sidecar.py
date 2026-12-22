"""Sidecars: steps that run in a program of their own beside the helper, usually a second container.

The two share a folder (`[sidecars.<name>] folder`) and nothing else. The sidecar listens on the Unix socket `plugin.sock` in
it; the helper connects for each call, sends one JSON line and reads event lines (events.py) up to the `result` or `error`.
The whole contract is in docs/sidecars.md.

To the pipeline a sidecar's step is a step like any other (`SidecarStep.run`), so everything the pipeline holds plugins to
holds for it too. What is different is how little it gets: a copy of the file in a folder of its own, what is known about the
song, and its options. Never the key, the site's address, the job's id, or the helper's own folders. What it says is checked
before it is used, and a file comes back only as a copy (shared.py).

The helper can't see what a sidecar connects to: the private-address guard works inside this process only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import socket
import stat
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

from .config import SIDECAR_SOCKET, ConfigError, FetcherConfig, SidecarConfig
from .events import LineReader, ProgressLog, number, one_line, parse_event
from .fetch import INFO_FIELDS, NAME_FIELDS, pick_info
from .plugins import STEP_GROUP, Fetched, FetchFailed, Job, JobWarning, TryNext, installed
from .shared import CallFolder, SharedFolder

log = logging.getLogger(__name__)

PROTOCOL = 1  # the version of the contract this helper speaks

START_WAIT_S = 60.0  # how long the start waits for the sidecars to be there, together
JOB_WAIT_S = 30.0  # the same for a job: one may just be updating
DESCRIBE_S = 5.0  # how long `describe` may take, and connecting
UPLOAD_S = 120.0  # what a job's lease keeps for the start of the upload, which renews it
RETRY_S = 0.5
MAX_WARNINGS = 50  # read from one call; the pipeline sends fewer

EXT_RE = re.compile(r"[a-z0-9]{1,10}")


class _NotThere(Exception):
    """Nobody answers at the socket. Nothing has been sent yet."""


class _Broken(Exception):
    """The connection ended, or the time was up, before the answer was complete."""


class _Refused(Exception):
    """An answer that says no, or that can't be used: trying again won't help."""


@dataclass(frozen=True)
class _Offer:
    title: str  # what the sidecar calls itself, for the log
    steps: tuple[str, ...]


class Sidecar:
    def __init__(self, config: SidecarConfig, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.name = config.name
        self.folder = SharedFolder(config.folder)
        self.timeout_s = float(config.timeout_s)
        self.socket_path = os.path.join(config.folder, SIDECAR_SOCKET)
        self.options: dict[str, dict[str, Any]] = {}  # of the steps the config uses, by name
        self.offered: tuple[str, ...] = ()
        self.ends_at: float | None = None  # when this job's calls must be over (clock)
        self.sleep, self.clock = sleep, clock

    def __str__(self) -> str:
        return f"the sidecar {self.name!r}"

    # --- is it there, and does it do what the config wants ---------------------

    def describe(self, give_up_at: float) -> _Offer:
        """Ask what it offers, sending the options of the steps in use so that it can check them. Until `give_up_at` it asks
        again while nobody answers."""
        request = {"v": PROTOCOL, "call": "describe", "options": self.options}
        while True:
            try:
                answer = self._ask(request, DESCRIBE_S)
                break
            except (_NotThere, _Broken) as e:
                if self.clock() + RETRY_S >= give_up_at:
                    raise _Refused(f"{self} is not there: {self.folder.problem() or e}") from None
                self.sleep(RETRY_S)
        if answer["event"] == "error":
            raise _Refused(f"{self} says: {answer['detail'] or 'error'}")
        versions = [v for v in _list(answer.get("versions")) if type(v) is int]
        if PROTOCOL not in versions:
            older = bool(versions) and max(versions) < PROTOCOL
            raise _Refused(f"{self} speaks version {', '.join(map(str, versions)) or '?'} of the sidecar contract and this "
                           f"helper version {PROTOCOL}: update {'the sidecar' if older or not versions else 'the helper'}")
        title = " ".join(filter(None, (one_line(answer.get("name"), 60), one_line(answer.get("version"), 40))))
        steps = tuple(s for s in _list(answer.get("steps")) if isinstance(s, str))
        missing = [step for step in self.options if step not in steps]
        if missing:
            raise _Refused(f"{self} ({title or '?'}) doesn't offer the step {missing[0]!r}; it offers "
                           f"{', '.join(map(repr, steps)) or 'none'}")
        return _Offer(title or "?", steps)

    def start(self, give_up_at: float) -> None:
        try:
            offer = self.describe(give_up_at)
        except _Refused as e:
            raise ConfigError(str(e)) from None
        self.offered = offer.steps
        log.info("Sidecar %s: %s, with the steps %s", self.name, offer.title, ", ".join(offer.steps) or "none")

    def use(self, step: str, options: dict[str, Any]) -> SidecarStep:
        try:
            json.dumps(options, allow_nan=False)
        except (TypeError, ValueError) as e:
            raise ConfigError(f"[plugins.{step}] has a value that can't be sent to {self}: {e}") from None
        self.options[step] = options
        return SidecarStep(step, self)

    def begin_job(self, ends_at: float | None, give_up_at: float) -> None:
        """Before anything is fetched for a job: when its calls must be over, and whether the sidecar is there and still
        offers what the config uses. It may have been updated since the last job."""
        self.ends_at = ends_at
        try:
            self.offered = self.describe(give_up_at).steps
        except _Refused as e:
            raise FetchFailed("error", str(e)) from None

    # --- one call ----------------------------------------------------------------

    def _left(self) -> float:
        """How long a call may take now."""
        return self.timeout_s if self.ends_at is None else min(self.timeout_s, self.ends_at - self.clock())

    def step(self, name: str, folder: CallFolder, given: dict[str, Any], job: Job, plog: logging.Logger
             ) -> tuple[dict[str, Any], list[JobWarning]]:
        """Have a step look at the file `given` in `folder`. Returns its result, unchecked, and its warnings."""
        who = f"{name} ({self})"
        warnings: list[JobWarning] = []
        progress = ProgressLog(plog)

        def on_event(event: dict[str, Any]) -> None:
            if event["event"] == "progress":
                progress(event)
            elif len(warnings) < MAX_WARNINGS:
                warnings.append(JobWarning(event["code"], event["detail"]))

        give_up_at = self.clock() + JOB_WAIT_S
        while True:
            timeout = self._left()
            if timeout <= 0:
                raise FetchFailed("error", f"{who}: no time left for it in this job")
            request = {"v": PROTOCOL, "call": "step", "name": name, "options": self.options[name], "timeout_s": int(timeout),
                       "job": _job(job), "folder": folder.name, "file": given}
            try:
                answer = self._ask(request, timeout, on_event)
                break
            except _NotThere as e:  # it was there when the job began: it may be restarting
                if self.clock() + RETRY_S >= give_up_at:
                    raise FetchFailed("error", f"{who} is not there: {e}") from None
                self.sleep(RETRY_S)
            except _Broken as e:
                raise FetchFailed("error", f"{who} {e}") from None
        if answer["event"] == "error":
            raise FetchFailed(answer["reason"], f"{name}: {answer['detail'] or 'it failed without saying why'}")
        return answer, warnings

    def _ask(self, request: dict[str, Any], timeout_s: float, on_event: Callable[[dict[str, Any]], None] | None = None
             ) -> dict[str, Any]:
        """One connection: send the request, pass each progress and warning event on, and return the `result` or `error`.
        It all happens in the calling thread, because the job's log on the site takes only that thread's lines."""
        line = json.dumps(request, allow_nan=False).encode() + b"\n"
        ends_at = self.clock() + timeout_s
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:  # closing it tells the sidecar to stop
            try:
                if not stat.S_ISSOCK(os.lstat(self.socket_path).st_mode):
                    raise _NotThere(f"{self.socket_path} is not a socket")
                sock.settimeout(min(DESCRIBE_S, timeout_s))
                sock.connect(self.socket_path)
            except OSError as e:
                raise _NotThere(f"nobody answers at {self.socket_path} ({e.strerror or e})") from None
            reader = LineReader()
            try:
                sock.settimeout(timeout_s)
                sock.sendall(line)
                while True:
                    sock.settimeout(max(0.001, ends_at - self.clock()))
                    data = sock.recv(65536)
                    if not data:
                        raise _Broken("stopped before it gave an answer")
                    for raw in reader.feed(data):
                        event = parse_event(raw)
                        if event is None:
                            log.debug("Not an event from %s: %.200r", self, raw)
                        elif event["event"] in ("result", "error"):
                            return event
                        elif on_event is not None:
                            on_event(event)
                    if self.clock() >= ends_at:
                        raise TimeoutError
            except TimeoutError:
                raise _Broken(f"took longer than {timeout_s:.0f} s") from None
            except OSError as e:
                raise _Broken(f"stopped before it gave an answer ({e.strerror or e})") from None


def begin_job(sidecars: list[Sidecar], lease_s: float | None) -> None:
    """Get every sidecar ready for a job. They share one end, which leaves time for the upload, and one wait: a slow one
    takes from the job's time and doesn't move the end for the others."""
    now = time.monotonic()
    ends_at = None if lease_s is None else now + max(lease_s - UPLOAD_S, lease_s / 2)
    for sidecar in sidecars:
        sidecar.begin_job(ends_at, now + JOB_WAIT_S)


class SidecarStep:
    """A step of a sidecar, with the `run` every step has."""

    def __init__(self, name: str, sidecar: Sidecar):
        self.name = name
        self.sidecar = sidecar

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched:
        name = f"in.{fetched.ext}" if EXT_RE.fullmatch(fetched.ext) else "in"
        info = {k: v for k, v in pick_info(fetched.info).items() if isinstance(v, str) or number(v) is not None}
        with self.sidecar.folder.call() as folder:
            try:
                folder.put(fetched.path, name)
            except OSError as e:
                raise FetchFailed("error", f"{self.name}: the file can't be copied to {self.sidecar} ({e.strerror or e})") from None
            answer, warnings = self.sidecar.step(self.name, folder, {"path": name, "ext": fetched.ext, "info": info}, job, log)
            verdict = answer.get("verdict", "accept")
            if verdict == "accept":
                return self._take(answer, fetched, warnings, folder, job)
            if verdict != "next":
                raise FetchFailed("error", f"{self.name} gave a verdict this helper doesn't know: {verdict!r:.60}")
            fallback = None
            if isinstance(answer.get("fallback"), dict):
                try:
                    fallback = self._take(answer["fallback"], fetched, warnings, folder, job)
                except FetchFailed as e:  # it is turned down either way
                    log.warning("The fallback can't be used: %s", e.detail)
            raise TryNext(one_line(answer.get("reason"), 500) or "turned down without a reason", fallback,
                          answer["code"] if isinstance(answer.get("code"), str) else "fallback_used")

    def _take(self, given: dict[str, Any], before: Fetched, warnings: list[JobWarning], folder: CallFolder, job: Job
              ) -> Fetched:
        """The file an answer gives: the one the step was handed, or its new one, copied to where the old one was."""
        after = replace(before, info=_changed(before.info, given.get("info")), warnings=[*before.warnings, *warnings])
        if given.get("path") is None:
            return after
        ext = given.get("ext")
        if not isinstance(ext, str) or not EXT_RE.fullmatch(ext):
            raise FetchFailed("error", f"{self.name} gave a new file without its type (`ext`)")
        target = os.path.join(os.path.dirname(before.path), f"{self.name}-{secrets.token_hex(4)}.{ext}")
        try:
            folder.take(given["path"], target, job.limits["max_bytes"], self.name)
        except OSError as e:
            raise FetchFailed("error", f"{self.name}: its file can't be copied back ({e.strerror or e})") from None
        os.remove(before.path)  # only the newest file is kept around while the job runs
        return replace(after, path=target, ext=ext, size=None)


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _job(job: Job) -> dict[str, Any]:
    """What a sidecar is told about a job, field by field: never its id."""
    return {"search": job.search, "url": job.url, "hints": dict(job.hints),
            "limits": {k: job.limits[k] for k in ("max_seconds", "max_bytes")}}


def _changed(info: dict[str, Any], changes: Any) -> dict[str, Any]:
    """`info` with a step's changes: a field it sets is replaced, one it sets to null is dropped, the others stay."""
    out = dict(info)
    if isinstance(changes, dict):
        for field in (*INFO_FIELDS, *NAME_FIELDS):
            if field not in changes:
                continue
            if changes[field] is None:
                out.pop(field, None)
                continue
            value = number(changes[field]) if field == "duration" else one_line(changes[field], 1000)
            if value and (field != "duration" or value > 0):  # else it isn't one: the field stays as it was
                out[field] = value
    return out


# --- all of them -------------------------------------------------------------------


def start_sidecars(config: FetcherConfig, wait_s: float = START_WAIT_S) -> list[Sidecar]:
    """Connect to every sidecar in the config and ask what it offers. Raises ConfigError when one isn't there in time."""
    sidecars = [Sidecar(one) for one in config.sidecars]
    give_up_at = time.monotonic() + wait_s
    for sidecar in sidecars:
        sidecar.start(give_up_at)
    return sidecars


def sidecar_step(name: str, options: dict[str, Any], sidecars: Iterable[Sidecar], builtin: bool) -> SidecarStep | None:
    """The sidecar's step a name in the config's `steps` stands for, or None when no sidecar offers it. A name that could
    mean two things is a ConfigError: which program gets the file must never be a guess."""
    offers = [str(s) for s in sidecars if name in s.offered]
    if not offers:
        return None
    if builtin:
        raise ConfigError(f"{offers[0]} offers the step {name!r}, which is the name of a built-in one; give it another name")
    offers += [f"the installed plugin {ep.value}" for ep in installed(STEP_GROUP).get(name, [])]
    if len(offers) > 1:
        raise ConfigError(f"the step {name!r} is offered by {' and by '.join(offers)}; remove one, or rename its step")
    return next(s for s in sidecars if name in s.offered).use(name, options)


def check_sidecars(sidecars: Iterable[Sidecar], wait_s: float = START_WAIT_S) -> None:
    """Once every step is picked: have each sidecar check the options of its steps, and refuse one nothing uses."""
    give_up_at = time.monotonic() + wait_s
    for sidecar in sidecars:
        if not sidecar.options:
            raise ConfigError(f"[sidecars.{sidecar.name}] is set but none of its steps is in steps (it offers "
                              f"{', '.join(map(repr, sidecar.offered)) or 'none'})")
        try:
            sidecar.describe(give_up_at)
        except _Refused as e:
            raise ConfigError(str(e)) from None
