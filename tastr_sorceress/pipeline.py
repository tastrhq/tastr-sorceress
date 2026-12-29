"""The fetch pipeline: sources in turn, each with one or more candidates, then steps in order, then the checks that
always hold.

One candidate at a time: its file is fetched and goes through the steps. A step that raises `TryNext` drops it, and so
does the source's own `fetch_candidate`; the next candidate gets its turn, then the next source. The first file all steps
accept is the job's. When none is, the first `fallback` a source or step gave is used, going on with the steps it hasn't
been through; without one the job fails, with the reasons.
At most `max_candidates` are tried, and no new one once half of the job's lease is gone: nothing renews the lease before
the upload starts, which needs the rest. (The first is always tried.)

The checks here are what keep a custom pipeline safe for the site, whatever its plugins do. They hold for every
candidate, and for a fallback:

- a link has passed the allowlist before anything is fetched from it: the job's own (the worker checks it first), each
  candidate's, and the one a YouTube search found for a source with only `fetch`;
- every plugin call runs under the private-address guard, except for the hosts in [network] local_hosts;
- every candidate has a folder of its own in the job's folder, and every file a plugin hands back must be a regular file
  inside it (so no plugin can make the helper upload a file from elsewhere on the machine), no bigger than max_bytes;
- after the last step, and after a source's own clean-up, the file is checked again: that it is a regular file in its
  folder, its size against max_bytes, its length against max_seconds when it is known, and its type against the types the
  site takes. No plugin code runs between that and the upload;
- the info sent to the site keeps only the fields of docs/api.md, plus `source` and `steps`. For a
  search job its `webpage_url` is the candidate's own link, the one that was fetched, whatever a plugin says;
- what the source read from the page (every field but the length) is remembered before the first step runs and sent as it
  was, whatever the steps say: the site compares it with the song it asked for, and a step that writes the asked-for name
  into it would make any find look right. Only the length comes from the final file, which a step may have changed. A
  title, artist or album a step gives goes beside it, as `tags`, with the step's name.

A dropped candidate's folder is deleted at once, unless it holds the fallback, so at most two candidates' files are on
disk. The warnings of a candidate go with it: each source and step may add some to its file, and only the accepted file's
reach the site, within the limits of docs/api.md. A fallback that is used says first why it had been turned down.

The worker deletes the job's folder afterwards, whatever the outcome.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator

from .config import DEFAULT_CANDIDATES, FetcherConfig
from .fetch import SITE_EXTS, clean_name, fetch, pick_info, public_addresses_only, url_allowed
from .plugins import (REASONS, Candidate, Fetched, FetchFailed, Job, JobWarning, NotFound, TryNext,
                      gives_candidates, make_plugin)
from .search import SongSearch, clock
from .sidecar import (START_WAIT_S, Sidecar, SidecarSource, SidecarStep, begin_job, check_sidecars, pick_sidecar,
                      start_sidecars)

log = logging.getLogger(__name__)

# The limits on warnings (docs/api.md).
MAX_WARNINGS = 10
WARNING_CODE = re.compile(r"[a-z0-9_]{1,40}")
WARNING_DETAIL = 300
WARNING_FROM = 40

# What a step may say the song is, and the limits on it (docs/api.md, `info.tags`).
TAG_FIELDS = {"title": 500, "artist": 300, "album": 500}
TAG_FROM = 40


def plugin_log(kind: str, name: str) -> logging.Logger:
    return logging.getLogger(f"tastr_sorceress.{kind}.{name}")


@dataclass
class _File:
    """A candidate's file on its way through the steps."""

    fetched: Fetched
    folder: str  # the candidate's own
    source: str
    link: str  # what the steps see as job.url
    label: str  # how the log names it
    page: str | None = None  # the candidate's link; None for a source with only `fetch`
    facts: dict[str, Any] = field(default_factory=dict)  # what the source read from the page, as the site is told it
    tags: dict[str, str] = field(default_factory=dict)  # what the last step to name the song called it, and `from`: that step
    doubt: str = ""  # why its own source turned it down: a fallback from the start, no steps run yet
    ran: list[str] = field(default_factory=list)  # the steps so far; the next one is steps[len(ran)]
    warnings: list[JobWarning] = field(default_factory=list)  # so far, cleaned, each with who said it

    def add_tags(self, who: str, before: dict[str, Any], given: Fetched) -> None:
        """Note the names in the file a step gave back, when it changed any: those that aren't just what the page said."""
        after = names(given.info)
        if after != before:
            said = {k: v for k, v in after.items() if v != clean_name(self.facts.get(k), TAG_FIELDS[k])}
            self.tags = {**said, "from": who[:TAG_FROM]} if said else {}

    def add_warnings(self, who: str, *files: Any) -> None:
        """Take over what a source or step added: the warnings on `files` that aren't known yet."""
        for given in files:
            warnings = getattr(given, "warnings", None)
            for warning in warnings if isinstance(warnings, (list, tuple)) else ():
                if warning in self.warnings:
                    continue  # handed on from an earlier source or step
                clean = clean_warning(warning, who)
                if clean is not None and clean not in self.warnings:
                    self.warnings.append(clean)


