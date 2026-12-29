"""Finding a song on YouTube by its title and artist, for a job that has no link (docs/api.md, "search" jobs).

The search asks two lists, with only YouTube's extractors loaded: first YouTube Music's song results (yt-dlp's
`youtube:music:search_url` extractor on music.youtube.com/search?q=...#songs), which are mostly the label's own uploads,
then the plain YouTube video search (`ytsearch`). If YouTube Music fails or has nothing, the video search alone
decides, as it always did. It logs each result, and picks the best:

- its link passes the allowlist (both this helper's and the site's), and it isn't live or longer than the limit;
- it isn't another version of the song: a title with a word such as live, remix, cover, karaoke, instrumental,
  acoustic, sped up, slowed or nightcore is skipped, unless the song's own title or the person's words have it
  ("Song - Live" may pick a live upload);
- with the track's length known (`duration_s`), a result within LENGTH_SLACK_S or LENGTH_SLACK of it, whichever is
  larger; none that close fails the job, so the wrong version is never saved. Of those, an official upload (a
  YouTube "Topic" channel, VEVO, or the artist's own channel) wins, then one naming the artist, then a result that
  isn't a lyric video, then the closest length;
- without a length, the first result whose title has the song's title in it (an official upload first), else the
  first result.

Both lists go through the rules above. A flat song result has only a title and a link (no length, channel or
artist), so the best songs by title are looked up once each (`extract_info` on the song's own link, at most LOOKUPS per
job, only for a song whose title has the wanted title's words in it): the length, channel, uploader, artist, title and
live status found are merged in, and the song goes through the same rules again, with the logged reason when it is
dropped. Nothing unknown counts for a song: with a length to match it must have one, near the track's; with an artist
to match, its title, channel, uploader or artist field must name one. If a lookup fails, the video pick is used. A song
that passed is then scored with the video the video rules pick, out of 100: title 50, artist 30, length 20 (how close
to the track's), and 5 less for a lyric video. A video is taken over the song only when it scores VIDEO_LEAD points
more. (Version words are not a penalty but a skip, as above.)

When the pick turns out to be no good (it can't be fetched, or a step says it is the wrong song), the same rules pick
again from what is left: the next video in the same order, or the second song if a lookup is left for it. LOOKUPS holds
for the whole job, and an upload already given isn't given again under its other link.

The site checks what was picked again when the audio arrives, so a find that may be another song waits for the
person there.

The pipeline checks each link against the allowlist like any other before it is fetched.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import parse_qs, quote_plus, urlsplit

from .fetch import _YdlLogger, clean_detail, map_error, public_addresses_only, url_allowed
from .plugins import Candidate, FetchFailed, Job

log = logging.getLogger(__name__)

RESULTS = 8
LENGTH_SLACK_S = 10.0
LENGTH_SLACK = 0.05
SEARCH_EXTRACTORS = [r"youtube(:.+)?"]  # the search ("youtube:search") and nothing else
_WORD = re.compile(r"[\w']+")
# Words in a result's title that mark another version than the song's (checked as whole words or phrases)
OTHER_VERSIONS = ("live", "remix", "cover", "karaoke", "instrumental", "acoustic", "sped up", "slowed", "nightcore",
                  "8d", "reverb", "mashup", "bootleg", "demo", "reaction", "tutorial", "full album")
LOOKUPS = 2  # song pages looked up per job
VIDEO_LEAD = 12  # a video must score this many points (of 100) more than the best song to be taken over it
LYRIC_PENALTY = 5
MUSIC_SEARCH = "https://music.youtube.com/search?q={}#songs"
LYRIC_VIDEO = ("lyric", "lyrics", "lyric video")


def query_for(hints: dict[str, Any]) -> str:
    """artist, title and the person's extra words, in that order."""
    return " ".join(str(hints[k]).strip() for k in ("artist", "title", "words") if hints.get(k))[:300]


def clock(seconds: float | None) -> str:
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
        return "?:??"
    s = int(round(seconds))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


