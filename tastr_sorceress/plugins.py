"""The plugin interface: what a source and a step look like, and how they are found.

A fetcher runs a pipeline for each job: it tries its sources in turn until one finds the audio, then runs its steps
in order on the file, then uploads the result. The default pipeline is one source, `yt-dlp`, and no steps.

Writing a plugin
----------------
A plugin is an installed Python package that names a factory in an entry point:

    [project.entry-points."tastr_sorceress.sources"]
    my-source = "my_package:MySource"

    [project.entry-points."tastr_sorceress.steps"]
    my-step = "my_package:MyStep"

The factory (usually a class) is called once at start with the `[plugins.<name>]` table from the config file, as a
plain dict (empty when there is none). It should check its options there and raise `ConfigError` (or any
exception) for bad ones, so a mistake shows up at start rather than on the first job.

A source comes in two kinds.

**One find a job.** A `fetch(job, workdir, log)` method that writes the audio into `workdir` and returns a `Fetched`.
It raises `NotFound` to let the next source try, or `FetchFailed(reason, detail)` to fail the job with one of the
reasons in docs/api.md. `job.url` is always a link: for a search job, the one the helper's YouTube search found.

**Several candidates a job.** Two methods instead, so that a wrong find isn't the end (a source with both is used this
way, whether or not it also has a `fetch`):

- `candidates(job, log)` yields `Candidate`s, best first. Make it a generator that looks things up only as it goes: the
  helper asks for the next one only when it needs it. It downloads nothing. For a search job `job.search` is True and
  `job.url` is None, so search with `job.hints`; for a job with a link, `job.url` is that link. Yield nothing, or raise
  `NotFound(why)`, when there is nothing (more) to offer, and the next source gets its turn. `FetchFailed` fails the job.
  Don't yield inside a `with` block that changes the thread's or the process's state (`public_addresses_only` is one).
- `fetch_candidate(candidate, job, workdir, log)` writes that candidate's audio into `workdir`, a new empty folder for
  each candidate, and returns a `Fetched`. The helper calls it only once the candidate's link has passed the allowlist.
  It raises `TryNext(reason)` (or `NotFound`) when this one can't be had but the next may, and `FetchFailed` to fail
  the job. A source that checks its own download and doubts it may give that file as the `fallback` of `TryNext`, as a
  step does (below); if it is used, all the steps still run on it. In a search job the helper sets `webpage_url` in `info` to the candidate's `url`; for a job with a link
  it does so when there is none.

A step has a `run(fetched, job, log)` method that says what it thinks of the file:

- it returns a `Fetched` to accept it: the same one, or a new one for a new file, which must be written next to the old
  one (in the same folder);
- it raises `TryNext(reason, fallback=None, code="fallback_used")` to reject this file: it isn't the
  right song, say. The helper drops it and takes the next candidate, then the next source. `fallback` is a `Fetched`
  (often the one the step was given) to use if nothing better turns up: the first one given in a job is kept, and once
  there are no more candidates it goes on with the steps after the one that rejected it. The person then sees the reason
  as a warning with that `code` ("artist_mismatch", say). Without a fallback the job fails as `unavailable`, with the
  reasons. When the sources have only one find to give, that is what happens at once;
- it raises `FetchFailed(reason, detail)` to fail the whole job.

What a step puts in `info` is for the steps after it: the site is told what the source read from the page (every field but
`duration`), so that it can check the find against the song it asked for. A step that knows what the song is called sets
`title`, `artist` and `album`: the site gets those beside the page's, as `tags` with the step's name, and may name the song
after them. `duration` is the length of the file the last
step returned; leave it out when a step changed the length and doesn't know the new one, and the site measures it.

A step sees `job.url` as the link this file came from (for a source with only `fetch`, the link it was given). It runs
once for each candidate, so a step that checks belongs before one that keeps or converts the file (`copy`, `convert`).

A source or step that accepts a file but has a doubt about it appends a `JobWarning(code, detail)` to the `warnings`
of the `Fetched` it returns, and the site shows it with the finished upload: `code` is a short name (`degraded_tags`,
`artist_mismatch`, `title_mismatch` and `duration_mismatch` are known; others may be made up), `detail` a sentence for
the person. The helper adds which source or step said it. It keeps the earlier ones when a step returns a new `Fetched`
without them, and drops a candidate's together with the candidate. One that isn't well-formed is left out and logged:
a warning never fails a job. The site gets at most 10 of them.

At most `max_candidates` candidates are tried per job (3 unless the config says otherwise), over all sources, and no new
one is started once half of the time the site gives the job is gone. The file a source with only `fetch` returns counts
as one.

Whatever a plugin does, the helper keeps its own rules (see `pipeline.py`): a link must pass the allowlist before
anything is fetched from it, the final file must stay within the job's limits and be a type the site takes, the job's
folder is deleted afterwards, and name lookups to private addresses are refused unless the config lists the host. Plugins
never see the helper's key. They do run in the helper's process with its permissions, so install only plugins you
trust. The same plugin can run in a container of its own instead, away from the key: `tastr-sorceress serve-plugins`
(`serve.py`, and docs/sidecars.md for the few differences).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any, Callable, Iterable, Protocol, runtime_checkable
from urllib.parse import urlsplit

from .config import ConfigError

log = logging.getLogger(__name__)

SOURCE_GROUP = "tastr_sorceress.sources"
STEP_GROUP = "tastr_sorceress.steps"
MAX_EXCLUDE_URLS = 20
MAX_EXCLUDE_URL_LEN = 2048
PREFER_QUALITIES = ("high", "lossless")

# The reasons the site understands in a failure report (docs/api.md).
REASONS = ("bot_check", "unavailable", "too_long", "too_big", "not_allowed", "live", "playlist", "error")


class FetchFailed(Exception):
    """The job can't be done; `reason` is one of REASONS and is shown to the person on the site."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail[:500]