class _Rejected(Exception):
    """A step, or its own source, turned a file down. `fallback` is the file to go on with if nothing better turns up."""

    def __init__(self, reason: str, fallback: _File | None):
        super().__init__(reason)
        self.reason = reason
        self.fallback = fallback


@dataclass
class _Hunt:
    """What has been tried for one job."""

    job_id: str
    give_up_at: float | None  # no new candidate from then on
    count: int = 0  # candidates taken up
    tried: list[str] = field(default_factory=list)  # sources
    reasons: list[str] = field(default_factory=list)
    only_refused: bool = True  # so far every candidate was off the allowlist

    def note(self, reason: str, *, refused: bool = False) -> None:
        if reason and reason not in self.reasons:
            self.reasons.append(reason)
        self.only_refused = self.only_refused and refused

    def failure(self) -> FetchFailed:
        why = f": {'; '.join(self.reasons)}" if self.reasons else ""
        return FetchFailed("not_allowed" if self.only_refused and self.reasons else "unavailable",
                           f"no source found this track (tried {', '.join(self.tried)}){why}")


_END = object()


@dataclass
class Pipeline:
    sources: list[tuple[str, Any]]
    steps: list[tuple[str, Any]] = field(default_factory=list)
    local_hosts: frozenset[tuple[str, str | None]] = frozenset()
    max_candidates: int = DEFAULT_CANDIDATES
    search: SongSearch = field(default_factory=SongSearch)  # finds the link for a source with only `fetch`
    clock: Callable[[], float] = time.monotonic
    sidecars: list[Sidecar] = field(default_factory=list)  # the ones some of the sources and steps run in

    def describe(self) -> str:
        return f"sources {', '.join(n for n, _ in self.sources)}; steps {', '.join(n for n, _ in self.steps) or 'none'}"

    def run(self, job: Job, workdir: str, *, lease_s: float | None = None) -> Fetched:
        """Fetch one job's audio into `workdir` and return the checked file, ready to upload. `lease_s` is how long the
        job is the helper's from now on; None means there is no such limit."""
        limits = dict(job.limits)  # the checks use this copy, so a plugin that changes job.limits changes nothing
        workdir = os.path.realpath(workdir)  # resolved now, before a plugin could put a link in its place
        hunt = _Hunt(job.id, None if lease_s is None else self.clock() + lease_s / 2)
        begin_job(self.sidecars, lease_s)  # before anything is fetched: without their steps the job can't be done
        away = [source.sidecar.away for _, source in self.sources if isinstance(source, SidecarSource) and source.sidecar.away]
        if away and len(away) == len(self.sources):  # nothing was looked for, so don't say that nothing was found
            raise FetchFailed("error", away[0])
        held: _File | None = None
        accepted: _File | None = None
        files = self._files(job, workdir, limits, hunt)
        try:
            while True:
                try:
                    file = next(files, None)
                except FetchFailed as e:
                    if held is None:
                        raise
                    log.warning("Job %s: no better candidate (%s: %s)", job.id, e.reason, e.detail)
                    break
                if file is None:
                    break
                try:
                    if file.doubt:
                        raise _Rejected(file.doubt, file)
                    self._run_steps(file, job, limits)
                    accepted = file
                    break
                except _Rejected as e:
                    log.info("Job %s: dropped %s: %s", job.id, file.label, e.reason)
                    hunt.note(e.reason)
                    if held is None and e.fallback is not None:
                        held = e.fallback
                    else:
                        shutil.rmtree(file.folder, ignore_errors=True)
        finally:
            files.close()  # may run a source's own clean-up code, so the last checks come after it
            self.search.forget()
        if accepted is not None:
            return self._finish(accepted, job, limits)
        while held is not None:
            log.warning("Job %s: nothing better turned up; using %s after all", job.id, held.label)
            # Checked when it was given, and again now: other plugins have run since.
            who = f"the step {held.ran[-1]!r}" if held.ran else f"the source {held.source!r}"
            held.fetched = check_file(held.fetched, held.folder, limits, who)
            try:
                self._run_steps(held, job, limits)
                return self._finish(held, job, limits)
            except _Rejected as e:  # by a later step, which may have a fallback of its own
                log.info("Job %s: dropped %s: %s", job.id, held.label, e.reason)
                hunt.note(e.reason)
                held = e.fallback
        raise hunt.failure()

    def clear_leftovers(self) -> None:
        """Delete what a helper that was stopped in the middle of a job left in the folders it shares with sidecars."""
        for sidecar in self.sidecars:
            sidecar.folder.clear()

    # --- the steps -----------------------------------------------------------

    def _run_steps(self, file: _File, job: Job, limits: dict[str, int]) -> None:
        """Run the steps a file still has to go through. Raises _Rejected when one says no."""
        job = replace(job, url=file.link)
        for name, step in self.steps[len(file.ran):]:
            log.debug("Job %s: running step %s", job.id, name)
            who = f"the step {name!r}"
            given = replace(file.fetched, warnings=list(file.warnings))
            named = names(given.info)  # before the call: a step may change this very dict
            try:
                fetched = self._call("step", name, step.run, given, job, plugin_log("step", name))
            except TryNext as e:
                file.ran.append(name)
                fallback = self._fallback(e, name, given, file, limits, who)
                if fallback is not None:
                    fallback.add_tags(name, named, fallback.fetched)
                raise _Rejected(f"{name}: {e.reason}", fallback) from None
            file.add_warnings(name, given, fetched)  # `given` too: a step may add to it and return a new Fetched
            file.fetched = check_file(fetched, file.folder, limits, who)
            file.add_tags(name, named, file.fetched)
            file.ran.append(name)

    def _finish(self, file: _File, job: Job, limits: dict[str, int]) -> Fetched:
        """The last checks, and the file as it is sent. No plugin code may run after this."""
        fetched = check_output(check_file(file.fetched, file.folder, limits, "the pipeline"), limits)
        info = {**file.facts, "duration": pick_info(fetched.info)["duration"]}
        if file.tags:
            info["tags"] = file.tags
        info["source"] = file.source
        info["steps"] = file.ran
        return Fetched(path=fetched.path, ext=fetched.ext, info=info, size=fetched.size,
                       warnings=self._fitting(file.warnings, job))

    @staticmethod
    def _fitting(warnings: list[JobWarning], job: Job) -> list[JobWarning]:
        if len(warnings) > MAX_WARNINGS:
            log.info("Job %s: %d warnings; keeping the first %d", job.id, len(warnings), MAX_WARNINGS)
        return warnings[:MAX_WARNINGS]

    def _fallback(self, verdict: TryNext, name: str, given: Fetched | None, file: _File, limits: dict[str, int],
                  who: str) -> _File | None:
        """The file a source or step would settle for, or None when it gave none that can be used."""
        fallback = verdict.fallback
        if fallback is None:
            return None
        try:
            if not isinstance(fallback, Fetched):
                raise FetchFailed("error", f"{who} gave a {type(fallback).__name__}, not a Fetched")
            checked = check_file(fallback, file.folder, limits, who)
        except FetchFailed as e:
            log.warning("The fallback can't be used: %s", e.detail)
            return None
        kept = replace(file, fetched=replace(checked, info=dict(checked.info)), ran=list(file.ran),
                       warnings=list(file.warnings))
        kept.add_warnings(name, given, fallback)
        why = (clean_warning(JobWarning(verdict.code, verdict.reason), name)
               or clean_warning(JobWarning("fallback_used", verdict.reason or "a check turned this file down"), name))
        if why is not None:
            said = next((w for w in kept.warnings if (w.detail, w.origin) == (why.detail, why.origin)), None)
            if said is not None:  # the step gave its reason as a warning too
                kept.warnings.remove(said)
            kept.warnings.insert(0, said or why)  # first, so it is never the one cut
        return kept

    # --- the sources ---------------------------------------------------------

    def _files(self, job: Job, workdir: str, limits: dict[str, int], hunt: _Hunt) -> Iterator[_File]:
        """Each candidate's file in turn, fetched only when it is asked for. Raises FetchFailed when a source does."""
        for n, (name, source) in enumerate(self.sources, 1):
            if self._enough(hunt):
                return
            hunt.tried.append(name)
            log.debug("Job %s: trying source %s", job.id, name)
            if gives_candidates(source):
                yield from self._candidate_files(name, source, job, workdir, limits, hunt)
                continue
            file = self._single_file(name, source, job, os.path.join(workdir, f"source-{n}"), limits, hunt)
            if file is not None:
                yield file

    def _enough(self, hunt: _Hunt) -> bool:
        """Whether no new candidate may be started. The first always may."""
        if hunt.count == 0:
            return False
        if hunt.count >= self.max_candidates:
            log.info("Job %s: %d candidate%s tried, the most for one job", hunt.job_id, hunt.count,
                     "" if hunt.count == 1 else "s")
            return True
        if hunt.give_up_at is not None and self.clock() >= hunt.give_up_at:
            log.info("Job %s: half of the time for this job is gone; trying no other candidate", hunt.job_id)
            return True
        return False

    def _not_found(self, name: str, why: str, hunt: _Hunt) -> None:
        log.info("Job %s: %s did not find it%s", hunt.job_id, name, f" ({why})" if why else "")
        hunt.note(why)

    def _single_file(self, name: str, source: Any, job: Job, folder: str, limits: dict[str, int],
                     hunt: _Hunt) -> _File | None:
        """The one file of a source with only `fetch`. It always gets a link: for a search job, the one the YouTube
        search found."""
        if job.search:
            try:
                link = self._call("source", name, self.search.first, job, returns=str)
            except FetchFailed as e:
                if e.reason != "unavailable":
                    raise
                self._not_found(name, e.detail, hunt)
                return None
            if not url_allowed(link, job.allow_hosts):
                self._refuse(name, link, hunt)
                return None
            if self._enough(hunt):  # the search can take a while too
                return None
            job = replace(job, url=link)
        os.mkdir(folder, 0o700)
        try:
            fetched = self._call("source", name, source.fetch, job, folder, plugin_log("source", name))
        except (NotFound, TryNext) as e:
            self._not_found(name, str(e), hunt)
            shutil.rmtree(folder, ignore_errors=True)
            return None
        hunt.count += 1
        given, fetched = fetched, check_file(fetched, folder, limits, f"the source {name!r}")
        title = fetched.info.get("title")
        # No `page`: such a source may have found the audio anywhere, so only it can say where.
        file = _File(fetched, folder, name, job.url, f"{title or 'the file'} from {name}", facts=pick_info(fetched.info))
        file.add_warnings(name, given)
        return file

    def _candidate_files(self, name: str, source: Any, job: Job, workdir: str, limits: dict[str, int],
                         hunt: _Hunt) -> Iterator[_File]:
        plog = plugin_log("source", name)
        found = None
        try:
            try:
                found = self._call("source", name, lambda: iter(source.candidates(job, plog)), returns=object)
                while not self._enough(hunt):
                    candidate = self._call("source", name, lambda: next(found, _END), returns=object)
                    if candidate is _END:
                        return
                    if not isinstance(candidate, Candidate):
                        raise FetchFailed("error", f"the source {name!r} gave a {type(candidate).__name__}, not a "
                                                   "Candidate")
                    if self._enough(hunt):  # finding it can take a while too
                        return
                    file = self._candidate_file(name, source, candidate, job, workdir, limits, hunt, plog)
                    if file is not None:
                        yield file
            except (NotFound, TryNext) as e:  # from candidates(): nothing (more) to offer
                self._not_found(name, str(e), hunt)
        finally:
            if hasattr(found, "close"):
                try:
                    with public_addresses_only(self.local_hosts):
                        found.close()
                except Exception:
                    log.debug("Closing the candidates of %s failed", name, exc_info=True)

    def _candidate_file(self, name: str, source: Any, candidate: Candidate, job: Job, workdir: str,
                        limits: dict[str, int], hunt: _Hunt, plog: logging.Logger) -> _File | None:
        """Fetch one candidate, or return None when it is dropped."""
        hunt.count += 1
        if not url_allowed(candidate.url, job.allow_hosts):  # before anything is fetched from it
            self._refuse(name, candidate.url, hunt)
            return None
        label = f"candidate {hunt.count} ({candidate.title or candidate.url})"
        log.info("Job %s: candidate %d, from %s: %s (%s) by %s, %s", job.id, hunt.count, name, candidate.title or "?",
                 clock(candidate.duration), candidate.channel or "?", candidate.url)
        folder = os.path.join(workdir, f"candidate-{hunt.count}")
        os.mkdir(folder, 0o700)
        try:
            fetched = self._call("source", name, source.fetch_candidate, candidate, job, folder, plog)
        except (NotFound, TryNext) as e:
            kept = None
            if isinstance(e, TryNext):
                blank = _File(Fetched("", "", {}), folder, name, candidate.url, label, page=candidate.url)
                kept = self._fallback(e, name, None, blank, limits, f"the source {name!r}")
            if kept is not None:
                kept.doubt = f"{name}: {e}"
                return self._with_page(kept, job)
            log.info("Job %s: dropped %s: %s", job.id, label, e)
            hunt.note(str(e))
            shutil.rmtree(folder, ignore_errors=True)
            return None
        given, fetched = fetched, check_file(fetched, folder, limits, f"the source {name!r}")
        file = _File(fetched, folder, name, candidate.url, label, page=candidate.url)
        file.add_warnings(name, given)
        return self._with_page(file, job)

    def _with_page(self, file: _File, job: Job) -> _File:
        """The steps see the page the site will be told; what the source said of it is remembered before they run."""
        file.fetched.info = {**file.fetched.info, "webpage_url": self._page(file, file.fetched.info, job)}
        file.facts = pick_info(file.fetched.info)
        return file

    @staticmethod
    def _page(file: _File, info: dict[str, Any], job: Job) -> Any:
        """What `webpage_url` says. For a search job's candidate always the link that was picked (docs/api.md), which is
        the one that passed the allowlist; for a job with a link, the source may name the page behind it."""
        return file.page if file.page and job.search else info.get("webpage_url") or file.page

    def _refuse(self, name: str, link: object, hunt: _Hunt) -> None:
        log.warning("Job %s: refusing a link from %s that is not on the allowlist: %.200r", hunt.job_id, name, link)
        hunt.note("the link is not an https link to an allowed site", refused=True)

    # --- calling a plugin ----------------------------------------------------

    def _call(self, kind: str, name: str, method: Callable[..., Any], *args: Any, returns: type = Fetched) -> Any:
        """Run one plugin call under the private-address guard, and turn anything unexpected into a failure. NotFound
        (sources only) and TryNext go through."""
        try:
            with public_addresses_only(self.local_hosts):
                result = method(*args)
        except TryNext:
            raise
        except NotFound:
            if kind == "source":
                raise
            raise FetchFailed("error", f"the step {name!r} raised NotFound, which only sources may") from None
        except FetchFailed as e:
            if e.reason not in REASONS:
                raise FetchFailed("error", f"{name}: {e.reason}: {e.detail}") from None
            raise
        except Exception as e:
            log.exception("The %s %r failed", kind, name)
            raise FetchFailed("error", f"{kind} {name}: {type(e).__name__}: {e}") from None
        if not isinstance(result, returns):
            raise FetchFailed("error", f"the {kind} {name!r} returned {type(result).__name__}, not a {returns.__name__}")
        return result


