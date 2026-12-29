"""The built-in source (yt-dlp) and steps (copy, convert)."""

from __future__ import annotations

import itertools
import logging
import os
import re
import shutil
import subprocess
import unicodedata
from typing import Any, Callable, Iterator

from . import archive
from .config import DEFAULT_CANDIDATES, PREFER_CHOICES, ConfigError, SoundCloudAuth
from .fetch import check_soundcloud_auth, fetch, is_soundcloud
from .plugins import Candidate, Fetched, FetchFailed, Job, NotFound, TryNext
from .search import SongSearch

# --- yt-dlp ------------------------------------------------------------------

# Why one search result can't be fetched although the next may well be. Not bot_check: the next would hit it too.
NEXT_RESULT = ("unavailable", "live", "too_long", "too_big")


class YtDlpSource:
    """Fetches with yt-dlp: the job's link, or for a search job the results of the helper's YouTube search in turn. The
    allowlist, the allowed extractors only, the size and length limits and the private-address guard all live in
    `fetch.fetch`."""

    name = "yt-dlp"

    def __init__(self, options: dict[str, Any] | None = None, *, fetcher: Callable[..., Fetched] = fetch,
                 cache_dir: str | None = None, search: SongSearch | None = None,
                 max_candidates: int = DEFAULT_CANDIDATES,
                 archive_finder: Callable[..., Iterator[Candidate]] = archive.find_items,
                 allow_other_ext: bool = False):
        options = dict(options or {})
        self.prefer = options.pop("prefer", None)
        self.archive = options.pop("archive", True)
        self.soundcloud = options.pop("soundcloud", None)
        if options:
            raise ConfigError("yt-dlp takes only the options prefer, archive and soundcloud")
        if not isinstance(self.archive, bool):
            raise ConfigError("[yt-dlp] archive must be true or false")
        if self.soundcloud is not None:
            if not isinstance(self.soundcloud, SoundCloudAuth):
                raise ConfigError("[soundcloud] must be a SoundCloudAuth")
            check_soundcloud_auth(self.soundcloud)
        self.allow_other_ext = bool(allow_other_ext)
        self.max_candidates = max_candidates
        self.archive_finder = archive_finder
        if self.prefer is not None and self.prefer not in PREFER_CHOICES:
            raise ConfigError(f"[yt-dlp] prefer must be one of {', '.join(PREFER_CHOICES)}, not {self.prefer!r}")
        self.fetcher = fetcher
        self.cache_dir = cache_dir
        self.search = search or SongSearch(cache_dir)

    def candidates(self, job: Job, log: logging.Logger) -> Iterator[Candidate]:
        """The job's link, or for a search job YouTube's results and, when the site's list for the job names it and
        `[yt-dlp] archive` isn't false, the Internet Archive's. Normally YouTube goes first and gives at most
        `max_candidates - 1` results so the Archive gets a turn; when `prefer_quality` is `"lossless"`, the Archive
        goes first (also at most `max_candidates - 1`) so YouTube still gets a turn if nothing from the Archive fits."""
        if not job.search:
            yield Candidate(url=job.url)
            return
        use_archive = self.archive and archive.allowed_for(job)
        archive_first = use_archive and job.hints.get("prefer_quality") == "lossless"
        found = 0
        nothing: FetchFailed | None = None
        hosts = list(job.allow_hosts) if job.allow_hosts is not None else None
        limit = max(1, self.max_candidates - 1)
        if archive_first:
            log.info("Lossless quality preferred; searching the Internet Archive before YouTube")
            archive_results = itertools.islice(
                self.archive_finder(job.hints, dict(job.limits), server_hosts=hosts, cache_dir=self.cache_dir),
                limit,
            )
            for candidate in archive_results:
                found += 1
                yield candidate
        results = self.search.results(job)
        if use_archive and not archive_first:
            results = itertools.islice(results, limit)  # stops without asking for one more
        try:
            for candidate in results:
                found += 1
                yield candidate
        except FetchFailed as e:
            if e.reason != "unavailable":  # a bot check and the like stop the job: the Archive would hit it too
                raise
            nothing = e  # nothing fits on YouTube: the Archive may still have the song
        if use_archive and not archive_first:
            for candidate in self.archive_finder(job.hints, dict(job.limits), server_hosts=hosts,
                                                 cache_dir=self.cache_dir):
                found += 1
                yield candidate
        if nothing is not None and not found:
            raise NotFound(nothing.detail) from None

    def fetch_candidate(self, candidate: Candidate, job: Job, workdir: str, log: logging.Logger) -> Fetched:
        try:
            return self._fetch(candidate.url, job, workdir)
        except FetchFailed as e:
            if job.search and e.reason in NEXT_RESULT:
                raise TryNext(f"{e.reason}: {e.detail}") from None
            raise

    def fetch(self, job: Job, workdir: str, log: logging.Logger) -> Fetched:
        """The job's link alone, for a plugin that hands over to this source."""
        return self._fetch(job.url, job, workdir)

    def _fetch(self, url: str, job: Job, workdir: str) -> Fetched:
        hosts = list(job.allow_hosts) if job.allow_hosts is not None else None
        extra: dict[str, Any] = {}
        if self.prefer:
            extra["prefer"] = self.prefer
        prefer_quality = job.hints.get("prefer_quality")
        if prefer_quality:
            extra["prefer_quality"] = prefer_quality
        if self.soundcloud is not None and is_soundcloud(url):
            extra["soundcloud_auth"] = self.soundcloud
            if self.allow_other_ext:
                extra["allow_other_ext"] = True
        return self.fetcher(url, job.limits, workdir, server_hosts=hosts, cache_dir=self.cache_dir, **extra)


