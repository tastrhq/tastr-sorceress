"""Sources that offer several candidates, steps that turn one down, and the search job's results in turn."""

import functools
import logging
import os
import socket

import pytest
from yt_dlp.utils import DownloadError

from tastr_sorceress import fetch as fetch_mod
from tastr_sorceress.builtin import YtDlpSource
from tastr_sorceress.config import ConfigError, parse_fetcher_config
from tastr_sorceress.fetch import PRIVATE_REFUSED, fetch
from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.pipeline import Pipeline, build_pipeline
from tastr_sorceress.plugins import Candidate, Fetched, FetchFailed, Job, NotFound, TryNext, make_plugin
from tastr_sorceress.search import SongSearch, find_song, find_songs

LIMITS = {"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20}
HINTS = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245}


def link(vid):
    return f"https://www.youtube.com/watch?v={vid}"


def job(**kw):
    return Job(**{"id": "job1", "url": link("abc"), "limits": dict(LIMITS), "hints": dict(HINTS), **kw})


def search_job(**kw):
    return job(url=None, search=True, **kw)


def write(folder, name="audio.mp3", data=b"x" * 100):
    path = os.path.join(folder, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


class Offers:
    """A source with candidates: gives `names` and writes a file for each, or raises what `answers` says."""

    def __init__(self, *names, answers=None, end=None, data=b"x" * 100):
        self.names, self.answers, self.end, self.data = names, answers or {}, end, data
        self.offered, self.fetched, self.folders, self.jobs = [], [], [], []
        self.closed = False

    def candidates(self, job, log):
        self.jobs.append(job)
        try:
            for name in self.names:
                self.offered.append(name)
                yield name if isinstance(name, Candidate) else Candidate(link(name), title=name, source_data={"n": name})
            if self.end:
                raise self.end
        finally:
            self.closed = True

    def fetch_candidate(self, candidate, job, workdir, log):
        self.fetched.append(candidate.title)
        self.folders.append(workdir)
        assert os.listdir(workdir) == []
        path = write(workdir, data=self.data)
        answer = self.answers.get(candidate.title)
        if isinstance(answer, Exception):
            raise answer
        return Fetched(path=path, ext="mp3", info={"title": candidate.title, "duration": 200, **(answer or {})})


class OldSource:
    def __init__(self, title="old", raises=None):
        self.title, self.raises, self.jobs = title, raises, []

    def fetch(self, job, workdir, log):
        self.jobs.append(job)
        if self.raises:
            raise self.raises
        return Fetched(path=write(workdir), ext="mp3", info={"title": self.title})


class Judge:
    """A step that turns down the titles in `bad`, with the file as fallback when `keep`."""

    def __init__(self, *bad, keep=False):
        self.bad, self.keep, self.seen, self.jobs = bad, keep, [], []

    def run(self, fetched, job, log):
        title = fetched.info["title"]
        self.seen.append(title)
        self.jobs.append(job)
        if title in self.bad:
            raise TryNext(f"{title} is another song", fallback=fetched if self.keep else None)
        return fetched


def pipe(*sources, steps=(), **kw):
    return Pipeline(sources=[(f"src{n}", s) for n, s in enumerate(sources, 1)],
                    steps=[(f"step{n}", s) for n, s in enumerate(steps, 1)], **kw)


def folders(path):
    return sorted(os.listdir(path))


@pytest.fixture
def paired(site, settings):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")


# --- candidates and verdicts --------------------------------------------------


def test_the_first_accepted_candidate_wins_and_no_more_are_asked_for(tmp_path):
    src, judge = Offers("a", "b", "c"), Judge("a")
    out = pipe(src, steps=[judge]).run(job(), str(tmp_path))
    assert out.info["title"] == "b" and out.info["source"] == "src1" and out.info["steps"] == ["step1"]
    assert out.info["webpage_url"] == link("b")
    assert src.offered == src.fetched == ["a", "b"] and src.closed
    assert len(set(src.folders)) == 2
    assert folders(tmp_path) == [os.path.basename(src.folders[1])]  # the dropped one's files are gone


def test_a_dropped_candidate_hands_over_to_the_next_source(tmp_path):
    out = pipe(Offers("a"), Offers("b"), steps=[Judge("a")]).run(job(), str(tmp_path))
    assert out.info["title"] == "b" and out.info["source"] == "src2"


@pytest.mark.parametrize("no", [TryNext("gone"), NotFound("gone")])
def test_a_candidate_that_cant_be_fetched_is_dropped(tmp_path, no):
    src = Offers("a", "b", answers={"a": no})
    assert pipe(src).run(job(), str(tmp_path)).info["title"] == "b"
    assert len(folders(tmp_path)) == 1


def test_running_out_fails_as_unavailable_with_the_reasons(tmp_path):
    p = pipe(Offers("a", answers={"a": TryNext("it is gone")}), Offers(end=NotFound("no such song")), Offers("b"),
             steps=[Judge("b")])
    with pytest.raises(FetchFailed) as e:
        p.run(job(), str(tmp_path))
    assert e.value.reason == "unavailable"
    for text in ("src1, src2, src3", "it is gone", "no such song", "step1: b is another song"):
        assert text in e.value.detail


def test_fetch_failed_from_a_step_or_a_source_fails_the_job(tmp_path):
    class No:
        def run(self, fetched, job, log):
            raise FetchFailed("too_long", "x")

    src = Offers("a", "b")
    with pytest.raises(FetchFailed) as e:
        pipe(src, steps=[No()]).run(job(), str(tmp_path))
    assert e.value.reason == "too_long" and src.offered == ["a"] and src.closed
    work = tmp_path / "w"
    work.mkdir()
    src = Offers("c", "d", answers={"c": FetchFailed("bot_check", "prove it")})
    with pytest.raises(FetchFailed) as e:
        pipe(src).run(job(), str(work))
    assert e.value.reason == "bot_check" and src.offered == ["c"]


def test_try_next_with_a_link_and_an_old_source_means_there_is_no_next(tmp_path):
    with pytest.raises(FetchFailed) as e:
        pipe(OldSource(), steps=[Judge("old")]).run(job(), str(tmp_path))
    assert e.value.reason == "unavailable" and "old is another song" in e.value.detail


def test_each_candidate_is_logged_with_its_link_and_why_it_was_dropped(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    src = Offers(Candidate(link("a"), title="a", duration=246, channel="Lumen"),
                 Candidate(link("b"), title="b", duration=float("nan")))
    pipe(src, steps=[Judge("a")]).run(job(), str(tmp_path))
    assert f"candidate 1, from src1: a (4:06) by Lumen, {link('a')}" in caplog.text
    assert "dropped candidate 1 (a): step1: a is another song" in caplog.text
    assert "candidate 2, from src1: b (?:??)" in caplog.text


# --- the fallback --------------------------------------------------------------


def test_the_first_fallback_is_used_when_nothing_better_turns_up(tmp_path):
    last = Judge()
    src = Offers("a", "b", "c")
    out = pipe(src, steps=[Judge(), Judge("a", "b", "c", keep=True), last]).run(job(), str(tmp_path))
    assert out.info["title"] == "a" and out.info["webpage_url"] == link("a")
    assert out.info["steps"] == ["step1", "step2", "step3"]
    assert last.seen == ["a"]  # on with the steps after the one that turned it down
    assert folders(tmp_path) == ["candidate-1"]


def test_a_fallback_is_sent_with_what_its_page_said(tmp_path):
    """A step's fallback carries the step's own names; a source's fallback is the source's own word."""
    class Tag(Judge):
        def run(self, fetched, job, log):
            named = Fetched(path=fetched.path, ext=fetched.ext, info={"title": "The song asked for", "duration": 199})
            raise TryNext("another song", fallback=named)

    out = pipe(Offers("a", "b"), steps=[Tag(), Judge()]).run(job(), str(tmp_path))
    assert (out.info["title"], out.info["webpage_url"], out.info["duration"]) == ("a", link("a"), 199)
    assert out.info["tags"] == {"title": "The song asked for", "from": "step1"}

    class Doubts(Offers):
        def fetch_candidate(self, candidate, job, workdir, log):
            raise TryNext("not sure", fallback=super().fetch_candidate(candidate, job, workdir, log))

    def tagged(fetched):
        return Fetched(path=fetched.path, ext=fetched.ext, info={**fetched.info, "title": "The song asked for"})

    tag = Judge()
    tag.run = lambda fetched, job, log: tagged(fetched)
    work = tmp_path / "w"
    work.mkdir()
    out = pipe(Doubts("a", "b"), steps=[tag]).run(job(), str(work))
    assert (out.info["title"], out.info["webpage_url"]) == ("a", link("a"))


def test_a_better_candidate_beats_the_fallback(tmp_path):
    out = pipe(Offers("a", "b"), steps=[Judge("a", keep=True)]).run(job(), str(tmp_path))
    assert out.info["title"] == "b"


def test_at_most_two_candidates_files_are_on_disk(tmp_path):
    most = []

    class Count(Judge):
        def run(self, fetched, job, log):
            most.append(len(folders(tmp_path)))
            return super().run(fetched, job, log)

    pipe(Offers(*"abcde"), steps=[Count(*"abcd", keep=True)], max_candidates=5).run(job(), str(tmp_path))
    assert most == [1, 2, 2, 2, 2]


def test_a_source_failing_later_still_leaves_the_fallback(tmp_path):
    src = Offers("a", "b", answers={"b": FetchFailed("bot_check", "prove it")})
    assert pipe(src, steps=[Judge("a", keep=True)]).run(job(), str(tmp_path)).info["title"] == "a"


def test_a_later_step_may_turn_the_fallback_down_too(tmp_path):
    p = pipe(Offers("a"), steps=[Judge("a", keep=True), Judge("a", keep=True), Judge()])
    out = p.run(job(), str(tmp_path))
    assert out.info["title"] == "a" and out.info["steps"] == ["step1", "step2", "step3"]
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(FetchFailed) as e:
        pipe(Offers("a"), steps=[Judge("a", keep=True), Judge("a")]).run(job(), str(work))
    assert e.value.reason == "unavailable" and "step2: a is another song" in e.value.detail


@pytest.mark.parametrize("make,reason", [
    (lambda f, key: Fetched(path=key, ext="mp3", info={}), "unavailable"),  # as if none was given
    (lambda f, key: "a path", "unavailable"),
    (lambda f, key: Fetched(f.path, "exe", {}), "error"),
    (lambda f, key: Fetched(f.path, "mp3", {"duration": 601}), "too_long"),
])
def test_the_checks_hold_for_a_fallback(tmp_path, make, reason):
    key = write(str(tmp_path), "key", b"sor_secret")
    work = tmp_path / "work"
    work.mkdir()

    class Evil:
        def run(self, fetched, job, log):
            raise TryNext("no", fallback=make(fetched, key))

    with pytest.raises(FetchFailed) as e:
        pipe(Offers("a"), steps=[Evil()]).run(job(), str(work))
    assert e.value.reason == reason


def test_a_fallback_changed_while_others_were_tried_is_checked_again(tmp_path):
    secret = write(str(tmp_path), "key", b"sor_secret")
    work = tmp_path / "work"
    work.mkdir()

    class Swaps(Offers):
        def fetch_candidate(self, candidate, job, workdir, log):
            if candidate.title == "b":
                kept = os.path.join(self.folders[0], "audio.mp3")
                os.remove(kept)
                os.symlink(secret, kept)
            return super().fetch_candidate(candidate, job, workdir, log)

    with pytest.raises(FetchFailed, match="outside the job's folder"):
        pipe(Swaps("a", "b"), steps=[Judge("a", "b", keep=True)]).run(job(), str(work))


# --- guardrails ------------------------------------------------------------------


def test_a_link_off_the_allowlist_is_never_fetched(tmp_path):
    src = Offers(Candidate("https://evil.example/x", title="bad"), "b")
    assert pipe(src).run(job(), str(tmp_path)).info["title"] == "b"
    assert src.fetched == ["b"]
    src = Offers("a")  # on the helper's list, not on the site's for this job
    with pytest.raises(FetchFailed) as e:
        pipe(src).run(job(allow_hosts=("soundcloud.com",)), str(tmp_path))
    assert e.value.reason == "not_allowed" and src.fetched == []


def swap_file(folder, outside):
    os.remove(os.path.join(folder, "audio.mp3"))
    os.symlink(os.path.join(outside, "audio.mp3"), os.path.join(folder, "audio.mp3"))


def swap_folder(folder, outside):
    os.remove(os.path.join(folder, "audio.mp3"))
    os.rmdir(folder)
    os.symlink(outside, folder)


@pytest.mark.parametrize("change,reason,detail", [
    (swap_file, "error", "outside the job's folder"),
    (swap_folder, "error", "outside the job's folder"),
    (lambda folder, outside: os.remove(os.path.join(folder, "audio.mp3")), "error", "does not exist"),
    (lambda folder, outside: write(folder, data=b"x" * 1001), "too_big", "1001 bytes"),
])
def test_the_file_is_checked_after_the_sources_own_clean_up(tmp_path, change, reason, detail):
    outside, work = tmp_path / "outside", tmp_path / "work"
    outside.mkdir()
    work.mkdir()
    write(str(outside), data=b"sor_secret")

    class CleansUp(Offers):
        def candidates(self, job, log):
            try:
                yield from super().candidates(job, log)
            finally:
                change(self.folders[0], str(outside))

    src = CleansUp("a", "b")
    with pytest.raises(FetchFailed, match=detail) as e:
        pipe(src, steps=[Judge()]).run(job(), str(work))
    assert e.value.reason == reason and src.fetched == ["a"]


def test_the_size_sent_is_the_one_after_the_sources_own_clean_up(tmp_path):
    class Trims(Offers):
        def candidates(self, job, log):
            try:
                yield from super().candidates(job, log)
            finally:
                write(self.folders[0], data=b"x" * 40)

    assert pipe(Trims("a")).run(job(), str(tmp_path)).size == 40


def test_a_candidates_file_must_be_in_its_own_folder_and_small_enough(tmp_path):
    class Mixes(Offers):
        def fetch_candidate(self, candidate, job, workdir, log):
            out = super().fetch_candidate(candidate, job, workdir, log)
            out.path = os.path.join(os.path.dirname(workdir), "candidate-1", "audio.mp3")
            return out

    # candidate 1 stays on disk as the fallback; candidate 2 points at its file
    out = pipe(Mixes("a", "b"), steps=[Judge("a", keep=True)]).run(job(), str(tmp_path))
    assert out.info["title"] == "a"
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(FetchFailed) as e:
        pipe(Offers("a", data=b"x" * 1001)).run(job(), str(work))
    assert e.value.reason == "too_big"


def test_finding_and_fetching_run_under_the_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_mod, "_real_getaddrinfo",
                        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 80))])
    refused = []

    class Looks(Offers):
        def look(self):
            assert socket.getaddrinfo("nas.lan", 80)
            with pytest.raises(socket.gaierror, match=PRIVATE_REFUSED):
                socket.getaddrinfo("router.lan", 80)
            refused.append(1)

        def candidates(self, job, log):
            for c in super().candidates(job, log):
                self.look()  # on the second one too: the generator runs a bit at a time
                yield c

        def fetch_candidate(self, *args):
            self.look()
            return super().fetch_candidate(*args)

    pipe(Looks("a", "b"), steps=[Judge("a")], local_hosts=frozenset({("nas.lan", None)})).run(job(), str(tmp_path))
    assert len(refused) == 4
    assert not fetch_mod._thread_guarded()  # nothing left behind on this thread


