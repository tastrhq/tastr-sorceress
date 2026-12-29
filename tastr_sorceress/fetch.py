"""Checking links and fetching their audio with yt-dlp."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import logging
import os
import re
import socket
import stat
import threading
import time
from typing import Any, Iterable
from urllib.parse import urlsplit

from . import curlguard
from .config import ConfigError, SoundCloudAuth, is_valid_oauth_token
from .plugins import Fetched, FetchFailed  # defined with the plugin interface; still importable from here

os.environ.setdefault("YTDLP_NO_PLUGINS", "1")  # no yt-dlp plugins from the home folder or the working directory

log = logging.getLogger(__name__)

# The same list the site enforces (docs/api.md). A link must match it here AND the
# list the site sends with the job.
ALLOW_HOSTS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "soundcloud.com",
    "bandcamp.com",
    "mixcloud.com",
    "archive.org",
)

# yt-dlp extractor names (regexes, matched in full). The generic extractor, which
# would fetch from any web page, is never loaded.
EXTRACTORS = [r"youtube(:.+)?", r"soundcloud(:.+)?", r"bandcamp(:.+)?", r"mixcloud(:.+)?"]
# A link on archive.org loads this one extractor and no other (not even `web.archive:youtube`, which reads old
# YouTube pages from the Wayback Machine).
ARCHIVE_EXTRACTORS = [r"archive\.org"]


def extractors_for(url: str) -> list[str]:
    """The extractors yt-dlp may load for this link: the Internet Archive's alone for a link on archive.org, else the
    others. (The generic extractor is in neither.)"""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host == "archive.org" or host.endswith(".archive.org"):
        return list(ARCHIVE_EXTRACTORS)
    return list(EXTRACTORS)


# The file types the site takes (docs/api.md).
SITE_EXTS = ("webm", "m4a", "mp4", "opus", "ogg", "mp3", "aac", "flac", "wav")
# SoundCloud original downloads in order of preference when no step can convert another type (such as .aiff).
_SOUNDCLOUD_SITE_EXTS = ("flac", "wav", "m4a", "mp3", "opus", "ogg", "aac", "mp4", "webm")

MAX_COOKIES_BYTES = 1 << 20  # 1 MiB
MAX_TOKEN_FILE_BYTES = 16 * 1024  # 16 KiB
_HTTPONLY_PREFIX = "#HttpOnly_"
_NETSCAPE_HEADER = re.compile(r"#( Netscape)? HTTP Cookie File")
_COOKIE_EXPIRES = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_ORIGINAL_REGISTERED_ONLY = "original download format is only available for registered users"

DEFAULT_LIMITS = {"max_seconds": 10800, "max_bytes": 1 << 30, "part_bytes": 32 << 20}

INFO_FIELDS = ("id", "extractor", "title", "duration", "uploader", "artist", "webpage_url", "upload_date")
MAX_LICENSE = 300  # `info.license` (docs/api.md): a licence link or a short name
NAME_FIELDS = ("track", "album")  # the song and album, when the page names them apart from its title; else left out
MAX_NAME = 500

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_EXT = re.compile(r"^[a-z0-9]{1,10}$")


HOST_RE = re.compile(r"[a-z0-9.-]+")


def _match(host: str, entries: Iterable[str]) -> bool:
    for entry in entries:
        entry = str(entry).strip().lower().rstrip(".")
        if entry and (host == entry or host.endswith("." + entry)):
            return True
    return False


def is_soundcloud(url: str) -> bool:
    """Whether `url` is on soundcloud.com (or a subdomain of it)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    return bool(host) and _match(host, ["soundcloud.com"])


