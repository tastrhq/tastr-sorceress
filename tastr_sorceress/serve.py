"""`tastr-sorceress serve-plugins`: the other side of sidecar.py. It offers the plugins installed beside it as a sidecar.

So the image a plugin lives in can run as a second container, without the key, while the official image does the pairing, the
checks and the upload. The plugins are the same ones, written the same way (plugins.py); only where they run changes. The
contract is in docs/sidecars.md.

Every call gets a process of its own, forked from this one, which has no threads. That is the only sure way to stop a plugin in
the middle of its work: when the helper closes the connection, the process gets an exception first, so that a plugin's `finally`
can stop its programs, and GRACE_S later it is killed with everything in its process group. A plugin that crashes takes only its
own call with it.

A plugin is held to the same rules here as inside the helper: its calls run under the private-address guard (SIDECAR_LOCAL_HOSTS
names the exceptions, as [network] local_hosts does there), and its file must be a plain one in the call's folder. The helper
checks everything again, since it can't know who is answering.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import secrets
import select
import signal
import socket
import threading
import time
from typing import Any, Callable, Iterable

from . import __version__
from .config import BUILTIN_SOURCES, BUILTIN_STEPS, MAX_SOCKET_PATH, NAME_RE, SIDECAR_SOCKET, ConfigError, parse_local_host
from .events import LEVELS, MAX_LINE
from .fetch import pick_info, public_addresses_only
from .pipeline import TAG_FIELDS, check_file, plugin_log
from .plugins import (REASONS, SOURCE_GROUP, STEP_GROUP, Candidate, Fetched, FetchFailed, Job, JobWarning, NotFound, TryNext,
                      clean_hints, gives_candidates, installed, make_plugin)
from .shared import SharedFolder, is_bare_name
from .sidecar import EXT_RE, MAX_SOURCE_DATA, PROTOCOL

log = logging.getLogger(__name__)

DEFAULT_FOLDER = "/sidecar"
READ_S = 10.0  # how long the request may take to arrive
GRACE_S = 10.0  # how long a call the helper gave up on may take to clean up

Offer = dict[str, list[str]]  # the names of the installed plugins, for "source" and "step"


class _GaveUp(BaseException):
    """The helper closed the connection. Not an Exception, so that no plugin takes it for a failure of its own."""


def serve_from_env(env: dict[str, str]) -> None:
    """Serve until stopped. Raises ConfigError when that can't work."""
    hosts = set()
    for entry in filter(None, map(str.strip, (env.get("SIDECAR_LOCAL_HOSTS") or "").split(","))):
        try:
            hosts.add(parse_local_host(entry))
        except ConfigError:
            raise ConfigError(f"SIDECAR_LOCAL_HOSTS: {entry!r} is not a host name or address with an optional :port") from None
    serve(env.get("SIDECAR_FOLDER") or DEFAULT_FOLDER, frozenset(hosts))


def offered() -> Offer:
    """What is installed here. Nothing is loaded: that waits until the helper wants it."""
    return {kind: sorted(name for name in installed(group) if NAME_RE.fullmatch(name) and name not in builtin)
            for kind, group, builtin in (("source", SOURCE_GROUP, BUILTIN_SOURCES), ("step", STEP_GROUP, BUILTIN_STEPS))}


def serve(folder: str, local_hosts: frozenset[tuple[str, str | None]] = frozenset()) -> None:
    offer = offered()
    if not any(offer.values()):
        raise ConfigError("no plugin is installed here, so there is nothing to serve")
    problem = SharedFolder(folder).problem()
    if problem:
        raise ConfigError(f"the folder shared with the helper can't be used: {problem}")
    path = os.path.join(folder, SIDECAR_SOCKET)
    if len(os.fsencode(path)) > MAX_SOCKET_PATH:
        raise ConfigError(f"{path} is too long for a socket: it may have {MAX_SOCKET_PATH} bytes")
    with public_addresses_only():
        pass  # loads what the guard needs, once: every call's process then has it from the start
    os.umask(0o077)
    try:
        os.unlink(path)  # left by an earlier run
    except FileNotFoundError:
        pass
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, _Calls() as calls:
        server.bind(path)
        server.listen()
        log.info("tastr-sorceress %s serves %s at %s", __version__,
                 "; ".join(f"{kind}s {', '.join(names)}" for kind, names in offer.items() if names), path)
        while True:
            calls.wait_for(server)
            conn, _ = server.accept()
            with conn:
                calls.start(lambda: (server.close(), _Call(conn, offer, folder, local_hosts).run()))