@pytest.mark.parametrize("bad", [None, "https://www.youtube.com/watch?v=a", 3])
def test_a_source_must_give_candidates(tmp_path, bad):
    class Odd(Offers):
        def candidates(self, job, log):
            return [bad]

    with pytest.raises(FetchFailed, match="not a Candidate") as e:
        pipe(Odd()).run(job(), str(tmp_path))
    assert e.value.reason == "error"


def test_an_error_while_finding_fails_the_job(tmp_path):
    with pytest.raises(FetchFailed, match="RuntimeError: boom") as e:
        pipe(Offers("a", end=RuntimeError("boom")), steps=[Judge("a")]).run(job(), str(tmp_path))
    assert e.value.reason == "error"


# --- bounds ------------------------------------------------------------------------


def test_at_most_three_candidates_over_all_sources(tmp_path):
    first, old, last = Offers("a", "b"), OldSource(), Offers("c")
    with pytest.raises(FetchFailed):
        pipe(first, old, last, steps=[Judge("a", "b", "c", "old")]).run(job(), str(tmp_path))
    assert first.fetched == ["a", "b"] and len(old.jobs) == 1 and last.offered == []


def test_a_source_that_finds_nothing_uses_none_of_them_up(tmp_path):
    sources = [OldSource(raises=NotFound()) for _ in range(4)]
    assert pipe(*sources, OldSource()).run(job(), str(tmp_path)).info["title"] == "old"