def names(info: dict[str, Any]) -> dict[str, str]:
    """The title, artist and album in a file's info, each as the site takes them; the ones it has."""
    return {k: text for k, limit in TAG_FIELDS.items() if (text := clean_name(info.get(k), limit))}


def clean_warning(warning: Any, who: str) -> JobWarning | None:
    """A warning as the site takes it, from the source or step `who`; None, and a line in the log, when it is malformed."""
    if (not isinstance(warning, JobWarning) or not isinstance(warning.code, str) or not isinstance(warning.detail, str)
            or not WARNING_CODE.fullmatch(warning.code)):
        log.info("Left out a malformed warning from %s: %.200r", who, warning)
        return None
    detail = " ".join("".join(ch if ch.isprintable() else " " for ch in warning.detail).split())[:WARNING_DETAIL]
    if not detail:
        log.info("Left out a warning without a text from %s: %s", who, warning.code)
        return None
    return JobWarning(warning.code, detail, who[:WARNING_FROM])


def check_file(fetched: Fetched, folder: str, limits: dict[str, int], who: str) -> Fetched:
    """The file must be a regular file (not a link) inside `folder`, not empty and within max_bytes."""
    path = fetched.path
    if not isinstance(path, str) or not path:
        raise FetchFailed("error", f"{who} returned no file")
    real = os.path.realpath(path)  # `folder` is a real path already; resolving it here would follow a link put in its place
    if os.path.commonpath([real, folder]) != folder or real == folder:
        raise FetchFailed("error", f"{who} returned a file outside the job's folder")
    try:
        st = os.lstat(path)
    except OSError:
        raise FetchFailed("error", f"{who} returned a file that does not exist") from None
    if not stat.S_ISREG(st.st_mode):
        raise FetchFailed("error", f"{who} returned something that is not a plain file")
    if st.st_size == 0:
        raise FetchFailed("error", f"{who} returned an empty file")
    if st.st_size > limits["max_bytes"]:
        raise FetchFailed("too_big", f"{st.st_size} bytes is more than the limit of {limits['max_bytes']} bytes")
    ext = fetched.ext.lower() if isinstance(fetched.ext, str) else ""
    info = fetched.info if isinstance(fetched.info, dict) else {}
    return Fetched(path=path, ext=ext, info=info, size=st.st_size)


