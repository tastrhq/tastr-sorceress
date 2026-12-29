"""The Internet Archive as the fallback of a search job, and `info.license`."""

import io
import json
import logging
import os
import urllib.request
from urllib.parse import urlsplit

import pytest

from tastr_sorceress import archive
from tastr_sorceress.archive import find_items, parse_length, query_for
from tastr_sorceress.builtin import YtDlpSource
from tastr_sorceress.config import ConfigError, FetcherConfig, parse_fetcher_config
from tastr_sorceress.fetch import ALLOW_HOSTS, extractors_for, fetch, pick_info, url_allowed
from tastr_sorceress.pipeline import Pipeline, build_pipeline
from tastr_sorceress.plugins import Candidate, Fetched, FetchFailed, Job, NotFound
from tastr_sorceress.search import SongSearch
from tastr_sorceress.worker import fit_done

LIMITS = {"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20}
HINTS = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245}
SITE = ("youtube.com", "youtu.be", "music.youtube.com", "archive.org")
OLD_SITE = ("youtube.com", "youtu.be", "music.youtube.com")
A = "https://archive.org/details/lumen-park"


def yt(vid):
    return f"https://www.youtube.com/watch?v={vid}"


def search_job(hosts=SITE, **kw):
    return Job(id="j", url=None, search=True, limits=dict(LIMITS), hints=dict(HINTS), allow_hosts=hosts, **kw)


def youtube(*vids, error=None):
    def finder(hints, limits, **kw):
        for v in vids:
            yield Candidate(yt(v), title=v)
        if error:
            raise error

    return SongSearch(finder=finder)


class Finder:
    def __init__(self, *links):
        self.links, self.calls = links, 0

    def __call__(self, hints, limits, **kw):
        self.calls += 1
        for link in self.links:
            yield Candidate(link, title="Lumen Park")


def source(search, finder, **kw):
    return YtDlpSource({}, search=search, archive_finder=finder, **kw)


def offered(src, job):
    return [c.url for c in src.candidates(job, logging.getLogger("t"))]


# --- when it is asked -----------------------------------------------------------------


def test_the_archive_comes_after_youtubes_results():
    f = Finder(A)
    assert offered(source(youtube("a"), f), search_job()) == [yt("a"), A]


def test_the_archive_gets_a_try_when_youtube_has_nothing():
    f = Finder(A)
    err = FetchFailed("unavailable", "nothing fits")
    assert offered(source(youtube(error=err), f), search_job()) == [A]


def test_with_nothing_anywhere_the_job_fails_as_before():
    f = Finder()
    err = FetchFailed("unavailable", "nothing fits")
    with pytest.raises(NotFound, match="nothing fits"):
        offered(source(youtube(error=err), f), search_job())


def test_a_bot_check_stops_the_job_without_asking_the_archive():
    f = Finder(A)
    with pytest.raises(FetchFailed) as e:
        offered(source(youtube(error=FetchFailed("bot_check", "x")), f), search_job())
    assert e.value.reason == "bot_check" and f.calls == 0


def test_youtube_leaves_one_try_for_the_archive():
    f = Finder(A)
    assert offered(source(youtube("a", "b", "c", "d"), f, max_candidates=3), search_job()) == [yt("a"), yt("b"), A]
    assert offered(source(youtube("a", "b", "c", "d"), f, max_candidates=1), search_job()) == [yt("a"), A]


def test_it_works_through_the_pipeline_when_youtube_results_fail(tmp_path):
    asked = []

    def fetcher(url, limits, workdir, **kw):
        asked.append(url)
        if urlsplit(url).hostname == "www.youtube.com":
            raise FetchFailed("unavailable", "gone")
        path = os.path.join(workdir, "audio.mp3")
        open(path, "wb").write(b"x" * 100)
        return Fetched(path=path, ext="mp3", info={"title": "Lumen Park", "webpage_url": url, "license": "x"})

    s = youtube("a", "b", "c")
    src = YtDlpSource({}, fetcher=fetcher, search=s, archive_finder=Finder(A), max_candidates=3)
    done = Pipeline(sources=[("yt-dlp", src)], max_candidates=3, search=s).run(search_job(), str(tmp_path))
    assert asked == [yt("a"), yt("b"), A]  # without the reserve the three YouTube results would have used every try
    assert done.info["webpage_url"] == A and done.info["license"] == "x"