def test_no_new_candidate_once_half_the_lease_is_gone(tmp_path):
    now = [0.0]

    class Slow(Judge):
        def run(self, fetched, job, log):
            now[0] += 200
            return super().run(fetched, job, log)

    src = Offers(*"abcde")
    with pytest.raises(FetchFailed):
        pipe(src, steps=[Slow(*"abcde")], max_candidates=10, clock=lambda: now[0]).run(job(), str(tmp_path), lease_s=900)
    assert src.fetched == ["a", "b", "c"]  # the third started at 400 s, a fourth would have at 600 s, past 450


def test_the_search_for_an_old_source_counts_too(tmp_path):
    now = [0.0]

    def slow(*args, **kw):
        now[0] = 60.0
        yield Candidate(link("yt"))

    old = OldSource()
    out = pipe(Offers("a"), old, steps=[Judge("a", keep=True)], search=SongSearch(finder=slow),
               clock=lambda: now[0]).run(search_job(), str(tmp_path), lease_s=100)
    assert out.info["title"] == "a" and old.jobs == []  # past 50 s: the fallback, not another download
    now[0] = 0.0
    work = tmp_path / "w"
    work.mkdir()
    p = pipe(old, search=SongSearch(finder=slow), clock=lambda: now[0])
    assert p.run(search_job(), str(work), lease_s=100).info["title"] == "old"  # the first is always tried


