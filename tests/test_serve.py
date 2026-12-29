"""`serve-plugins`: installed plugins offered as a sidecar, by a program of its own, to a helper that uses them."""

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from tastr_sorceress.config import ConfigError, parse_fetcher_config
from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.pipeline import build_pipeline
from tastr_sorceress.plugins import FetchFailed, Job

LIMITS = {"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20}
HOSTS = ("youtube.com",)

# A plugin whose options say what to do. It is installed for the served program and for this one, so that the same plugin can
# be run both ways.
PLUGIN = '''
import dataclasses, json, os, signal, socket, subprocess, tempfile, time
from tastr_sorceress.config import ConfigError
from tastr_sorceress.plugins import Candidate, Fetched, FetchFailed, JobWarning, NotFound, TryNext

def note(options, text):
    with open(options["notes"], "a") as f:
        f.write(text + "\\n")

def look(options, job, given):
    """Note everything a plugin can see of a call."""
    told = {"job": vars(job), "given": dataclasses.asdict(given)}
    note(options, "saw " + json.dumps(told, default=list))

def sleeper(options):
    """A program that would run on for a minute, stopped by a `finally` as a good plugin does."""
    program = subprocess.Popen(["sleep", "60"], start_new_session=True)
    note(options, f"program {program.pid}")
    try:
        program.wait()
    finally:
        program.kill()
        program.wait()
        note(options, "cleaned up")

class Finder:
    name = "finder"
    def __init__(self, options):
        if options.get("mode") == "wrong":
            raise ConfigError("mode can't be wrong")
        self.options, self.mode = options, options.get("mode")

    def candidates(self, job, log):
        assert set(job.limits) >= {"max_seconds", "max_bytes"} and job.id
        log.info("looking for %s", job.hints.get("title"))
        log.debug("a detail")
        if self.mode == "none":
            raise NotFound("nothing near 200 s")
        if self.mode == "big data":
            yield Candidate("https://www.youtube.com/watch?v=1", source_data="x" * 20000)
        if self.mode == "odd data":
            yield Candidate("https://www.youtube.com/watch?v=1", source_data={1, 2})
        if self.mode == "not a candidate":
            yield "https://www.youtube.com/watch?v=1"
        if self.mode in ("no link", "a number", "plain http", "a file"):
            yield Candidate({"no link": None, "a number": 5, "plain http": "http://youtube.com/watch?v=1",
                             "a file": "file:///etc/hosts"}[self.mode])
            return
        if self.mode == "nothing":
            return
        if self.mode == "the same twice":
            yield Candidate("https://www.youtube.com/watch?v=1", "One", source_data=1)
            yield Candidate("https://www.youtube.com/watch?v=1", "One", source_data=2)
        if self.mode == "search breaks":
            raise ValueError("a mistake in the search")
        if self.mode == "guard":
            try:
                socket.getaddrinfo("localhost", 80)
                note(self.options, "reached localhost")
            except OSError as e:
                note(self.options, f"refused: {e}")
        if self.mode == "ends badly":
            yield Candidate("https://www.youtube.com/watch?v=0", "0")
            raise FetchFailed("bot_check", "asked for a captcha")
        yield Candidate("https://elsewhere.example.com/x", "Not allowed")
        yield Candidate(job.url or "https://www.youtube.com/watch?v=1", "Eén", 200, "Band - Topic", {"n": [1, None], "s": "ü"})
        note(self.options, "asked for a third")
        yield Candidate("https://www.youtube.com/watch?v=2", "Two", 200.5, None, {"n": 2})
        note(self.options, "asked for a fourth")
        yield Candidate("https://www.youtube.com/watch?v=3", "Three")

    def fetch_candidate(self, candidate, job, workdir, log):
        assert os.listdir(workdir) == []
        log.info("fetching %s", candidate.title)
        if self.mode == "looks":
            look(self.options, job, candidate)
        if self.mode == "slow":
            sleeper(self.options)
        if self.mode == "deaf":
            note(self.options, f"program {os.getpid()}")
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            time.sleep(60)
        if self.mode == "crash":
            os.kill(os.getpid(), signal.SIGKILL)
        if self.mode == "nothing written":
            return Fetched(os.path.join(workdir, "no.m4a"), "m4a", {})
        if self.mode == "too big":
            with open(os.path.join(workdir, "a.m4a"), "wb") as f:
                f.write(b"x" * 1001)
            return Fetched(f.name, "m4a", {})
        if self.mode == "all gone":
            raise TryNext(f"{candidate.source_data} is gone")
        if self.mode == "fetch breaks":
            raise ValueError("a mistake in the download")
        if self.mode == "fetch gives nothing":
            return None
        if self.mode == "gone" and candidate.url.endswith("=1"):
            raise NotFound("it is gone")
        os.mkdir(os.path.join(workdir, "sub"))
        path = os.path.join(workdir, "sub", "a name\\nwith a line break.m4a")
        with open(path, "wb") as f:
            f.write(f"audio {candidate.title} {candidate.source_data}".encode())
        found = Fetched(path, "m4a", {"id": "abc", "extractor": "youtube", "title": candidate.title or "?", "duration": 200,
                                      "album": "LP", "license": "https://creativecommons.org/licenses/by/4.0/", "made_up": 1},
                        warnings=[JobWarning("weak_match", "Only the length fits.")])
        if self.mode in ("no type", "an odd type"):
            found.ext = "" if self.mode == "no type" else ".M4A"
        if self.mode == "doubt":
            raise TryNext(f"doubts about {candidate.title}", found, "duration_mismatch")
        return found

class OneFile:
    name = "one-file"
    def __init__(self, options): pass
    def fetch(self, job, workdir, log): raise NotFound("no")

class Tagger:
    name = "tagger"
    def __init__(self, options):
        self.options, self.mode = options, options.get("mode")

    def run(self, fetched, job, log):
        log.warning("tagging as %s", self.mode)
        folder, info = os.path.dirname(fetched.path), dict(fetched.info)
        def new():
            file, path = tempfile.mkstemp(dir=folder)
            os.write(file, b"new file")
            os.close(file)
            os.remove(fetched.path)
            return path
        if self.mode in (None, "same"):
            return fetched
        if self.mode == "looks":
            look(self.options, job, fetched)
            return fetched
        if self.mode == "no doubts":
            if any(w.code == "weak_match" and w.origin == "finder" for w in fetched.warnings):
                raise TryNext("somebody doubts it")
            return fetched
        if self.mode == "in place":
            stat = os.stat(fetched.path)
            with open(fetched.path, "r+b") as f:
                f.write(b"AUDIO")
            os.utime(fetched.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            return fetched
        if self.mode == "type":
            fetched.ext = "flac"
            return fetched
        if self.mode == "type, in the fallback":
            raise TryNext("Another artist: X", Fetched(fetched.path, "flac", info), "artist_mismatch")
        if self.mode == "names":
            fetched.warnings.append(JobWarning("degraded_tags", "From the file name."))
            info.update(title="Real name", artist="Real band", duration=None)
            return Fetched(new(), "flac", info, warnings=[JobWarning("artist_mismatch", "Another artist.")])
        if self.mode == "names in place":
            fetched.info["title"] = "Real name"
            return fetched
        if self.mode == "forgets":
            for field in ("title", "album", "id", "license"):
                fetched.info.pop(field)
            return fetched
        if self.mode == "odd info":
            return Fetched(fetched.path, fetched.ext, {"title": ["a"], "artist": 7, "album": "LP", "artists": ["A", "B"]})
        if self.mode == "no info":
            return Fetched(fetched.path, fetched.ext, None)
        if self.mode == "too long":
            fetched.info["duration"] = 100000
            return fetched
        if self.mode == "a type nobody takes":
            fetched.ext = "exe"
            return fetched
        if self.mode == "an odd type":
            fetched.ext = ".M4A"
            return fetched
        if self.mode == "a new file of no type":
            return Fetched(new(), "", info)
        if self.mode == "removes it":
            os.remove(fetched.path)
            return fetched
        if self.mode == "empties it":
            open(fetched.path, "w").close()
            return fetched
        if self.mode == "a link":
            os.symlink(fetched.path, os.path.join(folder, "link.m4a"))
            return Fetched(os.path.join(folder, "link.m4a"), "m4a", info)
        if self.mode == "a relative path":
            return Fetched(os.path.basename(fetched.path), "m4a", info)
        if self.mode == "next without a code":
            raise TryNext("No")
        if self.mode == "next, odd words":
            raise TryNext("two\\nlines", fetched, "NOT A CODE")
        if self.mode == "same warning twice":
            fetched.warnings += [JobWarning("weak_match", "Only the length fits."), JobWarning("weak_match", "Only the length fits.")]
            return fetched
        if self.mode == "many warnings":
            fetched.warnings += [JobWarning(f"w{n}", "Hm " * 200) for n in range(30)]
            return fetched
        if self.mode == "drops warnings":
            fetched.warnings.clear()
            return fetched
        if self.mode == "warnings aren't a list":
            fetched.warnings = "none"
            return fetched
        if self.mode == "warns only":
            return Fetched(fetched.path, fetched.ext, info, warnings=[JobWarning("weak_tags", "Hm."), "not a warning"])
        if self.mode == "next":
            raise TryNext("Another artist: X", code="artist_mismatch")
        if self.mode == "next with fallback":
            info["title"] = "Other"
            raise TryNext("Another artist: X", Fetched(new(), "flac", info), "artist_mismatch")
        if self.mode == "next with a bad fallback":
            raise TryNext("Another artist: X", Fetched("/etc/hosts", "flac", info), "artist_mismatch")
        if self.mode == "fails":
            raise FetchFailed("too_long", "over an hour")
        if self.mode == "odd reason":
            raise FetchFailed("tired", "no coffee")
        if self.mode == "not found":
            raise NotFound("a step can't say this")
        if self.mode == "breaks":
            raise ValueError("a mistake in the plugin")
        if self.mode == "returns nothing":
            return None
        if self.mode == "outside":
            return Fetched("/etc/hosts", "flac", info)
        if self.mode == "slow":
            sleeper(self.options)
        if self.mode == "leaves a program":
            note(self.options, f"program {subprocess.Popen(['sleep', '60']).pid}")
            return fetched
        raise AssertionError(self.mode)
'''
ENTRY_POINTS = """
[tastr_sorceress.sources]
finder = served_plugin:Finder
one-file = served_plugin:OneFile
yt-dlp = served_plugin:Finder

[tastr_sorceress.steps]
tagger = served_plugin:Tagger
one-file = served_plugin:Tagger
"""


@pytest.fixture(scope="module")
def site_packages(tmp_path_factory):
    """A folder with the plugin installed in it, the way pip leaves one."""
    where = tmp_path_factory.mktemp("site")
    (where / "served_plugin.py").write_text(PLUGIN)
    info = where / "served_plugin-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: served-plugin\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text(ENTRY_POINTS)
    return str(where)


@pytest.fixture
def folder():
    path = tempfile.mkdtemp(prefix="sv-", dir="/tmp")  # short enough for a Unix socket
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def serve(folder, site_packages, tmp_path):
    """Starts `tastr-sorceress serve-plugins` as its container does: no TASTR_URL, no config, no key."""
    programs = []

    def start(grace_s=None, **env):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("TASTR", "SORCERESS", "SIDECAR"))}
        code = "import sys; from tastr_sorceress import cli, serve\n"
        if grace_s is not None:
            code += f"serve.GRACE_S = {grace_s}\n"
        log = open(tmp_path / "serve.log", "ab")
        program = subprocess.Popen([sys.executable, "-c", code + "sys.exit(cli.main(['serve-plugins']))"], stdout=log, stderr=log,
                                   env={**keep, "PYTHONPATH": site_packages, "SIDECAR_FOLDER": folder, **env})
        log.close()
        programs.append(program)
        return program

    start.log = lambda: (tmp_path / "serve.log").read_text()
    yield start
    for program in programs:
        if program.poll() is None:
            program.terminate()
            assert program.wait(10) == 0, start.log()


