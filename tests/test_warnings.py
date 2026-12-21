"""Warnings that sources and steps add to a file, and that go to the site with the finished upload."""

import logging
import os

import pytest

from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.pipeline import Pipeline
from tastr_sorceress.plugins import Candidate, Fetched, FetchFailed, Job, JobWarning, TryNext


def link(vid):
    return f"https://www.youtube.com/watch?v={vid}"


def job():
    return Job(id="job1", url=link("abc"), limits={"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20},
               hints={"duration_s": 245})


def warned(*codes):
    return [JobWarning(code, f"about {code}") for code in codes]


class Source:
    """One candidate for each name, whose file carries the warning `<name>_found`."""

    def __init__(self, *names):
        self.names = names

    def candidates(self, job, log):
        return (Candidate(link(n), title=n) for n in self.names)

    def fetch_candidate(self, candidate, job, workdir, log):
        path = os.path.join(workdir, "audio.mp3")
        with open(path, "wb") as f:
            f.write(b"x" * 100)
        return Fetched(path, "mp3", {"title": candidate.title}, warnings=warned(f"{candidate.title}_found"))


class Step:
    def __init__(self, does):
        self.does = does

    def run(self, fetched, job, log):
        return self.does(fetched)


def pipe(*steps, names="a"):
    return Pipeline(sources=[("src", Source(*names))], steps=[(f"step{n}", Step(s)) for n, s in enumerate(steps, 1)])


def got(fetched):
    return [(w.code, w.origin) for w in fetched.warnings]


def add(*codes):
    def step(f):
        f.warnings.extend(warned(*codes))
        return f

    return step


def new_file_info(f):
    return Fetched(f.path, f.ext, dict(f.info))  # as steps written before warnings do


def test_warnings_add_up_and_say_who_said_them(tmp_path):
    out = pipe(add("one"), new_file_info, add("two", "one")).run(job(), str(tmp_path))
    assert got(out) == [("a_found", "src"), ("one", "step1"), ("two", "step3"), ("one", "step3")]
    assert out.warnings[0].detail == "about a_found"


def test_a_step_may_return_a_new_file_with_only_its_own(tmp_path):
    def step(f):
        return Fetched(f.path, f.ext, f.info, warnings=warned("mine"))

    def both(f):  # adds to the one it was given, returns another
        f.warnings.extend(warned("given"))
        return Fetched(f.path, f.ext, f.info)

    assert got(pipe(step, both).run(job(), str(tmp_path))) == [("a_found", "src"), ("mine", "step1"), ("given", "step2")]


def test_a_source_with_only_fetch_may_warn_too(tmp_path):
    class Old:
        def fetch(self, job, workdir, log):
            return Source().fetch_candidate(Candidate(link("o"), title="o"), job, workdir, log)

    assert got(Pipeline(sources=[("old", Old())]).run(job(), str(tmp_path))) == [("o_found", "old")]


def test_a_dropped_candidates_warnings_go_with_it(tmp_path):
    def check(f):
        if f.info["title"] == "a":
            f.warnings.extend(warned("bad"))
            raise TryNext("no")
        return f

    assert got(pipe(check, names="ab").run(job(), str(tmp_path))) == [("b_found", "src")]


def test_a_used_fallback_says_why_it_was_turned_down(tmp_path):
    def check(f):
        f.warnings.extend(warned("noted"))
        raise TryNext("it is by another artist", fallback=new_file_info(f), code="artist_mismatch")

    out = pipe(check, add("later"), names="ab").run(job(), str(tmp_path))
    assert out.info["title"] == "a"
    assert got(out) == [("artist_mismatch", "step1"), ("a_found", "src"), ("noted", "step1"), ("later", "step2")]
    assert out.warnings[0].detail == "it is by another artist"


@pytest.mark.parametrize("code", ["Not A Code", None])
def test_a_fallback_without_a_good_code_still_warns(tmp_path, code):
    def check(f):
        raise TryNext("", fallback=f, code=code)

    out = pipe(check).run(job(), str(tmp_path))
    assert got(out)[0] == ("fallback_used", "step1") and out.warnings[0].detail


def test_a_reason_the_step_already_gave_as_a_warning_is_not_said_twice(tmp_path):
    def check(f):
        f.warnings.append(JobWarning("artist_mismatch", "another artist"))
        raise TryNext("another artist", fallback=f)

    assert got(pipe(check).run(job(), str(tmp_path))) == [("a_found", "src"), ("artist_mismatch", "step1")]


@pytest.mark.parametrize("bad", ["text", None, {"code": "x"}, JobWarning("Bad Code", "x"), JobWarning("a" * 41, "x"),
                                 JobWarning("ok\n", "x"), JobWarning("ok", ""), JobWarning("ok", None)])
def test_a_malformed_warning_is_left_out_and_the_job_goes_on(tmp_path, bad):
    def step(f):
        f.warnings.append(bad)
        return f

    assert got(pipe(step).run(job(), str(tmp_path))) == [("a_found", "src")]


def test_no_list_at_all_is_no_warning(tmp_path):
    out = pipe(lambda f: Fetched(f.path, f.ext, f.info, warnings=None)).run(job(), str(tmp_path))
    assert got(out) == [("a_found", "src")]


def test_the_limits(tmp_path):
    def step(f):
        f.warnings.append(JobWarning("long", "x\n" * 400, origin="made up"))
        f.warnings.extend(warned(*(f"w{n}" for n in range(12))))
        return f

    out = pipe(step).run(job(), str(tmp_path))
    assert len(out.warnings) == 10 and got(out)[:3] == [("a_found", "src"), ("long", "step1"), ("w0", "step1")]
    assert len(out.warnings[1].detail) == 300 and "\n" not in out.warnings[1].detail


# --- the worker ------------------------------------------------------------------------


@pytest.fixture
def paired(site, settings):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")


def test_done_carries_the_warnings_and_each_is_logged(site, paired, make_worker, caplog):
    caplog.set_level(logging.WARNING)
    site.add_job()
    make_worker(pipeline=pipe(add("degraded_tags"))).step()
    assert site.done["job1"]["warnings"] == [
        {"code": "a_found", "detail": "about a_found", "from": "src"},
        {"code": "degraded_tags", "detail": "about degraded_tags", "from": "step1"}]
    logged = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "Job job1: step1 says: about degraded_tags (degraded_tags)" in logged


def test_done_has_no_such_field_without_warnings(site, paired, make_worker):
    class Quiet(Source):
        def fetch_candidate(self, *args):
            return new_file_info(super().fetch_candidate(*args))

    site.add_job()
    make_worker(pipeline=Pipeline(sources=[("src", Quiet("a"))])).step()
    assert "warnings" not in site.done["job1"]


def test_the_examples_length_check_warns(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(os.path.join(os.path.dirname(__file__), "..", "examples", "plugin"))
    import sorceress_example

    step = sorceress_example.CheckLength({"keep": True})
    fetched = Fetched("x", "mp3", {})
    assert [w.code for w in step.run(fetched, job(), None).warnings] == ["length_unknown"]
    with pytest.raises(TryNext) as e:
        step.run(Fetched("x", "mp3", {"duration": 412}), job(), None)
    assert e.value.code == "duration_mismatch" and e.value.fallback is not None


def test_a_failed_job_sends_no_warnings(site, paired, make_worker):
    def fail(f):
        f.warnings.extend(warned("x"))
        raise FetchFailed("error", "no")

    site.add_job()
    make_worker(pipeline=pipe(fail)).step()
    assert "warnings" not in site.failed["job1"]
