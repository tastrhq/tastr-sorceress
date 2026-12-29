"""Search jobs (no link: find the song on YouTube by its hints) and the job log sent to the site."""

import functools
import logging

import pytest

from tastr_sorceress.fetch import fetch
from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.plugins import FetchFailed, clean_hints
from tastr_sorceress.search import (_link, VIDEO_LEAD, excluded_keys, find_song, find_songs, other_version, pick,
                                    query_for, score, upload_key)

LIMITS = {"max_seconds": 10800, "max_bytes": 1 << 30, "part_bytes": 5 << 20}


@pytest.fixture
def paired(site, settings):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")


def entry(vid, title, duration, **kw):
    return {"id": vid, "title": title, "duration": duration, "channel": "Lumen",
            "url": f"https://www.youtube.com/watch?v={vid}", **kw}


# ---- picking a search result ----

def test_the_result_closest_to_the_tracks_length_wins():
    entries = [entry("ext", "Lumen Park (Extended Mix)", 412), entry("radio", "Lumen Park", 246),
               entry("live", "Lumen Park live", 250, live_status="is_live")]
    link, got = pick(entries, {"title": "Lumen Park", "duration_s": 245.3}, LIMITS, None)
    assert link == "https://www.youtube.com/watch?v=radio" and got["title"] == "Lumen Park"


def test_no_result_near_the_length_fails_rather_than_saving_the_wrong_version():
    entries = [entry("ext", "Lumen Park (Extended Mix)", 412)]
    with pytest.raises(FetchFailed) as e:
        pick(entries, {"title": "Lumen Park", "duration_s": 245}, LIMITS, None)
    assert e.value.reason == "unavailable" and "4:05" in e.value.detail and "Extended Mix" in e.value.detail


def test_slack_grows_with_long_tracks():
    entries = [entry("a", "Long one", 3600 + 150)]  # 2.5 minutes off an hour: inside 5 %
    assert pick(entries, {"title": "Long one", "duration_s": 3600}, LIMITS, None)[0].endswith("v=a")


def test_without_a_length_the_first_result_with_the_title_wins():
    entries = [entry("a", "Some other song", 200), entry("b", "Lumen - Lumen Park (Official)", 240)]
    assert pick(entries, {"title": "Lumen Park"}, LIMITS, None)[0].endswith("v=b")
    assert pick(entries, {"title": "Nothing like it"}, LIMITS, None)[0].endswith("v=a")


def test_results_off_the_allowlist_or_too_long_are_skipped():
    entries = [{"id": "x", "title": "Lumen Park", "duration": 245, "url": "https://evil.example/watch?v=x"},
               entry("long", "Lumen Park", 20000), entry("ok", "Lumen Park", 245)]
    assert pick(entries, {"title": "Lumen Park", "duration_s": 245}, LIMITS, None)[0].endswith("v=ok")
    with pytest.raises(FetchFailed):
        pick(entries[:2], {"title": "Lumen Park"}, LIMITS, None)
    with pytest.raises(FetchFailed):  # the site's list for the job narrows it too
        pick(entries, {"title": "Lumen Park"}, LIMITS, ["soundcloud.com"])


def test_other_versions_are_skipped_unless_asked_for():
    entries = [entry("live", "Lumen Park (Live at the Hall)", 246), entry("rmx", "Lumen Park - Kartell Remix", 245),
               entry("ok", "Lumen Park", 250)]
    assert pick(entries, {"title": "Lumen Park", "duration_s": 245}, LIMITS, None)[0].endswith("v=ok")
    assert pick(entries[:1], {"title": "Lumen Park", "words": "live", "duration_s": 245}, LIMITS, None)[0].endswith("v=live")
    assert pick(entries[:1], {"title": "Lumen Park - Live", "duration_s": 245}, LIMITS, None)[0].endswith("v=live")
    with pytest.raises(FetchFailed) as e:
        pick(entries[:2], {"title": "Lumen Park", "duration_s": 245}, LIMITS, None)
    assert e.value.detail.startswith("the search found only other versions of the song (live, remix)")
    # the artist's own name isn't a version: the band Live
    band = [entry("lc", "Live - Lightning Crashes (Official Music Video)", 325, channel="LiveVEVO"),
            entry("lv", "Live - Lightning Crashes (Live at Woodstock)", 326, channel="x")]
    hints = {"title": "Lightning Crashes", "artist": "Live", "duration_s": 325}
    assert pick(band, hints, LIMITS, None)[0].endswith("v=lc")
    assert other_version(band[1], hints) == "live"
    # a word inside another word isn't a version ("Delivery" has "live" in it)
    assert pick([entry("d", "Delivery", 200)], {"title": "Delivery"}, LIMITS, None)[0].endswith("v=d")