@pytest.fixture
def notes(tmp_path):
    path = tmp_path / "notes"
    path.touch()
    return path


def config(notes, finder=None, tagger=None, **more):
    raw = {"sources": ["finder"], "steps": ["tagger"],
           "plugins": {"finder": {"notes": str(notes)}, "tagger": {"notes": str(notes)}}, **more}
    for name, mode in (("finder", finder), ("tagger", tagger)):
        if mode:
            raw["plugins"][name]["mode"] = mode
    return raw


def sidecar(folder, **more):
    return {"sidecars": {"box": {"folder": folder, **more}}}


def build(raw, wait_s=10.0):
    return build_pipeline(parse_fetcher_config(raw), sidecar_wait_s=wait_s)


def job(**kw):
    return Job(**{**dict(id="job-17", url=None, search=True, limits=dict(LIMITS), allow_hosts=HOSTS,
                         hints={"title": "A söng", "artist": "Band", "duration_s": 201}), **kw})


def outcome(pipeline, workdir, **kw):
    """What a job comes to, in a form that can be compared."""
    os.mkdir(workdir)
    try:
        got = pipeline.run(job(**kw), str(workdir))
    except FetchFailed as e:
        return e.reason
    with open(got.path, "rb") as f:
        return f.read(), got.ext, got.size, got.info, got.warnings