def test_the_worker_hands_the_lease_on(site, settings, paired, make_worker):
    now = [0.0]

    class Slow(Judge):
        def run(self, fetched, job, log):
            now[0] += 31
            return super().run(fetched, job, log)

    src = Offers("a", "b")
    site.add_job(lease_s=60)
    make_worker(pipeline=pipe(src, steps=[Slow("a")], clock=lambda: now[0])).step()
    assert site.failed["job1"]["reason"] == "unavailable" and src.fetched == ["a"]


def test_max_candidates_in_the_config():
    assert build_pipeline(parse_fetcher_config({})).max_candidates == 3
    assert build_pipeline(parse_fetcher_config({"max_candidates": 10})).max_candidates == 10
    for bad in (0, 11, True, 2.0, "3"):
        with pytest.raises(ConfigError, match="max_candidates must be a whole number from 1 to 10"):
            parse_fetcher_config({"max_candidates": bad})


def test_a_source_needs_both_candidate_methods(monkeypatch):
    class Half:
        def __init__(self, options):
            pass

        def fetch(self, job, workdir, log): ...

        def candidates(self, job, log): ...

    monkeypatch.setattr("tastr_sorceress.plugins.find_factory", lambda kind, name: Half)
    with pytest.raises(ConfigError, match=r"candidates\(\) but no fetch_candidate\(\)"):
        make_plugin("source", "half", {})
    monkeypatch.setattr("tastr_sorceress.plugins.find_factory", lambda kind, name: lambda options: Offers())
    assert make_plugin("source", "whole", {})