class NotFound(Exception):
    """A source didn't find this track. The next source in the list gets a try."""


@dataclass(frozen=True)
class JobWarning:
    """Something the person should know about a file that is uploaded all the same. `code` is 1 to 40 of a-z, 0-9 and _,
    `detail` a sentence (cut to 300 characters). `origin` is the source or step it came from: the helper fills it in."""

    code: str
    detail: str
    origin: str = ""


class TryNext(Exception):
    """This candidate won't do, but another may: the helper drops it and takes the next candidate, then the next source.

    Raised by a step's `run`, or a source's `fetch_candidate`. `reason` is a sentence for the job's log and, when nothing
    else turns up, for the person. `fallback` is a `Fetched` in the same folder to use if nothing better is
    found; when it is used, `reason` becomes a `JobWarning` with this `code`."""

    def __init__(self, reason: str, fallback: Fetched | None = None, code: str = "fallback_used"):
        super().__init__(reason)
        self.reason = str(reason)[:500]
        self.fallback = fallback
        self.code = code


@dataclass(frozen=True)
class Job:
    """What a plugin is told about a job. Never the helper's key.

    `url` has already passed the allowlist. In a search job (`search` is True: the site had no link) it is None for a
    source's `candidates` and `fetch_candidate`, the link the helper's YouTube search found for a source with only
    `fetch`, and the link the file came from for a step. `limits` holds `max_seconds`, `max_bytes` and `part_bytes`. `hints` may hold `title`,
    `artist`, `words` (strings: the person's extra search words, such as "extended mix"), `duration_s` (a
    number), `exclude_urls` (list of `https://` links to skip in a search, such as an upload the track already came
    from) and `prefer_quality` (`"high"` or `"lossless"`), for sources that search by song; any of them can be
    missing. `allow_hosts` is the site's allowlist
    for this job."""

    id: str
    url: str | None
    limits: dict[str, int]
    hints: dict[str, Any] = field(default_factory=dict)
    allow_hosts: tuple[str, ...] | None = None
    search: bool = False


@dataclass(frozen=True)
class Candidate:
    """One find a source offers. `url` is the https link it would be fetched from, checked against the allowlist before
    `fetch_candidate` may run. `title`, `duration` (seconds) and `channel` are what is known before fetching, for the
    job's log. `source_data` is the source's own: the helper never looks at it."""

    url: str
    title: str | None = None
    duration: float | None = None
    channel: str | None = None
    source_data: Any = None


@dataclass
class Fetched:
    """An audio file in the job's folder. `ext` is its type without the dot (`webm`, `m4a`, `flac`, ...). `info`
    holds what is known about the track, with the fields of `info` in docs/api.md (`id`, `extractor`, `title`,
    `duration`, `uploader`, `artist`, `webpage_url`, `upload_date`, `track`, `album`); unknown fields are dropped before upload. A source
    says what the page says and leaves out what it doesn't know; it never repeats the job's hints there.
    `size` is filled in by the helper. `warnings` are doubts about the file that the person should see; append to it."""

    path: str
    ext: str
    info: dict[str, Any]
    size: int | None = None
    warnings: list[JobWarning] = field(default_factory=list)


@runtime_checkable
class Source(Protocol):
    name: str

    def fetch(self, job: Job, workdir: str, log: logging.Logger) -> Fetched: ...