def test_an_official_upload_wins_among_results_near_the_length():
    entries = [entry("fan", "Lumen - Lumen Park", 245, channel="Music Fan"),
               entry("lyr", "Lumen - Lumen Park (Lyrics)", 245, channel="Lyric Land"),
               entry("topic", "Lumen Park", 249, channel="Lumen - Topic"),
               entry("far", "Lumen Park", 300, channel="Lumen - Topic")]
    hints = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245}
    assert pick(entries, hints, LIMITS, None)[0].endswith("v=topic")  # official beats 4 s closer
    assert pick(entries[:2], hints, LIMITS, None)[0].endswith("v=fan")  # not a lyric video beats a lyric video
    vevo = [entries[0], entry("v", "Lumen - Lumen Park (Official Video)", 247, channel="LumenVEVO")]
    assert pick(vevo, hints, LIMITS, None)[0].endswith("v=v")
    untimed = [entry("a", "Lumen Park cover", 200, channel="x"), entry("b", "Lumen Park", 200, channel="x"),
               entry("c", "Lumen Park", 200, channel="Lumen - Topic")]
    assert pick(untimed, {"title": "Lumen Park"}, LIMITS, None)[0].endswith("v=c")


def test_the_query_and_hints():
    assert query_for({"title": "Lumen Park", "artist": "Lumen", "words": "radio edit"}) == "Lumen Lumen Park radio edit"
    assert clean_hints({"title": " x ", "words": "live\x00", "note": "never", "duration_s": 3}) == \
        {"title": "x", "words": "live", "duration_s": 3}


@pytest.mark.parametrize(
    "url,want",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42&si=xyz", "youtube:dQw4w9WgXcQ"),
        ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&feature=share", "youtube:dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=abc", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/embed/dQw4w9WgXcQ?rel=0", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/live/dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/v/dQw4w9WgXcQ", "youtube:dQw4w9WgXcQ"),
        ("https://WWW.YouTube.com./watch?v=dQw4w9WgXcQ#t=5", "youtube:dQw4w9WgXcQ"),
        ("https://www.youtube.com/watch?list=PL123", ""),
        ("https://www.youtube.com/watch?v=short", ""),
        ("https://youtu.be/notvalid", ""),
        ("https://archive.org/details/lumen-park", "archive.org:lumen-park"),
        ("https://www.archive.org/details/lumen-park/?start=0", "archive.org:lumen-park"),
        ("https://archive.org/details/lumen-park/01.flac", "archive.org:lumen-park"),
        ("https://SoundCloud.com/lumen/lumen-park/?si=abc#t=10", "https://soundcloud.com/lumen/lumen-park"),
        ("https://lumen.bandcamp.com/track/lumen-park?from=search", "https://lumen.bandcamp.com/track/lumen-park"),
        ("https://www.mixcloud.com/dj/set/", "https://www.mixcloud.com/dj/set"),
        ("http://www.youtube.com/watch?v=dQw4w9WgXcQ", ""),
        ("not-a-url", ""),
    ],
)
def test_upload_key_normalizes_variants(url, want):
    assert upload_key(url) == want


def test_exclude_urls_skips_matching_variants_and_songs_without_lookup(caplog):
    caplog.set_level(logging.INFO)
    vid1, vid2 = "vid00000001", "vid00000002"
    entries = [entry(vid1, "Lumen Park", 245, channel="Lumen - Topic"),
               entry(vid2, "Lumen Park", 246, channel="Lumen")]
    for excluded in (
        f"https://www.youtube.com/watch?v={vid1}&t=10",
        f"https://youtu.be/{vid1}?si=track",
        f"https://music.youtube.com/watch?v={vid1}",
        f"https://www.youtube.com/shorts/{vid1}",
    ):
        hints = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245, "exclude_urls": [excluded]}
        assert pick(entries, hints, LIMITS, None)[0] == f"https://www.youtube.com/watch?v={vid2}"
    assert "skipped, excluded by job hints" in caplog.text

    # Non-YouTube URLs match across query/fragment/trailing slash
    sc1 = {"title": "Lumen Park", "duration": 245, "url": "https://soundcloud.com/lumen/lumen-park?in=set"}
    sc2 = {"title": "Lumen Park", "duration": 246, "url": "https://soundcloud.com/lumen/lumen-park-master"}
    hints = {"title": "Lumen Park", "duration_s": 245, "exclude_urls": ["https://SoundCloud.com/lumen/lumen-park/#t=1"]}
    assert pick([sc1, sc2], hints, LIMITS, None)[0] == sc2["url"]

    # Excluded YouTube Music song is skipped before spending a lookup, and the next song wins
    s1, s2 = "sng00000001", "sng00000002"
    cls = ydl([song(s1, "Lumen Park"), song(s2, "Lumen Park")], [entry(vid1, "Lumen Park", 245)],
              {murl(s1): page(s1), murl(s2): page(s2)})
    hints = {**HINTS, "exclude_urls": [f"https://youtu.be/{s1}", f"https://www.youtube.com/watch?v={vid1}"]}
    assert [c.url for c in find_songs(hints, LIMITS, ydl_class=cls)] == [murl(s2)]
    assert murl(s1) not in cls.seen  # never looked up