def check_output(fetched: Fetched, limits: dict[str, int]) -> Fetched:
    """The last checks before upload: the type is one the site takes, and the length is within the limit."""
    if fetched.ext not in SITE_EXTS:
        raise FetchFailed("error", f"the file type {fetched.ext or '(none)'!r} is not one the site takes "
                                   f"({', '.join(SITE_EXTS)})")
    duration = fetched.info.get("duration")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > limits["max_seconds"]:
        raise FetchFailed("too_long", f"{duration:.0f} s is longer than the limit of {limits['max_seconds']} s")
    return fetched


def build_pipeline(config: FetcherConfig | None = None, *, cache_dir: str | None = None,
                   fetcher: Callable[..., Fetched] = fetch, sidecar_wait_s: float = START_WAIT_S) -> Pipeline:
    """Start every configured source and step. Any problem is a ConfigError, raised at start; a sidecar has
    `sidecar_wait_s` to be there."""
    from .builtin import YtDlpSource

    config = config or FetcherConfig()
    sources = []
    search = SongSearch(cache_dir)  # one for all sources, so a job searches YouTube once at most
    with public_addresses_only(config.local_hosts):
        sidecars = start_sidecars(config, sidecar_wait_s)
        for name in config.sources:
            options = config.options_for(name)
            sidecar = pick_sidecar("source", name, options, sidecars)
            if sidecar is not None:
                plugin = SidecarSource(name, sidecar, config.max_candidates)
            elif name == "yt-dlp":
                # Allow non-SITE_EXTS originals (such as .aiff) only when a step other than `copy` may convert them.
                plugin = YtDlpSource(options, fetcher=fetcher, cache_dir=cache_dir, search=search,
                                     max_candidates=config.max_candidates,
                                     allow_other_ext=any(s != "copy" for s in config.steps))
            else:
                plugin = make_plugin("source", name, options)
            sources.append((name, plugin))
        steps = []
        for name in config.steps:
            options = config.options_for(name)
            sidecar = pick_sidecar("step", name, options, sidecars)
            steps.append((name, make_plugin("step", name, options) if sidecar is None else SidecarStep(name, sidecar)))
        check_sidecars(sidecars, sidecar_wait_s)
    return Pipeline(sources=sources, steps=steps, local_hosts=config.local_hosts,
                    max_candidates=config.max_candidates, search=search, sidecars=sidecars)
