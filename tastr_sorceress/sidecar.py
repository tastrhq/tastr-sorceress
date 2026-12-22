"""Sidecars: sources and steps that run in a program of their own beside the helper, usually a second container.

The two share a folder (`[sidecars.<name>] folder`) and nothing else. The sidecar listens on the Unix socket `plugin.sock` in
it; the helper connects for each call, sends one JSON line and reads event lines (events.py) up to the `result` or `error`.
The whole contract is in docs/sidecars.md.

To the pipeline a sidecar's source and step are like any other (`SidecarSource`, `SidecarStep`), so everything the pipeline
holds plugins to holds for them too: a candidate's link passes the allowlist before the sidecar is asked to fetch it. What is
different is how little a sidecar gets: a folder of its own for each call, with a copy of the file for a step, what is known
about the song, and its options. Never the key, the site's address, the job's id, or the helper's own folders. What it says is
checked before it is used, and a file comes back only as a copy (shared.py).

The helper can't see what a sidecar connects to: the private-address guard works inside this process only. So it can't see
either whether a sidecar's source really fetched the link it was given.

A sidecar that isn't there when a job begins fails the job when one of its steps is in use, since the file couldn't be finished.
One that only offers sources is left out of that job, and the next source gets its turn.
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
from typing import Any, Callable, Iterable, Iterator

from .config import BUILTIN_SOURCES, BUILTIN_STEPS, SIDECAR_SOCKET, ConfigError, FetcherConfig, SidecarConfig
from .events import EventLog, LineReader, number, one_line, parse_event
from .fetch import INFO_FIELDS, NAME_FIELDS, pick_info
from .plugins import (SOURCE_GROUP, STEP_GROUP, Candidate, Fetched, FetchFailed, Job, JobWarning, NotFound, TryNext,
                      installed)
from .shared import CallFolder, SharedFolder

log = logging.getLogger(__name__)

PROTOCOL = 1  # the version of the contract this helper speaks

START_WAIT_S = 60.0  # how long the start waits for the sidecars to be there, together
JOB_WAIT_S = 30.0  # the same for a job: one may just be updating
DESCRIBE_S = 5.0  # how long `describe` may take, and connecting
UPLOAD_S = 120.0  # what a job's lease keeps for the start of the upload, which renews it
RETRY_S = 0.5
MAX_WARNINGS = 50  # read from one call; the pipeline sends fewer
MAX_TOLD_WARNINGS = 10  # what a step is told of those from before it, as many as the site takes
MAX_SOURCE_DATA = 16 * 1024  # bytes of a candidate's `source_data` as JSON: it goes back in a line of at most 64 KiB

EXT_RE = re.compile(r"[a-z0-9]{1,10}")


class _NotThere(Exception):
    """Nobody answers at the socket. Nothing has been sent yet."""


class _Broken(Exception):
    """The connection ended, or the time was up, before the answer was complete."""


class _Refused(Exception):
    """An answer that says no, or that can't be used: trying again won't help."""


class _NoAnswer(Exception):
    """A call that got no answer, with the reason for the person."""


@dataclass(frozen=True)
class _Offer:
    title: str = "?"  # what the sidecar calls itself, for the log
    sources: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()

    def names(self, kind: str) -> tuple[str, ...]:
        return self.sources if kind == "source" else self.steps

    def __str__(self) -> str:
        said = [f"the {kind}{'' if len(names) == 1 else 's'} {', '.join(map(repr, names))}"
                for kind in ("source", "step") if (names := self.names(kind))]
        return " and ".join(said) or "nothing"


class Sidecar:
    def __init__(self, config: SidecarConfig, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.name = config.name
        self.folder = SharedFolder(config.folder)
        self.timeout_s = float(config.timeout_s)
        self.socket_path = os.path.join(config.folder, SIDECAR_SOCKET)
        self.options: dict[str, dict[str, Any]] = {}  # of the sources and steps the config uses, by name
        self.uses: dict[str, list[str]] = {"source": [], "step": []}  # their names
        self.offered = _Offer()
        self.ends_at: float | None = None  # when this job's calls must be over (clock)
        self.away = ""  # why its sources are left out of this job
        self.sleep, self.clock = sleep, clock

    def __str__(self) -> str:
        return f"the sidecar {self.name!r}"

    # --- is it there, and does it do what the config wants ---------------------

    def describe(self, give_up_at: float) -> _Offer:
        """Ask what it offers, sending the options of what is in use so that it can check them. Until `give_up_at` it asks
        again while nobody answers."""
        request = {"v": PROTOCOL, "call": "describe", "sources": self.uses["source"], "steps": self.uses["step"],
                   "options": self.options}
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
        title = " ".join(filter(None, (one_line(answer.get("name"), 60), one_line(answer.get("version"), 40)))) or "?"
        offer = _Offer(title, *(tuple(name for name in _list(answer.get(field)) if isinstance(name, str))
                                for field in ("sources", "steps")))
        for kind, names in self.uses.items():
            for name in names:
                if name not in offer.names(kind):
                    raise _Refused(f"{self} ({title}) doesn't offer the {kind} {name!r}; it offers {offer}")
        return offer

    def start(self, give_up_at: float) -> None:
        try:
            self.offered = self.describe(give_up_at)
        except _Refused as e:
            raise ConfigError(str(e)) from None
        log.info("Sidecar %s: %s, with %s", self.name, self.offered.title, self.offered)

    def use(self, kind: str, name: str, options: dict[str, Any]) -> None:
        try:
            json.dumps(options, allow_nan=False)
        except (TypeError, ValueError) as e:
            raise ConfigError(f"[plugins.{name}] has a value that can't be sent to {self}: {e}") from None
        self.options[name] = options
        self.uses[kind].append(name)

    def begin_job(self, ends_at: float | None, give_up_at: float) -> None:
        """Before anything is fetched for a job: when its calls must be over, and whether the sidecar is there and still
        offers what the config uses. It may have been updated since the last job."""
        self.ends_at, self.away = ends_at, ""
        try:
            self.offered = self.describe(give_up_at)
        except _Refused as e:
            if self.uses["step"]:
                raise FetchFailed("error", str(e)) from None
            self.away = str(e)
            log.warning("%s; leaving it out of this job", e)

    # --- one call ----------------------------------------------------------------

    def _left(self) -> float:
        """How long a call may take now."""
        return self.timeout_s if self.ends_at is None else min(self.timeout_s, self.ends_at - self.clock())

    def call(self, call: str, name: str, about: dict[str, Any], plog: logging.Logger,
             on_candidate: Callable[[dict[str, Any]], None] | None = None) -> tuple[dict[str, Any], list[JobWarning]]:
        """Have a source or step do something; `about` is what the call is about. Returns the result, unchecked, and the
        warnings. Raises FetchFailed when the sidecar says it failed, and _NoAnswer when it says nothing in time."""
        who = f"{name} ({self})"
        warnings: list[JobWarning] = []
        to_log = EventLog(plog)

        def on_event(event: dict[str, Any]) -> None:
            if event["event"] == "candidate":
                if on_candidate is not None:
                    on_candidate(event)
            elif event["event"] != "warning":
                to_log(event)
            elif len(warnings) < MAX_WARNINGS:
                warnings.append(JobWarning(event["code"], event["detail"]))

        give_up_at = self.clock() + JOB_WAIT_S
        while True:
            timeout = self._left()
            if timeout <= 0:
                raise _NoAnswer(f"{who}: no time left for it in this job")
            request = {"v": PROTOCOL, "call": call, "name": name, "options": self.options[name], "timeout_s": int(timeout),
                       **about}
            try:
                answer = self._ask(request, timeout, on_event)
                break
            except _NotThere as e:  # it was there when the job began: it may be restarting
                if self.clock() + RETRY_S >= give_up_at:
                    raise _NoAnswer(f"{who} is not there: {e}") from None
                self.sleep(RETRY_S)
            except _Broken as e:
                raise _NoAnswer(f"{who} {e}") from None
        if answer["event"] == "error":
            raise FetchFailed(answer["reason"], f"{name}: {answer['detail'] or 'it failed without saying why'}")
        return answer, warnings

    def _ask(self, request: dict[str, Any], timeout_s: float, on_event: Callable[[dict[str, Any]], None] | None = None
             ) -> dict[str, Any]:
        """One connection: send the request, pass every other event on, and return the `result` or `error`.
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
            doubts = [{"code": w.code, "detail": w.detail, "from": w.origin} for w in fetched.warnings[:MAX_TOLD_WARNINGS]]
            about = {"job": _job(job), "folder": folder.name,
                     "file": {"path": name, "ext": fetched.ext, "info": info, "warnings": doubts}}
            try:
                answer, warnings = self.sidecar.call("step", self.name, about, log)
            except _NoAnswer as e:
                raise FetchFailed("error", str(e)) from None
            return _verdict(self.name, answer, lambda given: self._take(given, fetched, warnings, folder, job), log)

    def _take(self, given: dict[str, Any], before: Fetched, warnings: list[JobWarning], folder: CallFolder, job: Job
              ) -> Fetched:
        """The file an answer gives: the one the step was handed, or its new one, copied to where the old one was."""
        after = replace(before, info=_changed(before.info, given.get("info")), warnings=[*before.warnings, *warnings])
        if given.get("path") is None:
            return after
        path, ext = _copy_out(self.name, given, folder, os.path.dirname(before.path), job)
        os.remove(before.path)  # only the newest file is kept around while the job runs
        return replace(after, path=path, ext=ext, size=None)