@pytest.mark.parametrize("hosts", [OLD_SITE, None, ()])
def test_a_site_whose_list_lacks_the_archive_changes_nothing(hosts):
    f = Finder(A)
    got = offered(source(youtube("a", "b", "c", "d"), f, max_candidates=3), search_job(hosts))
    assert got == [yt("a"), yt("b"), yt("c"), yt("d")] and f.calls == 0  # no search, and no try held back


def test_the_config_switch_turns_it_off():
    f = Finder(A)
    got = offered(YtDlpSource({"archive": False}, search=youtube("a"), archive_finder=f), search_job())
    assert got == [yt("a")] and f.calls == 0
    with pytest.raises(ConfigError):
        YtDlpSource({"archive": "no"})
    assert parse_fetcher_config({"yt-dlp": {"archive": False}}).options_for("yt-dlp") == {"archive": False}
    assert FetcherConfig().options_for("yt-dlp") == {}
    assert parse_fetcher_config({"yt-dlp": {"prefer": "m4a"}}).options_for("yt-dlp") == {"prefer": "m4a"}
    with pytest.raises(ConfigError):
        parse_fetcher_config({"yt-dlp": {"archive": "no"}})
    p = build_pipeline(parse_fetcher_config({"max_candidates": 5, "yt-dlp": {"archive": False}}))
    assert p.sources[0][1].archive is False and p.sources[0][1].max_candidates == 5


def test_a_link_job_never_asks_the_archive():
    f = Finder(A)
    src = source(youtube(), f)
    assert [c.url for c in src.candidates(Job(id="j", url=yt("x"), limits=dict(LIMITS), allow_hosts=SITE),
                                          logging.getLogger("t"))] == [yt("x")] and f.calls == 0


# --- the allowlist and the extractors -----------------------------------------------------


def test_archive_org_is_allowed_on_both_lists_over_https_only():
    assert any(host == "archive.org" for host in ALLOW_HOSTS)  # exact entries, not a substring
    assert url_allowed(A, SITE) and url_allowed("https://www.archive.org/details/x", SITE)
    assert not url_allowed(A, OLD_SITE)  # the site's list rules
    assert not url_allowed("http://archive.org/details/x", SITE)
    assert not url_allowed("https://notarchive.org/details/x", SITE)
    assert not url_allowed("https://archive.org.evil.example/details/x", SITE)


def test_an_archive_link_loads_only_the_archives_extractor():
    assert extractors_for(A) == [r"archive\.org"]
    assert extractors_for("https://web.archive.org/web/2020/https://youtube.com/watch?v=x") == [r"archive\.org"]
    assert extractors_for(yt("x"))[0].startswith("youtube")
    import yt_dlp

    with yt_dlp.YoutubeDL({"allowed_extractors": extractors_for(A), "quiet": True}) as y:
        names = [ie.IE_NAME for ie in y._ies.values()]
    assert names == ["archive.org"]


def test_fetch_uses_the_links_extractors(tmp_path, fake_ydl):
    fake_ydl.info = {**fake_ydl.info, "extractor": "archive.org", "webpage_url": A, "license": "https://creativecommons.org/licenses/by/4.0/"}
    fake_ydl.payload = b"x" * 10
    got = fetch(A, {"max_seconds": 600, "max_bytes": 1000, "part_bytes": 1}, str(tmp_path), server_hosts=list(SITE),
                ydl_class=fake_ydl)
    assert fake_ydl.instances[-1].params["allowed_extractors"] == [r"archive\.org"]
    assert got.info["license"] == "https://creativecommons.org/licenses/by/4.0/"


# --- the licence ------------------------------------------------------------------------


def test_license_is_sent_only_when_the_source_says_one():
    assert "license" not in pick_info({"title": "a"})
    assert "license" not in pick_info({"title": "a", "license": None})
    assert "license" not in pick_info({"title": "a", "license": "  "})
    assert "license" not in pick_info({"title": "a", "license": 5})
    assert pick_info({"license": "CC BY 4.0"})["license"] == "CC BY 4.0"
    assert len(pick_info({"license": "x" * 1000})["license"]) == 300


def test_a_licence_link_is_never_cut_shorter_to_fit_the_report():
    link = "https://creativecommons.org/licenses/by/4.0/"
    body = {"info": {"title": "é" * 1000, "license": link, "webpage_url": A}, "pad": "é" * 60000}
    got = fit_done(body)
    assert got["info"]["license"] == link and len(got["info"]["title"]) < 1000


