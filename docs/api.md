# tastr-sorceress API contract, v1 (2026-11-25; job log and search jobs 2026-11-26; body sizes 2026-12-03; the app on the same machine 2026-12-07; warnings 2026-12-20; page facts and song names 2026-12-21; upgrade hints 2026-12-29)

The HTTP contract between a Tastr site and this helper. The site implements the same contract, so change it only
together with the site.

## Basics
- Base URL: `https://<tastr host>/pub/sorceress/v1`. Routes under `/pub/` are public; auth is the helper key.
- **The Tastr app on the same machine** is the one base URL over plain http: `http://127.0.0.1:<port>`,
  `http://localhost:<port>` or `http://host.docker.internal:<port>` (the app's fetcher port; it shows the address).
  The app binds that port on 127.0.0.1 only, answers nothing there but these routes (404 `not_found` for the rest),
  and answers only to those three Host names (400 `unknown_host` for others). The helper takes `http://` for no
  other host, connects only when the name resolves to a loopback or private address, and uses no proxy. The routes,
  keys and pairing are the same; the person types the code in the app's Settings, so the helper names the app
  instead of printing `confirm_path` as a link. A helper on another machine can't pair with the app.
- Helper auth: `Authorization: Bearer <key>` on everything except `pair/*`. Key = 32 random bytes, urlsafe base64,
  prefixed `sor_`. Server stores only sha256(key). Unknown or revoked key -> 401 `{"error":"unpaired"}`; the helper
  stops, deletes its key and starts pairing again. A person the site's admin has switched off -> 403
  `{"error":"not_allowed"}` on every keyed route; the helper keeps its key and asks again much later (it works once
  they are switched back on).
- Every link the site queues passes its allowlist, which also refuses a backslash, whitespace or control characters
  anywhere, a host with characters other than letters, digits, dots and hyphens, userinfo, and ports other than 443.
  The helper checks the same.
- JSON in and out (except part bodies). Errors: `{"error": "<code>", "detail": "<sentence>"}`.
- A request with a body states its `Content-Length`; bodies are never chunked. A JSON body is at most 64 KiB, or
  512 KiB on `/jobs/<id>/log` (a part's own limit is `part_bytes`). A site may answer a larger body with 413
  `{"error":"body_too_large"}`, and a body with no stated size with 411 `{"error":"length_required"}`, before it
  reads any of it. The helper's own calls fit; its tests check the fullest of them.
- Off unless the site has helpers switched on: then every route answers 404.
- User-Agent: `tastr-sorceress/<version>`.

## Pairing (device-code flow)
1. `POST /pair/start` `{"name": "Pi in the hall", "version": "0.1.0"}` ->
   `{"pairing_id": "...", "poll_secret": "...", "code": "HXKM-4TQR", "expires_s": 600, "confirm_path": "/bank/sorceress"}`.
   Code: 8 chars from `ABCDEFGHJKLMNPQRSTUVWXYZ23456789`, shown as XXXX-XXXX. Rate limit: 10 starts per IP per hour (429).
2. The person, signed in, enters the code on the site's `confirm_path` page (and may rename the helper there). The
   site refuses an unknown or expired code, and refuses people its admin hasn't allowed to pair.
3. Helper polls `POST /pair/poll` `{"pairing_id", "poll_secret"}` every 3 s ->
   202 `{"state": "waiting"}` | 200 `{"state": "paired", "key": "sor_...", "helper_id": "..."}` (returned ONCE; the
   pairing row is then deleted) | 410 `{"state": "expired"}`.

The site's page lists the person's own helpers (name, created, last seen, version, yt-dlp version, out of date) and
can remove one, which revokes its key at once. The site's admin decides who may pair and can change limits per person.

## Jobs
- `GET /jobs/next?wait=25` -> long-poll up to `wait` s (max 25). 204 no job, or 200:
  A 204 may carry `Retry-After` (seconds): the site's quiet mode, when the key's owner hasn't used the site for a
  while (hosted only, for helpers whose heartbeat says 0.5.0 or later). The helper waits that long, at most 15
  minutes, before asking again; a 204 without it after less than a second waits 5 s. While the site restarts it may
  answer 503 with `Retry-After`; the helper waits that long and asks again.
  ```
  {"job_id": "...", "url": "https://www.youtube.com/watch?v=...", "search": false, "purpose": "moment|track|capture|upgrade",
   "lease_s": 900, "limits": {"max_seconds": 10800, "max_bytes": 1073741824, "part_bytes": 33554432},
   "allow_hosts": ["youtube.com", ...],
   "hints": {"title": "...", "artist": "...", "words": "...", "duration_s": 213,
             "exclude_urls": ["https://..."], "prefer_quality": "high|lossless"}}
  ```
  `hints` is optional, and so is each field in it: what the site knows about the track (the person's own title,
  artist and extra search `words` over a capture's), for helpers set up to search for a song (in a library or
  another service) instead of fetching the link. From 0.13.0 two more optional hints are defined: `exclude_urls`
  (a list of up to 20 printable `https://` links, at most 2048 characters each, that a search should skip — such as
  the upload the track already came from, matched by upload identity so variant URLs for the same upload are skipped)
  and `prefer_quality` (`"high"` or `"lossless"`, asking sources to prefer higher-quality or lossless audio; when
  `"lossless"` is set, the built-in `yt-dlp` source searches the Internet Archive before YouTube when `archive.org` is
  allowed, and prefers FLAC or WAV over lossy streams). Older helpers ignore both fields, and older sites omit them.
  The link is still the job and passes the allowlist first either way; a direct-link job (`"search": false`) is not
  blocked by `exclude_urls`.
  A **search job** has `"url": null` and `"search": true`: the site has no link, and the helper finds one by
  searching YouTube for `hints` (title required), preferring the result closest to `duration_s`; the link it picks
  then passes the allowlist like any other, and `done`'s `info.webpage_url` must be that link. The site gives search
  jobs only to helpers whose last heartbeat says version 0.2.0 or later.
  Taking a job leases it to this helper for `lease_s`; an expired lease returns the job to the queue (max 3 attempts, then failed).
  Only the key owner's jobs are ever returned.
- Server allowlist = helper allowlist (both enforce; https only; host equals or ends with "." + entry):
  `youtube.com, youtu.be, music.youtube.com, soundcloud.com, bandcamp.com, mixcloud.com, archive.org`.
  The site gives a helper `archive.org` in `allow_hosts` only when its heartbeat says 0.8.0 or later; a helper
  never offers a host its job's `allow_hosts` lacks. From 0.8.0, a search job may end with an item from the Internet
  Archive when YouTube has nothing usable left, so its `info.webpage_url` can be an `https://archive.org/details/...` link.
- `PUT /jobs/<id>/parts/<n>` (n = 1, 2, ...; body = raw bytes, `Content-Type: application/octet-stream`,
  `Content-Length` required, <= part_bytes; every part but the last >= 5 MiB, the storage's multipart minimum) ->
  200 `{"n": 1, "bytes": 33554432}`. 409 `not_your_job` / `lease_lost`; 413 `too_big` (part or running total > max_bytes; a total found over it once parts sent at the same time are recorded fails the job); 400 `bad_part` for a part number past what max_bytes can need.
  Re-sending part n replaces it. Each accepted part renews the lease for another `lease_s`. The server streams the body into a multipart upload; it never buffers a whole part.
- `POST /jobs/<id>/done` `{"parts": 3, "bytes": 81234567, "sha256": "<hex>", "ext": "webm|m4a|mp4|opus|ogg|mp3|aac|flac|wav",
  "info": {"id", "extractor", "title", "duration", "uploader", "artist", "webpage_url", "upload_date",
  "source", "steps", "license", "track", "album", "tags"}}` ->
  200 `{"deposit_id": "..."}`. 422 `size_mismatch` when bytes != sum of parts. The server completes the multipart
  upload and continues as for an uploaded file. sha256 is stored, not re-checked.
  `info.license` is optional and left out when the source states none: a licence link (https) or a short name, at
  most 300 characters, as the source (yt-dlp's extractor or the Internet Archive's item) gives it and never guessed.
  It is what the uploader declared, not something the helper or the site has checked. An old site ignores it.
  `id`, `extractor`, `title`, `uploader`, `artist`, `webpage_url`, `upload_date` and `license` are what the source read
  from the page the audio came from. From version 0.9.0 a step can't change them: the helper sends what the source said,
  whatever the steps return. A source leaves out what it doesn't know instead of repeating `hints`, and `extractor` and
  `id` are the music site's own (`youtube`, `<video id>`), never the tool's. `duration` is the length of the uploaded
  file. A site that compares a find with the song it asked for can rely on this only from a helper whose heartbeat says
  0.9.0 or later; before that a step could replace the title and artist with the names the site had asked for.
  From 0.10.0 three more, each optional and left out when unknown, so that the site can give the song a clean name.
  `info.track` and `info.album` (strings, at most 500 characters): the song and the album, when the page names them
  apart from its title, as YouTube Music does. `info.tags` (object): what a step says the song is, `{"title", "artist",
  "album", "from"}`, at most 500, 300, 500 and 40 characters; `from` is the step's name, and a name that is only what the
  page says is left out. The site may use `tags` for names, never as evidence that the find is right: a step may have
  taken them from the site's own `hints`. An old site ignores all three.
  `info.source` (string) names the source that found the audio (`yt-dlp` unless the person set up another) and
  `info.steps` (list of strings) the steps that ran on the file afterwards, in order; both are optional, short
  names from the helper's own config, for display.
  `warnings`, beside `info`, is optional and left out when there are none: what the person should know about an upload
  that is finished all the same. A list of at most 10 `{"code": "artist_mismatch", "detail": "<sentence>", "from": "..."}`.
  `code` matches `^[a-z0-9_]{1,40}$`; known are `degraded_tags`, `artist_mismatch`, `title_mismatch`
  and `duration_mismatch`, and others are allowed (this helper also sends `fallback_used`, when a check turned the file
  down but nothing better was found). `detail` is at most 300 characters. `from`, optional and at most 40, is the source
  or step that said it. The site cuts what is too long or too many and drops what is malformed: warnings never make it
  refuse a finished upload.
- `POST /jobs/<id>/failed` `{"reason": "bot_check|unavailable|too_long|too_big|not_allowed|live|playlist|error",
  "detail": "<= 500 chars>"}` -> 200. The server aborts the multipart upload and shows the reason on the page.
- `POST /jobs/<id>/log` `{"lines": [{"at": 1764195000.5, "level": "debug|info|warning|error", "step": "fetch",
  "text": "..."}]}` -> 200 `{"kept": n}`. What the helper logged while working on the job, shown on the person's
  Fetchers page beside the site's own lines. At most 50 lines a call; `text` is cut to 500 characters, `step` to 40.
  Accepted for a job leased to this helper, or done or failed by it in the last 10 minutes; else 409
  `not_your_job`. Best effort: the helper drops lines it can't send and stops sending on 404 or 409.
- `POST /heartbeat` `{"version": "0.1.0", "yt_dlp": "2026.11.23"}` every 5 min -> 200
  `{"min_version": "0.1.0", "latest_version": "0.1.0"}`; the page marks a helper out of date when yt-dlp is > 30 days old.

## Limits (defaults; per-person admin override)
20 jobs queued per person per UTC day (refused at queue time with 429 on the app route), 3 h and 1 GB per link,
a job queued 7 days without completing fails `helper_offline`. Fetched audio counts toward the storage cap.