class _Calls:
    """The processes of the calls that are running."""

    def __init__(self) -> None:
        self.pids: set[int] = set()

    def __enter__(self) -> _Calls:
        # A signal that arrives just before a wait begins doesn't end that wait by itself, so each one also writes here.
        self._woken, self._waker = socket.socketpair()
        self._woken.setblocking(False)
        self._waker.setblocking(False)
        signal.set_wakeup_fd(self._waker.fileno(), warn_on_full_buffer=False)
        signal.signal(signal.SIGCHLD, self._reap)
        return self

    def __exit__(self, *exc: Any) -> None:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        signal.set_wakeup_fd(-1)
        self._woken.close()
        self._waker.close()
        for pid in self.pids:  # none of them may outlive this program
            _signal_group(pid, signal.SIGKILL)

    def wait_for(self, server: socket.socket) -> None:
        """Wait until somebody connects. Signals are handled meanwhile; the one to stop raises out of here."""
        while True:
            ready, _, _ = select.select([server, self._woken], [], [])
            if self._woken in ready:
                self._woken.recv(1024)
            if server in ready:
                return

    def start(self, work: Callable[[], Any]) -> None:
        """Run `work` in a new process. Signals wait meanwhile, so that none finds it half known."""
        waiting = {signal.SIGCHLD, signal.SIGTERM, signal.SIGINT}
        signal.pthread_sigmask(signal.SIG_BLOCK, waiting)
        try:
            pid = os.fork()
            if pid == 0:
                try:
                    os.setsid()  # a process group of its own, and no Ctrl-C from this one's terminal
                    signal.set_wakeup_fd(-1)
                    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, waiting)
                    work()
                except BaseException:
                    log.exception("A call ended badly")
                finally:
                    _signal_group(os.getpid(), signal.SIGKILL)  # with whatever a plugin left running, and this process
                    os._exit(1)
            self.pids.add(pid)
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, waiting)

    def _reap(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)  # any: as the first program in a container it inherits strays
            except ChildProcessError:
                return
            if pid == 0:
                return
            self.pids.discard(pid)


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