def test_all_excluded_raises_clear_error_instead_of_blaming_other_versions():
    vid1 = "vid00000001"
    hints = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245,
             "exclude_urls": [f"https://youtu.be/{vid1}"]}
    entries = [entry(vid1, "Lumen Park", 245), entry("vid00000002", "Lumen Park (Live)", 245)]
    with pytest.raises(FetchFailed) as e:
        pick(entries, hints, LIMITS, None)
    assert e.value.reason == "unavailable"
    assert e.value.detail == "the search found only already-excluded sources; try adding words or a link"

    # Also when only YouTube Music songs matched and were all excluded (no video results)
    cls = ydl([song(vid1, "Lumen Park")], [], {murl(vid1): page(vid1)})
    with pytest.raises(FetchFailed) as e:
        find_song(hints, LIMITS, ydl_class=cls)
    assert e.value.reason == "unavailable"
    assert e.value.detail == "the search found only already-excluded sources; try adding words or a link"
    assert excluded_keys({"exclude_urls": [f"https://youtu.be/{vid1}"]}) == {f"youtube:{vid1}"}


def test_find_song_searches_youtube_only():
    seen = {}

    class YDL:
        def __init__(self, params):
            seen["params"] = params

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            seen.setdefault("urls", []).append(url)
            seen["download"] = download
            return {"entries": [entry("radio", "Lumen Park", 246)]}

    link = find_song({"title": "Lumen Park", "artist": "Lumen", "duration_s": 245}, LIMITS, ydl_class=YDL)
    assert link == "https://www.youtube.com/watch?v=radio"
    assert "ytsearch8:Lumen Lumen Park" in seen["urls"] and seen["download"] is False
    assert seen["params"]["allowed_extractors"] == [r"youtube(:.+)?"]
    with pytest.raises(FetchFailed):
        find_song({"artist": "Lumen"}, LIMITS, ydl_class=YDL)  # no title, no search


# ---- YouTube Music songs before videos ----

def song(vid, title):
    """What yt-dlp's flat YouTube Music result really holds: an id, a title and a link, no length or channel."""
    return {"id": vid, "title": title, "url": f"https://music.youtube.com/watch?v={vid}", "ie_key": "Youtube", "_type": "url"}


def page(vid, title="Lumen Park", duration=246, channel="Lumen", **kw):
    """What looking a song's own page up tells."""
    return {"id": vid, "title": title, "duration": duration, "channel": channel, "uploader": channel, **kw}


def moonpage(vid, **kw):
    return page(vid, title="Moonrise", **kw)


def murl(vid):
    return f"https://www.youtube.com/watch?v={vid}"


HINTS = {"title": "Lumen Park", "artist": "Lumen", "duration_s": 245}
MOON = {"title": "Moonrise", "artist": "Lumen", "duration_s": 245}  # the artist is not in the title


class Ydl:
    """A fake YoutubeDL that answers the song search, the video search and a song's own page from canned results."""

    songs: object = []
    videos: object = []
    pages: dict = {}
    seen: list = []

    def __init__(self, params):
        self.params = params

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        self.seen.append(url)
        assert download is False
        if "/watch?" in url:
            answer = self.pages.get(url, RuntimeError("no such page"))
            if isinstance(answer, Exception):
                raise answer
            return answer
        answer = self.songs if url.startswith("https://music.youtube.com/search") else self.videos
        if isinstance(answer, Exception):
            raise answer
        return {"entries": list(answer)}