class SidecarSource:
    """A source of a sidecar, with the two candidate methods. It gives at most `most` finds a job, which is as many as the
    pipeline may try."""

    def __init__(self, name: str, sidecar: Sidecar, most: int):
        self.name = name
        self.sidecar = sidecar
        self.most = most

    def candidates(self, job: Job, log: logging.Logger) -> Iterator[Candidate]:
        if self.sidecar.away:
            raise NotFound(self.sidecar.away)
        found: list[Candidate] = []

        def add(event: dict[str, Any]) -> None:
            if len(found) < self.most and (candidate := _candidate(event, log)) is not None:
                found.append(candidate)

        # What goes wrong after a find matters only once the finds before it are used up, so they come first.
        problem: Exception | None = None
        try:
            answer, _ = self.sidecar.call("candidates", self.name, {"job": _job(job), "max_candidates": self.most},
                                          log, add)
            if answer.get("verdict") == "next":
                problem = NotFound(one_line(answer.get("reason"), 500))
        except _NoAnswer as e:
            problem = NotFound(str(e))
        except FetchFailed as e:
            problem = e
        yield from found
        if problem is not None:
            raise problem

    def fetch_candidate(self, candidate: Candidate, job: Job, workdir: str, log: logging.Logger) -> Fetched:
        told = {"url": candidate.url, "title": candidate.title, "duration": candidate.duration, "channel": candidate.channel,
                "source_data": candidate.source_data}
        with self.sidecar.folder.call() as folder:
            try:
                answer, warnings = self.sidecar.call(
                    "fetch", self.name, {"job": _job(job), "folder": folder.name, "candidate": told}, log)
            except _NoAnswer as e:
                raise TryNext(str(e)) from None

            def take(given: dict[str, Any]) -> Fetched:
                if given.get("path") is None:
                    raise FetchFailed("error", f"{self.name} gave no file")
                path, ext = _copy_out(self.name, given, folder, workdir, job)
                return Fetched(path, ext, _changed({}, given.get("info")), warnings=list(warnings))

            return _verdict(self.name, answer, take, log)


