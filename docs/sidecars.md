# Sidecars, contract version 1

A sidecar is a program beside the helper that offers it sources and steps. A source looks for the song and fetches it; a step
gets the file, and says to use it as it is, to use a new one, or to try another find. It usually runs in a second container.
The helper's official image then runs unchanged and keeps updating itself, while the programs a source or step needs (ffmpeg,
a tagger) live in an image of their own.

[`examples/sidecar`](../examples/sidecar) is a small complete one, with one step. If you already have a
[plugin](../README.md#plugins-and-your-own-image), you don't need to write anything:
[`serve-plugins`](#serving-the-plugins-you-have) runs it as a sidecar.

## Setting one up

1. Give the two a folder they share, and nothing else. Both must run as the same user (10001 in the helper's image), and
   the folder must belong to it.
2. In the helper's `config.toml`, name the sidecar and that folder, and use its sources and steps like any other:

   ```toml
   steps = ["ffmpeg-convert"]

   [sidecars.convert]
   folder = "/sidecars/convert"   # each sidecar needs one of its own
   # timeout_s = 300              # how long one call may take: a search, a download or a step; 1 to 3600

   [plugins.ffmpeg-convert]       # the step's options, checked by the sidecar when the helper starts
   format = "flac"
   ```

[`compose.yaml`](../examples/sidecar/compose.yaml) in the example does this with a folder in memory. The folder holds the
file and the step's new one, so up to twice the site's size limit (2 GB by default) for a moment; most songs need a few MB.
On a small device use a folder on disk: make one that belongs to user 10001 with mode 0700 (on Linux
`sudo install -d -o 10001 -g 10001 -m 0700 ./convert`), and mount it in both. A plain Docker volume won't do: it belongs to
root, and the helper stops and says it can't write there.

Without Docker, start both programs as the same user with a folder of that user's. Both must run on the same system: a
helper in Docker on a Mac can't reach the socket of a program on the Mac itself.

**When a sidecar isn't there.** At its start the helper waits up to 60 seconds for its sidecars, then stops and says which
one is missing. Before it fetches anything for a job it asks again and waits up to 30 seconds, so a sidecar can be updated
at any time. If it doesn't come back, that job fails and says so when the sidecar has one of the job's steps. One that has
only sources is left out of that job, and your other sources get their turn.

## Serving the plugins you have

`tastr-sorceress serve-plugins` offers every plugin installed beside it as a sidecar. So your own image, the official one with
a plugin and its programs added, can move to the second container, and the official image takes over the first. The plugins
stay as they are.

```yaml
services:
  sorceress:
    image: ghcr.io/tastrhq/tastr-sorceress:latest
    # as in examples/sidecar/compose.yaml, with the shared folder:
    volumes:
      - sorceress-data:/data
      - ./config.toml:/data/config.toml:ro
      - plugins:/sidecars/plugins

  plugins:
    image: my-sorceress           # your image, built on the official one
    command: serve-plugins
    restart: unless-stopped
    networks: [plugins]           # or network_mode: none, if they need no internet
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    tmpfs:
      - /tmp:size=1g,mode=1777
    volumes:
      - plugins:/sidecar          # and nothing else: no /data, no TASTR_URL

networks:
  plugins:

volumes:
  sorceress-data:
  plugins:
    driver_opts: {type: tmpfs, device: tmpfs, o: "size=3g,uid=10001,gid=10001,mode=0700"}
```

In `config.toml`, add `[sidecars.plugins]` with `folder = "/sidecars/plugins"`. `sources`, `steps` and `[plugins.<name>]` stay
as they were. The container needs three settings at most, all from the environment: `SIDECAR_FOLDER` (`/sidecar`),
`SORCERESS_LOG_LEVEL` (`info`), and `SIDECAR_LOCAL_HOSTS`, the hosts on your own network that a plugin may reach, separated by
commas; `[network] local_hosts` in the helper's config doesn't count here.

What is different from a plugin inside the helper:

- A source needs `candidates()` and `fetch_candidate()`. One with only `fetch()` gets its link from the helper's own search,
  which a sidecar doesn't have; `serve-plugins` refuses it.
- `candidates()` is asked for all the finds the helper may try at once (`max_candidates`), not one at a time.
- A candidate's `source_data` must be plain JSON of at most 16 KiB. It comes back as JSON gives it: a tuple as a list.
  Keep what the download needs there: a candidate's `title` and `channel` come back on one line of at most 300 characters.
- `job.id` is always `sidecar`, and `job.limits` has no `part_bytes`.
- A type that isn't 1 to 10 of a-z and 0-9 counts as unknown.
- A step's file is called `in.` and its type, and its `info` has only the fields in [api.md](api.md), `None` when unknown.
- Each call runs in a process of its own, so nothing a plugin remembers in memory is there for the next call.
- When the helper gives up on a call, the plugin gets an exception wherever it is. Stop the programs you started in a
  `finally`; what is still running 10 seconds later is killed, but not a program in a session or process group of its own.

## What a sidecar can and can't do

It never gets the helper's key, the address of your Tastr site, the job's id, or any other folder of the helper. It gets
what is known about the song (title, artist, your search words, length, links to skip and quality preference if set, and the link if there is one), and a step also gets a
copy of the file.

What it says is checked like a plugin's: a link must pass the allowlist before the sidecar is asked to fetch it, a file must be
within the site's limits and of a type the site takes, and a step can't change what the source read from the page. A file comes
back only by its bare name in the call's folder, and only when it is a plain file; the helper copies it out and checks and
uploads the copy.

**The helper can't see what a sidecar connects to.** Its rule that nothing reaches your home network holds inside the helper
only. A sidecar with internet access can also reach the other devices on your home network, and can send what it gets
anywhere. Nor can the helper tell whether a source fetched the link it was given or something else. So:

- give a step that needs no internet `network_mode: none`, as in the example;
- give any other a network of its own, away from your other containers. That keeps it from those, not from your home network:
  Docker has no switch for "the internet but not my network";
- run only sidecars you have read or trust.

## The protocol

The sidecar listens on the Unix stream socket `plugin.sock` in the shared folder. For every call the helper connects, sends
one line of JSON and reads lines of JSON until the last one, `result` or `error`; then it closes the connection. Lines are
UTF-8, end with a newline and are at most 64 KiB. The helper sends nothing after its request.

- Ignore fields you don't know; the helper does the same. A change that would break either side gets a new `v`.
- `describe` may come at any time, also while another call runs. The other calls come one at a time.
- When the helper closes the connection before the last line, it has given up: stop the work and its programs.

### describe

What the sidecar offers, and whether its options are right.

```
> {"v": 1, "call": "describe", "sources": [], "steps": ["ffmpeg-convert"], "options": {"ffmpeg-convert": {"format": "flac"}}}
< {"event": "result", "versions": [1], "name": "ffmpeg-convert", "version": "1.0", "sources": [], "steps": ["ffmpeg-convert"]}
```

- `versions`: the versions of this contract the sidecar speaks. Answer `describe` with them whatever `v` says, so that the
  helper can say which side to update.
- `sources` and `steps` in the answer: their names, of lower-case letters, digits, `.`, `_` and `-`; leave out the one you have
  none of. A name the helper has built in (`yt-dlp`; `copy`, `convert`), or that an installed plugin or another sidecar also
  offers, stops the helper when the config uses it. Helpers before 0.12.0 use steps only.
- In the request, `sources` and `steps` are the ones the config uses, and `options` has the `[plugins.<name>]` table of each.
  Check those, and answer an `error` that names the mistake. All three are empty the first time the helper asks, when it doesn't
  know yet which names are whose. Helpers before 0.12.0 send `options` only, for steps.

Answer within 5 seconds.

### candidates

What a source would fetch for a job, best first. It downloads nothing yet.

```
> {"v": 1, "call": "candidates", "name": "my-source", "options": {}, "timeout_s": 300, "max_candidates": 3,
   "job": {"search": true, "url": null, "hints": {"title": "Song", "artist": "Artist", "words": "extended mix",
           "duration_s": 213, "exclude_urls": ["https://youtu.be/old12345678"], "prefer_quality": "lossless"},
           "limits": {"max_seconds": 10800, "max_bytes": 1073741824}, "allow_hosts": ["youtube.com"]}}
< {"event": "candidate", "url": "https://www.youtube.com/watch?v=abc", "title": "Song", "duration": 214, "channel": "Artist",
   "source_data": {"rank": 1}}
< {"event": "result"}
```

- `job.search` true: look for the song in `job.hints`, any of which can be missing (including `exclude_urls`, links
  the search should skip, and `prefer_quality`, `"high"` or `"lossless"`, from helpers 0.13.0 and later). False:
  `job.url` is the link to fetch, and usually the one candidate.
- `job.allow_hosts` is the site's list of hosts a link may be on; `null` when the site sent none. The helper refuses any other
  link, and one that isn't https.
- One `candidate` line for each find. `url` is where it would be fetched from. `title`, `duration` in seconds and `channel` are
  for the job's log and can be left out. `source_data` is yours, any JSON of at most 16 KiB: it comes back with `fetch`.
- `max_candidates` is the most the helper will try; it doesn't look at more.
- The last line is a `result`. `{"event": "result", "verdict": "next", "reason": "no result near 213 s"}` says why there is
  nothing (more). After an `error` the helper still tries the finds it got, and the job fails only if they are no good.

### fetch

One candidate, once its link has passed the allowlist.

```
> {"v": 1, "call": "fetch", "name": "my-source", "options": {}, "timeout_s": 300, "job": {...}, "folder": "call-5f0c9a1be2d34787",
   "candidate": {"url": "https://www.youtube.com/watch?v=abc", "title": "Song", "duration": 214, "channel": "Artist",
                 "source_data": {"rank": 1}}}
< {"event": "result", "path": "audio.m4a", "ext": "m4a", "info": {"id": "abc", "extractor": "youtube", "title": "Song",
   "uploader": "Artist", "duration": 213.4}}
```

- `job` is the same as for `candidates`. `folder` is a new, empty one in the shared folder; write the file there. The helper
  deletes it after the call.
- `path` and `ext` as for a step, below. `info` is what the page says about the song, with the fields of `info` in
  [api.md](api.md): leave out what it doesn't say, and never repeat the job's hints there, because the site compares the two.
- When this one can't be had: `{"event": "result", "verdict": "next", "reason": "the video is private"}`, and the helper takes
  the next. With a `code` and a `fallback`, as for a step, a file you doubt is used if nothing better turns up.
- An `error` fails the whole job. When you don't answer in time, the helper takes the next candidate.

### step

```
> {"v": 1, "call": "step", "name": "ffmpeg-convert", "options": {"format": "flac"}, "timeout_s": 300,
   "job": {"search": true, "url": "https://www.youtube.com/watch?v=abc", "hints": {"title": "Song", "artist": "Artist",
           "words": "extended mix", "duration_s": 213}, "limits": {"max_seconds": 10800, "max_bytes": 1073741824},
           "allow_hosts": ["youtube.com"]},
   "folder": "call-5f0c9a1be2d34787", "file": {"path": "in.m4a", "ext": "m4a", "info": {"title": "Song", "duration": 213.4},
           "warnings": [{"code": "weak_match", "detail": "Only the length fits.", "from": "my-source"}]}}
```

(One line; broken up here.) `folder` is in the shared folder and holds `file.path`, a copy that is the sidecar's to change.
Write new files there too. The helper deletes the folder after the call.

- `file.info` is what is known about the file, with the fields of `info` in [api.md](api.md); any can be missing.
- `file.warnings` are the doubts of the source and the steps before this one, at most 10. The helper has them already: send only
  new ones, as `warning` events. Helpers before 0.12.0 don't send this field, nor `job.allow_hosts`.
- `job.url` is the link the file came from, and `job.search` whether the helper searched for it. `job.hints` is the song the
  site asked for; any of its fields can be missing.
- `timeout_s`: after that the helper closes the connection and the job fails.

The last line is one of these:

```
< {"event": "result"}                                                             use the file as it is
< {"event": "result", "path": "out.flac", "ext": "flac"}                          use this new file
< {"event": "result", "verdict": "next", "reason": "Another artist: X",
   "code": "artist_mismatch", "fallback": {"path": "out.m4a", "ext": "m4a"}}      the wrong song: try the next find
< {"event": "error", "reason": "error", "detail": "the tagger stopped"}           fail the job
```

- `path` is a bare file name in the call's folder: no folder, no link. `ext` is its type without the dot, and belongs with it.
  It is `""` when the type isn't known: a later step must say it, or the job fails. Helpers before 0.12.0 refuse `""`.
- `info` (optional, beside `path` or without it): only the fields that change. `null` drops one. Give the new `duration` when
  the length changed, or `null` when you don't know it. `title`, `artist` and `album` say what the song is; the site gets them
  beside the page's own, with the step's name.
- `verdict` `next`: `reason` is a sentence for the person. `fallback` (optional) is what to use if nothing better turns up: `{}`
  for the file as it came, or a new one. Then the person sees `reason` as a warning with this `code`.
- `error`: `reason` is one of those in [api.md](api.md); use `error` when unsure.

## Events

Before the last line a sidecar may send these. A plugin that runs a tool can use the same lines on the tool's output, so one
convention fits both.

```
{"event": "progress", "phase": "convert", "message": "converting to flac", "percent": 40}
{"event": "log", "level": "info", "message": "Tagged by fingerprint: Artist - Song"}
{"event": "warning", "code": "degraded_tags", "detail": "No service recognized the song; its tags come from the file name."}
```

| Event | Fields | |
|---|---|---|
| `progress` | `message` or `phase` (at most 300 characters), `percent` (0 to 100, optional) | Any number. The helper puts the first in the job's log, then at most one every 10 seconds or 25 percent |
| `log` | `message` (at most 500 characters), `level` (`debug`, `info`, `warning` or `error`) | A line for the job's log, at most 200 a call. Helpers before 0.12.0 ignore it |
| `warning` | `code` (1 to 40 of a-z, 0-9 and _), `detail` (at most 300 characters) | A doubt about a file that can still be used. The person sees it if that file is used |
| `result` | what the call returns | The last line. Success |
| `error` | `reason`, `detail` (at most 500 characters) | The last line. Failure |

Unknown events are ignored. A line that isn't JSON goes to the helper's log at debug level.