def ydl(songs=(), videos=(), pages=None):
    return type("Ydl2", (Ydl,), {"songs": songs, "videos": videos, "pages": pages or {}, "seen": []})


def test_a_song_is_taken_over_an_equal_video_after_one_lookup():
    cls = ydl([song("s1", "Lumen Park")], [entry("v1", "Lumen - Lumen Park (Official Video)", 246)],
              {murl("s1"): page("s1")})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == murl("s1")
    assert cls.seen == ["https://music.youtube.com/search?q=Lumen+Lumen+Park#songs", "ytsearch8:Lumen Lumen Park",
                        murl("s1")]


def test_a_video_is_taken_only_when_it_scores_clearly_higher():
    video = entry("v1", "Lumen Park", 246)
    assert score(video, HINTS) - score(page("s1", "Park"), HINTS) >= VIDEO_LEAD
    close = page("s2", "Lumen Park Pt")  # one extra word costs 2 points: not enough for a video to win
    assert 0 < score(video, HINTS) - score(close, HINTS) < VIDEO_LEAD
    cls = ydl([song("s2", "Lumen Park Pt")], [video], {murl("s2"): close})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == murl("s2")
    worse = {**page("s3", "Lumen Park (Official Video) [HD] (Audio)"), "duration": 257}  # extras and 12 s off
    assert score(video, HINTS) - score(worse, HINTS) >= VIDEO_LEAD
    cls = ydl([song("s3", "Lumen Park (Official Video) [HD] (Audio)")], [video], {murl("s3"): worse})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"


def test_score_leaves_out_only_what_the_job_does_not_ask_for():
    flat_less = {"title": "Lumen Park"}
    assert score({"title": "Lumen Park"}, flat_less) == 100
    other = {"title": "Lumen Park", "artist": "Zed", "duration_s": 245}
    assert score(entry("v1", "Lumen Park", 245, channel="Somebody"), other) == 70  # title 50, artist 0, length 20
    assert score(entry("v1", "Lumen Park", 257), HINTS) == pytest.approx(90.2, abs=0.1)  # 12 s off of a 12.25 s slack
    assert score(entry("v1", "Lumen Park (Lyric Video)", 245), flat_less) == 100 * (50 - 4 - 5) / 50
    topic = page("s1", duration=245, channel="Lumen - Topic")
    assert score(topic, HINTS) == 100
    assert score(page("s1", title="Moonrise", duration=245, artist="Lumen", channel="Label"), MOON) == 100  # the artist field counts