@runtime_checkable
class CandidateSource(Protocol):
    name: str

    def candidates(self, job: Job, log: logging.Logger) -> Iterable[Candidate]: ...

    def fetch_candidate(self, candidate: Candidate, job: Job, workdir: str, log: logging.Logger) -> Fetched: ...


@runtime_checkable
class Step(Protocol):
    name: str

    def run(self, fetched: Fetched, job: Job, log: logging.Logger) -> Fetched: ...


def gives_candidates(source: Any) -> bool:
    """Whether a source has the two candidate methods, and so is used through them."""
    return all(callable(getattr(source, m, None)) for m in ("candidates", "fetch_candidate"))


def clean_hints(raw: object) -> dict[str, Any]:
    """Keep only the hints the API defines, with the right types."""
    hints: dict[str, Any] = {}
    if not isinstance(raw, dict):
        return hints
    for name in ("title", "artist", "words"):
        value = raw.get(name)
        if isinstance(value, str) and value.strip():
            hints[name] = "".join(ch for ch in value if ch.isprintable()).strip()[:1000]
    duration = raw.get("duration_s")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
        hints["duration_s"] = duration
    raw_exclude = raw.get("exclude_urls")
    if isinstance(raw_exclude, (list, tuple)):
        seen: set[str] = set()
        urls: list[str] = []
        for item in raw_exclude:
            if not isinstance(item, str) or not item.isprintable():
                continue
            url = item.strip()
            if (not url or len(url) > MAX_EXCLUDE_URL_LEN or not url.startswith("https://")
                    or "\\" in url or any(ch.isspace() for ch in url)):
                continue
            try:
                parts = urlsplit(url)
            except ValueError:
                continue
            if parts.scheme != "https" or not parts.hostname:
                continue
            if url not in seen:
                seen.add(url)
                urls.append(url)
                if len(urls) == MAX_EXCLUDE_URLS:
                    break
        if urls:
            hints["exclude_urls"] = urls
    quality = raw.get("prefer_quality")
    if isinstance(quality, str):
        normalized = quality.strip().lower()
        if normalized in PREFER_QUALITIES:
            hints["prefer_quality"] = normalized
    return hints


# --- finding plugins ---------------------------------------------------------


def _builtin_sources() -> dict[str, Callable[..., Any]]:
    from .builtin import YtDlpSource

    return {"yt-dlp": YtDlpSource}


def _builtin_steps() -> dict[str, Callable[..., Any]]:
    from .builtin import ConvertStep, CopyStep

    return {"copy": CopyStep, "convert": ConvertStep}


def installed(group: str) -> dict[str, list[metadata.EntryPoint]]:
    """Entry points in a group, by name. Nothing is imported here."""
    found: dict[str, list[metadata.EntryPoint]] = {}
    for ep in metadata.entry_points(group=group):
        found.setdefault(ep.name, []).append(ep)
    return found


def find_factory(kind: str, name: str) -> Callable[..., Any]:
    """The factory for a configured source or step name: a built-in, or one installed plugin's entry point."""
    builtins = _builtin_sources() if kind == "source" else _builtin_steps()
    if name in builtins:
        return builtins[name]  # built-in names can't be taken over by a plugin
    group = SOURCE_GROUP if kind == "source" else STEP_GROUP
    eps = installed(group).get(name, [])
    if not eps:
        known = sorted(set(builtins) | set(installed(group)))
        raise ConfigError(f"unknown {kind} {name!r}; known {kind}s: {', '.join(known)}")
    if len(eps) > 1:
        raise ConfigError(f"more than one installed plugin offers the {kind} {name!r}: "
                          + ", ".join(ep.value for ep in eps))
    try:
        return eps[0].load()
    except Exception as e:
        raise ConfigError(f"the {kind} {name!r} ({eps[0].value}) could not be loaded: {e}") from None


def make_plugin(kind: str, name: str, options: dict[str, Any]) -> Any:
    """Load and start one plugin, and check it has the method its kind needs."""
    factory = find_factory(kind, name)
    try:
        plugin = factory(dict(options))
    except ConfigError as e:
        raise ConfigError(f"{kind} {name!r}: {e}") from None
    except Exception as e:
        raise ConfigError(f"the {kind} {name!r} failed to start: {type(e).__name__}: {e}") from None
    if kind == "source":
        if gives_candidates(plugin):
            return plugin
        for one, other in (("candidates", "fetch_candidate"), ("fetch_candidate", "candidates")):
            if callable(getattr(plugin, one, None)):
                raise ConfigError(f"the source {name!r} has {one}() but no {other}() method")
    method = "fetch" if kind == "source" else "run"
    if not callable(getattr(plugin, method, None)):
        raise ConfigError(f"the {kind} {name!r} has no {method}() method")
    return plugin