FINDERS = ["none", "gone", "doubt", "too big", "nothing written", "not a candidate", "no link", "a number", "plain http", "a file",
           "nothing", "the same twice", "search breaks", "all gone", "fetch breaks", "fetch gives nothing", "no type", "an odd type"]
TAGGERS = ["same", "in place", "type", "type, in the fallback", "no doubts", "names", "warns only", "next", "next with fallback",
           "next with a bad fallback", "fails", "odd reason", "not found", "breaks", "returns nothing", "outside", "names in place",
           "forgets", "odd info", "no info", "too long", "a type nobody takes", "an odd type", "a new file of no type", "removes it",
           "empties it", "a link",
           "a relative path", "next without a code", "next, odd words", "same warning twice", "many warnings", "drops warnings",
           "warnings aren't a list"]
MODES = [*((mode, None) for mode in FINDERS), *((None, mode) for mode in TAGGERS), ("doubt", "names"), ("no type", "type"), ("an odd type", "type"),
         ("no type", "same warning twice"), ("ends badly", "same"),
         ("ends badly", "next")]


def test_a_plugin_does_the_same_in_a_sidecar_as_inside_the_helper(serve, folder, site_packages, notes, tmp_path, monkeypatch):
    with monkeypatch.context() as here:  # installed in this program only for as long as it takes to load it
        here.syspath_prepend(site_packages)
        inside = [build(config(notes, *modes)) for modes in MODES]
    serve()
    wrong, seen = [], set()
    for n, modes in enumerate(MODES):
        beside = build(config(notes, *modes, **sidecar(folder)))
        for link in (None, "https://www.youtube.com/watch?v=abc"):
            about = {"url": link, "search": link is None}
            expect = outcome(inside[n], tmp_path / f"in-{n}-{bool(link)}", **about)
            got = outcome(beside, tmp_path / f"out-{n}-{bool(link)}", **about)
            seen.add(expect if isinstance(expect, str) else "a file")
            if got != expect:
                wrong.append((modes, link, expect, got))
    assert wrong == []
    assert seen == {"a file", "unavailable", "error", "too_long", "too_big", "bot_check", "not_allowed"}  # the cases say something
    assert os.listdir(folder) == ["plugin.sock"]


