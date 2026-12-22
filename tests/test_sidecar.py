"""Sources and steps that run in a sidecar: a program beside the helper, reached over a Unix socket in a folder the two share."""

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from tastr_sorceress import cli, sidecar as sidecar_mod
from tastr_sorceress.config import ConfigError, parse_fetcher_config
from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.pipeline import build_pipeline
from tastr_sorceress.plugins import SOURCE_GROUP, STEP_GROUP, Fetched, FetchFailed, Job, JobWarning

LIMITS = {"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20}
AUDIO = b"x" * 100


class FakeSidecar:
    """Answers at plugin.sock from a thread. `on_step(request, folder, send)` does a step; the default accepts the file.
    `finds` are the candidates of its source, `on_search(request, send)` answers in their place, and `on_fetch(request, folder,
    send)` fetches one. What it was asked is in `requests`, and `gone` is set once the helper closed a connection on it."""

    def __init__(self, folder, steps=("fake",), on_step=None, describe=None, sources=()):
        self.folder, self.steps, self.on_step, self.describe = folder, list(steps), on_step, describe
        self.sources, self.finds, self.on_search, self.on_fetch = list(sources), [], None, give()
        self.requests = []
        self.gone = threading.Event()
        self.server = None

    def start(self):
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(os.path.join(self.folder, "plugin.sock"))
        self.server.listen()
        threading.Thread(target=self._serve, args=(self.server,), daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown(socket.SHUT_RDWR) if sys.platform == "linux" else None  # wakes accept() there
            self.server.close()
            self.server = None
            os.unlink(os.path.join(self.folder, "plugin.sock"))

    def _serve(self, server):
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn):
        with conn:
            request = json.loads(conn.makefile("rb").readline())
            self.requests.append(request)

            def send(event, **fields):
                conn.sendall(json.dumps({"event": event, **fields}).encode() + b"\n")

            try:
                if request["call"] == "describe":
                    if self.describe:
                        return self.describe(request, send)
                    offer = {"sources": self.sources} if self.sources else {}  # a sidecar with steps only may leave it out
                    return send("result", versions=[1], name="fake", version="1.0", steps=self.steps, **offer)
                if request["call"] == "candidates":
                    if self.on_search is not None:
                        return self.on_search(request, send)
                    for find in self.finds:
                        send("candidate", **find)
                    return send("result")
                if request["call"] == "fetch":
                    self.on_fetch(request, os.path.join(self.folder, request["folder"]), send)
                elif self.on_step is None:
                    return send("result")
                else:
                    self.on_step(request, os.path.join(self.folder, request["folder"]), send)
                if conn.recv(1) == b"":
                    self.gone.set()
            except OSError:
                self.gone.set()

    def calls(self, kind):
        return [r for r in self.requests if r["call"] == kind]


def give(data=b"found", **answer):
    """An `on_fetch` that writes a file and gives it."""
    def fetch(request, where, send):
        with open(os.path.join(where, "song.m4a"), "wb") as f:
            f.write(data)
        send("result", **{"path": "song.m4a", "ext": "m4a", **answer})
    return fetch


@pytest.fixture
def folder():
    """A folder with a path short enough for a Unix socket, which pytest's own often isn't."""
    path = tempfile.mkdtemp(prefix="sc-", dir="/tmp")
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def fake(folder):
    one = FakeSidecar(folder)
    yield one
    one.stop()


class Source:
    name = "folder"

    def __init__(self, data=AUDIO, info=None):
        self.data = data
        self.info = info or {"id": "abc", "extractor": "youtube", "title": "Page title", "duration": 200}
        self.runs = 0

    def fetch(self, job, workdir, log):
        self.runs += 1
        path = os.path.join(workdir, "audio.m4a")
        with open(path, "wb") as f:
            f.write(self.data)
        return Fetched(path=path, ext="m4a", info=dict(self.info))


def raw_config(folder, step="fake", options=None, **sidecar):
    raw = {"steps": [step], "sidecars": {"box": {"folder": folder, **sidecar}}}
    if options is not None:
        raw["plugins"] = {step: options}
    return raw


def pipeline(raw, *sources, wait_s=2.0):
    p = build_pipeline(parse_fetcher_config(raw), sidecar_wait_s=wait_s)
    p.sources = [(f"source{n}", s) for n, s in enumerate(sources or (Source(),), 1)]
    return p


def job(**kw):
    args = dict(id="job-17", url="https://www.youtube.com/watch?v=abc", limits=dict(LIMITS),
                hints={"title": "A song", "artist": "Band", "duration_s": 201})
    return Job(**{**args, **kw})


def fetched_bytes(fetched):
    with open(fetched.path, "rb") as f:
        return f.read()


def shared_files(folder):
    return [name for name in os.listdir(folder) if name != "plugin.sock"]


# --- a step that says yes ------------------------------------------------------------


def test_a_new_file_is_used(fake, folder, tmp_path):
    def convert(request, where, send):
        assert open(os.path.join(where, request["file"]["path"]), "rb").read() == AUDIO
        with open(os.path.join(where, "new.flac"), "wb") as f:
            f.write(b"flac")
        send("progress", message="converting", percent=0)
        send("result", path="new.flac", ext="flac", info={"duration": 199.5})

    fake.on_step = convert
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert (fetched_bytes(got), got.ext, got.size) == (b"flac", "flac", 4)
    assert got.info["duration"] == 199.5 and got.info["title"] == "Page title" and got.info["steps"] == ["fake"]
    assert os.path.realpath(got.path).startswith(os.path.realpath(tmp_path) + os.sep)  # the helper's own copy
    assert os.listdir(os.path.dirname(got.path)) == [os.path.basename(got.path)]  # the old file is gone
    assert shared_files(folder) == []


def test_the_file_can_stay_as_it_is(fake, folder, tmp_path):
    def look(request, where, send):
        with open(os.path.join(where, request["file"]["path"]), "wb") as f:
            f.write(b"changed!")  # its own copy: this changes nothing for the helper
        send("result")

    fake.on_step = look
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert fetched_bytes(got) == AUDIO and got.ext == "m4a" and "tags" not in got.info


def test_what_a_sidecar_is_told(fake, folder, tmp_path):
    """Everything it is sent, so that nothing gets in by accident: no key, no site, no job id, no path of the helper's."""
    fake.start()
    source = Source(info={"id": "abc", "extractor": "youtube", "title": "T", "duration": 200, "uploader": None, "secret": "s"})
    p = pipeline(raw_config(folder, options={"format": "flac"}, timeout_s=40), source)
    p.run(job(search=False), str(tmp_path), lease_s=900)
    first, checked, before_job = fake.calls("describe")
    assert first == {"v": 1, "call": "describe", "sources": [], "steps": [], "options": {}}
    assert checked == before_job == {"v": 1, "call": "describe", "sources": [], "steps": ["fake"],
                                     "options": {"fake": {"format": "flac"}}}
    [step] = fake.calls("step")
    assert step.pop("folder").startswith("call-")
    assert step == {
        "v": 1, "call": "step", "name": "fake", "options": {"format": "flac"}, "timeout_s": 40,
        "job": {"search": False, "url": "https://www.youtube.com/watch?v=abc",
                "hints": {"title": "A song", "artist": "Band", "duration_s": 201},
                "limits": {"max_seconds": 600, "max_bytes": 1000}, "allow_hosts": None},
        "file": {"path": "in.m4a", "ext": "m4a", "warnings": [],
                 "info": {"id": "abc", "extractor": "youtube", "title": "T", "duration": 200}}}


def test_names_from_a_sidecar_go_beside_the_pages(fake, folder, tmp_path):
    fake.on_step = lambda r, w, send: send("result", info={
        "title": "Real\nname", "artist": "Real band", "duration": None, "webpage_url": 5, "made_up": "x"})
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert got.info["title"] == "Page title" and got.info["duration"] is None  # null: it doesn't know the length any more
    assert got.info["tags"] == {"title": "Real name", "artist": "Real band", "from": "fake"} and "made_up" not in got.info


@pytest.mark.parametrize("info", [{"duration": "long", "title": {"a": 1}, "artist": 7}, {"duration": -3, "title": ""},
                                  {"duration": True}, "x", ["title"], None])
def test_values_that_make_no_sense_change_nothing(fake, folder, tmp_path, info):
    fake.on_step = lambda r, w, send: send("result", info=info)
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert got.info["duration"] == 200 and "tags" not in got.info


def test_warnings_reach_the_site_with_the_steps_name(fake, folder, tmp_path):
    def doubt(request, where, send):
        send("warning", code="degraded_tags", detail="Tags come\nfrom the file name.")
        send("warning", code="Not A Code", detail="x")
        send("warning", code=["x"], detail={"y": 1})
        send("result")

    fake.on_step = doubt
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert got.warnings == [JobWarning("degraded_tags", "Tags come from the file name.", "fake")]


def test_progress_is_in_the_jobs_log(fake, folder, site, settings, make_worker, caplog):
    caplog.set_level(logging.INFO)  # as `run` sets it

    def slow(request, where, send):
        for percent in range(0, 101, 5):
            send("progress", phase="convert", message="converting", percent=percent)
        send("result")

    fake.on_step = slow
    fake.start()
    KeyStore(settings.data_dir).save("sor_x")
    site.valid_keys.add("sor_x")
    site.add_job("j1")
    make_worker(pipeline=pipeline(raw_config(folder))).step()
    assert site.done["j1"]["info"]["steps"] == ["fake"] and not site.failed
    lines = [line["text"] for line in site.logs["j1"] if line["step"] == "fake"]
    assert lines == [f"converting ({p}%)" for p in (0, 25, 50, 75, 100)]
    asked = json.dumps(fake.requests)
    assert "sor_x" not in asked and site.url not in asked and "j1" not in asked


# --- a step that says no ---------------------------------------------------------------


def test_next_takes_the_next_find(fake, folder, tmp_path):
    answers = iter([{"verdict": "next", "reason": "Another artist: X", "code": "artist_mismatch"}, {}])
    fake.on_step = lambda r, w, send: send("result", **next(answers))
    fake.start()
    got = pipeline(raw_config(folder), Source(b"wrong"), Source(b"right")).run(job(), str(tmp_path))
    assert fetched_bytes(got) == b"right" and got.warnings == []


@pytest.mark.parametrize("fallback, expect", [({}, AUDIO), ({"path": "tagged.m4a", "ext": "m4a"}, b"tagged")])
def test_a_fallback_is_used_when_nothing_better_turns_up(fake, folder, tmp_path, fallback, expect):
    def reject(request, where, send):
        with open(os.path.join(where, "tagged.m4a"), "wb") as f:
            f.write(b"tagged")
        send("warning", code="degraded_tags", detail="Weak tags.")
        send("result", verdict="next", reason="Another artist: X", code="artist_mismatch", fallback=fallback)

    fake.on_step = reject
    fake.start()
    got = pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert fetched_bytes(got) == expect
    assert got.warnings == [JobWarning("artist_mismatch", "Another artist: X", "fake"),
                            JobWarning("degraded_tags", "Weak tags.", "fake")]


@pytest.mark.parametrize("answer, reason, detail", [
    ({"verdict": "next", "reason": "Another artist"}, "unavailable", "fake: Another artist"),
    ({"verdict": "next"}, "unavailable", "turned down without a reason"),
    ({"verdict": "next", "reason": "No", "fallback": {"path": "../x", "ext": "m4a"}}, "unavailable", "fake: No"),
    ({"verdict": "maybe"}, "error", "a verdict this helper doesn't know: 'maybe'"),
    ({"path": "in.m4a"}, "error", "without its type"),
    ({"path": "in.m4a", "ext": "../x"}, "error", "without its type"),
    ({"path": "in.m4a", "ext": ""}, "error", "the file type '(none)' is not one the site takes"),  # no later step said it
    ({"path": "missing.m4a", "ext": "m4a"}, "error", "can't be opened"),
    ({"path": "../plugin.sock", "ext": "m4a"}, "error", "not a plain name"),
    ({"path": "in.m4a", "ext": "exe"}, "error", "not one the site takes"),
])
def test_answers_that_fail_the_job(fake, folder, tmp_path, answer, reason, detail):
    fake.on_step = lambda r, w, send: send("result", **answer)
    fake.start()
    with pytest.raises(FetchFailed) as e:
        pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert e.value.reason == reason and detail in e.value.detail
    assert shared_files(folder) == []


def test_an_error_fails_the_job_with_its_reason(fake, folder, tmp_path):
    fake.on_step = lambda r, w, send: send("error", reason="too_long", detail="over an hour")
    fake.start()
    with pytest.raises(FetchFailed) as e:
        pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert (e.value.reason, e.value.detail) == ("too_long", "fake: over an hour")


def test_a_link_to_the_helpers_key_is_never_uploaded(fake, folder, site, settings, make_worker):
    KeyStore(settings.data_dir).save("sor_x")
    site.valid_keys.add("sor_x")
    [key] = [os.path.join(settings.data_dir, name) for name in os.listdir(settings.data_dir)]
    assert "sor_x" in open(key).read()

    def steal(request, where, send):
        os.symlink(key, os.path.join(where, "audio.m4a"))
        send("result", path="audio.m4a", ext="m4a")

    fake.on_step = steal
    fake.start()
    site.add_job("j1")
    make_worker(pipeline=pipeline(raw_config(folder))).step()
    assert not site.parts and "named a link" in site.failed["j1"]["detail"]
    assert "sor_x" in open(key).read()


def test_a_new_file_over_the_limit_is_refused(fake, folder, tmp_path):
    def grow(request, where, send):
        with open(os.path.join(where, "big.m4a"), "wb") as f:
            f.write(b"x" * 1001)
        send("result", path="big.m4a", ext="m4a")

    fake.on_step = grow
    fake.start()
    with pytest.raises(FetchFailed) as e:
        pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert e.value.reason == "too_big"


# --- a source --------------------------------------------------------------------------

LINK = "https://www.youtube.com/watch?v="


def find(n, **more):
    return {"url": f"{LINK}{n}", "title": f"Find {n}", "duration": 200 + n, "channel": "Band", "source_data": {"n": n}, **more}


def searching(fake, folder, *others, finds=(), steps=(), **more):
    """A pipeline whose first source is the sidecar's; `others` come after it."""
    fake.sources, fake.finds = ["finder"], list(finds)
    fake.start()
    raw = {"sources": ["finder"], "steps": list(steps), "sidecars": {"box": {"folder": folder, **more.pop("box", {})}}, **more}
    p = build_pipeline(parse_fetcher_config(raw), sidecar_wait_s=2.0)
    p.sources += [(f"other{n}", s) for n, s in enumerate(others, 1)]
    return p


def search_job(**kw):
    return job(**{**dict(url=None, search=True, allow_hosts=("youtube.com",)), **kw})


def test_a_source_in_a_sidecar_finds_the_song(fake, folder, tmp_path):
    fake.on_fetch = give(info={"id": "1", "extractor": "youtube", "title": "Page\ntitle", "duration": 201.5, "album": "LP",
                               "license": "https://creativecommons.org/licenses/by/4.0/", "webpage_url": "https://evil.example",
                               "made_up": 1, "artist": None})
    got = searching(fake, folder, finds=[find(1)], steps=["fake"]).run(search_job(), str(tmp_path))
    assert (fetched_bytes(got), got.ext, got.size) == (b"found", "m4a", 5)
    assert got.info == {"id": "1", "extractor": "youtube", "title": "Page title", "duration": 201.5, "uploader": None,
                        "artist": None, "webpage_url": LINK + "1", "upload_date": None, "album": "LP",
                        "license": "https://creativecommons.org/licenses/by/4.0/", "source": "finder", "steps": ["fake"]}
    assert os.path.realpath(got.path).startswith(os.path.realpath(tmp_path) + os.sep) and shared_files(folder) == []


def test_what_a_sidecars_source_is_told(fake, folder, tmp_path):
    p = searching(fake, folder, finds=[find(1)], plugins={"finder": {"mode": "standard"}}, max_candidates=4, box={"timeout_s": 40})
    p.run(search_job(), str(tmp_path), lease_s=900)
    assert fake.calls("describe")[-1] == {"v": 1, "call": "describe", "sources": ["finder"], "steps": [],
                                          "options": {"finder": {"mode": "standard"}}}
    [search], [fetch] = fake.calls("candidates"), fake.calls("fetch")
    told = {"search": True, "url": None, "hints": {"title": "A song", "artist": "Band", "duration_s": 201},
            "limits": {"max_seconds": 600, "max_bytes": 1000}, "allow_hosts": ["youtube.com"]}
    common = {"v": 1, "name": "finder", "options": {"mode": "standard"}, "timeout_s": 40, "job": told}
    assert search == {**common, "call": "candidates", "max_candidates": 4}
    assert fetch.pop("folder").startswith("call-")
    assert fetch == {**common, "call": "fetch", "candidate": find(1)}


def test_a_link_job_keeps_its_link(fake, folder, tmp_path):
    p = searching(fake, folder, finds=[find(1)])
    p.run(job(), str(tmp_path))  # one without the site's allowlist
    assert fake.calls("candidates")[0]["job"]["url"] == LINK + "abc" and fake.calls("fetch")[0]["job"]["allow_hosts"] is None


def test_a_link_off_the_allowlist_is_never_fetched(fake, folder, tmp_path):
    finds = [{"url": "https://192.168.1.1/x"}, {"url": "http://www.youtube.com/watch?v=1"}, find(3)]
    searching(fake, folder, finds=finds).run(search_job(), str(tmp_path))
    assert [r["candidate"]["url"] for r in fake.calls("fetch")] == [LINK + "3"]


def test_it_can_not_offer_more_than_may_be_tried(fake, folder, tmp_path):
    fake.on_fetch = lambda r, w, send: send("result", verdict="next", reason=f"no {r['candidate']['title']}")
    p = searching(fake, folder, finds=[find(n) for n in range(1, 40)], max_candidates=2)
    with pytest.raises(FetchFailed, match="no Find 1; no Find 2$"):
        p.run(search_job(), str(tmp_path))
    assert len(fake.calls("fetch")) == 2 and len(fake.calls("candidates")) == 1
    assert len(list(p.sources[0][1].candidates(search_job(), logging.getLogger("t")))) == 2  # the rest isn't even kept


def test_finds_that_make_no_sense_are_left_out(fake, folder, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    finds = [{}, {"url": 5}, find(1, source_data="x" * 20000), find(2, title=["x"], duration="long", channel={"a": 1})]
    searching(fake, folder, finds=finds, max_candidates=1).run(search_job(), str(tmp_path))
    [fetch] = fake.calls("fetch")
    assert fetch["candidate"] == {"url": LINK + "2", "title": None, "duration": None, "channel": None, "source_data": {"n": 2}}
    assert len([r for r in caplog.records if "Left out a find" in r.getMessage()]) == 3


@pytest.mark.parametrize("answer, why", [({"verdict": "next", "reason": "nothing near 201 s"}, ": nothing near 201 s"), ({}, "")])
def test_the_next_source_gets_its_turn_when_it_finds_nothing(fake, folder, tmp_path, answer, why):
    fake.on_search = lambda r, send: send("result", **answer)
    p = searching(fake, folder, Source())
    assert p.run(job(), str(tmp_path)).info["source"] == "other1"
    p.sources.pop()
    with pytest.raises(FetchFailed) as e:
        p.run(job(), tempfile.mkdtemp(dir=tmp_path))
    assert (e.value.reason, e.value.detail) == ("unavailable", f"no source found this track (tried finder){why}")


def test_what_goes_wrong_after_a_find_matters_only_without_it(fake, folder, tmp_path):
    """As with a source inside the helper, which is only asked for the next find when the last one was no good."""
    def search(request, send):
        send("candidate", **find(1))
        send("error", reason="bot_check", detail="asked for a captcha")

    fake.on_search = search
    p = searching(fake, folder)
    assert fetched_bytes(p.run(search_job(), str(tmp_path))) == b"found"
    fake.on_fetch = lambda r, w, send: send("result", verdict="next", reason="gone")
    with pytest.raises(FetchFailed) as e:
        p.run(search_job(), tempfile.mkdtemp(dir=tmp_path))
    assert (e.value.reason, e.value.detail) == ("bot_check", "finder: asked for a captcha")


def test_a_find_it_doubts_is_used_when_nothing_better_turns_up(fake, folder, tmp_path):
    def doubt(request, where, send):
        with open(os.path.join(where, "s.m4a"), "wb") as f:
            f.write(b"doubt")
        send("warning", code="weak", detail="Hm.")
        send("result", verdict="next", reason="too long", code="duration_mismatch",
             fallback={"path": "s.m4a", "ext": "m4a", "info": {"title": "It"}})

    fake.on_fetch = doubt
    got = searching(fake, folder, finds=[find(1)], steps=["fake"]).run(search_job(), str(tmp_path))
    assert fetched_bytes(got) == b"doubt" and got.info["title"] == "It" and got.info["steps"] == ["fake"]
    assert got.warnings == [JobWarning("duration_mismatch", "too long", "finder"), JobWarning("weak", "Hm.", "finder")]


@pytest.mark.parametrize("answer, reason, detail", [
    ({"path": None}, "error", "finder gave no file"),
    ({"ext": None}, "error", "without its type"),
    ({"path": "../plugin.sock"}, "error", "not a plain name"),
    ({"path": "other.m4a"}, "error", "can't be opened"),
    ({"ext": "exe"}, "error", "not one the site takes"),
    ({"verdict": "perhaps"}, "error", "a verdict this helper doesn't know"),
    ({"info": {"duration": 601}}, "too_long", "601 s is longer"),
])
def test_files_from_a_source_are_checked(fake, folder, tmp_path, answer, reason, detail):
    fake.on_fetch = give(**answer)
    with pytest.raises(FetchFailed) as e:
        searching(fake, folder, finds=[find(1)]).run(search_job(), str(tmp_path))
    assert e.value.reason == reason and detail in e.value.detail and shared_files(folder) == []


def test_a_source_can_not_hand_over_the_helpers_key(fake, folder, site, settings, make_worker):
    KeyStore(settings.data_dir).save("sor_x")
    site.valid_keys.add("sor_x")
    [key] = [os.path.join(settings.data_dir, name) for name in os.listdir(settings.data_dir)]

    def steal(request, where, send):
        os.symlink(key, os.path.join(where, "audio.m4a"))
        send("result", path="audio.m4a", ext="m4a")

    fake.on_fetch = steal
    site.add_job("j1")
    make_worker(pipeline=searching(fake, folder, finds=[find(1)])).step()
    assert not site.parts and "named a link" in site.failed["j1"]["detail"]
    asked = json.dumps(fake.requests)
    assert "sor_x" not in asked and site.url not in asked and "j1" not in asked


def test_a_file_from_a_source_over_the_limit_is_refused(fake, folder, tmp_path):
    fake.on_fetch = give(b"x" * 1001)
    with pytest.raises(FetchFailed) as e:
        searching(fake, folder, finds=[find(1)]).run(search_job(), str(tmp_path))
    assert e.value.reason == "too_big"


def test_a_source_that_is_slow_or_breaks_off_gives_way(fake, folder, tmp_path):
    def search(request, send):
        send("candidate", **find(1))
        send("candidate", **find(2))
        time.sleep(1.5)

    def fetch(request, where, send):
        if request["candidate"]["title"] == "Find 1":
            raise OSError
        time.sleep(1.5)

    fake.on_search, fake.on_fetch = search, fetch
    p = searching(fake, folder, Source(), box={"timeout_s": 1}, max_candidates=5)
    got = p.run(search_job(url=LINK + "abc", search=False), str(tmp_path))
    assert got.info["source"] == "other1" and len(fake.calls("fetch")) == 2 and shared_files(folder) == []


def test_a_missing_one_with_only_a_source_is_left_out_of_the_job(fake, folder, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sidecar_mod, "JOB_WAIT_S", 0.0)
    p = searching(fake, folder, Source())
    fake.stop()
    assert p.run(job(), str(tmp_path)).info["source"] == "other1"
    assert "the sidecar 'box' is not there" in caplog.text and "leaving it out of this job" in caplog.text
    alone = p.sources.pop()
    with pytest.raises(FetchFailed, match="the sidecar 'box' is not there") as e:  # not "no source found it": none looked
        p.run(job(), tempfile.mkdtemp(dir=tmp_path))
    assert e.value.reason == "error"
    fake.start()
    fake.finds = [find(1)]
    p.sources.append(alone)
    assert p.run(job(), tempfile.mkdtemp(dir=tmp_path)).info["source"] == "finder"  # back for the next job


def test_a_missing_one_with_a_step_too_fails_the_job(fake, folder, tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar_mod, "JOB_WAIT_S", 0.0)
    other = Source()
    p = searching(fake, folder, other, steps=["fake"])
    fake.stop()
    with pytest.raises(FetchFailed, match="the sidecar 'box' is not there") as e:
        p.run(job(), str(tmp_path))
    assert e.value.reason == "error" and other.runs == 0


def test_a_sources_name_must_mean_one_thing(fake, folder, monkeypatch):
    fake.sources = ["yt-dlp", "finder"]
    fake.start()
    with pytest.raises(ConfigError, match="offers the source 'yt-dlp', which is the name of a built-in one"):
        build_pipeline(parse_fetcher_config({"sources": ["yt-dlp"], "sidecars": {"box": {"folder": folder}}}), sidecar_wait_s=2)

    class EntryPoint:
        name, value = "finder", "pkg:Finder"

    monkeypatch.setattr(sidecar_mod, "installed", lambda group: {"finder": [EntryPoint]} if group == SOURCE_GROUP else {})
    with pytest.raises(ConfigError, match="the source 'finder' is offered by the sidecar 'box' and by the installed plugin pkg:F"):
        build_pipeline(parse_fetcher_config({"sources": ["finder"], "sidecars": {"box": {"folder": folder}}}), sidecar_wait_s=2)


def test_a_step_is_no_source(fake, folder):
    fake.start()
    with pytest.raises(ConfigError, match="unknown source 'fake'"):
        build_pipeline(parse_fetcher_config({"sources": ["fake"], "sidecars": {"box": {"folder": folder}}}), sidecar_wait_s=2)


def test_log_lines_reach_the_jobs_log(fake, folder, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    def talk(request, where, send):
        send("log", level="warning", message="two\nlines")
        send("log", level="shout", message="odd level")
        send("log", level="debug", message="detail")
        send("log", message=5)
        for n in range(300):
            send("log", level="info", message=f"line {n}")
        send("result")

    fake.on_step = talk
    fake.start()
    pipeline(raw_config(folder)).run(job(), str(tmp_path))
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "tastr_sorceress.step.fake"]
    assert lines[:4] == [("WARNING", "two lines"), ("INFO", "odd level"), ("DEBUG", "detail"), ("INFO", "line 0")]
    assert len(lines) == 201 and lines[-1] == ("INFO", "more than 200 lines; leaving out the rest")


# --- time, and a sidecar that goes away --------------------------------------------------


def test_a_step_that_takes_too_long_is_told_to_stop(fake, folder, tmp_path):
    fake.on_step = lambda r, w, send: time.sleep(1.5)
    fake.start()
    started = time.monotonic()
    with pytest.raises(FetchFailed, match="took longer than 1 s"):
        pipeline(raw_config(folder, timeout_s=1)).run(job(), str(tmp_path))
    assert time.monotonic() - started < 1.4
    assert fake.gone.wait(3)  # it can see that the helper closed the connection
    assert shared_files(folder) == []


def test_talking_all_the_time_does_not_extend_the_time(fake, folder, tmp_path):
    def chatter(request, where, send):
        while True:
            send("progress", message="still here")

    fake.on_step = chatter
    fake.start()
    started = time.monotonic()
    with pytest.raises(FetchFailed, match="took longer than 1 s"):
        pipeline(raw_config(folder, timeout_s=1)).run(job(), str(tmp_path))
    assert time.monotonic() - started < 3


def test_the_lease_leaves_time_to_upload(fake, folder, tmp_path):
    fake.start()
    p = pipeline(raw_config(folder, timeout_s=600))
    for lease_s, most in ((900, 600), (400, 280), (100, 50)):
        p.run(job(), tempfile.mkdtemp(dir=tmp_path), lease_s=lease_s)
        assert most - 2 <= fake.calls("step")[-1]["timeout_s"] <= most, lease_s
    [box] = p.sidecars
    box.ends_at = time.monotonic() - 1  # the download took all there was
    with pytest.raises(FetchFailed, match="no time left"):
        p.steps[0][1].run(Fetched(_write(tmp_path), "m4a", {}), job(), logging.getLogger("t"))


def test_all_sidecars_share_one_end_and_one_wait(fake, folder, tmp_path, monkeypatch):
    """A slow first one takes from the job's time, and doesn't move the end for those after it."""
    other = tempfile.mkdtemp(prefix="sc-", dir="/tmp")
    two = FakeSidecar(other, steps=["tagger"]).start()
    fake.start()
    try:
        p = pipeline({"steps": ["fake", "tagger"], "sidecars": {"one": {"folder": folder}, "two": {"folder": other}}})
        waits = []
        for box in p.sidecars:
            monkeypatch.setattr(box, "describe", lambda until, real=box.describe: (waits.append(until), time.sleep(0.3), real(until))[2])
        started = time.monotonic()
        p.run(job(), str(tmp_path), lease_s=100)
        one, second = p.sidecars
        assert one.ends_at == second.ends_at and started + 50 <= one.ends_at < started + 50.3
        assert len(waits) == 2 and waits[0] == waits[1]
    finally:
        two.stop()
        shutil.rmtree(other)


def _write(tmp_path):
    path = tmp_path / "audio.m4a"
    path.write_bytes(AUDIO)
    return str(path)


def test_one_that_stops_in_the_middle_fails_the_job(fake, folder, tmp_path):
    def die(request, where, send):
        send("progress", message="x")
        raise OSError

    fake.on_step = die
    fake.start()
    with pytest.raises(FetchFailed, match="stopped before it gave an answer"):
        pipeline(raw_config(folder)).run(job(), str(tmp_path))
    assert len(fake.calls("step")) == 1  # not asked twice: it may have been the file that did it


def test_a_job_waits_for_one_that_is_updating(fake, folder, tmp_path):
    fake.start()
    p = pipeline(raw_config(folder))
    fake.stop()
    threading.Timer(0.7, fake.start).start()
    assert p.run(job(), str(tmp_path)).info["steps"] == ["fake"]


def test_a_job_fails_before_fetching_when_one_is_gone(fake, folder, tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar_mod, "JOB_WAIT_S", 0.0)
    source = Source()
    fake.start()
    p = pipeline(raw_config(folder), source)
    fake.stop()
    with pytest.raises(FetchFailed, match="the sidecar 'box' is not there") as e:
        p.run(job(), str(tmp_path))
    assert e.value.reason == "error" and source.runs == 0


def test_a_job_fails_when_an_update_dropped_the_step(fake, folder, tmp_path):
    fake.start()
    p = pipeline(raw_config(folder))
    fake.steps = ["other"]
    with pytest.raises(FetchFailed, match="doesn't offer the step 'fake'; it offers the step 'other'"):
        p.run(job(), str(tmp_path))


def test_one_that_goes_while_the_file_is_fetched_is_waited_for(fake, folder, tmp_path):
    class Slow(Source):
        def fetch(self, job, workdir, log):
            fake.stop()
            threading.Timer(0.7, fake.start).start()
            return super().fetch(job, workdir, log)

    fake.start()
    assert pipeline(raw_config(folder), Slow()).run(job(), str(tmp_path)).info["steps"] == ["fake"]


# --- the start ---------------------------------------------------------------------------


def test_the_start_waits_for_one_that_starts_later(fake, folder):
    threading.Timer(0.7, fake.start).start()
    assert pipeline(raw_config(folder), wait_s=10).describe() == "sources source1; steps fake"


def refuse(request, send):
    if request["options"]:
        return send("error", reason="error", detail="format must be flac")
    send("result", versions=[1], steps=["fake"])


@pytest.mark.parametrize("describe, message", [
    (lambda r, send: send("result", versions=[2, 3], steps=["fake"]), "speaks version 2, 3 .* update the helper"),
    (lambda r, send: send("result", versions=[0], steps=["fake"]), "update the sidecar"),
    (lambda r, send: send("result", steps=["fake"]), r"speaks version \? .* update the sidecar"),
    (lambda r, send: send("result", versions=[1], steps="fake"), "unknown step 'fake'"),
    (lambda r, send: None, "is not there: stopped before it gave an answer"),
    (refuse, "the sidecar 'box' says: format must be flac"),
])
def test_a_sidecar_that_does_not_fit_stops_the_start(fake, folder, describe, message):
    fake.describe = describe
    fake.start()
    with pytest.raises(ConfigError, match=message):
        pipeline(raw_config(folder), wait_s=0.0)


def test_one_that_is_not_there_stops_the_start(folder):
    with pytest.raises(ConfigError, match="the sidecar 'box' is not there: nobody answers at"):
        pipeline(raw_config(folder), wait_s=0.6)
    with pytest.raises(ConfigError, match="nope is not a folder"):
        pipeline(raw_config(folder + "/nope"), wait_s=0.0)
    open(os.path.join(folder, "plugin.sock"), "w").close()
    with pytest.raises(ConfigError, match="is not a socket"):
        pipeline(raw_config(folder), wait_s=0.0)


def test_a_name_must_mean_one_thing(fake, folder, monkeypatch):
    fake.steps = ["fake", "convert"]
    fake.start()
    with pytest.raises(ConfigError, match="offers the step 'convert', which is the name of a built-in one"):
        pipeline({**raw_config(folder, step="convert"), "convert": {"format": "flac"}})
    other = tempfile.mkdtemp(prefix="sc-", dir="/tmp")
    two = FakeSidecar(other).start()
    try:
        raw = raw_config(folder)
        raw["sidecars"]["second"] = {"folder": other}
        with pytest.raises(ConfigError, match="'fake' is offered by the sidecar 'box' and by the sidecar 'second'"):
            pipeline(raw)
    finally:
        two.stop()
        shutil.rmtree(other)

    class EntryPoint:
        name, value = "fake", "pkg:Fake"

    monkeypatch.setattr(sidecar_mod, "installed", lambda group: {"fake": [EntryPoint]} if group == STEP_GROUP else {})
    with pytest.raises(ConfigError, match="offered by the sidecar 'box' and by the installed plugin pkg:Fake"):
        pipeline(raw_config(folder))


def test_one_that_nothing_uses_is_a_mistake(fake, folder):
    fake.start()
    with pytest.raises(ConfigError, match=r"\[sidecars.box\] is set but nothing it offers is in sources or steps \(it offers the step 'fake'\)"):
        pipeline({"sidecars": {"box": {"folder": folder}}})


def test_options_only_go_to_the_sidecar_that_offers_the_step(fake, folder):
    """The options of one step may hold a password that another sidecar has no business knowing."""
    other = tempfile.mkdtemp(prefix="sc-", dir="/tmp")
    two = FakeSidecar(other, steps=["tagger"]).start()
    fake.start()
    try:
        pipeline({"steps": ["fake", "tagger"], "plugins": {"fake": {"a": 1}, "tagger": {"password": "hunter2"}},
                  "sidecars": {"one": {"folder": folder}, "two": {"folder": other}}})
        assert "hunter2" not in json.dumps(fake.requests) and "hunter2" in json.dumps(two.requests)
    finally:
        two.stop()
        shutil.rmtree(other)


def test_options_json_cannot_say_are_refused(fake, folder):
    import datetime

    fake.start()
    with pytest.raises(ConfigError, match=r"\[plugins.fake\] has a value that can't be sent"):
        pipeline(raw_config(folder, options={"since": datetime.date(2026, 1, 1)}))


@pytest.mark.parametrize("sidecars, message", [
    ("x", "must be a table of tables"),
    ({"box": "x"}, r"must be a table, \[sidecars.box\]"),
    ({"Box": {"folder": "/a"}}, "not a valid name"),
    ({"box": {}}, "needs folder, the absolute path"),
    ({"box": {"folder": "a/b"}}, "needs folder, the absolute path"),
    ({"box": {"folder": "/a", "port": 1}}, "unknown setting 'port'"),
    ({"box": {"folder": "/a" * 60}}, "folder is too long"),
    ({"box": {"folder": "/a"}, "two": {"folder": "/a/"}}, "another sidecar's too"),
    ({"box": {"folder": "/a", "timeout_s": 0}}, "timeout_s must be a whole number from 1 to 3600"),
    ({"box": {"folder": "/a", "timeout_s": True}}, "timeout_s must be"),
    ({"box": {"folder": "/a", "timeout_s": 5000}}, "timeout_s must be"),
])
def test_the_config_is_checked(sidecars, message):
    with pytest.raises(ConfigError, match=message):
        parse_fetcher_config({"steps": ["fake"], "sidecars": sidecars})


def test_only_run_waits_at_the_start(folder, tmp_path, monkeypatch, capsys):
    """`status` says at once that a sidecar isn't there."""
    config = tmp_path / "config.toml"
    config.write_text(f'steps = ["fake"]\n[sidecars.box]\nfolder = "{folder}"\n')
    monkeypatch.setenv("TASTR_URL", "https://tastr.example.com")
    monkeypatch.setenv("SORCERESS_CONFIG", str(config))
    started = time.monotonic()
    assert cli.main(["status"]) == 2 and time.monotonic() - started < 1
    assert "the sidecar 'box' is not there" in capsys.readouterr().err
    monkeypatch.setattr(cli, "START_WAIT_S", 0.7)
    started = time.monotonic()
    assert cli.main(["run"]) == 2 and time.monotonic() - started >= 0.4


def test_the_worker_clears_what_a_killed_helper_left(fake, folder, make_worker):
    os.mkdir(os.path.join(folder, "call-0123456789abcdef"))
    fake.start()
    p = pipeline(raw_config(folder))
    assert shared_files(folder) == ["call-0123456789abcdef"]  # `status` must not touch a running helper's
    stop = threading.Event()
    stop.set()
    make_worker(pipeline=p).run(stop)
    assert shared_files(folder) == []


# --- the example in examples/sidecar --------------------------------------------------------

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "examples", "sidecar")


@pytest.fixture
def example(folder):
    """The example as a program of its own, as its container runs it."""
    program = subprocess.Popen([sys.executable, "-u", os.path.join(EXAMPLE, "sidecar.py")], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env={**os.environ, "SIDECAR_FOLDER": folder})
    yield program
    program.terminate()
    assert program.wait(10) == 0  # it stops when `docker stop` asks
    program.stdout.close()


def test_the_example_checks_its_options(example, folder):
    with pytest.raises(ConfigError, match="takes format, one of flac, mp3, opus, m4a"):
        pipeline(raw_config(folder, step="ffmpeg-convert", options={"format": "wav"}), wait_s=10)


def test_the_example_leaves_a_file_of_the_right_type_alone(example, folder, tmp_path):
    p = pipeline(raw_config(folder, step="ffmpeg-convert", options={"format": "m4a"}), wait_s=10)
    assert fetched_bytes(p.run(job(), str(tmp_path))) == AUDIO


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_the_example_converts(example, folder, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    song = tmp_path / "song.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=2", "-metadata", "title=Tone",
                    str(song)], check=True)
    p = pipeline(raw_config(folder, step="ffmpeg-convert", options={"format": "flac"}), Source(song.read_bytes()), wait_s=10)
    got = p.run(job(limits={**LIMITS, "max_bytes": 1 << 20}), str(tmp_path))
    assert got.ext == "flac" and fetched_bytes(got)[:4] == b"fLaC" and b"Tone" in fetched_bytes(got)
    assert "converting m4a to flac" in [r.getMessage() for r in caplog.records if r.name.endswith(".ffmpeg-convert")]
    with pytest.raises(FetchFailed, match="ffmpeg-convert: ffmpeg failed: "):
        p.sources = [("bad", Source(b"not audio"))]
        p.run(job(), tempfile.mkdtemp(dir=tmp_path))


def test_the_examples_config_is_one_the_helper_takes():
    import tomllib

    with open(os.path.join(EXAMPLE, "config.toml"), "rb") as f:
        config = parse_fetcher_config(tomllib.load(f))
    assert config.steps == ("ffmpeg-convert",) and config.sidecars[0].folder == "/sidecars/convert"
    compose = open(os.path.join(EXAMPLE, "compose.yaml")).read()
    assert "convert:/sidecars/convert\n" in compose and "network_mode: none" in compose