# --- the search -------------------------------------------------------------------------


def test_the_search_asks_for_the_title_words_only():
    q = query_for({"title": "Lumen Park", "artist": "Secret Person", "words": "extended", "duration_s": 245})
    assert q == 'title:("lumen" AND "park") AND mediatype:audio'
    assert query_for({"title": "!!"}) is None


@pytest.mark.parametrize("value,want", [(245, 245.0), ("245.5", 245.5), ("4:05", 245.0), ("1:02:03", 3723.0),
                                        ("", None), ("x", None), (None, None), (True, None), (0, None), (["3:00"], 180.0)])
def test_the_archives_lengths(value, want):
    assert parse_length(value) == want


def test_ask_sends_nothing_but_the_words_and_reads_a_limited_answer():
    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, dict(request.header_items()), timeout))
            return io.BytesIO(json.dumps({"response": {"docs": [{"identifier": "a"}, "x"]}}).encode())

    assert archive.ask("title:(x)", opener=Opener()) == [{"identifier": "a"}]
    url, headers, timeout = seen[0]
    assert url.startswith("https://archive.org/advancedsearch.php?") and timeout <= 30
    assert headers == {"User-agent": "tastr-sorceress", "Accept": "application/json"}

    class Big(Opener):
        def open(self, request, timeout):
            return io.BytesIO(b"x" * (archive.MAX_ANSWER + 5))

    with pytest.raises(ValueError):
        archive.ask("q", opener=Big())


def test_the_search_does_not_follow_redirects(monkeypatch):
    opener = urllib.request.build_opener(archive._NoRedirects())
    handler = archive._NoRedirects()
    assert handler.redirect_request(None, None, 302, "", {}, "https://elsewhere.example/") is None
    assert opener is not None


DOCS = [
    {"identifier": "lumen-park", "title": "Lumen Park", "creator": "Lumen", "length": "4:05"},
    {"identifier": "lumen-park-live", "title": "Lumen Park (Live)", "creator": "Lumen", "length": "4:05"},
    {"identifier": "other", "title": "Another Song", "creator": "Lumen", "length": "4:05"},
    {"identifier": "wrong-length", "title": "Lumen Park", "creator": "Lumen", "length": "9:05"},
    {"identifier": "bad id!", "title": "Lumen Park"},
]


class Ydl:
    pages: dict = {}
    seen: list = []

    def __init__(self, params):
        self.params = params

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        Ydl.seen.append((url, self.params["allowed_extractors"]))
        answer = Ydl.pages[url]
        if isinstance(answer, Exception):
            raise answer
        return answer


def items(docs=DOCS, pages=None, hints=HINTS, **kw):
    Ydl.pages, Ydl.seen = pages or {}, []
    return list(find_items(hints, dict(LIMITS), server_hosts=list(SITE), asker=lambda q: docs, ydl_class=Ydl, **kw))


def page(ident, **kw):
    return {"id": ident, "title": "Lumen Park", "duration": 245.0, "uploader": "Lumen", **kw}


def test_an_item_that_fits_is_offered_after_one_lookup_with_the_archives_extractor_only():
    Ydl.pages, Ydl.seen = {"https://archive.org/details/lumen-park": page("lumen-park")}, []
    got = next(find_items(HINTS, dict(LIMITS), server_hosts=list(SITE), asker=lambda q: DOCS, ydl_class=Ydl))
    assert got.url == "https://archive.org/details/lumen-park" and got.duration == 245.0
    assert Ydl.seen == [("https://archive.org/details/lumen-park", [r"archive\.org"])]


def test_other_versions_other_titles_and_bad_ids_are_not_looked_up():
    items(pages={"https://archive.org/details/lumen-park": page("lumen-park"),
                 "https://archive.org/details/wrong-length": page("wrong-length", duration=545.0)})
    assert [u for u, _ in Ydl.seen] == ["https://archive.org/details/lumen-park",
                                         "https://archive.org/details/wrong-length"]


def test_a_wrong_length_or_an_unknown_one_is_skipped_when_a_length_is_wanted():
    assert items(pages={"https://archive.org/details/lumen-park": page("lumen-park", duration=545.0),
                        "https://archive.org/details/wrong-length": page("wrong-length", duration=None)}) == []
    got = items(pages={"https://archive.org/details/lumen-park": page("lumen-park", duration=None),
                       "https://archive.org/details/wrong-length": page("x")}, hints={"title": "Lumen Park"})
    assert [c.url for c in got] == ["https://archive.org/details/lumen-park", "https://archive.org/details/wrong-length"]


