"""The folder the helper shares with a sidecar, and moving files in and out of it safely.

The sidecar can write there too, so nothing in it can be taken for what it looks like: a file named audio.m4a may be a link
to the helper's own key, or be swapped for one between a check and its use. So here

- a call gets a new folder with a name nobody can guess, opened right after it is made without following a link; everything
  after that goes through that open folder, never through its path;
- a file goes in only as a new file (never over, or through, something that is there already);
- a file comes out only by its bare name, opened without following a link, and only when what was opened is a plain file.
  It is copied, at most `max_bytes` of it, and every later check and the upload use the copy.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import secrets
import shutil
import stat
from typing import Any, Iterator

from .plugins import FetchFailed

log = logging.getLogger(__name__)

CALL_RE = re.compile(r"call-[0-9a-f]{16}")
CHUNK = 1 << 20

_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC  # NONBLOCK: opening a pipe would wait for a writer
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


class CallFolder:
    """The folder of one call. `name` is what the sidecar is told: a bare name inside the shared folder."""

    def __init__(self, name: str, fd: int):
        self.name = name
        self._fd = fd

    def put(self, path: str, name: str) -> None:
        """Copy the helper's own file `path` in, as the new file `name`."""
        with open(path, "rb") as src, os.fdopen(os.open(name, _NEW, 0o600, dir_fd=self._fd), "wb") as dst:
            shutil.copyfileobj(src, dst, CHUNK)

    def take(self, name: Any, path: str, max_bytes: int, who: str) -> None:
        """Copy the file `name`, as the sidecar called it, out to the new file `path`. Raises FetchFailed when it isn't a
        plain file directly in this folder, or is over `max_bytes`."""
        if not is_bare_name(name):
            raise FetchFailed("error", f"{who} named a file that is not a plain name in its folder: {name!r:.100}")
        try:
            fd = os.open(name, _READ, dir_fd=self._fd)
        except OSError as e:
            what = "a link, not a file" if e.errno in (errno.ELOOP, errno.EMLINK) else "a file that can't be opened"
            raise FetchFailed("error", f"{who} named {what}: {name!r:.100}") from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FetchFailed("error", f"{who} named something that is not a plain file: {name!r:.100}")
            with open(fd, "rb", closefd=False) as src, os.fdopen(os.open(path, _NEW, 0o600), "wb") as dst:
                left = max_bytes
                while chunk := src.read(min(CHUNK, left + 1)):
                    left -= len(chunk)
                    if left < 0:
                        raise FetchFailed("too_big", f"{who} made a file larger than the limit of {max_bytes} bytes")
                    dst.write(chunk)
        finally:
            os.close(fd)


class SharedFolder:
    """One sidecar's shared folder. `path` comes from the config file, so it is the person's own choice; only what is in
    it isn't trusted."""

    def __init__(self, path: str):
        self.path = path

    def problem(self) -> str | None:
        """Why the folder can't be used, for the person; None when it can."""
        if not os.path.isdir(self.path):
            return f"{self.path} is not a folder"
        if not os.access(self.path, os.R_OK | os.W_OK | os.X_OK):
            return f"{self.path} is not writable by this helper (user {os.getuid()})"
        return None

    @contextlib.contextmanager
    def call(self) -> Iterator[CallFolder]:
        """A new folder for one call, deleted with all that is in it afterwards."""
        name = f"call-{secrets.token_hex(8)}"
        root = os.open(self.path, _FOLDER)
        try:
            os.mkdir(name, 0o700, dir_fd=root)
            try:
                fd = os.open(name, _FOLDER | os.O_NOFOLLOW, dir_fd=root)
                try:
                    yield CallFolder(name, fd)
                finally:
                    os.close(fd)
            finally:
                _remove(name, root)
        finally:
            os.close(root)

    def clear(self) -> None:
        """Delete the call folders a helper that was stopped left behind. Nothing else in the folder is touched."""
        try:
            root = os.open(self.path, _FOLDER)
        except OSError:
            return
        try:
            for name in os.listdir(root):
                if CALL_RE.fullmatch(name):
                    _remove(name, root)
        finally:
            os.close(root)


def is_bare_name(name: Any) -> bool:
    """Whether `name` is a file's name and nothing more: no folder, no "..", nothing a path could hide in."""
    return (isinstance(name, str) and 0 < len(os.fsencode(name.encode("utf-8", "replace").decode())) <= 255
            and name not in (".", "..") and "/" not in name and "\0" not in name and name.isprintable())


def _remove(name: str, root: int) -> None:
    """Delete a call's folder by its name in the open shared folder. rmtree follows no links, and a link the sidecar put in
    the folder's place is deleted itself."""
    try:
        shutil.rmtree(name, dir_fd=root)
    except FileNotFoundError:
        pass
    except OSError as e:
        try:
            os.unlink(name, dir_fd=root)
        except OSError:
            log.debug("Could not delete %s in the shared folder: %s", name, e)
