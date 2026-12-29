# tastr-sorceress

A small helper you run in Docker on your own always-on hardware (a Raspberry Pi, a NAS, a Mac) that fetches the
audio of music links for your own account on a Tastr site.

## Why it exists

YouTube asks cloud servers to prove they're not bots, so a Tastr site can't reliably fetch a link itself. This
helper does the fetching from your home connection instead: you queue a link on the site, the helper picks it up,
fetches the audio with [yt-dlp](https://github.com/yt-dlp/yt-dlp) and uploads it to your account.

It talks only to your Tastr site's address and to the music sites it fetches from. It has no open ports and needs
no other accounts or services. The HTTP API it speaks is in [docs/api.md](docs/api.md).

## Setup (once)

1. Save [compose.yaml](compose.yaml) on the machine and set `TASTR_URL` to your Tastr site (for example
   `https://tastr.example.com`). Set `SORCERESS_NAME` to how you want the helper listed.
2. Start it:

   ```sh
   docker compose up -d
   ```

3. Read the pairing code it prints:

   ```sh
   docker compose logs sorceress
   ```

   You'll see something like:

   ```
   ================================================================
     Pair this helper with your Tastr account:
       1. Open   https://tastr.example.com/bank/sorceress
       2. Enter  HXKM-4TQR
   ================================================================
   ```

4. Open the site's **/bank/sorceress** page while signed in and enter the code. The helper notices within a few
   seconds and starts taking your links. If the code runs out first, a new one appears in the logs.

The helper keeps its key in the `sorceress-data` volume. If you remove the helper on the site, it notices, forgets
the key and shows a new pairing code.

### Settings

| Variable         | Default    | Meaning                                                       |
| ---------------- | ---------- | ------------------------------------------------------------- |
| `TASTR_URL`      | (required) | Your Tastr site, `https://` only. Or the Tastr app on the same machine ([below](#with-the-tastr-app-on-the-same-mac)). |
| `SORCERESS_NAME` | host name  | How the helper is listed on the site.                          |
| `SORCERESS_DATA` | `/data`    | Where the key is kept (one file, mode 0600), and the optional config file. |
| `SORCERESS_TMP`  | `/tmp`     | Where audio waits while it's fetched and uploaded.             |
| `SORCERESS_CONFIG` | `<SORCERESS_DATA>/config.toml` | The optional config file ([below](#customising-your-fetcher)). |
| `SORCERESS_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`; wins over the config file. |

The compose file puts `/tmp` on a tmpfs, which lives in memory and is limited to 1.5 GB (a link may be up to 1 GB).
On a device with little memory, mount a folder on disk at `/tmp` instead, for example `- ./sorceress-tmp:/tmp` under
`volumes:` (make it writable for user 10001).

### Commands

`docker compose exec sorceress tastr-sorceress status` shows whether the helper is paired and the site accepts its
key. `tastr-sorceress unpair` deletes the key on the machine; also remove the helper on the site.

## Customising your fetcher

With no config file the helper does what this page describes: it fetches the link with yt-dlp and uploads the
audio as the music site serves it. A config file lets you change that: look somewhere else first (a music library
you already have, or a service on your own network), convert the file, keep a copy, or log more.

The file is TOML. Put it at `/data/config.toml` in the container, or anywhere and point `SORCERESS_CONFIG` at it.
With compose, mount it read-only next to the key:

```yaml
    volumes:
      - sorceress-data:/data
      - ./config.toml:/data/config.toml:ro
      - ./copies:/copies            # only for the copy step; make it writable for user 10001
```

Every key is optional. The helper checks the whole file when it starts and refuses to start on anything it doesn't
know, naming the problem, so a typo can't quietly change what it does. `tastr-sorceress status` shows the sources
and steps it will use.

```toml
# How much to log: debug, info (the default), warning or error. SORCERESS_LOG_LEVEL wins over this.
log_level = "info"

# Where to look for the audio, in order. A source that doesn't find the track hands over to the next;
# the first one that finds it wins. Built in: "yt-dlp". The default is ["yt-dlp"].
sources = ["yt-dlp"]

# What to do with the file once it's found, in order, before it's uploaded. Built in: "convert" and
# "copy". The default is none.
steps = ["convert", "copy"]

# How many finds to try for one job, over all sources, when a step turns one down as the wrong song or a
# search result can't be fetched. 1 to 10; the default is 3.
max_candidates = 3

# The copy step keeps a copy of every file in this folder, named after the track's title. It never
# writes outside the folder and never overwrites a file (a second copy gets " (2)" added).
[copy]
folder = "/copies"

# The convert step converts the file with ffmpeg, keeping its tags where the new format can hold them.
# format is flac, mp3, opus or m4a. ffmpeg isn't in the default image: see "Plugins and your own image".
[convert]
format = "flac"
# bitrate = "192k"   # for mp3, opus and m4a (defaults 192k, 160k, 192k); flac is lossless

# Which audio yt-dlp picks. Left out, it takes the best there is, which on YouTube is often Opus (a .webm
# file) that CDJs and rekordbox can't play. prefer = "m4a" asks for the best m4a (AAC) stream and falls
# back to the best audio if a track has none. Nothing is converted and ffmpeg isn't needed.
#
# A search job asks the Internet Archive (only an item that is one track) after YouTube, when YouTube has
# nothing left to try and your site's list names archive.org. archive = false turns that off.
# [yt-dlp]
# prefer = "m4a"
# archive = false

# Your own SoundCloud login, to fetch the artist's original download file (often WAV or FLAC) when a
# SoundCloud track has downloads enabled. Set at most one of cookies, oauth_token or oauth_token_file.
# Mount a Netscape cookies.txt file read-only; the helper reads only soundcloud.com cookies into memory
# and never writes the file back. Sent only to soundcloud.com, never logged, and never shared with the
# Tastr site, plugins or sidecars.
# [soundcloud]
# cookies = "/data/soundcloud-cookies.txt"
# oauth_token_file = "/run/secrets/soundcloud-oauth-token"
# oauth_token = "..."

# Hosts on your own network that a plugin may reach, such as a Lidarr or slskd server or a NAS.
# Everything else that resolves to a private or local address stays off limits, and yt-dlp never gets
# an exemption. "name" allows any port; "name:port" or "address:port" only that port.
[network]
local_hosts = ["lidarr.lan", "192.168.1.20:8686"]

# Options for a plugin, handed to it as they are. Only for names in sources or steps.
# [plugins.my-source]
# url = "http://lidarr.lan:8686"

# A program beside the helper that offers sources and steps: see "A container of their own" below.
# [sidecars.convert]
# folder = "/sidecars/convert"
```

A step that fails, or a source that fails in a way other than "not found", fails the job, and the site shows why. A
step can also turn a file down as the wrong song: then the helper tries the next find
([below](#when-a-find-is-the-wrong-song)).

### SoundCloud original files

Some SoundCloud tracks have artist-enabled downloads (often the original WAV or FLAC file), which SoundCloud only
serves to signed-in listeners. Without `[soundcloud]` in `config.toml`, the helper fetches SoundCloud's usual stream
and notes in the job log when a track has an original download available.

To fetch those original files with your own SoundCloud account, add a `[soundcloud]` table with one of:

- `cookies` — the absolute path to a Netscape `cookies.txt` file, mounted read-only (for example
  `- ./soundcloud-cookies.txt:/data/soundcloud-cookies.txt:ro`). On each SoundCloud fetch the helper reads the file
  into memory, strips every cookie that isn't for `soundcloud.com`, and hands yt-dlp an in-memory stream so the file on
  disk is never written to.
- `oauth_token_file` — the absolute path to a file holding your SoundCloud OAuth token (such as a Docker secret).
- `oauth_token` — your SoundCloud OAuth token directly in `config.toml`.

When a login is set, the helper prefers SoundCloud's original `download` format if it is a type the site takes (or any
type when the `convert` step is configured), and falls back to the usual stream otherwise. Your SoundCloud login
stays on your machine: it is sent only on `soundcloud.com` links (never for YouTube, Bandcamp, Mixcloud, Archive.org
or searches), never logged or printed by `status`, and never passed to the Tastr site, plugins or sidecars.

### Following a job

Everything the helper logs while it works on a job is also sent to the site, so the job's page under **Your
fetchers** shows each step: the job taken, what the search found, the format picked, the download at each quarter,
each part uploaded, and why it failed. With `SORCERESS_LOG_LEVEL=debug` (or `--verbose`) the helper logs, and
sends, more: yt-dlp's own output and each file's sha256. Only the job's own lines go; the key is never logged.

### Moments without a link

When you send a moment with no link to your fetchers (a Shazam capture, say), the site gives the helper a search
job instead: the song's title and artist (yours, if you corrected them), any extra words you added such as
"extended mix", and the track's length when it is known. The helper asks YouTube Music for the song's results first
(they are mostly the label's own uploads), then YouTube's video search, and lists every result in the job's log. If
YouTube Music fails or finds nothing, the video search decides alone. It skips results that are another version of the song (live, remix, cover, karaoke,
instrumental, acoustic, sped up, slowed, nightcore and the like), unless the song's title or your words ask for
it. Of the results within 10 seconds (or 5 %) of the track's length, it prefers an official upload (a YouTube
"Topic" channel, VEVO, or the artist's own channel), then one naming the artist, then one that isn't a lyric video,
then the closest length. When no result is that close, the job fails rather than saving the wrong version: add
words or a link and send it again. Without a known length it takes the first result with the title in it (an
official upload first). Then, because YouTube Music's results carry only a title and a link, it looks up the best song's own page (at most two
songs per job; a song whose title lacks the wanted title is not looked up) to learn its length, channel and artist, and
runs the same rules again. A song whose length is unknown, when the track's length is known, or that doesn't name the
artist in its title, channel, uploader or artist field, when an artist was given, is not used. If the lookup fails it
uses the video pick. Last it scores the song and that video out of 100 (title 50, artist 30, length 20, a little less
for a lyric video) and takes the song unless the video scores at least 12 points more. The link it picks passes the allowlist like any other.

When YouTube has no result left to try, and the site's list for the job names archive.org (an older site's doesn't),
the helper asks the Internet Archive's public search (no key) for items whose title has the song's words, and sends it
only those words. It keeps the items that are one track (an item with several files is skipped), that aren't another
version, and whose own page, looked up like a song's (at most two), has a length near the track's and names the artist.
So that a few YouTube results that fail can't use every try, YouTube gives at most `max_candidates - 1` results while
this is on. The Archive is fetched with yt-dlp's own Archive extractor alone. If its search fails, the job goes on as if
it had no such results. `[yt-dlp] archive = false` turns it off. The licence an item or a CC-licensed YouTube video
declares is passed to the site as `info.license` (the helper states what the source says and never decides one). The
Archive's [terms of use](https://archive.org/about/terms.php) limit use of its collection to noninfringing or fair use
and say a declared licence governs its item: what you fetch from it is yours to use as that licence and your law allow.

If that result can't be fetched (it is gone, live, too long or too big), the helper goes on to the next one by the same
rules. When YouTube asks it to prove it isn't a bot it stops, since the next result would meet the same question.

A search job can also carry upgrade hints: `exclude_urls` skips uploads the track already came from (matching variant
links for the same upload), and `prefer_quality = "lossless"` checks the Internet Archive before YouTube (when
`archive.org` is allowed) and prefers FLAC or WAV over lossy streams.

### When a find is the wrong song

A step can check the file and turn it down, for example because its length or its sound doesn't match the track. The
helper then drops that file and tries the next find: the next search result, then the next source. The job's log says
for each one what it was, its link and why it was dropped. It stops after `max_candidates` finds, or once half of the
time the site gives a job is gone, so there is time left to upload. If nothing better turned up, the first file a step
turned down but said may be used after all is taken, and the site shows the reason as a warning; if there is none, the job
fails and the site shows the reasons.

Put steps that check before `copy` and `convert`, or files that are turned down later are copied and converted too.
None of the built-in steps turns a file down; [`examples/plugin`](examples/plugin) has one that does.

### Warnings

A source or step can accept a file and still have a doubt about it: the artist in the file is another one, say, or some
tags couldn't be written. It adds a warning, and the site shows it with the finished upload. The helper sends at most
10 per job and also logs each one. The built-in sources and steps add none.

### What always holds

Whatever sources and steps you use, the helper keeps these rules, so a custom setup can't hurt your account or
your network by mistake:

- A link must pass the allowlist before anything is fetched from it: the job's own link before any source runs, and
  every link a source or the YouTube search comes up with. A source that searches for the song itself gets the title,
  artist, your extra words and length the site knows as hints.
- Before upload the file is checked again: it must be within the site's size and length limits, and a type the
  site takes (webm, m4a, mp4, opus, ogg, mp3, aac, flac or wav).
- The site is told what the source read from the page: its title, artist, uploader and link. A step can't change those,
  because the site uses them to check that the find is the song it asked for. Only the length is the final file's. The
  title, artist and album a step gives are sent beside them, with the step's name, and the site may name the song after them.
- Temporary files are deleted after every job. Only the copy step's folder keeps anything.
- Name lookups to private and local addresses are refused, except for the hosts in `local_hosts`. (Not in a sidecar, which is
  a program of its own.)
- Plugins never get the helper's key, and the site is told which source and steps handled each link.

### A container of their own

Sources and steps can run in a second container beside the helper, a *sidecar*. The official image then runs unchanged and
keeps updating itself, and the one with your key holds nothing else. The two share one folder and nothing else: the sidecar
never gets the helper's key or your site's address, only what is known about the song and, for a step, a copy of the file.

[`examples/sidecar`](examples/sidecar) is a complete one that converts files with ffmpeg and has no network at all:
its `compose.yaml` runs it beside the official image. [docs/sidecars.md](docs/sidecars.md) says how to set one up and how to
write your own, in any language. If you have a plugin in an image of your own already, `tastr-sorceress serve-plugins` in that
image [makes it a sidecar](docs/sidecars.md#serving-the-plugins-you-have), with nothing to rewrite.

**A sidecar that has internet access can also reach the devices on your home network.** The helper's own rule against that
holds inside the helper only, and it can't see what a sidecar connects to, nor whether its source fetched the link it was
given. Give one that needs no internet `network_mode: none`, and run only sidecars you have read or trust.

### Plugins and your own image

Other sources and steps come as Python packages that register themselves under the entry point groups
`tastr_sorceress.sources` and `tastr_sorceress.steps`; the helper loads only the ones your config names. The
interface is described in [`tastr_sorceress/plugins.py`](tastr_sorceress/plugins.py): a source either finds one file
(`fetch`) or offers several candidates in turn (`candidates` and `fetch_candidate`), and a step accepts a file, turns it
down for the next one (`TryNext`) or fails the job. [`examples/plugin`](examples/plugin)
is a small working one: a source that finds the track in a folder of music you already have, a step that fills
in the title and artist for the steps after it, and a step that turns down a file of the wrong length, with a `Dockerfile` that builds
your own image from the official one with the plugin and ffmpeg added. Rebuild your image whenever the official one updates.

A plugin runs inside the helper with the helper's permissions and could read its key, so install only plugins you have read
or trust; for one that brings its own programs, a sidecar is the better place, and `serve-plugins` runs it there unchanged.
The checks above keep mistakes away from the site and your network; they don't make a hostile plugin safe.

**You are responsible for what your own sources fetch.** This project ships only the yt-dlp source and an example
that reads your own files. It doesn't ship plugins for file-sharing networks or other download services, and
whether using one is legal where you live, and allowed by that service, is yours to check.

## Updating

YouTube changes often, so yt-dlp does too. The image is rebuilt weekly, and whenever a new yt-dlp has been out for
three days. That wait applies to everything the image takes from PyPI, so a bad release has time to be spotted and
pulled before it reaches your helper; when a site breaks and the fix can't wait, the image can be rebuilt sooner.
Every package in the image is locked with hashes (`image/requirements.lock`), and pip refuses anything that
differs. The tests run inside every image before it is published.
The site marks a helper as out of date when its yt-dlp is more than 30 days old. To update:

```sh
docker compose pull && docker compose up -d
```

Or let a tool such as [Watchtower](https://containrrr.dev/watchtower/) do it for you.

The image moved in December 2026 from `ghcr.io/pocketilmatto/tastr-sorceress` to `ghcr.io/tastrhq/tastr-sorceress`,
with the repository. The old name still pulls but gets no more updates: if your `compose.yaml` still says
`pocketilmatto`, change that line to the new name, then pull as above.

## Checking the image

Use only `ghcr.io/tastrhq/tastr-sorceress`, never a copy someone passes around: a changed helper holds your
key and could put any audio in your bank. Every image is built by GitHub Actions from this repository and comes
with a signed build provenance attestation. To check that an image you pulled was built here:

```sh
gh attestation verify oci://ghcr.io/tastrhq/tastr-sorceress:latest --repo TastrHq/tastr-sorceress
```

## With the Tastr app on the same Mac

The Tastr Mac app has no downloader of its own, so it uses a helper too: one that runs on the same Mac and pairs with
the app instead of a site. In the app, Settings > Fetchers shows the address to use under "On this Mac". Put it in
`TASTR_URL`:

```yaml
    environment:
      TASTR_URL: http://host.docker.internal:47815  # the address the app shows
```

Without Docker, the address is `http://127.0.0.1:47815`. Then start the helper as usual; it prints a code, and
you type it in the app's Settings > Fetchers. Links are fetched while the app is open, and wait while it is closed.
While the app is closed the helper asks again every 15 seconds or so, so it picks up soon after you open the app.

This is the only place the helper uses plain `http://`, and only because nothing leaves the machine:

- `http://` is taken only for `127.0.0.1`, `localhost` and `host.docker.internal`, with a port. Every other address
  must be `https://`, a machine on your home network included.
- When it connects, the name must resolve to this machine or a private address (Docker Desktop's address for its
  host is one). If a network's DNS answers with a public address, the helper doesn't connect, so the key never
  travels in the clear to another machine.
- It uses no proxy for the app, and follows no redirects, as with a site.

## What it can and can't do

- **One key, one person.** Pairing gives the helper a key that acts only for the account that confirmed it. With it,
  the helper can take that account's queued links, upload their audio and report back. It can't see or change
  anything else on the site, and the site only stores a hash of the key. Removing the helper on the site revokes the
  key at once.
- **An allowlist.** It only fetches `https://` links on youtube.com, youtu.be, music.youtube.com, soundcloud.com,
  bandcamp.com, mixcloud.com and archive.org (and their subdomains). It checks every link itself before doing anything, even
  though the site checks too, and yt-dlp is limited to the extractors for those sites, so it can't be pointed at any
  other web page. A search job runs yt-dlp's YouTube Music song search and YouTube video search (YouTube's extractors only) and fetches the result it
  picks after the same check; when YouTube has nothing left it may also ask the Internet Archive's public search with the
  song's title words, and fetch an item with yt-dlp's Archive extractor only.
- **Limits.** No playlists, no live streams, nothing longer than the site's limit (3 hours by default) or bigger than
  its size limit (1 GB by default). One link at a time.
- **No open ports.** It only makes outgoing HTTPS connections, to your Tastr site and to the music sites.
- **Never your home network.** A fetch, and every redirect it follows, is refused if a name points at a private,
  loopback or link-local address. That includes the requests where yt-dlp imitates a browser (with curl_cffi, which
  some sites such as Bandcamp require): the helper looks the address up and checks it, and curl uses only that address. Bandcamp links
  are fetched imitating Firefox (yt-dlp's `--impersonate firefox`).
- **Nothing kept.** Audio is deleted as soon as it's uploaded or fails; the only file it keeps is its key (plus any
  read-only config or SoundCloud login file you mount yourself, and the copy step's folder if you turn it on).
- **Hardened container.** It runs as a non-root user with a read-only root filesystem, no capabilities and
  `no-new-privileges`. No ffmpeg: audio stays in the format the music site serves (unless you build your own image
  for the convert step).

## Terms

YouTube's terms of service forbid downloading content except through download buttons or links YouTube itself
provides; other sites have their own terms. You run this helper on your own connection for your own account, and
you are responsible for what you fetch with it and for following the terms of the sites you fetch from.

## Development

```sh
python -m pip install -e '.[test]'
python -m pytest -q
```

The tests use a fake site and a fake yt-dlp; they don't touch the network (one convert test runs a real ffmpeg
when there is one). To run them inside the image the way the image workflow does:
`docker build --target test .` See [AGENTS.md](AGENTS.md) for the rules
for changes.

## Licence

MIT, see [LICENSE](LICENSE). The image also contains third-party software under its own terms; see [NOTICE](NOTICE).
