"""An example sidecar for tastr-sorceress: the step `ffmpeg-convert`, which converts a file to another format.

A sidecar runs beside the helper, usually in a container of its own, and offers it steps. So the official helper image runs
unchanged and keeps updating itself, while the programs a step needs (here ffmpeg) live in this one. docs/sidecars.md
describes what the two say to each other. This is the whole program, with nothing but Python's standard library, and it needs
no network. To make your own, keep the second half and write your own `check` and `run`.
"""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Any

NAME, VERSION = "ffmpeg-convert", "1.0"
SHARED = os.environ.get("SIDECAR_FOLDER", "/sidecar")  # the folder shared with the helper

# --- the step ------------------------------------------------------------------------

CODECS = {
    "flac": ["-c:a", "flac"],
    "mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    "opus": ["-c:a", "libopus", "-b:a", "160k"],
    "m4a": ["-c:a", "aac", "-b:a", "192k"],
}


def check(options: dict[str, Any]) -> None:
    """Refuse wrong options. The helper asks at its start, so a mistake in config.toml shows up there."""
    if set(options) != {"format"} or options["format"] not in CODECS:
        raise Failed(f"[plugins.ffmpeg-convert] takes format, one of {', '.join(CODECS)}")


def run(call: Call, folder: str, file: dict[str, Any], options: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Look at `file` in `folder` and say what to do with it: the fields of the `result`."""
    ext = options["format"]
    if file["ext"] == ext:
        call.send("progress", message=f"already {ext}; not converting")
        return {}  # accept the file as it is
    call.send("progress", phase="convert", message=f"converting {file['ext']} to {ext}")
    length = file["info"].get("duration")
    argv = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
            "-protocol_whitelist", "file,pipe",  # a crafted file can't make ffmpeg open a link
            "-i", "file:" + os.path.join(folder, file["path"]), "-map", "0:a:0", "-map_metadata", "0", "-vn",
            *CODECS[ext], "-y", "file:" + os.path.join(folder, f"converted.{ext}")]
    with tempfile.TemporaryFile() as errors:
        ffmpeg = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
        try:
            for line in call.lines_while_wanted(ffmpeg.stdout):
                key, _, value = line.partition("=")
                if key == "out_time_us" and value.isdigit() and length:
                    call.send("progress", phase="convert", message=f"converting to {ext}",
                              percent=int(value) / 1e4 / length)
            code = ffmpeg.wait()
        finally:
            ffmpeg.kill()  # when the helper gave up; does nothing to one that has ended
            ffmpeg.wait()
            ffmpeg.stdout.close()
        if code != 0:
            errors.seek(0)
            said = errors.read().decode("utf-8", "replace").strip().splitlines()
            raise Failed(f"ffmpeg failed: {said[-1] if said else f'exit {code}'}")
    return {"path": f"converted.{ext}", "ext": ext}  # the length is the same, so `info` needs no change


# --- talking to the helper -------------------------------------------------------------


class Failed(Exception):
    """Fails the job; the text is shown to the person."""


class Gone(Exception):
    """The helper closed the connection: it no longer wants the answer."""


class Call:
    """One connection from the helper: a line with the request comes in, event lines go out."""

    def __init__(self, conn: socket.socket):
        self.conn = conn

    def request(self) -> dict[str, Any]:
        self.conn.settimeout(10)
        with self.conn.makefile("rb") as lines:
            return json.loads(lines.readline())

    def send(self, event: str, **fields: Any) -> None:
        try:
            self.conn.sendall(json.dumps({"event": event, **fields}).encode() + b"\n")
        except OSError:
            raise Gone from None

    def lines_while_wanted(self, pipe: Any) -> Any:
        """The lines a program prints, until it ends. The helper says nothing after its request, so when there is something
        to read from it, it has closed the connection."""
        rest = b""
        while True:
            ready, _, _ = select.select([pipe, self.conn], [], [])
            if self.conn in ready:
                raise Gone
            data = os.read(pipe.fileno(), 65536)
            if not data:
                return
            *lines, rest = (rest + data).split(b"\n")
            for line in lines:
                yield line.decode("utf-8", "replace")


one_at_a_time = threading.Lock()


def answer(conn: socket.socket) -> None:
    call = Call(conn)
    try:
        request = call.request()
        options = request.get("options", {})
        if request.get("call") == "describe":  # may come at any time, also while a step runs
            if request.get("v") == 1 and NAME in options:
                check(options[NAME])
            call.send("result", versions=[1], name=NAME, version=VERSION, steps=[NAME])
        elif request.get("v") == 1 and request.get("call") == "step" and request.get("name") == NAME:
            check(options)
            with one_at_a_time:
                folder = os.path.join(SHARED, request["folder"])
                call.send("result", **run(call, folder, request["file"], options, request["job"]))
        else:
            raise Failed("this sidecar doesn't know that call")
    except Failed as e:
        try:
            call.send("error", reason="error", detail=str(e))
        except Gone:
            pass
    except Gone:
        print("the helper gave up on this call", flush=True)
    except (OSError, ValueError) as e:
        print(f"a call that can't be read: {e}", file=sys.stderr, flush=True)
    finally:
        conn.close()


def serve() -> None:
    os.umask(0o077)
    path = os.path.join(SHARED, "plugin.sock")
    try:
        os.unlink(path)  # left by an earlier run
    except FileNotFoundError:
        pass
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        server.listen()
        print(f"{NAME} {VERSION} is listening at {path}", flush=True)
        while True:
            conn, _ = server.accept()
            threading.Thread(target=answer, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # what `docker stop` sends
    serve()
