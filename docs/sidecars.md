# Sidecars, contract version 1

A sidecar is a program beside the helper that offers it steps: it gets a file, and says to use it as it is, to use a new
one, or to try another find. It usually runs in a second container. The helper's official image then runs unchanged and
keeps updating itself, while the programs a step needs (ffmpeg, a tagger) live in an image of their own.

[`examples/sidecar`](../examples/sidecar) is a small complete one. Sidecars offer steps only; a source is still an installed
plugin (see the [README](../README.md#plugins-and-your-own-image)).

## Setting one up

1. Give the two a folder they share, and nothing else. Both must run as the same user (10001 in the helper's image), and
   the folder must belong to it.
2. In the helper's `config.toml`, name the sidecar and that folder, and use its step like any other:

   ```toml
   steps = ["ffmpeg-convert"]

   [sidecars.convert]
   folder = "/sidecars/convert"   # each sidecar needs one of its own
   # timeout_s = 300              # how long one file may take, 1 to 3600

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
at any time; if it doesn't come back, that job fails and says so.

## What a sidecar can and can't do

It never gets the helper's key, the address of your Tastr site, the job's id, or any other folder of the helper. It gets a
copy of each file, its link, and what is known about the song: title, artist, your search words, length.

What it says is checked like a plugin's: its file must be within the site's limits and of a type the site takes, and it
can't change what the source read from the page. A file comes back only by its bare name in the call's folder, and only when
it is a plain file; the helper copies it out and checks and uploads the copy.

**The helper can't see what a sidecar connects to.** Its rule that nothing reaches your home network holds inside the helper
only. A sidecar with internet access can also reach the other devices on your home network, and can send what it gets
anywhere. So:

- give a step that needs no internet `network_mode: none`, as in the example;
- give any other a network of its own, away from your other containers. That keeps it from those, not from your home network:
  Docker has no switch for "the internet but not my network";
- run only sidecars you have read or trust.

## The protocol

The sidecar listens on the Unix stream socket `plugin.sock` in the shared folder. For every call the helper connects, sends
one line of JSON and reads lines of JSON until the last one, `result` or `error`; then it closes the connection. Lines are
UTF-8, end with a newline and are at most 64 KiB. The helper sends nothing after its request.

- Ignore fields you don't know; the helper does the same. A change that would break either side gets a new `v`.
- `describe` may come at any time, also while a step runs. Steps come one at a time.
- When the helper closes the connection before the last line, it has given up: stop the work and its programs.

### describe

What the sidecar offers, and whether its options are right.

```
> {"v": 1, "call": "describe", "options": {"ffmpeg-convert": {"format": "flac"}}}
< {"event": "result", "versions": [1], "name": "ffmpeg-convert", "version": "1.0", "steps": ["ffmpeg-convert"]}
```

- `versions`: the versions of this contract the sidecar speaks. Answer `describe` with them whatever `v` says, so that the
  helper can say which side to update.
- `steps`: their names, of lower-case letters, digits, `.`, `_` and `-`. A name the helper has built in (`copy`, `convert`), or
  that an installed plugin or another sidecar also offers, stops the helper when the config uses it.
- `options`: for each step the config uses, its `[plugins.<name>]` table. Check them, and answer an `error` that names the
  mistake. It is empty the first time the helper asks, when it doesn't know yet which steps are whose.

Answer within 5 seconds.

### step

```
> {"v": 1, "call": "step", "name": "ffmpeg-convert", "options": {"format": "flac"}, "timeout_s": 300,
   "job": {"search": true, "url": "https://www.youtube.com/watch?v=abc", "hints": {"title": "Song", "artist": "Artist",
           "words": "extended mix", "duration_s": 213}, "limits": {"max_seconds": 10800, "max_bytes": 1073741824}},
   "folder": "call-5f0c9a1be2d34787", "file": {"path": "in.m4a", "ext": "m4a", "info": {"title": "Song", "duration": 213.4}}}
```

(One line; broken up here.) `folder` is in the shared folder and holds `file.path`, a copy that is the sidecar's to change.
Write new files there too. The helper deletes the folder after the call.

- `file.info` is what is known about the file, with the fields of `info` in [api.md](api.md); any can be missing.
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
{"event": "warning", "code": "degraded_tags", "detail": "No service recognized the song; its tags come from the file name."}
```

| Event | Fields | |
|---|---|---|
| `progress` | `message` or `phase` (at most 300 characters), `percent` (0 to 100, optional) | Any number. The helper puts the first in the job's log, then at most one every 10 seconds or 25 percent |
| `warning` | `code` (1 to 40 of a-z, 0-9 and _), `detail` (at most 300 characters) | A doubt about a file that can still be used. The person sees it if that file is used |
| `result` | what the call returns | The last line. Success |
| `error` | `reason`, `detail` (at most 500 characters) | The last line. Failure |

Unknown events are ignored. A line that isn't JSON goes to the helper's log at debug level.