@pytest.mark.parametrize("link", [None, "https://www.youtube.com/watch?v=abc"])
def test_a_plugin_sees_the_same_in_a_sidecar_as_inside_the_helper(serve, folder, site_packages, notes, tmp_path, monkeypatch, link):
    """Whatever it bases a decision on. The differences are the ones docs/sidecars.md names, and no others."""
    raw = config(notes, "looks", "looks")
    with monkeypatch.context() as here:
        here.syspath_prepend(site_packages)
        inside = build(raw)
    serve()
    seen = []
    for where, p in (("in", inside), ("out", build({**raw, **sidecar(folder)}))):
        notes.write_text("")
        outcome(p, tmp_path / where, url=link, search=link is None)
        seen.append([json.loads(line[4:]) for line in notes.read_text().splitlines() if line.startswith("saw ")])
    (fetch, step), (its_fetch, its_step) = seen
    for told, its in ((fetch, its_fetch), (step, its_step)):
        assert (told["job"].pop("id"), its["job"].pop("id")) == ("job-17", "sidecar")
        assert told["job"]["limits"].pop("part_bytes") and "part_bytes" not in its["job"]["limits"]
    assert os.path.basename(step["given"].pop("path")) != os.path.basename(its_step["given"].pop("path")) == "in.m4a"
    assert step["given"]["info"].pop("made_up") == 1
    unknown = {k for k, v in its_step["given"]["info"].items() if v is None}
    assert {"uploader", "upload_date"} <= unknown  # a plugin may look them up without asking whether they are there
    step["given"]["info"] = {**dict.fromkeys(unknown), **step["given"]["info"]}
    assert step["given"]["size"] and step["given"]["warnings"] and step["job"]["allow_hosts"]  # there is something to compare
    assert (its_fetch, its_step) == (fetch, step)