class _Call:
    """One call, in its own process: a line with the request comes in, event lines go out."""

    def __init__(self, conn: socket.socket, offer: Offer, folder: str, local_hosts: frozenset[tuple[str, str | None]]):
        self.conn, self.offer, self.folder, self.local_hosts = conn, offer, folder, local_hosts
        self.over = False  # the answer is on its way, so the helper may close the connection

    def run(self) -> None:
        request = self._read()
        if request is None:
            return
        signal.signal(signal.SIGTERM, self._on_term)
        threading.Thread(target=self._watch, daemon=True).start()
        what = " ".join(str(part)[:70] for part in (request.get("call"), request.get("name")) if part)
        to_helper = _LogToHelper(self)
        logging.getLogger().addHandler(to_helper)
        try:
            with public_addresses_only(self.local_hosts):
                event, answer = "result", self._do(request)
        except _GaveUp:
            log.info("The helper gave up on %s", what)
            return
        except FetchFailed as e:
            reason, detail = (e.reason, e.detail) if e.reason in REASONS else ("error", f"{e.reason}: {e.detail}")
            event, answer = "error", {"reason": reason, "detail": detail}
        except ConfigError as e:
            event, answer = "error", {"reason": "error", "detail": str(e)}
        except Exception as e:
            log.exception("%s failed", what)
            event, answer = "error", {"reason": "error", "detail": f"{type(e).__name__}: {e}"}
        finally:
            logging.getLogger().removeHandler(to_helper)
        self.over = True
        try:
            try:
                self.send(event, **answer)
            except FetchFailed as e:  # too long
                self.send("error", reason=e.reason, detail=e.detail)
        except _GaveUp:
            log.info("The helper gave up on %s", what)

    def _read(self) -> dict[str, Any] | None:
        self.conn.settimeout(READ_S)
        try:
            with self.conn.makefile("rb") as lines:
                request = json.loads(lines.readline(4 * MAX_LINE))
        except (OSError, ValueError, RecursionError) as e:
            log.warning("A call that can't be read: %s", e)
            return None
        self.conn.settimeout(None)
        return request if isinstance(request, dict) else {}

    def send(self, event: str, **fields: Any) -> None:
        line = json.dumps({"event": event, **fields}, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
        if len(line) > MAX_LINE:  # the helper would drop it and wait for an answer that never comes
            raise FetchFailed("error", f"an answer of {len(line)} bytes is longer than the {MAX_LINE} the contract allows")
        try:
            self.conn.sendall(line)
        except OSError:
            raise _GaveUp from None

    # --- when the helper gives up --------------------------------------------------

    def _watch(self) -> None:
        """In a thread: the helper says nothing after its request, so when reading ends, it has closed the connection."""
        try:
            while self.conn.recv(1024):
                pass
        except OSError:
            pass
        ends_at = time.monotonic() + GRACE_S
        while time.monotonic() < ends_at:
            if not self.over:  # again, if need be: one that arrives just before the thread starts to wait doesn't end the wait
                signal.pthread_kill(threading.main_thread().ident, signal.SIGTERM)  # it gets _GaveUp, whatever it waits for
            time.sleep(0.2)
        _signal_group(os.getpid(), signal.SIGKILL)

    def _on_term(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        if not self.over:
            self.over = True  # once: what it interrupts is cleaning up from then on
            raise _GaveUp

    # --- the calls -----------------------------------------------------------------

    def _do(self, request: dict[str, Any]) -> dict[str, Any]:
        call, name, options = request.get("call"), request.get("name"), request.get("options") or {}
        if call == "describe":
            if request.get("v") == PROTOCOL:
                # A helper before 0.12.0 doesn't say what it uses; it knows steps only.
                uses = {"source": request.get("sources") or (), "step": request.get("steps") or ()}
                for kind, names in uses.items() if any(uses.values()) else [("step", options)]:
                    for wanted in names:
                        if wanted in self.offer[kind]:
                            self._start(kind, wanted, options.get(wanted) or {})
            return {"versions": [PROTOCOL], "name": "tastr-sorceress serve-plugins", "version": __version__,
                    "sources": self.offer["source"], "steps": self.offer["step"]}
        kind = {"candidates": "source", "fetch": "source", "step": "step"}.get(call)
        if request.get("v") != PROTOCOL or kind is None or name not in self.offer[kind]:
            raise FetchFailed("error", f"this sidecar doesn't know the call {call!r:.40} for {name!r:.70}")
        plugin, plog, job = self._start(kind, name, options), plugin_log(kind, name), _job(request["job"])
        if call == "candidates":
            return self._candidates(plugin, job, request.get("max_candidates"), plog)
        if not is_bare_name(request["folder"]):
            raise FetchFailed("error", "the call names no folder of its own")
        folder = os.path.join(os.path.realpath(self.folder), request["folder"])
        if call == "fetch":
            return self._fetch(plugin, name, request["candidate"], job, folder, plog)
        return self._step(plugin, name, request["file"], job, folder, plog)

    @staticmethod
    def _start(kind: str, name: str, options: dict[str, Any]) -> Any:
        plugin = make_plugin(kind, name, options)
        if kind == "source" and not gives_candidates(plugin):
            raise ConfigError(f"the source {name!r} has only fetch(), which gets its link from the helper's own search; a "
                              "sidecar's source needs candidates() and fetch_candidate()")
        return plugin

    def _candidates(self, plugin: Any, job: Job, most: Any, plog: logging.Logger) -> dict[str, Any]:
        try:
            for found in itertools.islice(plugin.candidates(job, plog), most if type(most) is int and most > 0 else None):
                if not isinstance(found, Candidate):
                    raise FetchFailed("error", f"candidates() gave a {type(found).__name__}, not a Candidate")
                try:
                    size = len(json.dumps(found.source_data, allow_nan=False))
                except (TypeError, ValueError) as e:
                    raise FetchFailed("error", f"a candidate's source_data must be plain JSON in a sidecar: {e}") from None
                if size > MAX_SOURCE_DATA:
                    raise FetchFailed("error", f"a candidate's source_data has {size} bytes; a sidecar's may have "
                                               f"{MAX_SOURCE_DATA}")
                url = found.url if isinstance(found.url, str) else ""  # not a link: the helper refuses it, and says why
                self.send("candidate", url=url, title=found.title, duration=found.duration, channel=found.channel,
                          source_data=found.source_data)
        except (NotFound, TryNext) as e:
            return {"verdict": "next", "reason": str(e)}
        return {}

    def _fetch(self, plugin: Any, name: str, told: dict[str, Any], job: Job, folder: str, plog: logging.Logger
               ) -> dict[str, Any]:
        candidate = Candidate(told["url"], told.get("title"), told.get("duration"), told.get("channel"), told.get("source_data"))

        def answer(fetched: Any) -> dict[str, Any]:
            file = self._file(fetched, folder, job, f"the source {name!r}")
            self._warn(fetched)
            return {**file, "info": _known(fetched.info)}

        try:
            return answer(plugin.fetch_candidate(candidate, job, folder, plog))
        except NotFound as e:
            return {"verdict": "next", "reason": str(e)}
        except TryNext as e:
            return self._next(e, answer)

    def _step(self, plugin: Any, name: str, told: dict[str, Any], job: Job, folder: str, plog: logging.Logger
              ) -> dict[str, Any]:
        if not is_bare_name(told["path"]):
            raise FetchFailed("error", "the call names no file")
        path = os.path.join(folder, told["path"])
        known = [JobWarning(w["code"], w["detail"], w.get("from") or "") for w in told.get("warnings") or ()]
        given = Fetched(path, told.get("ext") or "", pick_info(told.get("info") or {}), os.path.getsize(path), list(known))
        before, ext, stamp = _known(given.info), given.ext, _stamp(path)

        def answer(fetched: Any) -> dict[str, Any]:
            who = f"the step {name!r}"
            same = isinstance(fetched, Fetched) and (fetched.path, fetched.ext, _stamp(path)) == (path, ext, stamp)
            file = {} if same else self._file(fetched, folder, job, who)
            self._warn(given, fetched, known=known)  # a step may add to the file it was given and return a new one
            after = {k: v for k, v in _known(fetched.info).items() if k not in TAG_FIELDS or isinstance(fetched.info.get(k), str)}
            changes = {k: after.get(k) for k in {**before, **after} if after.get(k) != before.get(k)}
            return {**file, **({"info": changes} if changes else {})}

        try:
            return answer(plugin.run(given, job, plog))
        except NotFound:
            raise FetchFailed("error", f"the step {name!r} raised NotFound, which only sources may") from None
        except TryNext as e:
            return self._next(e, answer)

    # --- what goes back ------------------------------------------------------------

    def _file(self, fetched: Any, folder: str, job: Job, who: str) -> dict[str, Any]:
        """The file a plugin gave, held to the pipeline's own checks, under a plain name directly in the call's folder."""
        if not isinstance(fetched, Fetched):
            raise FetchFailed("error", f"{who} gave a {type(fetched).__name__}, not a Fetched")
        checked = check_file(fetched, folder, job.limits, who)
        ext = checked.ext
        if not EXT_RE.fullmatch(ext):  # no reason to fail yet: a later step may find out what it is
            if ext:
                log.warning("%s gave a file of the type %.40r, which is taken for unknown", who, ext)
            ext = ""
        name = f"out-{secrets.token_hex(4)}" + (f".{ext}" if ext else "")
        os.rename(checked.path, os.path.join(folder, name))
        return {"path": name, "ext": ext}

    def _next(self, verdict: TryNext, answer: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
        said = {"verdict": "next", "reason": verdict.reason, "code": verdict.code}
        if verdict.fallback is not None:
            try:
                said["fallback"] = answer(verdict.fallback)
            except FetchFailed as e:
                log.warning("The fallback can't be used: %s", e.detail)
        return said

    def _warn(self, *files: Fetched, known: Iterable[JobWarning] = ()) -> None:
        """Send the warnings on `files`, without the `known` ones, which the helper told this side."""
        said: list[Any] = list(known)
        for fetched in files:
            for warning in fetched.warnings if isinstance(fetched.warnings, (list, tuple)) else ():
                if warning in said:
                    continue
                said.append(warning)
                if isinstance(warning, JobWarning) and isinstance(warning.code, str) and isinstance(warning.detail, str):
                    self.send("warning", code=warning.code[:100], detail=warning.detail[:1000])
                else:
                    log.info("Left out a malformed warning: %.200r", warning)


class _LogToHelper(logging.Handler):
    """Sends what is logged during a call to the helper, for the job's log. Only the thread that does the work: the
    connection is written by one thread, and the helper has the same rule."""

    def __init__(self, call: _Call):
        super().__init__(logging.getLogger().getEffectiveLevel())
        self.call = call
        self.thread_id = threading.get_ident()

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id or self.call.over:
            return
        try:
            text = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                text += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
            level = next((name for name, value in reversed(LEVELS.items()) if record.levelno >= value), "debug")
        except Exception:  # a broken record never stops a call
            return
        self.call.send("log", level=level, message=text[:2000])


def _job(told: dict[str, Any]) -> Job:
    """The job as a plugin gets it. The helper doesn't say its id, nor `part_bytes`, which only matters to the upload."""
    hosts = told.get("allow_hosts")
    return Job(id="sidecar", url=told.get("url"), limits=dict(told["limits"]), hints=clean_hints(told.get("hints")),
               allow_hosts=tuple(hosts) if isinstance(hosts, list) else None, search=bool(told.get("search")))


def _known(info: Any) -> dict[str, Any]:
    """The fields of `info` that go to the helper, without the ones nobody knows."""
    return {k: v for k, v in pick_info(info if isinstance(info, dict) else {}).items() if v is not None}


def _stamp(path: str) -> tuple[int, int, int] | None:
    """Changes whenever the file does: the time in it is the system's own, which no program can set back."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_ctime_ns
