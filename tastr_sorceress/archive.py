"""Finding a song on the Internet Archive, for a search job when YouTube has nothing usable left (docs/api.md).

This is part of the built-in yt-dlp source, not a plugin for a download service: the Archive's own yt-dlp extractor
(and only that one) fetches the audio, through the same allowlist, limits and private-address guard as every link.

The Archive's public search (`advancedsearch.php`, no key) is asked with the song's title words alone: nothing about the
person or the site is sent. It is called with the standard library, under the private-address guard, with a short
timeout, an answer-size limit and no redirects (a proxy the person's environment names is honoured, as for yt-dlp). Whatever goes wrong there is logged and gives no candidate; it
never fails a job by itself.

An item the search finds goes through the rules search.py applies to YouTube's results: its title has the song's
words in it and is not another version (live, remix, ...), it isn't longer than the limit, and its own page (one yt-dlp
lookup, at most LOOKUPS per job) says the same, names the artist and has a length near the track's. Nothing unknown counts in its
favour: with a length to match, an item without one is skipped. An item with several files is a playlist to yt-dlp and
is skipped: only an item that is one track is offered.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Iterator
from urllib.parse import urlencode

from .fetch import ARCHIVE_EXTRACTORS, _YdlLogger, clean_detail, public_addresses_only, url_allowed
from .plugins import Candidate, Job
from .search import _WORD, LOOKUPS, _screen, _song_problem, _words, clock

log = logging.getLogger(__name__)

SEARCH_URL = "https://archive.org/advancedsearch.php"
SEARCH_HOST = "archive.org"
TIMEOUT_S = 15
MAX_ANSWER = 256 * 1024
RESULTS = 8
USER_AGENT = "tastr-sorceress"  # the same for everyone: nothing about the owner or the site
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CLOCK = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)")


def allowed_for(job: Job) -> bool:
    """Whether the site's list for this job names the Archive. A job with no list, or a list without it (an older
    site), never gets it."""
    return job.allow_hosts is not None and url_allowed(f"https://{SEARCH_HOST}/", job.allow_hosts)


def parse_length(value: object) -> float | None:
    """The Archive's `length`: seconds as a number or text, or `m:ss` or `h:mm:ss`. None when it isn't one."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        m = _CLOCK.fullmatch(text)
        try:
            seconds = (int(m[1] or 0) * 3600 + int(m[2]) * 60 + float(m[3])) if m else float(text)
        except ValueError:
            return None
    else:
        return None
    return seconds if 0 < seconds < 10 ** 6 else None


def _title_words(hints: dict[str, Any]) -> list[str]:
    """The title's words in order, each once, at most 12."""
    return list(dict.fromkeys(w.casefold() for w in _WORD.findall(str(hints.get("title") or ""))))[:12]


def query_for(hints: dict[str, Any]) -> str | None:
    """The Archive's search for a title's words, audio only; None without a word to ask for."""
    words = _title_words(hints)
    if not words:
        return None
    return "title:(" + " AND ".join(f'"{w}"' for w in words) + ") AND mediatype:audio"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the answer comes from archive.org itself or not at all
        return None


def ask(query: str, *, opener: urllib.request.OpenerDirector | None = None) -> list[dict[str, Any]]:
    """The Archive's answer to one search: the items' fields. Raises on any failure (the caller logs it)."""
    params = [("q", query), ("rows", str(RESULTS)), ("output", "json"), ("sort[]", "downloads desc")]
    params += [("fl[]", f) for f in ("identifier", "title", "creator", "length")]
    request = urllib.request.Request(f"{SEARCH_URL}?{urlencode(params)}", headers={"User-Agent": USER_AGENT,
                                                                                    "Accept": "application/json"})
    opener = opener or urllib.request.build_opener(_NoRedirects())
    with public_addresses_only(), opener.open(request, timeout=TIMEOUT_S) as resp:
        body = resp.read(MAX_ANSWER + 1)
    if len(body) > MAX_ANSWER:
        raise ValueError("the answer is larger than the limit")
    docs = (json.loads(body).get("response") or {}).get("docs")
    return [d for d in docs if isinstance(d, dict)] if isinstance(docs, list) else []


def _text(value: object) -> str | None:
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value[:3])
    return value.strip()[:300] or None if isinstance(value, str) else None


def _entries(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The items as flat results like YouTube's: a title, a link and what the search told."""
    out = []
    for doc in docs:
        ident = doc.get("identifier")
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            continue
        out.append({"id": ident, "title": _text(doc.get("title")), "uploader": _text(doc.get("creator")),
                    "duration": parse_length(doc.get("length")), "url": f"https://{SEARCH_HOST}/details/{ident}"})
    return out


def find_items(hints: dict[str, Any], limits: dict[str, int], *, server_hosts: Any = None, cache_dir: str | None = None,
               asker=ask, ydl_class=None) -> Iterator[Candidate]:
    """The Archive's items that fit `hints`, best first. Gives nothing when the search fails or nothing fits."""
    query = query_for(hints)
    if query is None:
        return
    log.info("Searching the Internet Archive for %r", " ".join(_title_words(hints)))
    try:
        docs = asker(query)
    except Exception as e:  # the Archive failing never fails the job
        log.info("The Internet Archive's search failed (%s)", clean_detail(f"{type(e).__name__}: {e}")[:200])
        return
    log.info("The Internet Archive gave %d item%s", len(docs), "" if len(docs) == 1 else "s")
    wanted = _words(hints.get("title"))
    titled = []
    for link, entry in _screen(_entries(docs), hints, limits, server_hosts, "Archive result"):
        if wanted <= _words(entry.get("title")):
            titled.append((link, entry))
        else:
            log.info("Archive item %s: not looked up, %r doesn't have the song's title in it", link, entry.get("title"))
    if ydl_class is None:
        from yt_dlp import YoutubeDL as ydl_class
    params = {"extract_flat": "in_playlist", "allowed_extractors": list(ARCHIVE_EXTRACTORS), "quiet": True,
              "noprogress": True, "logger": _YdlLogger(), "cachedir": cache_dir or False, "socket_timeout": 30,
              "noplaylist": True}
    for n, (link, flat) in enumerate(titled[:LOOKUPS]):
        try:
            # Its own guard and yt-dlp: nothing may stay open while the caller holds this generator between results.
            with public_addresses_only(), ydl_class(params) as ydl:
                info = ydl.extract_info(link, download=False)
        except Exception as e:
            log.info("Archive item %s: the lookup failed (%s)", link, clean_detail(str(e))[:200])
            return
        if not isinstance(info, dict) or info.get("_type") in ("playlist", "multi_video") or "entries" in info:
            log.info("Archive item %s: skipped, it has more than one file", link)
            continue
        entry = {**flat, **{k: info[k] for k in ("title", "duration", "uploader", "artist", "artists", "live_status")
                            if info.get(k) is not None}}
        if not wanted <= _words(entry.get("title")):  # the page's title may be another than the search's
            log.info("Archive item %s: skipped, its page's title %r doesn't have the song's title in it", link,
                     entry.get("title"))
            continue
        if not _screen([entry], hints, limits, server_hosts, "Archive item"):
            continue
        problem = _song_problem(entry, hints)
        if problem:
            log.info("Archive item %s: skipped, %s", link, problem)
            continue
        log.info("Picked the Internet Archive item %s: %s, %s", link, entry.get("title"), clock(entry.get("duration")))
        yield Candidate(url=link, title=entry.get("title"), duration=entry.get("duration"),
                        channel=entry.get("uploader"))