def test_the_right_title_by_another_artist_is_not_used():
    cls = ydl([song("s1", "Moonrise")], [entry("v1", "Lumen - Moonrise", 246)],
              {murl("s1"): moonpage("s1", channel="Other Band")})
    assert find_song(MOON, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"


def test_the_right_title_of_the_wrong_length_is_not_used():
    cls = ydl([song("s1", "Lumen Park")], [entry("v1", "Lumen - Lumen Park", 246)], {murl("s1"): page("s1", duration=412)})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"
    cls = ydl([song("s1", "Lumen Park")], [], {murl("s1"): page("s1", duration=412)})
    with pytest.raises(FetchFailed):  # no usable video either: the failure is today's
        find_song(HINTS, LIMITS, ydl_class=cls)


def test_a_song_whose_length_stays_unknown_is_not_used_when_a_length_is_asked_for():
    unknown = {**page("s1"), "duration": None}
    cls = ydl([song("s1", "Lumen Park")], [entry("v1", "Lumen - Lumen Park", 246)], {murl("s1"): unknown})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"
    cls = ydl([song("s1", "Lumen Park")], [entry("v1", "Lumen - Lumen Park", 246)], {murl("s1"): unknown})
    assert find_song({"title": "Lumen Park"}, LIMITS, ydl_class=cls) == murl("s1")  # none asked for, none needed


def test_the_first_song_wrong_and_the_second_right():
    cls = ydl([song("s1", "Moonrise"), song("s2", "Moonrise"), song("s3", "Moonrise")], [],
              {murl("s1"): moonpage("s1", channel="Other Band"), murl("s2"): moonpage("s2"), murl("s3"): moonpage("s3")})
    assert find_song(MOON, LIMITS, ydl_class=cls) == murl("s2")
    assert [u for u in cls.seen if "/watch?" in u] == [murl("s1"), murl("s2")]


def test_at_most_two_lookups_per_job():
    bad = moonpage("x", channel="Other Band")
    cls = ydl([song(v, "Moonrise") for v in "abc"], [entry("v1", "Lumen - Moonrise", 246)],
              {murl(v): bad for v in "abc"})
    assert find_song(MOON, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"
    assert len([u for u in cls.seen if "/watch?" in u]) == 2


def test_a_song_without_the_titles_words_is_not_looked_up():
    cls = ydl([song("s1", "Something Else"), song("s2", "Lumen Park")], [], {murl("s2"): page("s2")})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == murl("s2")
    assert murl("s1") not in cls.seen


@pytest.mark.parametrize("artist,channel,extra", [
    ("Lumen", "Lumen - Topic", {}), ("Lumen & Zed", "Zed - Topic", {}), ("Zed feat. Lumen", "Some Label", {"artist": "Lumen"}),
    ("Lumen", "Some Label", {"artists": ["Lumen"]}), ("LUMEN", "lumen official", {})])
def test_the_artist_may_be_named_in_any_of_the_fields(artist, channel, extra):
    hints = {**HINTS, "artist": artist}
    cls = ydl([song("s1", "Lumen Park")], [], {murl("s1"): page("s1", channel=channel, **extra)})
    assert find_song(hints, LIMITS, ydl_class=cls) == murl("s1")


def test_no_artist_or_length_asked_for_means_none_is_needed():
    cls = ydl([song("s1", "Lumen Park")], [], {murl("s1"): page("s1", channel="Anyone", duration=None)})
    assert find_song({"title": "Lumen Park"}, LIMITS, ydl_class=cls) == murl("s1")


def test_a_failed_lookup_uses_the_video_pick():
    videos = [entry("v1", "Lumen - Lumen Park", 246)]
    for pages in ({}, {murl("s1"): ValueError("boom")}, {murl("s1"): {"entries": [page("x")]}}):
        cls = ydl([song("s1", "Lumen Park"), song("s2", "Lumen Park")], videos, pages)
        assert find_song(HINTS, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"
        assert len([u for u in cls.seen if "/watch?" in u]) == 1  # no second try after a failure
    cls = ydl([song("s1", "Lumen Park")], [entry("ext", "Lumen Park (Extended Mix)", 412)])
    with pytest.raises(FetchFailed) as e:  # the same failure as the video search alone gave
        find_song(HINTS, LIMITS, ydl_class=cls)
    assert e.value.reason == "unavailable" and "Extended Mix" in e.value.detail


def test_songs_go_through_the_same_rules_as_videos():
    songs = [song("a", "Lumen Park (Karaoke Version)"), song("b", "Lumen Park (Live)"),
             {"id": "c", "title": "Lumen Park", "url": "https://evil.example/watch?v=c"}]
    videos = [entry("v1", "Lumen Park", 246)]
    assert find_song(HINTS, LIMITS, ydl_class=ydl(songs, videos)) == "https://www.youtube.com/watch?v=v1"
    # the looked-up page goes through the rules too: live, or too long
    for bad in (page("d", live_status="is_live"), page("d", duration=20000), page("d", title="Lumen Park (Remix)")):
        cls = ydl([song("d", "Lumen Park")], videos, {murl("d"): bad})
        assert find_song({**HINTS, "duration_s": None}, LIMITS, ydl_class=cls) == "https://www.youtube.com/watch?v=v1"
    # the site's own list for the job holds for the songs too, by the link that would be fetched: never looked up
    cls = ydl([song("e", "Lumen Park")], videos, {murl("e"): page("e")})
    with pytest.raises(FetchFailed):
        find_song(HINTS, LIMITS, server_hosts=["music.youtube.com", "soundcloud.com"], ydl_class=cls)
    assert murl("e") not in cls.seen
    assert find_song(HINTS, LIMITS, server_hosts=["www.youtube.com"], ydl_class=cls) == murl("e")


def test_the_skips_and_the_scores_are_logged(caplog):
    caplog.set_level(logging.INFO)
    cls = ydl([song("a", "Lumen Park (Karaoke Version)"), song("b", "Moonrise"), song("c", "Moonrise")],
              [entry("v1", "Moonrise", 246)], {murl("b"): moonpage("b", channel="Other"), murl("c"): moonpage("c")})
    find_song(MOON, LIMITS, ydl_class=cls)
    text = caplog.text
    assert "Song result 1: Lumen Park (Karaoke Version)" in text and "skipped, another version (karaoke)" in text
    assert "Song details 1: Moonrise (4:06) by Other" in text and "skipped, it doesn't name the artist" in text
    assert "Result 1: Moonrise (4:06)" in text
    assert f"Picked the song {murl('c')}" in text and "scoring 99 against the video's" in text


@pytest.mark.parametrize("failure", [FetchFailed("error", "x"), RuntimeError("extractor broke"), ValueError("no")])
def test_youtube_music_failing_falls_back_to_the_video_search(failure):
    link = find_song(HINTS, LIMITS, ydl_class=ydl(failure, [entry("v1", "Lumen Park", 246)]))
    assert link == "https://www.youtube.com/watch?v=v1"


def test_youtube_music_with_nothing_leaves_the_video_search_as_it_was():
    assert find_song(HINTS, LIMITS, ydl_class=ydl([], [entry("v1", "Lumen Park", 246)])) \
        == "https://www.youtube.com/watch?v=v1"
    with pytest.raises(FetchFailed) as e:
        find_song(HINTS, LIMITS, ydl_class=ydl([], [entry("ext", "Lumen Park (Extended Mix)", 412)]))
    assert e.value.reason == "unavailable" and "Extended Mix" in e.value.detail


def test_a_failing_video_search_still_lets_a_checked_song_through_but_not_alone():
    from yt_dlp.utils import DownloadError

    cls = ydl([song("s1", "Lumen Park")], DownloadError("boom"), {murl("s1"): page("s1")})
    assert find_song(HINTS, LIMITS, ydl_class=cls) == murl("s1")
    with pytest.raises(FetchFailed) as e:
        find_song(HINTS, LIMITS, ydl_class=ydl([], DownloadError("ERROR: Video unavailable")))
    assert e.value.reason == "unavailable"
    bad = ydl([song("s1", "Lumen Park")], DownloadError("ERROR: Video unavailable"), {murl("s1"): page("s1", duration=999)})
    with pytest.raises(FetchFailed) as e:  # the video search's own error, not "nothing found"
        find_song(HINTS, LIMITS, ydl_class=bad)
    assert "unavailable" in e.value.detail.lower()


def test_the_real_extractor_for_the_song_search_is_allowed_and_matches():
    """No network: the extractor yt-dlp picks for the YouTube Music search link is one of YouTube's."""
    import re

    import yt_dlp

    from tastr_sorceress.search import MUSIC_SEARCH, SEARCH_EXTRACTORS

    url = MUSIC_SEARCH.format("a+b")
    with yt_dlp.YoutubeDL({"allowed_extractors": list(SEARCH_EXTRACTORS), "quiet": True}) as y:
        names = [ie.IE_NAME for ie in y._ies.values() if ie.suitable(url)]
        assert names == ["youtube:music:search_url"] and re.fullmatch(SEARCH_EXTRACTORS[0], names[0])
        assert [ie.IE_NAME for ie in y._ies.values() if ie.suitable(murl("abc12345678"))] == ["youtube"]


# ---- search jobs in the worker ----

def test_a_search_job_fetches_what_the_search_picked(site, settings, paired, make_worker, fake_ydl):
    fake_ydl.payload = b"x" * 1000
    asked = []

    def searcher(hints, limits, **kw):
        asked.append(hints)
        return "https://www.youtube.com/watch?v=abc"

    site.add_job(url=None, search=True, hints={"title": "Lumen Park", "artist": "Lumen", "words": "radio edit"})
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl), searcher=searcher).step()
    assert asked == [{"title": "Lumen Park", "artist": "Lumen", "words": "radio edit"}]
    assert site.done["job1"]["info"]["webpage_url"] == "https://www.youtube.com/watch?v=abc"


def test_a_search_that_finds_nothing_fails_the_job(site, settings, paired, make_worker, fake_ydl):
    def searcher(hints, limits, **kw):
        raise FetchFailed("unavailable", "no result is close to the track's length")

    site.add_job(url=None, search=True, hints={"title": "Lumen Park"})
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl), searcher=searcher).step()
    assert site.failed["job1"]["reason"] == "unavailable" and fake_ydl.instances == []