def test_upgrade_hints_survive_sidecar_roundtrip(serve, folder, notes, tmp_path):
    """exclude_urls and prefer_quality reach plugins running in serve-plugins unchanged."""
    serve()
    hints = {
        "title": "A söng",
        "artist": "Band",
        "duration_s": 201,
        "exclude_urls": ["https://youtu.be/abc12345678", "https://archive.org/details/lumen-park"],
        "prefer_quality": "lossless",
    }
    outcome(build(config(notes, "looks", "looks", **sidecar(folder))), tmp_path / "out", hints=hints)
    seen = [json.loads(line[4:]) for line in notes.read_text().splitlines() if line.startswith("saw ")]
    assert len(seen) == 2
    assert all(call["job"]["hints"] == hints for call in seen)


def test_a_whole_job(serve, folder, notes, site, settings, make_worker, caplog):
    """From the site's job to the upload, with the plugin's own log lines in the job's log."""
    caplog.set_level(logging.INFO)
    serve()
    KeyStore(settings.data_dir).save("sor_x")
    site.valid_keys.add("sor_x")
    site.add_job("j1")
    make_worker(pipeline=build(config(notes, tagger="names", **sidecar(folder)))).step()
    assert not site.failed
    done = site.done["j1"]
    assert (done["info"]["source"], done["info"]["steps"]) == ("finder", ["tagger"])
    assert done["info"]["tags"] == {"title": "Real name", "artist": "Real band", "from": "tagger"}
    assert [(w["code"], w["from"]) for w in done["warnings"]] == [
        ("weak_match", "finder"), ("degraded_tags", "tagger"), ("artist_mismatch", "tagger")]
    lines = [(line["step"], line["level"], line["text"]) for line in site.logs["j1"]]
    assert ("finder", "info", "fetching Eén") in lines and ("tagger", "warning", "tagging as names") in lines
    assert not any(text == "a detail" for _, _, text in lines)  # debug, which this log didn't ask for
    assert "a detail" not in serve.log() and "tagging as names" in serve.log()  # and it is in the container's own log


def test_only_what_the_config_uses_is_checked(serve, folder, notes, tmp_path):
    """The source of the same name can't run in a sidecar, but nobody asked for it."""
    serve()
    raw = {"sources": ["finder"], "steps": ["one-file"], "plugins": {"finder": {"notes": str(notes)}, "one-file": {"mode": "same"}}}
    assert outcome(build({**raw, **sidecar(folder)}), tmp_path / "w")[1] == "m4a"