_MUSIC_WATCH = re.compile(r"https://music\.youtube\.com/watch\?v=([A-Za-z0-9_-]+)(?:&.*)?")
_YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_ARCHIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def upload_key(url: str) -> str:
    """Canonical identity for an upload link, so variant URLs for the same upload match.
    Returns '' when `url` isn't a valid https link or lacks a canonical upload identity."""
    if not isinstance(url, str):
        return ""
    text = url.strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() != "https" or not parts.hostname:
        return ""
    host = parts.hostname.lower().rstrip(".")
    segments = [s for s in parts.path.split("/") if s]
    if host == "youtu.be" or host.endswith(".youtu.be"):
        if segments and _YT_ID.fullmatch(segments[0]):
            return f"youtube:{segments[0]}"
        return ""
    if host == "youtube.com" or host.endswith(".youtube.com"):
        v = parse_qs(parts.query).get("v", [None])[0]
        if isinstance(v, str) and _YT_ID.fullmatch(v):
            return f"youtube:{v}"
        if len(segments) >= 2 and segments[0] in ("shorts", "embed", "live", "v") and _YT_ID.fullmatch(segments[1]):
            return f"youtube:{segments[1]}"
        if segments and segments[0] == "watch":
            return ""
        return f"https://{host}{parts.path.rstrip('/')}"
    if host in ("archive.org", "www.archive.org"):
        if len(segments) >= 2 and segments[0] == "details" and _ARCHIVE_ID.fullmatch(segments[1]):
            return f"archive.org:{segments[1]}"
    return f"https://{host}{parts.path.rstrip('/')}"


def excluded_keys(hints: dict[str, Any]) -> set[str]:
    """Canonical upload keys for the links in `hints["exclude_urls"]`."""
    raw = hints.get("exclude_urls")
    if not isinstance(raw, (list, tuple)):
        return set()
    return {key for url in raw if isinstance(url, str) and (key := upload_key(url))}


def _link(entry: dict[str, Any]) -> str | None:
    """A result's link. A YouTube Music song becomes the same video's www.youtube.com link, which is what yt-dlp
    reports as `webpage_url` once it is fetched: `done` must name the link that was picked (docs/api.md)."""
    url = entry.get("webpage_url") or entry.get("url")
    if isinstance(url, str) and url.startswith("https://"):
        music = _MUSIC_WATCH.fullmatch(url)
        return f"https://www.youtube.com/watch?v={music[1]}" if music else url
    vid = entry.get("id")
    if isinstance(vid, str) and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
        return f"https://www.youtube.com/watch?v={vid}"
    return None


def _words(text: object) -> set[str]:
    return {w.casefold() for w in _WORD.findall(str(text or ""))}


def _skip_reason(entry: dict[str, Any], link: str | None, hints: dict[str, Any], limits: dict[str, int],
                 server_hosts: Iterable[str] | None, excluded: set[str]) -> str | None:
    if link is None or not url_allowed(link, server_hosts):
        return "not on the allowlist"
    if entry.get("live_status") in ("is_live", "is_upcoming") or entry.get("is_live"):
        return "live"
    length = entry.get("duration")
    if isinstance(length, (int, float)) and length > limits["max_seconds"]:
        return "longer than the limit"
    if version := other_version(entry, hints):
        return f"another version ({version})"
    if excluded and upload_key(link) in excluded:
        return "excluded by job hints"
    return None


def _screen(entries: list[Any], hints: dict[str, Any], limits: dict[str, int], server_hosts: Iterable[str] | None,
            label: str = "Result") -> list[tuple[str, dict[str, Any]]]:
    """Log every result and return those that pass the allowlist, aren't live, too long, another version or excluded."""
    excluded = excluded_keys(hints)
    usable: list[tuple[str, dict[str, Any]]] = []
    for n, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            continue
        link, title, length = _link(entry), entry.get("title"), entry.get("duration")
        why = _skip_reason(entry, link, hints, limits, server_hosts, excluded)
        log.info("%s %d: %s (%s) by %s, %s%s", label, n, title or "?", clock(length),
                 entry.get("channel") or entry.get("uploader") or "?", link or "no link", f": skipped, {why}" if why else "")
        if why is None and link is not None:
            usable.append((link, entry))
    return usable