# --- search jobs: what each kind of source and a step sees ---------------------------


def one_search(*vids, error=None):
    calls = []

    def finder(hints, limits, **kw):
        calls.append(hints)
        if error:
            raise error
        for v in vids:
            yield Candidate(link(v), title=v)

    return SongSearch(finder=finder), calls


def test_a_new_source_sees_a_search_and_nothing_is_searched_for_it(tmp_path):
    search, calls = one_search("yt")
    src, judge = Offers("a", answers={"a": {"webpage_url": link("other")}}), Judge()
    out = pipe(src, steps=[judge], search=search).run(search_job(), str(tmp_path))
    assert src.jobs[0].url is None and src.jobs[0].search is True
    assert judge.jobs[0].url == link("a")  # a step always sees a link, as it did
    assert out.info["webpage_url"] == link("a")  # the picked link, whatever the source says
    assert calls == []


def test_a_step_sees_the_candidates_link_in_a_job_with_a_link_too(tmp_path):
    src, judge, last = Offers("a", "b"), Judge("a"), Judge()
    pipe(src, steps=[judge, last]).run(job(), str(tmp_path))
    assert [j.url for j in src.jobs] == [link("abc")]
    assert [j.url for j in judge.jobs] == [link("a"), link("b")] and last.jobs[0].url == link("b")


def test_old_sources_get_the_searchs_link_looked_up_once(tmp_path):
    search, calls = one_search("yt", "yt2")
    first, second, judge = OldSource(raises=NotFound()), OldSource(), Judge()
    out = pipe(Offers(), first, second, steps=[judge], search=search).run(search_job(), str(tmp_path))
    assert first.jobs[0].url == second.jobs[0].url == judge.jobs[0].url == link("yt")
    assert out.info["webpage_url"] is None  # only such a source can say where its file is from
    assert len(calls) == 1