def _verdict(name: str, answer: dict[str, Any], take: Callable[[dict[str, Any]], Fetched], log: logging.Logger) -> Fetched:
    """What a `result` says about a file: use it (`take` gets it), or TryNext, with the fallback if there is one."""
    verdict = answer.get("verdict", "accept")
    if verdict == "accept":
        return take(answer)
    if verdict != "next":
        raise FetchFailed("error", f"{name} gave a verdict this helper doesn't know: {verdict!r:.60}")
    fallback = None
    if isinstance(answer.get("fallback"), dict):
        try:
            fallback = take(answer["fallback"])
        except FetchFailed as e:  # it is turned down either way
            log.warning("The fallback can't be used: %s", e.detail)
    raise TryNext(one_line(answer.get("reason"), 500) or "turned down without a reason", fallback,
                  answer["code"] if isinstance(answer.get("code"), str) else "fallback_used")


def _copy_out(name: str, given: dict[str, Any], folder: CallFolder, to: str, job: Job) -> tuple[str, str]:
    """Copy the file an answer names out of the call's folder, into the helper's own folder `to`: its new path and type."""
    ext = given.get("ext")
    if not isinstance(ext, str) or (ext and not EXT_RE.fullmatch(ext)):  # "" is an answer: a later step may find out
        raise FetchFailed("error", f"{name} gave a new file without its type (`ext`)")
    target = os.path.join(to, f"{name}-{secrets.token_hex(4)}" + (f".{ext}" if ext else ""))
    try:
        folder.take(given["path"], target, job.limits["max_bytes"], name)
    except OSError as e:
        raise FetchFailed("error", f"{name}: its file can't be copied back ({e.strerror or e})") from None
    return target, ext