def test_an_item_that_does_not_name_the_artist_is_skipped():
    hints = {"title": "Moonrise", "artist": "Lumen"}
    docs = [{"identifier": "moon", "title": "Moonrise", "creator": "Zed"}]
    url = "https://archive.org/details/moon"
    assert items(docs=docs, hints=hints, pages={url: page("moon", title="Moonrise", uploader="Zed")}) == []
    got = items(docs=docs, hints=hints, pages={url: page("moon", title="Moonrise", uploader="Lumen")})
    assert [c.url for c in got] == [url]


def test_an_item_whose_own_page_has_another_title_is_skipped_and_the_next_looked_up():
    first, second = "https://archive.org/details/lumen-park", "https://archive.org/details/wrong-length"
    got = items(pages={first: page("lumen-park", title="Completely Different Track"),
                       second: page("wrong-length", title="01 - Lumen Park.mp3")})
    assert [u for u, _ in Ydl.seen] == [first, second]
    assert [(c.url, c.title) for c in got] == [(second, "01 - Lumen Park.mp3")]


def test_an_item_with_several_files_is_skipped_and_the_next_looked_up():
    got = items(pages={"https://archive.org/details/lumen-park": {"_type": "playlist", "entries": [{}, {}]},
                       "https://archive.org/details/wrong-length": page("wrong-length", duration=245.0)})
    assert [c.url for c in got] == ["https://archive.org/details/wrong-length"]


def test_at_most_two_lookups_and_a_failed_one_ends_it():
    docs = [{"identifier": f"i{n}", "title": "Lumen Park", "creator": "Lumen", "length": "4:05"} for n in range(5)]
    bad = {f"https://archive.org/details/i{n}": {"_type": "playlist", "entries": [1]} for n in range(5)}
    assert items(docs=docs, pages=bad) == [] and len(Ydl.seen) == archive.LOOKUPS
    assert items(docs=docs, pages={"https://archive.org/details/i0": RuntimeError("down")}) == [] and len(Ydl.seen) == 1


def test_a_failing_search_gives_nothing_and_does_not_raise(caplog):
    def broken(q):
        raise OSError("refused to connect to a private or local address")

    with caplog.at_level(logging.INFO):
        assert list(find_items(HINTS, dict(LIMITS), asker=broken)) == []
    assert "search failed" in caplog.text
    assert list(find_items({"title": "!!"}, dict(LIMITS), asker=broken)) == []


def test_allowed_for_needs_the_site_to_name_the_archive():
    assert archive.allowed_for(search_job(SITE)) and not archive.allowed_for(search_job(OLD_SITE))
    assert not archive.allowed_for(search_job(None))


def test_excluded_archive_item_is_skipped_without_lookup():
    docs = [
        {"identifier": "lumen-park", "title": "Lumen Park", "creator": "Lumen", "length": "4:05"},
        {"identifier": "lumen-park-flac", "title": "Lumen Park", "creator": "Lumen", "length": "4:05"},
    ]
    pages = {
        "https://archive.org/details/lumen-park": page("lumen-park"),
        "https://archive.org/details/lumen-park-flac": page("lumen-park-flac"),
    }
    for excluded in ("https://archive.org/details/lumen-park", "https://www.archive.org/details/lumen-park/?start=0"):
        got = items(docs=docs, pages=pages, hints={**HINTS, "exclude_urls": [excluded]})
        assert [c.url for c in got] == ["https://archive.org/details/lumen-park-flac"]
        assert [u for u, _ in Ydl.seen] == ["https://archive.org/details/lumen-park-flac"]