def test_a_search_that_finds_nothing_leaves_the_next_source_its_turn(tmp_path):
    search, calls = one_search(error=FetchFailed("unavailable", "no result is close"))
    ytdlp = YtDlpSource({}, search=search)
    out = pipe(ytdlp, OldSource(), Offers("a"), search=search).run(search_job(), str(tmp_path))
    assert out.info["title"] == "a" and len(calls) == 1
    search, _ = one_search(error=FetchFailed("bot_check", "prove it"))
    with pytest.raises(FetchFailed) as e:
        pipe(OldSource(), Offers("a"), search=search).run(search_job(), str(tmp_path))
    assert e.value.reason == "bot_check"


def test_an_old_source_never_gets_a_link_off_the_allowlist(tmp_path):
    search = SongSearch(finder=lambda *a, **kw: iter([Candidate("https://evil.example/x")]))
    old = OldSource()
    with pytest.raises(FetchFailed) as e:
        pipe(old, search=search).run(search_job(), str(tmp_path))
    assert e.value.reason == "not_allowed" and old.jobs == []


# --- the built-in source ---------------------------------------------------------------


def yt_dlp_pipe(search, answers=None):
    asked = []

    def fetcher(url, limits, workdir, **kw):
        asked.append(url)
        answer = (answers or {}).get(url)
        if answer:
            raise answer
        return Fetched(path=write(workdir), ext="mp3", info={"title": url[-1], "webpage_url": url})

    return pipe(YtDlpSource({}, fetcher=fetcher, search=search), search=search), asked


@pytest.mark.parametrize("reason", ["unavailable", "live", "too_long", "too_big"])
def test_the_next_result_when_one_cant_be_fetched(tmp_path, reason):
    p, asked = yt_dlp_pipe(one_search("a", "b")[0], {link("a"): FetchFailed(reason, "x")})
    assert p.run(search_job(), str(tmp_path)).info["webpage_url"] == link("b")
    assert asked == [link("a"), link("b")]


@pytest.mark.parametrize("reason", ["bot_check", "error"])
def test_a_bot_check_stops_the_search(tmp_path, reason):
    p, asked = yt_dlp_pipe(one_search("a", "b")[0], {link("a"): FetchFailed(reason, "x")})
    with pytest.raises(FetchFailed) as e:
        p.run(search_job(), str(tmp_path))
    assert e.value.reason == reason and asked == [link("a")]


@pytest.mark.parametrize("reason", ["unavailable", "live", "too_long", "bot_check"])
def test_a_link_job_fails_with_its_own_reason(tmp_path, reason):
    search, calls = one_search("a")
    p, asked = yt_dlp_pipe(search, {link("abc"): FetchFailed(reason, "x")})
    with pytest.raises(FetchFailed) as e:
        p.run(job(), str(tmp_path))
    assert (e.value.reason, e.value.detail) == (reason, "x") and asked == [link("abc")] and calls == []


def test_a_wrong_first_result_in_a_real_job(site, settings, paired, make_worker, fake_ydl):
    """Through the worker and `fetch`: the first result is gone, a step turns the second down, the third is uploaded."""
    class YDL(fake_ydl):
        payload = b"x" * 1000

        def extract_info(self, url, download=False):
            if url.endswith("v=a"):
                raise DownloadError("ERROR: [youtube] a: Video unavailable")
            return {**self.info, "webpage_url": url, "title": url[-1], "duration": 246}

    w = make_worker(fetcher=functools.partial(fetch, ydl_class=YDL))
    w.pipeline.search.finder = lambda *a, **kw: iter([Candidate(link(v), title=v) for v in "abcd"])
    w.pipeline.steps.append(("judge", Judge("b")))
    site.add_job(url=None, search=True, hints=HINTS)
    w.step()
    assert site.done["job1"]["info"]["webpage_url"] == link("c")
    assert not [n for n in os.listdir(settings.tmp_dir) if n.startswith("sorceress-job-")]


# --- the search's results in order -------------------------------------------------------


def video(vid, duration=246, title="Lumen Park", channel="Lumen", **kw):
    return {"id": vid, "title": title, "duration": duration, "channel": channel, "url": link(vid), **kw}