def _candidate(event: dict[str, Any], log: logging.Logger) -> Candidate | None:
    """A find as the sidecar told it, or None for one that can't be used. The pipeline checks the link."""
    url, duration = event.get("url"), number(event.get("duration"))
    try:
        size = len(json.dumps(event.get("source_data"), allow_nan=False))
    except (ValueError, RecursionError):
        size = MAX_SOURCE_DATA + 1
    if not isinstance(url, str) or size > MAX_SOURCE_DATA:
        log.warning("Left out a find %s", "without a link" if not isinstance(url, str) else
                    f"with source_data that is not plain JSON of at most {MAX_SOURCE_DATA} bytes")
        return None
    return Candidate(url, one_line(event.get("title"), 300) or None, duration if duration and duration > 0 else None,
                     one_line(event.get("channel"), 300) or None, event.get("source_data"))


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _job(job: Job) -> dict[str, Any]:
    """What a sidecar is told about a job, field by field: never its id."""
    return {"search": job.search, "url": job.url, "hints": dict(job.hints),
            "limits": {k: job.limits[k] for k in ("max_seconds", "max_bytes")},
            "allow_hosts": None if job.allow_hosts is None else list(job.allow_hosts)}


def _changed(info: dict[str, Any], changes: Any) -> dict[str, Any]:
    """`info` with a step's changes: a field it sets is replaced, one it sets to null is dropped, the others stay. For a
    source it starts empty."""
    out = dict(info)
    if isinstance(changes, dict):
        for field in (*INFO_FIELDS, *NAME_FIELDS, "license"):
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


def pick_sidecar(kind: str, name: str, options: dict[str, Any], sidecars: Iterable[Sidecar]) -> Sidecar | None:
    """The sidecar whose source or step a name in the config's `sources` or `steps` stands for, or None when no sidecar offers
    it. A name that could mean two things is a ConfigError: which program gets the job must never be a guess."""
    offering = [s for s in sidecars if name in s.offered.names(kind)]
    if not offering:
        return None
    if name in (BUILTIN_SOURCES if kind == "source" else BUILTIN_STEPS):
        raise ConfigError(f"{offering[0]} offers the {kind} {name!r}, which is the name of a built-in one; give it another name")
    group = SOURCE_GROUP if kind == "source" else STEP_GROUP
    offers = [*map(str, offering), *(f"the installed plugin {ep.value}" for ep in installed(group).get(name, []))]
    if len(offers) > 1:
        raise ConfigError(f"the {kind} {name!r} is offered by {' and by '.join(offers)}; remove one, or rename its {kind}")
    offering[0].use(kind, name, options)
    return offering[0]


def check_sidecars(sidecars: Iterable[Sidecar], wait_s: float = START_WAIT_S) -> None:
    """Once every source and step is picked: have each sidecar check the options of its own, and refuse one nothing uses."""
    give_up_at = time.monotonic() + wait_s
    for sidecar in sidecars:
        if not sidecar.options:
            raise ConfigError(f"[sidecars.{sidecar.name}] is set but nothing it offers is in sources or steps (it offers "
                              f"{sidecar.offered})")
        try:
            sidecar.describe(give_up_at)
        except _Refused as e:
            raise ConfigError(str(e)) from None
