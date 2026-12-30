# Notes for agents

Rules for anyone changing this repository, Claude and OpenAI Codex included. The repository is public.

## What this repository is

The tastr-sorceress helper: a Python package and Docker image that fetches audio from music links for one person's
account on a Tastr site. The only interface to the site is the HTTP API in [docs/api.md](docs/api.md).

- Don't mention private trackers, ticket numbers, or the Tastr app's internals beyond what docs/api.md says, in
  code, commits, pull requests, comments or docs. Describe the work instead.
- Never copy code, data, history or notes from the app's repository into this one.
- docs/api.md is shared with the site. Don't change the HTTP contract here alone; a change needs the site to change
  with it.

## Pull requests

- Open every pull request against `main`. Don't merge, tag, publish images by hand or change repository settings;
  say in the pull request what the owner needs to do.
- A review that seems hung gets one nudge, then goes to the owner. Codex usually reviews within about 2 minutes. If
  a review you are waiting on hasn't come 15 minutes after the push or the request, comment once on the pull request
  to ask again (`@codex review` for Codex). If it still hasn't come 15 minutes after that, tell the owner which pull
  request and reviewer it is, and don't ask the reviewer again.
- Run the tests before pushing: `python -m pip install -e '.[test]'` then `python -m pytest -q`. Never skip, weaken
  or delete a test to get a green run.
- Never commit secrets, keys, tokens or real people's emails. Tests use made-up keys and example.com addresses.
- Before pushing, check that `origin` is `TastrHq/tastr-sorceress`.

## Writing