def load_soundcloud_cookies(path: str) -> io.StringIO:
    """Read a Netscape cookies.txt file into memory, keeping only comments/headers and cookies for soundcloud.com
    (and its subdomains). Returning a StringIO also ensures yt-dlp's save_cookies() never writes back to disk."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise ConfigError(f"[soundcloud] cookies file {path} can't be read: {e}") from None
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"[soundcloud] cookies file {path} is not a regular file")
    if st.st_size > MAX_COOKIES_BYTES:
        raise ConfigError(f"[soundcloud] cookies file {path} is larger than 1 MiB")
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_COOKIES_BYTES + 1)
    except OSError as e:
        raise ConfigError(f"[soundcloud] cookies file {path} can't be read: {e}") from None
    if len(raw) > MAX_COOKIES_BYTES:
        raise ConfigError(f"[soundcloud] cookies file {path} is larger than 1 MiB")
    text = raw.decode("utf-8", "replace").lstrip("\ufeff")
    if text.lstrip().startswith(("{", "[")):
        raise ConfigError(f"[soundcloud] cookies file {path} looks like JSON; export it in Netscape cookies.txt format")
    lines = text.splitlines()
    if not lines or not _NETSCAPE_HEADER.match(lines[0]):
        raise ConfigError(f"[soundcloud] cookies file {path} does not look like a Netscape cookies.txt file")
    kept: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            kept.append("")
            continue
        httponly = False
        if line.startswith(_HTTPONLY_PREFIX):
            httponly = True
            body = line[len(_HTTPONLY_PREFIX):]
        elif stripped.lower().startswith(_HTTPONLY_PREFIX.lower()):
            httponly = True
            body = stripped[len(_HTTPONLY_PREFIX):]
        elif stripped.startswith("#"):
            kept.append(line)
            continue
        else:
            body = line
        parts = body.split("\t")
        domain = parts[0].strip().lower().lstrip(".").rstrip(".") if parts else ""
        if not (domain and _match(domain, ["soundcloud.com"])):
            continue
        # Validate every field before passing to yt-dlp: yt-dlp's cookie loader prints malformed raw lines
        # straight to stderr (bypassing _YdlLogger), which would leak credentials.
        if (
            len(parts) != 7
            or parts[1].upper() not in ("TRUE", "FALSE")
            or not parts[2]
            or parts[3].upper() not in ("TRUE", "FALSE")
            or (parts[4] != "" and not _COOKIE_EXPIRES.fullmatch(parts[4]))
            or not parts[5]
            or any(not ch.isprintable() for ch in body.replace("\t", ""))
        ):
            raise ConfigError(
                f"[soundcloud] cookies file {path} has a malformed SoundCloud cookie entry on line {lineno}"
            )
        normalized = f"{_HTTPONLY_PREFIX}{body}" if httponly else body
        kept.append(normalized)
    return io.StringIO("\n".join(kept) + "\n")


def read_soundcloud_token(auth: SoundCloudAuth) -> str | None:
    """Return the SoundCloud OAuth token from `auth`, reading `oauth_token_file` if configured."""
    if auth.oauth_token is not None:
        return auth.oauth_token
    if auth.oauth_token_file is None:
        return None
    path = auth.oauth_token_file
    try:
        st = os.stat(path)
    except OSError as e:
        raise ConfigError(f"[soundcloud] oauth_token_file {path} can't be read: {e}") from None
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"[soundcloud] oauth_token_file {path} is not a regular file")
    if st.st_size > MAX_TOKEN_FILE_BYTES:
        raise ConfigError(f"[soundcloud] oauth_token_file {path} is larger than {MAX_TOKEN_FILE_BYTES // 1024} KiB")
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_TOKEN_FILE_BYTES + 1)
    except OSError as e:
        raise ConfigError(f"[soundcloud] oauth_token_file {path} can't be read: {e}") from None
    if len(raw) > MAX_TOKEN_FILE_BYTES:
        raise ConfigError(f"[soundcloud] oauth_token_file {path} is larger than {MAX_TOKEN_FILE_BYTES // 1024} KiB")
    token = raw.decode("utf-8", "replace").lstrip("\ufeff").strip()
    if not is_valid_oauth_token(token):
        raise ConfigError(f"[soundcloud] oauth_token_file {path} must hold a single token with no whitespace")
    return token


def check_soundcloud_auth(auth: SoundCloudAuth) -> None:
    """Check at startup that any file named in [soundcloud] exists, is readable and has the expected format."""
    if auth.cookies is not None:
        load_soundcloud_cookies(auth.cookies)
    elif auth.oauth_token_file is not None:
        read_soundcloud_token(auth)
    elif auth.oauth_token is not None:
        if not is_valid_oauth_token(auth.oauth_token):
            raise ConfigError("[soundcloud] oauth_token must be a non-empty token with no whitespace")


def _extract_soundcloud_cookie_secrets(cookies_stream: io.StringIO) -> tuple[str, ...]:
    """Pull out non-trivial oauth_token cookie values so yt-dlp logs can never leak them."""
    secrets: list[str] = []
    for line in cookies_stream.getvalue().splitlines():
        if line.startswith(_HTTPONLY_PREFIX):
            body = line[len(_HTTPONLY_PREFIX):]
        elif line.startswith("#") or not line.strip():
            continue
        else:
            body = line
        parts = body.split("\t")
        if len(parts) >= 7 and parts[5] == "oauth_token" and len(parts[6]) >= 4:
            secrets.append(parts[6])
    return tuple(secrets)


def _redact(text: str, secrets: Iterable[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def url_allowed(url: object, server_hosts: Iterable[str] | None = None) -> bool:
    """https only, no login or odd port, host equal to or under an allowed entry,
    on both this helper's list and the site's list for the job."""
    if not isinstance(url, str) or len(url) > 2048 or not url.isprintable() or " " in url or "\\" in url:
        return False  # a backslash is read as part of the host by some parsers and as a path by others
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if "@" in parts.netloc or not HOST_RE.fullmatch(host or "-"):
        return False
    if not host or not _match(host, ALLOW_HOSTS):
        return False
    if server_hosts is not None and not _match(host, server_hosts):
        return False
    return True


def clean_limits(raw: object) -> dict[str, int]:
    limits = dict(DEFAULT_LIMITS)
    if isinstance(raw, dict):
        for name in limits:
            value = raw.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                limits[name] = int(value)
    return limits


PRIVATE_REFUSED = "refused to connect to a private or local address"

_real_getaddrinfo = socket.getaddrinfo
# Guarded threads -> a stack of the (host, port) pairs each guard lets through; the innermost guard decides.
_guarded: dict[int, list[frozenset[tuple[str, str | None]]]] = {}
_guard_lock = threading.Lock()


def _exempt(host: object, port: object, local_hosts: frozenset[tuple[str, str | None]]) -> bool:
    if not local_hosts or not isinstance(host, str):
        return False
    name = host.strip().lower().rstrip(".").strip("[]")
    return (name, None) in local_hosts or (port is not None and (name, str(port)) in local_hosts)


def _public_only_getaddrinfo(host, *args, **kwargs):
    results = _real_getaddrinfo(host, *args, **kwargs)
    stack = _guarded.get(threading.get_ident())
    if not stack:
        return results
    port = args[0] if args else kwargs.get("port")
    if _exempt(host, port, stack[-1]):
        return results
    for family, _type, _proto, _canon, sockaddr in results:
        if family in (socket.AF_INET, socket.AF_INET6):
            addr = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
            if not addr.is_global:
                raise socket.gaierror(f"{PRIVATE_REFUSED} ({host})")
    return results


def _thread_guarded() -> bool:
    return bool(_guarded.get(threading.get_ident()))


@contextlib.contextmanager
def public_addresses_only(local_hosts: Iterable[tuple[str, str | None]] = ()):
    """While a fetch runs in this thread, refuse every connection whose name resolves to a private, loopback,
    link-local or otherwise non-public address. yt-dlp follows redirects to the sites' own media hosts (which
    differ from the link's host), so redirects can't simply be turned off; this guard makes sure no request or
    redirect from a fetch can reach the person's home network.

    `local_hosts` are (host, port) pairs the person listed in the config's [network] local_hosts (port None means
    any port): a plugin may reach those although they are private. Guards nest; the innermost one decides, so
    yt-dlp's own guard (with no exemptions) holds even inside a plugin's."""
    me = threading.get_ident()
    allowed = frozenset(local_hosts)
    curlguard.install(_thread_guarded)  # yt-dlp's browser-imitating requests (curl_cffi) resolve outside Python
    with _guard_lock:
        _guarded.setdefault(me, []).append(allowed)
        socket.getaddrinfo = _public_only_getaddrinfo
    try:
        yield
    finally:
        with _guard_lock:
            stack = _guarded.get(me, [])
            if stack:
                stack.pop()
            if not stack:
                _guarded.pop(me, None)


def map_error(message: str) -> str:
    """Turn a yt-dlp error message into one of the reasons in docs/api.md."""
    low = _ANSI.sub("", message).lower().replace("’", "'")
    if PRIVATE_REFUSED in low:
        return "not_allowed"
    if "not a bot" in low or ("sign in to confirm" in low and "age" not in low) or "http error 429" in low:
        return "bot_check"
    if "no suitable extractor" in low or "unsupported url" in low:
        return "not_allowed"
    if "larger than max-filesize" in low:
        return "too_big"
    if any(s in low for s in ("live event will begin", "premieres in", "premiere will begin", "currently live")):
        return "live"
    if "requested format is not available" in low:
        return "error"
    if any(
        s in low
        for s in (
            "unavailable",
            "not available",
            "removed",
            "private video",
            "video is private",
            "deleted",
            "does not exist",
            "terminated",
            "copyright",
            "http error 404",
            "http error 410",
            "no longer",
            "confirm your age",
            "age-restricted",
            "members-only",
            "join this channel",
            "geo restrict",
            "not found",
        )
    ):
        return "unavailable"
    return "error"


def clean_detail(message: str, *, redact: Iterable[str] = ()) -> str:
    text = _redact(_ANSI.sub("", message), redact).strip()
    if text.startswith("ERROR: "):
        text = text[7:]
    return text[:500]


class _TooBigError(Exception):
    pass


def _too_big_class():
    """The exception the progress hook raises. A DownloadCancelled subclass, so
    yt-dlp passes it straight up instead of retrying."""
    from yt_dlp.utils import DownloadCancelled

    class TooBig(DownloadCancelled, _TooBigError):
        msg = "the download is larger than the size limit"

    return TooBig


class _YdlLogger:
    def __init__(self, *, redact: Iterable[str] = ()):
        self._redact = tuple(s for s in redact if s)
        self.saw_original_login_warning = False

    def _clean(self, msg: str) -> str:
        return _redact(_ANSI.sub("", str(msg)), self._redact)

    def debug(self, msg: str) -> None:
        if not msg.startswith("[debug] "):
            log.debug("yt-dlp: %s", self._clean(msg))

    def info(self, msg: str) -> None:
        log.debug("yt-dlp: %s", self._clean(msg))

    def warning(self, msg: str) -> None:
        text = self._clean(msg)
        if _ORIGINAL_REGISTERED_ONLY in text.lower():
            self.saw_original_login_warning = True
        log.info("yt-dlp warning: %s", text)

    def error(self, msg: str) -> None:
        log.info("yt-dlp error: %s", self._clean(msg))


# Sites whose pages only answer a particular browser's fingerprint: every request for a link on one of them imitates
# that browser (yt-dlp's --impersonate), through curl_cffi and so through curlguard.py. Bandcamp serves Firefox's;
# without it yt-dlp only imitates a browser after a "Client Challenge" page, and picks Chrome.
IMPERSONATE = {"bandcamp.com": "firefox"}


def impersonate_for(url: str) -> str | None:
    """The browser to imitate for this link, or None."""
    host = (urlsplit(url).hostname or "").rstrip(".")
    for site, target in IMPERSONATE.items():
        if _match(host, [site]):
            return target
    return None


FORMATS = {None: "bestaudio/best", "m4a": "bestaudio[ext=m4a]/bestaudio/best"}  # [yt-dlp] prefer -> yt-dlp format
LOSSLESS_FORMAT = "bestaudio[ext=flac]/bestaudio[ext=wav]/bestaudio/best"


def soundcloud_format(prefer: str | None = None, *, allow_other_ext: bool = False,
                      prefer_quality: str | None = None) -> str:
    """Format selector for SoundCloud links when a login is configured: prefer the artist's original `download`
    format when available (and of a type the site takes, unless a step may convert it), falling back to the normal
    streaming choice without picking an unsupported `download` format."""
    base = LOSSLESS_FORMAT if prefer_quality == "lossless" else FORMATS[prefer]
    if allow_other_ext:
        return f"download/{base}"
    supported = "/".join(f"download[ext={ext}]" for ext in _SOUNDCLOUD_SITE_EXTS)
    fallback = "/".join(f"{part}[format_id!=download]" for part in base.split("/"))
    return f"{supported}/{fallback}"


def ydl_options(workdir: str, cache_dir: str | None, max_bytes: int, hook, impersonate: str | None = None,
                prefer: str | None = None, extractors: list[str] | None = None,
                prefer_quality: str | None = None, *, url: str | None = None,
                soundcloud_auth: SoundCloudAuth | None = None, allow_other_ext: bool = False) -> dict[str, Any]:
    redact: list[str] = []
    sc_extra: dict[str, Any] = {}
    fmt = LOSSLESS_FORMAT if prefer_quality == "lossless" else FORMATS[prefer]
    if soundcloud_auth is not None and url is not None and is_soundcloud(url):
        if soundcloud_auth.cookies is not None:
            cookie_stream = load_soundcloud_cookies(soundcloud_auth.cookies)
            sc_extra["cookiefile"] = cookie_stream
            redact.extend(_extract_soundcloud_cookie_secrets(cookie_stream))
            fmt = soundcloud_format(prefer, allow_other_ext=allow_other_ext, prefer_quality=prefer_quality)
        else:
            token = read_soundcloud_token(soundcloud_auth)
            if token:
                sc_extra["username"] = "oauth"
                sc_extra["password"] = token
                redact.append(token)
                fmt = soundcloud_format(prefer, allow_other_ext=allow_other_ext, prefer_quality=prefer_quality)
    options = _base_options(workdir, cache_dir, max_bytes, hook, extractors, logger=_YdlLogger(redact=redact))
    options["format"] = fmt
    options.update(sc_extra)
    if impersonate:
        from yt_dlp.networking.impersonate import ImpersonateTarget

        options["impersonate"] = ImpersonateTarget.from_str(impersonate)
    return options


def _base_options(workdir: str, cache_dir: str | None, max_bytes: int, hook,
                  extractors: list[str] | None = None, logger: _YdlLogger | None = None) -> dict[str, Any]:
    return {
        "format": "bestaudio/best",
        "noplaylist": True,
        "extract_flat": "in_playlist",  # never resolve playlist entries; playlists are refused
        "allowed_extractors": list(extractors or EXTRACTORS),
        "outtmpl": {"default": os.path.join(workdir, "audio.%(ext)s")},
        "paths": {"home": workdir, "temp": workdir},
        "postprocessors": [],  # no ffmpeg: keep the native audio format
        "fixup": "never",
        "overwrites": True,
        "writethumbnail": False,
        "writesubtitles": False,
        "writeinfojson": False,
        "skip_unavailable_fragments": False,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "progress_hooks": [hook],
        "cachedir": cache_dir or False,
        "quiet": True,
        "noprogress": True,
        "logger": logger or _YdlLogger(),
    }


def check_info(info: Any, limits: dict[str, int], server_hosts: Iterable[str] | None) -> None:
    if not isinstance(info, dict):
        raise FetchFailed("error", "yt-dlp returned nothing for this link")
    if info.get("_type") in ("playlist", "multi_video") or "entries" in info:
        raise FetchFailed("playlist", "the link is a playlist; send a link to a single track")
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        raise FetchFailed("live", "the link is a live stream")
    duration = info.get("duration")
    if isinstance(duration, (int, float)) and duration > limits["max_seconds"]:
        raise FetchFailed("too_long", f"{duration:.0f} s is longer than the limit of {limits['max_seconds']} s")
    size = info.get("filesize")
    if isinstance(size, int) and size > limits["max_bytes"]:
        raise FetchFailed("too_big", f"{size} bytes is more than the limit of {limits['max_bytes']} bytes")
    page = info.get("webpage_url")
    if page is not None and not url_allowed(page, server_hosts):
        raise FetchFailed("not_allowed", "the link leads to a site that is not on the allowlist")


def _describe(info: dict[str, Any]) -> None:
    """What yt-dlp found, and the format it is about to download, for the job's log."""
    duration = info.get("duration")
    log.info("Found [%s] %s by %s, %s long", info.get("extractor") or "?", info.get("title") or "?",
             info.get("artist") or info.get("uploader") or info.get("channel") or "?",
             f"{int(duration) // 60}:{int(duration) % 60:02d}" if isinstance(duration, (int, float)) else "?")
    fmt = info
    if isinstance(info.get("requested_formats"), list) and info["requested_formats"]:
        fmt = info["requested_formats"][0]
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if fmt.get("format_id") or fmt.get("acodec"):
        log.info("Format %s: %s, %s%s%s", fmt.get("format_id") or "?", fmt.get("ext") or "?",
                 fmt.get("acodec") or "?", f", {fmt['abr']:.0f} kbit/s" if isinstance(fmt.get("abr"), (int, float)) else "",
                 f", about {size / 1e6:.1f} MB" if isinstance(size, (int, float)) else "")