# --- copy --------------------------------------------------------------------

_UNSAFE = re.compile(r"[^\w .,()\[\]'&+-]+")
MAX_NAME = 150


def safe_filename(info: dict[str, Any], ext: str) -> str:
    """A file name made from the title (or the id), that can't name a folder or leave the copy folder: no path
    separators, no leading dots, no control characters, at most MAX_NAME characters before the extension."""
    for candidate in (info.get("title"), info.get("id"), "audio"):
        if not isinstance(candidate, str):
            continue
        text = unicodedata.normalize("NFC", candidate)
        text = "".join(ch for ch in text if ch.isprintable())
        text = _UNSAFE.sub("_", text).strip(" ._")
        text = text[:MAX_NAME].strip(" ._")
        if text:
            return f"{text}.{ext}"
    return f"audio.{ext}"  # pragma: no cover - "audio" always gives a name


class CopyStep:
    """Keeps a copy of the final file in `[copy] folder`. Nothing is written outside that folder, and an existing
    file is never overwritten: a second copy of the same title gets " (2)", " (3)", ... added."""

    name = "copy"

    def __init__(self, options: dict[str, Any]):
        folder = options.get("folder")
        if not isinstance(folder, str) or not os.path.isabs(folder):
            raise ConfigError("[copy] folder must be an absolute path")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            raise ConfigError(f"[copy] folder {folder} can't be created: {e}") from None
        if not os.access(folder, os.W_OK | os.X_OK):
            raise ConfigError(f"[copy] folder {folder} is not writable by this helper")
        self.folder = os.path.realpath(folder)

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched:
        name = safe_filename(fetched.info, fetched.ext)
        stem, ext = name.rsplit(".", 1)
        for n in range(1, 1000):
            base = name if n == 1 else f"{stem} ({n}).{ext}"
            if os.path.basename(base) != base or base.startswith("."):
                raise FetchFailed("error", "copy: the file name would leave the copy folder")
            target = os.path.join(self.folder, base)
            try:
                # O_EXCL and O_NOFOLLOW: never overwrite a file or follow a link someone left in the folder.
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as out, open(fetched.path, "rb") as src:
                shutil.copyfileobj(src, out, 1 << 20)
            log.info("Kept a copy as %s", target)
            return fetched
        raise FetchFailed("error", "copy: too many files with this name in the copy folder")


# --- convert -----------------------------------------------------------------

# format -> (ffmpeg audio codec, default bitrate or None for lossless)
CODECS = {
    "flac": ("flac", None),
    "mp3": ("libmp3lame", "192k"),
    "opus": ("libopus", "160k"),
    "m4a": ("aac", "192k"),
}
CONVERT_TIMEOUT_S = 3600


class ConvertStep:
    """Converts the file to `[convert] format` with ffmpeg, keeping the tags where the new format can hold them.
    ffmpeg must be on PATH (the default image doesn't have it); without it the helper refuses to start."""

    name = "convert"

    def __init__(self, options: dict[str, Any], *, which: Callable[[str], str | None] | None = None,
                 run: Callable[..., Any] | None = None):
        fmt = options.get("format")
        if fmt not in CODECS:
            raise ConfigError(f"[convert] format must be one of {', '.join(CODECS)}")
        ffmpeg = (which or shutil.which)("ffmpeg")
        if not ffmpeg:
            raise ConfigError("the convert step needs ffmpeg, and there is none on PATH. The default image has "
                              "no ffmpeg; build your own image with it (see the README) or remove \"convert\" "
                              "from steps")
        self.ffmpeg = ffmpeg
        self.format = fmt
        self.bitrate = options.get("bitrate") or CODECS[fmt][1]
        self._run = run or subprocess.run

    def argv(self, src: str, dst: str) -> list[str]:
        codec, _ = CODECS[self.format]
        args = [
            self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-protocol_whitelist", "file",  # local files only: a crafted input can't make ffmpeg fetch anything
            "-i", "file:" + src,
            "-map", "0:a:0", "-map_metadata", "0", "-vn",
            "-c:a", codec,
        ]
        if CODECS[self.format][1] is not None:
            args += ["-b:a", self.bitrate]
        return args + ["-y", "file:" + dst]

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched:
        if fetched.ext == self.format:
            log.info("Already %s; not converting", self.format)
            return fetched
        folder = os.path.dirname(fetched.path)
        dst = os.path.join(folder, f"converted.{self.format}")
        argv = self.argv(fetched.path, dst)
        log.debug("Running %s", argv)
        try:
            done = self._run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=CONVERT_TIMEOUT_S, check=False)
        except subprocess.TimeoutExpired:
            raise FetchFailed("error", f"convert: ffmpeg took longer than {CONVERT_TIMEOUT_S} s") from None
        if done.returncode != 0 or not os.path.isfile(dst):
            text = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
            raise FetchFailed("error", "convert: ffmpeg failed" + (f": {text[-1]}" if text else ""))
        log.info("Converted %s to %s", fetched.ext, self.format)
        os.remove(fetched.path)  # only the newest file is kept around while the job runs
        return Fetched(path=dst, ext=self.format, info=dict(fetched.info))