def test_a_searchs_pick_still_passes_the_allowlist(site, settings, paired, make_worker, fake_ydl):
    site.add_job(url=None, search=True, hints={"title": "Lumen Park"})
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl),
                searcher=lambda hints, limits, **kw: "https://evil.example/x").step()
    assert site.failed["job1"]["reason"] == "not_allowed" and fake_ydl.instances == []


def test_a_job_without_a_link_and_not_a_search_is_refused(site, settings, paired, make_worker, fake_ydl):
    site.add_job(url=None)
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl)).step()
    assert site.failed["job1"]["reason"] == "not_allowed"


# ---- the job's log on the site ----

@pytest.fixture
def at_info():
    """The level the helper runs at (cli.py). A test run's root logger starts at WARNING, so without this a test
    that expects info lines passes only after another test happened to start the helper's own logging."""
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.INFO)
    yield
    root.setLevel(old)


def test_each_step_is_sent_to_the_site(site, settings, paired, make_worker, fake_ydl, at_info):
    fake_ydl.payload = b"x" * (3 << 20)
    site.add_job()
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl)).step()
    texts = [line["text"] for line in site.logs["job1"]]
    assert texts[0].startswith("Job job1 (track) taken")
    assert any(t.startswith("Found [youtube] A song by Band, 3:20 long") for t in texts)
    assert any(t.startswith("Downloaded 100%") for t in texts)
    assert any(t.startswith("Uploaded part 1/1") for t in texts)
    assert all(line["level"] != "debug" for line in site.logs["job1"])  # info unless the helper is verbose
    assert all("sor_good" not in t for t in texts)
    assert site.done["job1"]