def clean_license(value: object) -> str | None:
    """A licence as the source states it (a link or a name), cut to MAX_LICENSE; None when there is none. Never guessed."""
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch.isprintable()).strip()
    return text[:MAX_LICENSE] or None


def clean_name(value: Any, limit: int = MAX_NAME) -> str | None:
    """A name on one line, without control characters and at most `limit` long; None for anything but a text."""
    if not isinstance(value, str):
        return None
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())[:limit].strip() or None


def pick_info(info: dict[str, Any]) -> dict[str, Any]:
    artist = info.get("artist")
    if not artist and isinstance(info.get("artists"), list):
        artist = ", ".join(str(a) for a in info["artists"])
    out: dict[str, Any] = {}
    licence = clean_license(info.get("license"))
    if licence:  # only what the site or the item itself says; left out when unknown
        out["license"] = licence
    out.update({name: text for name in NAME_FIELDS if (text := clean_name(info.get(name)))})
    for name in INFO_FIELDS:
        value = artist if name == "artist" else info.get(name)
        if isinstance(value, str):
            value = value[:1000]
        elif name == "duration" and isinstance(value, (int, float)) and not isinstance(value, bool):
            pass
        elif value is not None:
            value = str(value)[:1000]
        out[name] = value
    return out


def _download_format(info: dict[str, Any]) -> dict[str, Any] | None:
    if info.get("format_id") == "download":
        return info
    req = info.get("requested_formats")
    if isinstance(req, list):
        for fmt in req:
            if isinstance(fmt, dict) and fmt.get("format_id") == "download":
                return fmt
    return None