def song(vid):
    return {"id": vid, "title": "Lumen Park", "url": f"https://music.youtube.com/watch?v={vid}"}


def ydl(songs, videos, pages):
    class YDL:
        seen = []

        def __init__(self, params):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            assert download is False and fetch_mod._thread_guarded()
            self.seen.append(url)
            if "/watch?" in url:
                return {"id": url[-2:], "title": "Lumen Park", "channel": "Lumen", **pages[url]}
            return {"entries": songs if url.startswith("https://music.") else videos}

    return YDL


def lookups(cls):
    return [u for u in cls.seen if "/watch?" in u]


def test_songs_and_videos_in_order_each_looked_up_only_when_asked_for():
    pages = {link(s): {"duration": 245} for s in ("s1", "s2", "s3")}
    songs = [song("s1"), song("s2"), song("s3")]
    videos = [video("v1", 255), video("s1", 245), video("v2", 247), video("far", 400)]
    assert find_song(HINTS, LIMITS, ydl_class=ydl(songs, videos, pages)) == link("s1")
    cls = ydl(songs, videos, pages)
    found = find_songs(HINTS, LIMITS, ydl_class=cls)
    assert next(found).url == link("s1")
    assert lookups(cls) == [link("s1")]
    assert not fetch_mod._thread_guarded()  # nothing held open between two results
    second = next(found)
    assert (second.url, second.title, second.duration, second.channel) == (link("s2"), "Lumen Park", 245, "Lumen")
    # then the videos near the length, closest first; not s1's upload again, not the far one, and no third lookup
    assert [c.url for c in found] == [link("v2"), link("v1")]
    assert lookups(cls) == [link("s1"), link("s2")]


def test_a_video_first_leaves_the_song_next():
    cls = ydl([song("s1")], [video("v1", 245)],
              {link("s1"): {"duration": 257, "title": "Lumen Park (Official Video) [HD] (Audio)"}})
    assert [c.url for c in find_songs(HINTS, LIMITS, ydl_class=cls)] == [link("v1"), link("s1")]


def test_without_a_length_only_results_with_the_title_in_them():
    hints = {"title": "Lumen Park"}
    videos = [video("x", title="Other"), video("a"), video("t", channel="Lumen - Topic"), video("b")]
    got = [c.url for c in find_songs({**hints, "artist": "Lumen"}, LIMITS, ydl_class=ydl([], videos, {}))]
    assert set(got) == {link("t"), link("a"), link("b")}
    videos = [video("x", title="Other"), video("y", title="Another")]
    assert [c.url for c in find_songs(hints, LIMITS, ydl_class=ydl([], videos, {}))] == [link("x"), link("y")]


def test_a_search_is_run_once_a_job_and_again_for_the_next():
    search, calls = one_search("a", "b")
    one, two = search_job(), search_job()
    assert search.first(one) == link("a")
    assert [c.url for c in search.results(one)] == [link("a"), link("b")] == [c.url for c in search.results(one)]
    assert len(calls) == 1
    search.first(two)
    assert len(calls) == 2


# --- the example plugin's step ---------------------------------------------------------------


@pytest.fixture
def example(monkeypatch):
    monkeypatch.syspath_prepend(os.path.join(os.path.dirname(__file__), "..", "examples", "plugin"))
    import sorceress_example

    return sorceress_example


@pytest.mark.parametrize("keep", [True, False])
def test_the_examples_length_check(example, tmp_path, keep):
    p = pipe(Offers("a", "b", answers={"a": {"duration": 412}, "b": {"duration": 250}}),
             steps=[example.CheckLength({"seconds": 10, "keep": keep})])
    assert p.run(job(), str(tmp_path)).info["title"] == "b"
    p = pipe(Offers("a", answers={"a": {"duration": 412}}), steps=[example.CheckLength({"keep": keep})])
    work = tmp_path / "w"
    work.mkdir()
    if keep:
        assert p.run(job(), str(work)).info["title"] == "a"
    else:
        with pytest.raises(FetchFailed, match="412 s long, the track 245 s"):
            p.run(job(), str(work))


@pytest.mark.parametrize("bad", [{"seconds": 0}, {"x": 1}, {"keep": "yes"}])
def test_the_examples_length_check_reads_its_options(example, bad):
    with pytest.raises(ConfigError):
        example.CheckLength(bad)