def _video_order(entries: Iterable[dict[str, Any]], hints: dict[str, Any], limits: dict[str, int],
                 server_hosts: Iterable[str] | None) -> list[tuple[str, dict[str, Any], str]]:
    """The results that may be fetched, best first: the link, its entry and why it was picked. Never empty: raises
    FetchFailed("unavailable") when nothing fits."""
    target = hints.get("duration_s")
    entries = list(entries)
    usable = _screen(entries, hints, limits, server_hosts)
    if not usable:
        excluded = excluded_keys(hints)
        if excluded and any(
            _skip_reason(e, _link(e), hints, limits, server_hosts, excluded) == "excluded by job hints"
            for e in entries if isinstance(e, dict)
        ):
            raise FetchFailed("unavailable", "the search found only already-excluded sources; try adding words or a link")
        versions = sorted({v for v in (other_version(e, hints) for e in entries if isinstance(e, dict)) if v})
        raise FetchFailed("unavailable", "the search found only other versions of the song (" + ", ".join(versions)
                          + "); add words such as \"live\", or a link" if versions
                          else "the search found nothing to fetch")
    if isinstance(target, (int, float)) and target > 0:
        timed = [(abs(e["duration"] - target), link, e) for link, e in usable
                 if isinstance(e.get("duration"), (int, float))]
        slack = _slack(target)
        if not timed or min(timed, key=lambda t: t[0])[0] > slack:
            nearest = min(timed, key=lambda t: t[0]) if timed else None
            raise FetchFailed("unavailable", f"no result is close to the track's length of {clock(target)}"
                              + (f" (nearest: {nearest[2].get('title')!r}, {clock(nearest[2]['duration'])})"
                                 if nearest else "") + "; add words such as \"extended mix\", or a link")
        close = [(gap, link, e) for gap, link, e in timed if gap <= slack]
        close.sort(key=lambda t: (tuple(not r for r in _rank(t[2], hints)), t[0]))
        return [(link, e, f"{clock(e.get('duration'))}, " + _why(e, hints, f"near the track's {clock(target)}"))
                for _, link, e in close]
    wanted = _words(hints.get("title"))
    titled = [(link, e) for link, e in usable if wanted and wanted <= _words(e.get("title"))]
    if titled:  # then a result without the title in it is never used
        titled.sort(key=lambda t: _rank(t[1], hints), reverse=True)  # stable: the search's own order among equals
        return [(link, e, _why(e, hints, "the title in it")) for link, e in titled]
    return [(link, e, f"the {'first' if n == 0 else 'next'} result (no length to compare)")
            for n, (link, e) in enumerate(usable)]


def _announce(video: tuple[str, dict[str, Any], str]) -> None:
    link, entry, why = video
    log.info("Picked %s: %s, %s", link, entry.get("title"), why)


def pick(entries: Iterable[dict[str, Any]], hints: dict[str, Any], limits: dict[str, int],
         server_hosts: Iterable[str] | None) -> tuple[str, dict[str, Any]]:
    """The best video result's link and its entry. Raises FetchFailed("unavailable") when nothing fits."""
    best = _video_order(entries, hints, limits, server_hosts)[0]
    _announce(best)
    return best[0], best[1]


def _fold(text: object) -> str:
    return " ".join(w.casefold() for w in re.findall(r"[^\W_]+", str(text or "")))


def _has(folded: str, phrase: str) -> bool:
    return f" {phrase} " in f" {folded} "


def other_version(entry: dict[str, Any], hints: dict[str, Any]) -> str | None:
    """The word in a result's title that marks another version than the one asked for, if any."""
    title, asked = _without_artist(entry.get("title"), hints), _fold(f"{hints.get('title') or ''} {hints.get('words') or ''}")
    return next((w for w in OTHER_VERSIONS if _has(title, w) and not _has(asked, w)), None)


def _without_artist(text: object, hints: dict[str, Any]) -> str:
    """A title folded, with the artist's own name taken out (once): the band Live's "Live - Lightning Crashes" isn't live."""
    out = f" {_fold(text)} "
    for name in re.split(r",|&|;|\band\b|\bx\b|\bfeat\.?|\bft\.?", str(hints.get("artist") or ""), flags=re.I):
        folded = _fold(name)
        if folded:
            out = out.replace(f" {folded} ", " ", 1)  # once: the name, not a "(Live at …)" after it
    return " ".join(out.split())


def _artists(hints: dict[str, Any]) -> list[str]:
    parts = re.split(r",|&|;|\band\b|\bx\b|\bfeat\.?|\bft\.?", str(hints.get("artist") or ""), flags=re.I)
    return [n for n in (_fold(p).replace(" ", "") for p in parts) if len(n) >= 2]


def _credited(entry: dict[str, Any]) -> str:
    """Everything a result says about who made it: title, channel, uploader and artist fields."""
    artists = entry.get("artists")
    parts = [entry.get("title"), entry.get("channel"), entry.get("uploader"), entry.get("artist"),
             *(artists if isinstance(artists, list) else [])]
    return " ".join(str(p) for p in parts if p)


