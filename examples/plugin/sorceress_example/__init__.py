"""An example tastr-sorceress plugin.

- The source `folder` looks for the track in a folder of music you already have, by the artist and title the site
  sends as hints, so a song you own is used instead of fetching it. When it finds nothing it raises NotFound, and
  the helper tries the next source in your config.
- The step `fill-from-hints` fills in the title and artist when the source didn't know them, for the steps after it: `copy`
  names its file after the title. The site gets them apart from what the source said, so that it can still check the find.
  (A step that writes tags into the file itself would do the same with a tagging library.)
- The step `check-length` turns down a file whose length isn't near the one the site knows, so the helper tries the
  next find. It says what to do when there is none: `keep = true` uses the first such file after all, with a warning on
  the site, and without it the job fails. When the file's length isn't known it accepts the
  file with a warning. Put it before steps that keep or convert the file.

Config:

    sources = ["folder", "yt-dlp"]
    steps = ["check-length", "fill-from-hints"]

    [plugins.folder]
    folder = "/music"   # mount your music here, read-only

    [plugins.check-length]
    seconds = 10        # how far off the length may be
    keep = true

Plugins get the job's link, limits and hints, never the helper's key, and every call runs under the helper's guard
against private network addresses.
"""

from __future__ import annotations

import logging
import os
import shutil
from typing import Any

from tastr_sorceress.config import ConfigError
from tastr_sorceress.pipeline import SITE_EXTS
from tastr_sorceress.plugins import Fetched, Job, JobWarning, NotFound, TryNext


def _words(text: str) -> str:
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text.casefold()).split())


class FolderSource:
    name = "folder"

    def __init__(self, options: dict[str, Any]):
        folder = options.get("folder")
        if not isinstance(folder, str) or not os.path.isdir(folder):
            raise ConfigError("[plugins.folder] folder must be a folder that exists")
        self.folder = folder

    def fetch(self, job: Job, workdir: str, log: logging.Logger) -> Fetched:
        title, artist = job.hints.get("title"), job.hints.get("artist")
        if not title:
            raise NotFound("the site sent no title to search for")
        found = self._find(_words(title), _words(artist or ""), job.limits["max_bytes"])
        if found is None:
            raise NotFound(f"no file for {artist or '?'} - {title}")
        ext = found.rsplit(".", 1)[-1].lower()
        target = os.path.join(workdir, f"audio.{ext}")
        shutil.copyfile(found, target)  # the helper deletes the job's folder afterwards; the original stays
        log.info("Found %s", found)
        # What the file is called, not the site's own words back: the site checks the find with it.
        info = {"title": os.path.splitext(os.path.basename(found))[0]}
        return Fetched(path=target, ext=ext, info=info)

    def _find(self, title: str, artist: str, max_bytes: int) -> str | None:
        for root, _dirs, files in os.walk(self.folder):
            for name in sorted(files):
                stem, _, ext = name.rpartition(".")
                words = _words(os.path.join(os.path.relpath(root, self.folder), stem))
                if ext.lower() in SITE_EXTS and title in words and artist in words:
                    path = os.path.join(root, name)
                    if os.path.isfile(path) and os.path.getsize(path) <= max_bytes:
                        return path
        return None


class FillFromHints:
    name = "fill-from-hints"

    def __init__(self, options: dict[str, Any]):
        if options:
            raise ConfigError("fill-from-hints takes no options")

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched:
        info = dict(fetched.info)
        for field in ("title", "artist"):
            if not info.get(field) and job.hints.get(field):
                info[field] = job.hints[field]
                log.debug("Filled in %s from the site's hints", field)
        return Fetched(path=fetched.path, ext=fetched.ext, info=info)


class CheckLength:
    name = "check-length"

    def __init__(self, options: dict[str, Any]):
        options = dict(options)
        self.seconds = options.pop("seconds", 10)
        self.keep = options.pop("keep", False)
        if options or type(self.seconds) is not int or self.seconds < 1 or not isinstance(self.keep, bool):
            raise ConfigError("check-length takes seconds (a whole number) and keep (true or false)")

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched:
        wanted, length = job.hints.get("duration_s"), fetched.info.get("duration")
        if not wanted:
            return fetched  # nothing to compare with
        if not length:
            fetched.warnings.append(JobWarning("length_unknown", "The file's length is not known, so it wasn't checked."))
            return fetched
        if abs(length - wanted) <= self.seconds:
            return fetched
        raise TryNext(f"it is {length:.0f} s long, the track {wanted:.0f} s", fallback=fetched if self.keep else None,
                      code="duration_mismatch")