def _clear_soundcloud_auth_cache() -> None:
    """Clear yt-dlp's class-level SoundCloud Authorization header so rotated tokens/cookies always take effect
    and no credential outlives a fetch."""
    try:
        from yt_dlp.extractor.soundcloud import SoundcloudBaseIE
    except Exception:
        return
    headers = getattr(SoundcloudBaseIE, "_HEADERS", None)
    if isinstance(headers, dict):
        headers.pop("Authorization", None)


def fetch(
    url: str,
    limits: dict[str, int],
    workdir: str,
    *,
    server_hosts: Iterable[str] | None = None,
    cache_dir: str | None = None,
    ydl_class=None,
    prefer: str | None = None,
    prefer_quality: str | None = None,
    soundcloud_auth: SoundCloudAuth | None = None,
    allow_other_ext: bool = False,
) -> Fetched:
    """Fetch the audio of one link into `workdir`. Raises FetchFailed with a reason."""
    if not url_allowed(url, server_hosts):
        raise FetchFailed("not_allowed", "the link is not on the allowlist")
    from yt_dlp.utils import DownloadError

    if ydl_class is None:
        from yt_dlp import YoutubeDL as ydl_class

    TooBig = _too_big_class()
    max_bytes = limits["max_bytes"]
    state: dict[str, Any] = {"too_big": False, "shown": 0, "started": time.monotonic()}

    def hook(d: dict[str, Any]) -> None:
        for key in ("downloaded_bytes", "total_bytes"):
            value = d.get(key)
            if isinstance(value, (int, float)) and value > max_bytes:
                state["too_big"] = True
                raise TooBig()
        got, total = d.get("downloaded_bytes"), d.get("total_bytes") or d.get("total_bytes_estimate")
        if isinstance(got, (int, float)) and isinstance(total, (int, float)) and total > 0:
            quarter = min(4, int(got * 4 // total))  # a line at each quarter of the download
            if quarter > state["shown"]:
                state["shown"] = quarter
                speed = d.get("speed")
                log.info("Downloaded %d%% (%.1f of %.1f MB%s)", quarter * 25, got / 1e6, total / 1e6,
                         f", {speed / 1e6:.1f} MB/s" if isinstance(speed, (int, float)) and speed else "")

    on_soundcloud = is_soundcloud(url)
    sc_auth = soundcloud_auth if on_soundcloud else None
    try:
        options = ydl_options(
            workdir, cache_dir, max_bytes, hook, impersonate_for(url), prefer, extractors_for(url),
            prefer_quality=prefer_quality, url=url, soundcloud_auth=sc_auth, allow_other_ext=allow_other_ext,
        )
    except ConfigError as e:
        raise FetchFailed("error", str(e)) from None
    ydl_logger: _YdlLogger = options["logger"]
    redact = ydl_logger._redact
    if on_soundcloud:
        _clear_soundcloud_auth_cache()
    try:
        with public_addresses_only(), ydl_class(options) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except DownloadError as e:
                raise FetchFailed(map_error(str(e)), clean_detail(str(e), redact=redact)) from None
            check_info(info, limits, server_hosts)
            _describe(info)
            if on_soundcloud:
                dl = _download_format(info)
                if dl is not None:
                    log.info("Using SoundCloud original download (.%s)", dl.get("ext") or "?")
                elif sc_auth is None and (
                    ydl_logger.saw_original_login_warning
                    or (info.get("downloadable") and info.get("has_downloads_left"))
                ):
                    log.info("SoundCloud has an original download for this track; add a [soundcloud] login in config.toml to fetch it.")
            try:
                ydl.process_ie_result(info, download=True)
            except _TooBigError:
                state["too_big"] = True
            except DownloadError as e:
                if not state["too_big"]:
                    raise FetchFailed(map_error(str(e)), clean_detail(str(e), redact=redact)) from None
    finally:
        if on_soundcloud:
            _clear_soundcloud_auth_cache()
    if state["too_big"]:
        raise FetchFailed("too_big", f"the download is larger than the limit of {max_bytes} bytes")

    files = [
        os.path.join(workdir, f)
        for f in os.listdir(workdir)
        if f.startswith("audio.") and not f.endswith((".part", ".ytdl", ".temp", ".tmp"))
    ]
    files = [f for f in files if os.path.isfile(f)]
    if not files:
        raise FetchFailed("error", "yt-dlp finished without writing a file")
    path = max(files, key=os.path.getsize)
    size = os.path.getsize(path)
    if size == 0:
        raise FetchFailed("error", "the download was empty")
    if size > max_bytes:
        raise FetchFailed("too_big", f"{size} bytes is more than the limit of {max_bytes} bytes")
    ext = path.rsplit(".", 1)[-1].lower()
    if not _EXT.match(ext):
        raise FetchFailed("error", "the download has an unexpected file type")
    log.info("Downloaded %.1f MB (.%s) in %.1f s", size / 1e6, ext, time.monotonic() - state["started"])
    return Fetched(path=path, ext=ext, info=pick_info(info), size=size)