def _channel(entry: dict[str, Any]) -> str:
    return str(entry.get("channel") or entry.get("uploader") or "")


def official(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    """A YouTube "Topic" channel (the label's own upload), VEVO, or a channel named for one of the artists."""
    ch = _fold(_channel(entry))
    flat = ch.replace(" ", "")
    return ch.endswith(" topic") or "vevo" in flat or any(flat in (n, n + "official") for n in _artists(hints))


def _names_artist(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    hay = _fold(_credited(entry)).replace(" ", "")
    return any(n in hay for n in _artists(hints))


def _lyric_video(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    title, asked = _without_artist(entry.get("title"), hints), _fold(f"{hints.get('title') or ''} {hints.get('words') or ''}")
    return any(_has(title, w) and not _has(asked, w) for w in LYRIC_VIDEO)


def _rank(entry: dict[str, Any], hints: dict[str, Any]) -> tuple[bool, bool, bool]:
    """Higher is better: official upload, then naming the artist, then not a lyric video."""
    return official(entry, hints), _names_artist(entry, hints), not _lyric_video(entry, hints)


def _why(entry: dict[str, Any], hints: dict[str, Any], base: str) -> str:
    extra = ["an official upload"] if official(entry, hints) else []
    return ", ".join([base, *extra])


def _slack(target: float) -> float:
    return max(LENGTH_SLACK_S, target * LENGTH_SLACK)


def score(entry: dict[str, Any], hints: dict[str, Any]) -> float:
    """How well a result fits, 0 to 100: title 50, artist 30, length 20, less 5 for a lyric video. A part the result
    doesn't tell or the job doesn't ask (no artist, no length) is left out of the points and of the total, so the rest
    is scaled to 100. (A song only gets here after its own lookup, which tells its length and channel.)"""
    wanted = _words(hints.get("title"))
    have = _words(entry.get("title"))
    possible = 50.0
    points = 50.0 * (len(wanted & have) / len(wanted) if wanted else 0.0)
    known = wanted | _words(hints.get("artist")) | _words(hints.get("words"))
    points -= min(10.0, 2.0 * len(have - known))  # "(Official Video) [HD]" and the like
    names = _artists(hints)
    if names and _credited(entry) != str(entry.get("title") or ""):  # something besides the title to go by
        possible += 30
        hay = _fold(_credited(entry)).replace(" ", "")
        points += 30.0 * sum(n in hay for n in names) / len(names)
    target, length = hints.get("duration_s"), entry.get("duration")
    if isinstance(target, (int, float)) and target > 0 and isinstance(length, (int, float)):
        possible += 20
        points += 20.0 * max(0.0, 1 - abs(length - target) / (2 * _slack(target)))  # 20 on the mark, 10 at the slack
    if _lyric_video(entry, hints):
        points -= LYRIC_PENALTY
    return round(100.0 * max(0.0, points) / possible, 1)


DETAIL_FIELDS = ("title", "duration", "channel", "uploader", "artist", "artists", "live_status", "is_live")


def _song_details(link: str, flat: dict[str, Any], lookup) -> dict[str, Any] | None:
    """The flat song result with what its own page tells (length, channel, artist, uploader, title, live status)
    merged in; None when the lookup fails."""
    try:
        info = lookup(link)
    except Exception as e:
        log.info("Song %s: the lookup failed (%s)", link, clean_detail(str(e))[:200])
        return None
    if not isinstance(info, dict) or info.get("_type") in ("playlist", "multi_video") or "entries" in info:
        log.info("Song %s: the lookup gave no single track", link)
        return None
    merged = {**flat, **{k: info[k] for k in DETAIL_FIELDS if info.get(k) is not None}}
    merged["url"], merged["webpage_url"] = link, link  # the link the search gave, already through the allowlist
    return merged


def _song_problem(entry: dict[str, Any], hints: dict[str, Any]) -> str | None:
    """Why a looked-up song can't be used. Nothing unknown counts in its favour: with a length to match its length
    must be known and near, with an artist to match the artist must be named."""
    target, length = hints.get("duration_s"), entry.get("duration")
    if isinstance(target, (int, float)) and target > 0:
        if not isinstance(length, (int, float)):
            return "it has no length to compare with the track's"
        if abs(length - target) > _slack(target):
            return f"{clock(length)} is not near the track's {clock(target)}"
    names = _artists(hints)
    if names and not any(n in _fold(_credited(entry)).replace(" ", "") for n in names):
        return "it doesn't name the artist"
    return None


def _video_id(link: str, entry: dict[str, Any]) -> str:
    """What tells two results apart: a song and a video can be the same upload under two links."""
    return str(entry.get("id") or link)


def _passing_songs(songs: list[Any], hints: dict[str, Any], limits: dict[str, int],
                   server_hosts: Iterable[str] | None, lookup, used: set[str]) -> Iterator[tuple[str, dict[str, Any]]]:
    """The songs, best by title first, that pass every rule once their own page has been looked up: at most LOOKUPS
    pages, each only when the next song is asked for, and none for an upload already in `used`. Ends at a lookup that
    fails."""
    usable = _screen(songs, hints, limits, server_hosts, "Song result")
    wanted = _words(hints.get("title"))
    titled = []
    for link, entry in usable:
        if wanted <= _words(entry.get("title")):
            titled.append((link, entry))
        else:
            log.info("Song %s: not looked up, %r doesn't have the song's title in it", link, entry.get("title"))
    titled.sort(key=lambda t: -score(t[1], hints))  # stable: YouTube Music's own order among equals
    lookups = 0
    for link, flat in titled:
        if _video_id(link, flat) in used:
            continue
        if lookups == LOOKUPS:
            return
        lookups += 1
        entry = _song_details(link, flat, lookup)
        if entry is None:
            return  # a failed lookup: the video search decides
        if not _screen([entry], hints, limits, server_hosts, "Song details"):
            continue
        problem = _song_problem(entry, hints)
        if problem:
            log.info("Song %s: skipped, %s", link, problem)
            continue
        yield link, entry


def choose(songs: list[Any], videos: list[Any], hints: dict[str, Any], limits: dict[str, int],
           server_hosts: Iterable[str] | None, lookup) -> Iterator[tuple[str, dict[str, Any]]]:
    """What to fetch from YouTube Music's song results and the video results, best first. Each round takes the best song
    and the best video left and gives one of them, so the next is only worked out when it is asked for. `lookup(link)`
    gives a song's own details. Raises FetchFailed before the first when nothing fits."""
    used: set[str] = set()
    passing = _passing_songs(songs, hints, limits, server_hosts, lookup, used)
    song = next(passing, None)
    try:
        left = _video_order(videos, hints, limits, server_hosts)
    except FetchFailed:
        if song is None:
            excluded = excluded_keys(hints)
            if excluded and not videos and any(
                _skip_reason(s, _link(s), hints, limits, server_hosts, excluded) == "excluded by job hints"
                for s in songs if isinstance(s, dict)
            ):
                raise FetchFailed("unavailable", "the search found only already-excluded sources; try adding words or a link") from None
            raise
        left = []
    while song or left:
        video = left[0] if left else None
        if song is None:
            _announce(video)
            taken = video[:2]
        elif video is None:
            log.info("Picked the song %s: %s, scoring %.0f; no video result fits", song[0], song[1].get("title"),
                     score(song[1], hints))
            taken = song
        else:
            song_score, video_score = score(song[1], hints), score(video[1], hints)
            if video_score >= song_score + VIDEO_LEAD:
                log.info("Picked the video %s: %s, scoring %.0f against the song's %.0f (%s)", video[0],
                         video[1].get("title"), video_score, song_score,
                         _why(video[1], hints, f"at least {VIDEO_LEAD} points higher"))
                taken = video[:2]
            else:
                log.info("Picked the song %s: %s, scoring %.0f against the video's %.0f (a video needs %d more)",
                         song[0], song[1].get("title"), song_score, video_score, VIDEO_LEAD)
                taken = song
        yield taken
        used.add(_video_id(*taken))
        left = [v for v in left if _video_id(v[0], v[1]) not in used]
        if song and _video_id(*song) in used:
            song = next(passing, None)


def find_songs(hints: dict[str, Any], limits: dict[str, int], *, server_hosts: Iterable[str] | None = None,
               cache_dir: str | None = None, ydl_class=None, results: int = RESULTS) -> Iterator[Candidate]:
    """Search YouTube Music's songs and YouTube's videos for the song in `hints` and give the links to fetch, best first.
    The two searches run once, before the first; a second song is looked up only when a caller asks for more. Raises
    FetchFailed."""
    query = query_for(hints)
    if not hints.get("title") or not query:
        raise FetchFailed("unavailable", "a search needs at least the song's title")
    from yt_dlp.utils import DownloadError

    if ydl_class is None:
        from yt_dlp import YoutubeDL as ydl_class
    params = {"extract_flat": "in_playlist", "allowed_extractors": list(SEARCH_EXTRACTORS), "quiet": True,
              "noprogress": True, "logger": _YdlLogger(), "cachedir": cache_dir or False, "socket_timeout": 30,
              "playlistend": results}
    log.info("Searching YouTube Music and YouTube for %r%s", query,
             f", for a track {clock(hints['duration_s'])} long" if hints.get("duration_s") else "")
    songs: list[Any] = []
    with public_addresses_only(), ydl_class(params) as ydl:
        try:
            songs = list((ydl.extract_info(MUSIC_SEARCH.format(quote_plus(query)), download=False) or {}).get("entries") or [])
        except Exception as e:  # YouTube Music failing never fails the job: the video search below still runs
            log.info("YouTube Music's songs are not available (%s); using the video search alone", clean_detail(str(e))[:200])
        log.info("YouTube Music gave %d song%s", len(songs), "" if len(songs) == 1 else "s")
        video_error = None
        try:
            found = ydl.extract_info(f"ytsearch{results}:{query}", download=False)
        except DownloadError as e:
            if not songs:
                raise FetchFailed(map_error(str(e)), clean_detail(str(e))) from None
            video_error = FetchFailed(map_error(str(e)), clean_detail(str(e)))
            log.info("The video search failed (%s); only a song can be used", clean_detail(str(e))[:200])
            found = None
        entries = list((found or {}).get("entries") or [])
        log.info("The video search gave %d result%s", len(entries), "" if len(entries) == 1 else "s")

    def lookup(link: str) -> Any:
        # Its own guard and yt-dlp: nothing may stay open while a caller holds this generator between two results.
        with public_addresses_only(), ydl_class(params) as ydl:
            return ydl.extract_info(link, download=False)

    try:
        for link, entry in choose(songs[:results], entries, hints, limits, server_hosts, lookup):
            yield Candidate(url=link, title=entry.get("title"), duration=entry.get("duration"),
                            channel=_channel(entry) or None)
    except FetchFailed:
        if video_error:
            raise video_error from None
        raise


def find_song(hints: dict[str, Any], limits: dict[str, int], **options: Any) -> str:
    """The first link `find_songs` gives: the one to fetch when only one can be. Takes the same options."""
    return next(find_songs(hints, limits, **options)).url


class SongSearch:
    """The YouTube search for one search job, run at most once however many sources ask. The built-in yt-dlp source
    takes its results in turn; a source with only `fetch` gets the first. Nothing is searched before one of them asks."""

    def __init__(self, cache_dir: str | None = None, finder: Callable[..., Iterator[Candidate]] = find_songs):
        self.cache_dir = cache_dir
        self.finder = finder
        self.forget()

    def forget(self) -> None:
        """Between jobs: the next one searches again."""
        self._job: Job | None = None
        self._more: Iterator[Candidate] = iter(())
        self._found: list[Candidate] = []
        self._error: Exception | None = None

    def results(self, job: Job) -> Iterator[Candidate]:
        """The results in order, the ones already worked out for this job first. Raises FetchFailed."""
        if job is not self._job:
            self.forget()
            self._job = job
            hosts = list(job.allow_hosts) if job.allow_hosts is not None else None
            self._more = iter(self.finder(job.hints, dict(job.limits), server_hosts=hosts, cache_dir=self.cache_dir))
        n = 0
        while True:
            if n == len(self._found):
                if self._error is not None:
                    raise self._error
                try:
                    self._found.append(next(self._more))
                except StopIteration:
                    return
                except Exception as e:
                    self._error = e  # asked again for this job, it fails the same way without searching again
                    raise
            yield self._found[n]
            n += 1

    def first(self, job: Job) -> str:
        found = next(self.results(job), None)
        if found is None:
            raise FetchFailed("unavailable", "the search found nothing to fetch")
        return found.url


def one_result(searcher: Callable[..., str]) -> Callable[..., Iterator[Candidate]]:
    """A finder for SongSearch from a function that gives one link, as `find_song` does."""
    def finder(hints: dict[str, Any], limits: dict[str, int], **options: Any) -> Iterator[Candidate]:
        yield Candidate(url=searcher(hints, limits, **options))

    return finder