- Write every text people read (docs, the README, error and log messages, release notes, pull request text) with the
  `writing-clearly-and-concisely` skill. Claude Code lists it among its skills, other agents find it in the shared
  skills folder (`.agents/skills`), and the original is in
  [softaworks/agent-toolkit](https://github.com/softaworks/agent-toolkit). If you can't load it, write plain words in
  short full sentences and say so in the pull request.

## Rules for the helper

The person can change how their helper fetches with a config file: other sources, and steps that run on the file
before upload ([README](README.md#customising-your-fetcher)). Custom sources and steps are that person's own opt-in,
on their own machine and their own responsibility. The rules below describe what the helper does by default, and the
guardrails that hold whatever the config says.

By default, with no config file:

- It talks only to the configured Tastr site (`TASTR_URL`, https only; the one exception is the Tastr app on the
  same machine, below) and the music sites it fetches from: no
  storage, compute or telemetry services, no redirects followed on calls to the site, no connections from a fetch
  to private or local addresses (yt-dlp may follow the music sites' redirects to their media hosts), no open ports.
- It fetches with the built-in `yt-dlp` source only, limited to the extractors for allowlisted sites (never the
  generic extractor), with no postprocessors and no ffmpeg. A search job (no link) runs yt-dlp's YouTube Music
  song search (music.youtube.com/search) and then its YouTube video search, with YouTube's extractors only, and looks up
  the page of at most two song results (their own links, through the same guard) to check their length and artist.
  When YouTube has no result left to try, and only if the site's list for the job names `archive.org`, it asks the Internet
  Archive's public search (standard library, same guard, short timeout, answer-size limit, no redirects, only the title's
  words sent) and looks up at most two items with yt-dlp's `archive.org` extractor alone (an item that is several files is
  skipped); YouTube then gives at most `max_candidates - 1` results so that this gets a turn. `[yt-dlp] archive = false`
  turns it off. This is part of the built-in source, not a plugin for a download service. Each
  link it picks goes through the allowlist like any other before it is fetched; one that is unavailable, live, too long or too big gives way to the next result (at most `max_candidates` per job, 3 by
  default), but a bot check stops the job. yt-dlp plugins stay off (`YTDLP_NO_PLUGINS`), whatever
  the config says.
- Nothing is kept but the key (an optional SoundCloud login file is supplied and mounted read-only by the person).
- The default image has no ffmpeg; a person who wants the `convert` step builds their own image (`examples/`).

Always, for every source and step, built-in or not (`tastr_sorceress/pipeline.py`, `worker.py`):

- The allowlist check comes first and is enforced locally as well as on the site: on the job's link before any source
  runs, and in the pipeline on every candidate a source offers and on the link the search found for a source with only
  `fetch`, before anything is downloaded from it.
- Candidates are tried one at a time, each in its own folder, with every check below; a dropped one's folder is deleted
  at once unless it holds the fallback. At most `max_candidates` (1 to 10) per job over all sources, and no new one once
  half of the job's lease is gone.
- Warnings (`Fetched.warnings`) go to the site only with a finished upload, only the accepted file's, and within the
  limits in docs/api.md. A malformed one is left out; a warning never fails a job.
- Installed plugins keep working: a source with only `fetch(job, workdir, log)` always gets a link in `job.url`, and
  steps are `run(fetched, job, log)`; both return a `Fetched`. Add to the interface, don't change it.
- What the helper logs during a job is sent to the site's job log (`joblog.py`): only the job thread's lines, never
  the key, best effort, and never in the way of the job.
- Every plugin call runs under the private-address guard; only hosts the person lists in `[network] local_hosts` are
  exempt, and never for yt-dlp itself.
- yt-dlp's curl_cffi requests resolve names inside libcurl, outside the guard's getaddrinfo: `curlguard.py` looks
  each host up through the guard, pins libcurl to that address and follows redirects itself. Keep it that way.
- Before upload the file is re-checked: a plain file inside the job's folder, within `max_bytes`, within
  `max_seconds` when the length is known, and a type the site takes. Only the info fields in docs/api.md are sent, and
  all but the length as the source read them from the page: a step can't change them. What a step calls the song goes
  beside them, as `tags`.
- Temporary files are deleted after every job, whatever the outcome; only the `copy` step's folder keeps anything.
- An optional `[soundcloud]` login (`cookies`, `oauth_token` or `oauth_token_file`) stays on the person's machine: it is
  passed only to yt-dlp for `soundcloud.com` links (never for other sites or searches), cookies files are read into
  memory and filtered to `soundcloud.com` so read-only mounts are never written to, and credentials are never logged or
  passed to the Tastr site, plugins or sidecars.
- Plugins never get the key. Plugins are found only through the `tastr_sorceress.sources` and
  `tastr_sorceress.steps` entry points and loaded only when the config names them; a name that isn't installed
  stops the helper at start.
- A sidecar (`sidecar.py`, `shared.py`, `events.py`) is a program outside the helper that offers sources and steps over a Unix
  socket in a folder the two share. docs/sidecars.md is the contract with programs other people write: add to it, never change
  what a field means without a new version. A sidecar never gets the key, `TASTR_URL`, the job's id or another folder of the
  helper; what it is told is put together field by field. To the pipeline its source and step are like any other, with every
  check there is: the allowlist check on a candidate comes before the sidecar is asked to fetch it.
- `serve-plugins` (`serve.py`) is the other side: it offers installed plugins as a sidecar. It needs no key, site or config file
  and must never read any. A plugin does the same there as inside the helper (`tests/test_serve.py` compares the two), under
  the private-address guard too, and a call the helper gives up on is stopped with its programs.
- Nothing in a shared folder is trusted, since the sidecar can write there: files go in and out only through `shared.py`
  (open folder handles, no links followed, new files only, and everything after that uses the helper's own copy). Never open
  a path in there directly.
- The helper can't limit what a sidecar connects to. Say so wherever sidecars are described, and keep `network_mode: none`
  in the example.
- The package is standard library plus yt-dlp only; the image adds what yt-dlp itself needs (its default extras,
  curl_cffi for sites that need a browser's fingerprint, and Deno for YouTube). No new runtime dependencies without a good reason; add any with terms of their own to
  [NOTICE](NOTICE). Don't ship plugins for other download services in this repository; the example in `examples/`
  stays a local-folder example.
- Plain `http://` is only for the Tastr app on the same machine (`config.LOCAL_APP_HOSTS`: 127.0.0.1, localhost,
  host.docker.internal, with a port). Don't widen that list without the owner: the key travels in the clear there.
  `api.py` connects for it only to a loopback or private address and with no proxy; every other site stays https.
- Back off on errors; never hammer the site.
- Workflows: least-privilege `permissions:` per job, third-party actions pinned by full commit SHA, and never
  interpolate `${{ github.event.* }}` text into `run:`.