def test_verbose_sends_debug_lines_too(site, settings, paired, make_worker, fake_ydl):
    fake_ydl.payload = b"x" * 1000
    site.add_job()
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.DEBUG)
    try:
        make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl)).step()
    finally:
        root.setLevel(old)
    assert any(line["level"] == "debug" and line["text"].startswith("Job job1: sha256") for line in site.logs["job1"])


def test_a_site_without_the_log_route_still_gets_the_job(site, settings, paired, make_worker, fake_ydl, at_info):
    fake_ydl.payload = b"x" * 1000
    site.override["POST /jobs/job1/log"] = (404, {"error": "not_found"})
    site.add_job()
    make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl)).step()
    assert site.done["job1"]
    assert len([p for p in site.paths("POST") if p.endswith("/log")]) == 1  # gave up after the first 404


class SlowClient:
    """Stands in for the site client: each call takes `delay` seconds and answers `answers` in turn (then 200)."""

    def __init__(self, delay=0.0, answers=()):
        import threading

        self.delay, self.answers, self.calls = delay, list(answers), []
        self.lock = threading.Lock()

    def call(self, method, path, body=None, **kw):
        import time

        from tastr_sorceress.api import Response

        with self.lock:
            self.calls.append(body)
        time.sleep(self.delay)
        status, wait = self.answers.pop(0) if self.answers else (200, None)
        return Response(status, {}, wait)


def test_a_slow_site_never_holds_up_the_job():
    import time

    from tastr_sorceress.joblog import SiteLog

    client = SlowClient(delay=2.0)
    log = logging.getLogger("tastr_sorceress.fetch")
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.INFO)
    try:
        started = time.monotonic()
        with SiteLog(client, "job1", send_every_s=0.01, finish_s=0.2):
            for i in range(120):  # more than two batches: the job thread never waits for a send
                log.info("line %d", i)
            in_job = time.monotonic() - started
        total = time.monotonic() - started
    finally:
        root.setLevel(old)
    assert in_job < 0.5 and total < 1.0


def test_the_log_backs_off_when_the_site_asks():
    import time

    from tastr_sorceress.joblog import SiteLog

    client = SlowClient(answers=[(429, 120.0)])
    log = logging.getLogger("tastr_sorceress.fetch")
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.INFO)
    try:
        with SiteLog(client, "job1", send_every_s=0.01, finish_s=0.5) as site_log:
            log.info("first")
            deadline = time.monotonic() + 2
            while not client.calls and time.monotonic() < deadline:
                time.sleep(0.01)
            for i in range(60):
                log.info("more %d", i)
            time.sleep(0.2)
    finally:
        root.setLevel(old)
    assert len(client.calls) == 1  # nothing more sent during the pause the site asked for
    assert site_log.dropped == 61 and site_log.sent == 0


# ---- request sizes (docs/api.md, Basics) ----

JSON_MAX = 64 * 1024  # the most a JSON body may be,
LOG_MAX = 512 * 1024  # and on a job's log