def test_lossless_prefer_quality_searches_archive_before_youtube(caplog):
    caplog.set_level(logging.INFO)
    a1, a2, a3 = A, "https://archive.org/details/lumen-park-2", "https://archive.org/details/lumen-park-3"
    lossless_job = Job(id="j", url=None, search=True, limits=dict(LIMITS),
                       hints={**HINTS, "prefer_quality": "lossless"}, allow_hosts=SITE)
    # Archive first (capped at max_candidates - 1), then YouTube
    f = Finder(a1, a2, a3)
    assert offered(source(youtube("y1", "y2"), f, max_candidates=3), lossless_job) == [a1, a2, yt("y1"), yt("y2")]
    assert "searching the Internet Archive before YouTube" in caplog.text

    # When Archive yields nothing, YouTube still runs
    assert offered(source(youtube("y1"), Finder(), max_candidates=3), lossless_job) == [yt("y1")]

    # When prefer_quality is "high" (or absent), YouTube still comes before Archive
    high_job = Job(id="j", url=None, search=True, limits=dict(LIMITS),
                   hints={**HINTS, "prefer_quality": "high"}, allow_hosts=SITE)
    assert offered(source(youtube("y1"), Finder(a1), max_candidates=3), high_job) == [yt("y1"), a1]

    # When archive.org is not allowed on the job (or archive=False), YouTube runs alone
    no_arch_job = Job(id="j", url=None, search=True, limits=dict(LIMITS),
                      hints={**HINTS, "prefer_quality": "lossless"}, allow_hosts=OLD_SITE)
    f2 = Finder(a1)
    assert offered(source(youtube("y1", "y2"), f2, max_candidates=3), no_arch_job) == [yt("y1"), yt("y2")]
    assert f2.calls == 0


def test_lossless_pipeline_uses_archive_or_falls_back_to_youtube_and_passes_prefer_quality(tmp_path):
    asked = []

    def fetcher(url, limits, workdir, **kw):
        asked.append((url, kw.get("prefer_quality")))
        if url == A:
            raise FetchFailed("unavailable", "archive item gone")
        path = os.path.join(workdir, "audio.flac")
        open(path, "wb").write(b"x" * 100)
        return Fetched(path=path, ext="flac", info={"title": "Lumen Park", "webpage_url": url})

    # Archive fails -> falls back to YouTube, passing prefer_quality="lossless"
    lossless_job = Job(id="j", url=None, search=True, limits=dict(LIMITS),
                       hints={**HINTS, "prefer_quality": "lossless"}, allow_hosts=SITE)
    w1, w2, w3 = tmp_path / "w1", tmp_path / "w2", tmp_path / "w3"
    for w in (w1, w2, w3):
        w.mkdir()
    s = youtube("y1", "y2")
    src = YtDlpSource({}, fetcher=fetcher, search=s, archive_finder=Finder(A), max_candidates=3)
    done = Pipeline(sources=[("yt-dlp", src)], max_candidates=3, search=s).run(lossless_job, str(w1))
    assert asked == [(A, "lossless"), (yt("y1"), "lossless")]
    assert done.info["webpage_url"] == yt("y1")

    # Archive succeeds on first try -> YouTube is never searched
    yt_calls = []

    def tracking_yt(hints, limits, **kw):
        yt_calls.append(hints)
        yield Candidate(yt("y1"), title="y1")

    def ok_fetcher(url, limits, workdir, **kw):
        path = os.path.join(workdir, "audio.flac")
        open(path, "wb").write(b"x" * 100)
        return Fetched(path=path, ext="flac", info={"title": "Lumen Park", "webpage_url": url})

    s2 = SongSearch(finder=tracking_yt)
    src2 = YtDlpSource({}, fetcher=ok_fetcher, search=s2, archive_finder=Finder(A), max_candidates=3)
    done2 = Pipeline(sources=[("yt-dlp", src2)], max_candidates=3, search=s2).run(lossless_job, str(w2))
    assert done2.info["webpage_url"] == A and yt_calls == []

    # Backward compatibility: fetcher without prefer_quality kwarg still works when hint is absent,
    # and direct-link jobs are never blocked by exclude_urls.
    seen_direct = []

    def legacy_fetcher(url, limits, workdir, server_hosts=None, cache_dir=None):
        seen_direct.append(url)
        path = os.path.join(workdir, "audio.m4a")
        open(path, "wb").write(b"x" * 100)
        return Fetched(path=path, ext="m4a", info={"title": "Lumen Park", "webpage_url": url})

    direct_url = "https://www.youtube.com/watch?v=abc12345678"
    direct_job = Job(id="j", url=direct_url, search=False, limits=dict(LIMITS),
                     hints={"title": "Lumen Park", "exclude_urls": [direct_url]}, allow_hosts=SITE)
    src3 = YtDlpSource({}, fetcher=legacy_fetcher, search=youtube(), archive_finder=Finder(A))
    done3 = Pipeline(sources=[("yt-dlp", src3)]).run(direct_job, str(w3))
    assert seen_direct == [direct_url] and done3.info["webpage_url"] == direct_url