def test_only_as_many_finds_as_can_be_tried_are_looked_for(serve, folder, notes, tmp_path):
    serve()
    assert outcome(build(config(notes, max_candidates=2, **sidecar(folder))), tmp_path / "w")[0].startswith(b"audio E")
    assert notes.read_text() == ""


@pytest.mark.parametrize("mode, message", [
    ("big data", "source_data has 20002 bytes; a sidecar's may have 16384"),
    ("odd data", "source_data must be plain JSON in a sidecar"),
])
def test_what_only_works_inside_the_helper_says_so(serve, folder, notes, tmp_path, mode, message):
    serve()
    with pytest.raises(FetchFailed, match=message):
        build(config(notes, mode, **sidecar(folder))).run(job(), str(tmp_path))


def test_the_start_checks_the_options(serve, folder, notes):
    serve()
    with pytest.raises(ConfigError, match="the sidecar 'box' says: source 'finder': mode can't be wrong"):
        build(config(notes, "wrong", **sidecar(folder)))
    with pytest.raises(ConfigError, match=r"the source 'one-file' has only fetch\(\)"):
        build({"sources": ["one-file"], **sidecar(folder)})


def ask(folder, *lines):
    """Talk to the program directly, as something that isn't the helper."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(os.path.join(folder, "plugin.sock"))
        for line in lines:
            sock.sendall(line if isinstance(line, bytes) else json.dumps(line).encode() + b"\n")
        return [json.loads(line) for line in sock.makefile("rb")]


def test_what_it_answers(serve, folder, notes, tmp_path):
    from tastr_sorceress import __version__

    serve()
    build(config(notes, **sidecar(folder)))  # waits until it is there
    [offer] = ask(folder, {"v": 9, "call": "describe", "options": {"finder": {"mode": "wrong"}}, "new": 1})
    assert offer["versions"] == [1] and offer["version"] == __version__
    assert "finder" in offer["sources"] and "tagger" in offer["steps"] and "yt-dlp" not in offer["sources"]
    told = {"search": True, "url": None, "hints": {}, "limits": {"max_seconds": 9, "max_bytes": 9}}
    for request in ({"v": 2, "call": "step", "name": "tagger"}, {"v": 1, "call": "dance", "name": "tagger"},
                    {"v": 1, "call": "step", "name": "finder"},
                    {"v": 1, "call": "step", "name": "tagger", "job": told, "folder": "x", "file": {"path": "../plugin.sock"}},
                    {"v": 1, "call": "step", "name": "tagger"}, {}, []):
        [answer] = [e for e in ask(folder, request) if e["event"] != "log"]
        assert answer["event"] == "error" and answer["detail"], request
    os.mkdir(os.path.join(folder, "call"))
    for where, path, why in (("..", "x", "no folder of its own"), ("", "x", "no folder of its own"), ("call", "../plugin.sock", "no file")):
        request = {"v": 1, "call": "step", "name": "tagger", "job": told, "folder": where, "file": {"path": path}}
        assert why in ask(folder, request)[-1]["detail"]
    assert ask(folder, b"not json\n") == []
    assert ask(folder, {"v": 1, "call": "describe"})[0]["event"] == "result"  # none of that stopped it
    older = {"v": 1, "call": "describe", "options": {"one-file": {"mode": "same"}, "tagger": 5}}  # what helper 0.11.0 sends
    assert "tagger" in ask(folder, older)[0]["detail"] and ask(folder, {**older, "options": {"one-file": {}}})[0]["event"] == "result"


# --- a call the helper gives up on ---------------------------------------------------------


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def wait_for(what, seconds=8.0):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "it didn't happen in time"
        time.sleep(0.05)


def program_in(notes):
    wait_for(lambda: "\nprogram" in "\n" + notes.read_text())
    return next(int(line.split()[1]) for line in notes.read_text().splitlines() if line.startswith("program"))


def test_a_call_that_takes_too_long_is_stopped_with_its_programs(serve, folder, notes, tmp_path):
    serve()
    with pytest.raises(FetchFailed, match="took longer than 1 s"):
        build(config(notes, tagger="slow", **sidecar(folder, timeout_s=1))).run(job(), str(tmp_path))
    wait_for(lambda: "cleaned up" in notes.read_text())
    assert not running(program_in(notes))
    wait_for(lambda: "The helper gave up on step tagger" in serve.log())  # written once the plugin has cleaned up


def test_a_plugin_that_does_not_listen_is_killed(serve, folder, notes, tmp_path):
    serve(grace_s=0.5)
    with pytest.raises(FetchFailed, match="took longer than 1 s"):
        build(config(notes, "deaf", max_candidates=2, **sidecar(folder, timeout_s=1))).run(job(), str(tmp_path))
    pid = program_in(notes)
    wait_for(lambda: not running(pid))


def test_a_program_a_plugin_leaves_behind_is_stopped(serve, folder, notes, tmp_path):
    serve()
    assert outcome(build(config(notes, tagger="leaves a program", **sidecar(folder))), tmp_path / "w")[1] == "m4a"
    pid = program_in(notes)
    wait_for(lambda: not running(pid))


def test_a_plugin_that_crashes_takes_only_its_own_call(serve, folder, notes, tmp_path):
    program = serve()
    raw = config(notes, "crash", **sidecar(folder))
    assert outcome(build(raw), tmp_path / "a") == "unavailable"
    assert program.poll() is None
    assert outcome(build(config(notes, **sidecar(folder))), tmp_path / "b")[0].startswith(b"audio")


def test_stopping_the_program_stops_its_calls(serve, folder, notes, tmp_path):
    program = serve()
    pipeline = build(config(notes, tagger="slow", **sidecar(folder)))
    ended = []
    thread = threading.Thread(target=lambda: ended.append(outcome(pipeline, tmp_path / "w")))
    thread.start()
    pid = program_in(notes)
    assert ask(folder, {"v": 1, "call": "describe"})[0]["event"] == "result"  # it still answers while a step runs
    program.send_signal(signal.SIGTERM)
    assert program.wait(10) == 0
    thread.join(10)
    assert ended == ["error"]
    os.kill(pid, signal.SIGKILL)  # in a session of its own; a container ends it, here nothing does


# --- the network, and the start --------------------------------------------------------------


@pytest.mark.parametrize("env, note", [({}, "refused: "), ({"SIDECAR_LOCAL_HOSTS": "nas.lan:80, localhost"}, "reached localhost"),
                                       ({"SIDECAR_LOCAL_HOSTS": "localhost:81"}, "refused: ")])
def test_private_addresses_are_off_limits_unless_named(serve, folder, notes, tmp_path, env, note):
    serve(**env)
    outcome(build(config(notes, "guard", **sidecar(folder))), tmp_path / "w")
    assert notes.read_text().startswith(note)


@pytest.mark.parametrize("env, message", [
    ({"SIDECAR_FOLDER": "/nowhere"}, "the folder shared with the helper can't be used: /nowhere is not a folder"),
    ({"SIDECAR_LOCAL_HOSTS": "http://nas"}, "SIDECAR_LOCAL_HOSTS: 'http://nas' is not a host name"),
    ({"SORCERESS_LOG_LEVEL": "loud"}, "SORCERESS_LOG_LEVEL must be one of"),
])
def test_a_wrong_setting_stops_the_start(serve, env, message):
    assert serve(**env).wait(20) == 2
    assert message in serve.log()


def test_nothing_installed_is_a_mistake(folder, monkeypatch):
    from tastr_sorceress import serve as serve_mod

    monkeypatch.setattr(serve_mod, "installed", lambda group: {})
    with pytest.raises(ConfigError, match="no plugin is installed here"):
        serve_mod.serve(folder)


def test_a_socket_left_behind_is_replaced(serve, folder, notes, tmp_path):
    first = serve()
    build(config(notes, **sidecar(folder)))
    first.kill()
    first.wait()
    assert os.listdir(folder) == ["plugin.sock"]
    serve()
    assert outcome(build(config(notes, **sidecar(folder))), tmp_path / "w")[1] == "m4a"