def test_every_call_states_its_size_and_json_bodies_stay_small(site, settings, make_worker, fake_ydl, at_info):
    """Every kind of call the helper makes with a body: pairing, the heartbeat, parts, the log, done and failed."""
    fake_ydl.payload = b"x" * (11 << 20)  # three parts
    site.add_job()
    site.add_job("job2", url="https://example.com/not-on-the-allowlist")
    worker = make_worker(fetcher=functools.partial(fetch, ydl_class=fake_ydl))
    worker.step()  # no key yet, so it pairs first
    worker.step()
    assert site.done["job1"] and site.failed["job2"]["reason"] == "not_allowed"
    assert site.logs["job1"] and site.logs["job2"]  # both jobs sent their lines
    sent = [r for r in site.requests if r["method"] != "GET"]
    kinds = {r["path"].rsplit("/", 1)[-1] for r in sent}
    assert kinds >= {"start", "poll", "heartbeat", "1", "2", "3", "log", "done", "failed"}
    for r in sent:
        headers = {name.lower(): value for name, value in r["headers"].items()}
        assert headers.get("content-length") == str(len(r["raw"])), r["path"]
        assert "transfer-encoding" not in headers, r["path"]
        if "/parts/" not in r["path"]:
            assert len(r["raw"]) <= (LOG_MAX if r["path"].endswith("/log") else JSON_MAX), r["path"]


@pytest.mark.parametrize("ch", ["\U0001f3b5", "x"])
def test_the_fullest_done_call_fits_what_the_site_takes(site, settings, paired, make_worker, ch, caplog):
    """Every text in `info` and every warning as long as it gets, in the characters that take the most room in JSON (12
    bytes each) and in plain ones."""
    from tastr_sorceress.fetch import INFO_FIELDS, NAME_FIELDS
    from tastr_sorceress.pipeline import Pipeline
    from tastr_sorceress.plugins import Fetched, JobWarning

    class Full:
        def fetch(self, job, workdir, log):
            path = f"{workdir}/audio.mp3"
            with open(path, "wb") as f:
                f.write(b"x")
            info = {**{name: ch * 2000 for name in INFO_FIELDS + NAME_FIELDS}, "duration": 200, "webpage_url": link}
            return Fetched(path, "mp3", info, warnings=[JobWarning("c" * 40, f"{n:02d}" + ch * 400) for n in range(12)])

    class Tag:
        def run(self, fetched, job, log):
            return Fetched(fetched.path, "mp3", {**fetched.info, **{name: "-" + ch * 2000 for name in ("title", "artist", "album")}})

    link = "https://www.youtube.com/watch?v=" + "a" * 968  # 1000 characters
    site.add_job()
    name = "s" * 64
    make_worker(pipeline=Pipeline(sources=[(name, Full())], steps=[(name, Tag())])).step()
    done = site.done["job1"]
    size = next(len(r["raw"]) for r in site.requests if r["path"].endswith("/done"))
    print("done body:", size, "bytes")
    assert size <= JSON_MAX
    assert len(done["warnings"]) == 10
    assert all(len(w["detail"]) == 300 and len(w["code"]) == 40 and w["from"] == "s" * 40 for w in done["warnings"])
    assert done["info"]["webpage_url"] == link
    if ch == "x":  # nothing had to give
        assert len(done["info"]["title"]) == 1000 and "larger than the site takes" not in caplog.text
        assert [len(done["info"]["tags"][k]) for k in ("title", "artist", "album", "from")] == [500, 300, 500, 40]
        assert len(done["info"]["track"]) == len(done["info"]["album"]) == 500
    else:
        assert 0 < len(done["info"]["title"]) < 1000 and "larger than the site takes" in caplog.text


def test_the_fullest_log_call_fits_what_the_site_takes(site, paired, at_info):
    """As many lines as one call carries, each as long as a line gets and written the longest way JSON has (12 bytes
    for a character outside the basic plane)."""
    from tastr_sorceress.api import Client
    from tastr_sorceress.joblog import PER_CALL, TEXT, SiteLog

    log = logging.getLogger("tastr_sorceress.fetch")
    # With a long send_every_s the first call goes when PER_CALL lines wait: a call as full as one gets.
    with SiteLog(Client(site.url, key="sor_good", timeout=10), "job1", send_every_s=60, finish_s=5):
        for _ in range(PER_CALL * 2):
            log.info("%s", "\U0001f3b5" * (TEXT * 4), extra={"step": "s" * 40})
    calls = [r for r in site.requests if r["path"].endswith("/jobs/job1/log")]
    assert sum(len(r["json"]["lines"]) for r in calls) == PER_CALL * 2
    fullest = max(calls, key=lambda r: len(r["raw"]))
    assert len(fullest["json"]["lines"]) == PER_CALL
    assert all(len(line["text"]) == TEXT for line in fullest["json"]["lines"])
    assert PER_CALL * TEXT * 12 < len(fullest["raw"]) <= LOG_MAX
