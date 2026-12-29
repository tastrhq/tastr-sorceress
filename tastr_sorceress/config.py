"""Settings, read from the environment, and the optional config file that shapes the fetch pipeline."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import tomllib
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit


class ConfigError(ValueError):
    """A setting is missing or wrong."""


@dataclass(frozen=True)
class Settings:
    url: str  # the Tastr site, e.g. https://tastr.example.com (no trailing slash)
    name: str
    data_dir: str = "/data"
    tmp_dir: str = "/tmp"
    config_path: str = ""  # set by SORCERESS_CONFIG; empty means <data_dir>/config.toml, which may be missing
    log_level: str = ""  # set by SORCERESS_LOG_LEVEL; empty means the config file's, or info

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        log_level = (env.get("SORCERESS_LOG_LEVEL") or "").strip().lower()
        if log_level:
            check_log_level(log_level, "SORCERESS_LOG_LEVEL")
        return cls(
            url=check_site_url(env.get("TASTR_URL", "")),
            name=clean_name(env.get("SORCERESS_NAME") or socket.gethostname()),
            data_dir=env.get("SORCERESS_DATA") or "/data",
            tmp_dir=env.get("SORCERESS_TMP") or "/tmp",
            config_path=env.get("SORCERESS_CONFIG") or "",
            log_level=log_level,
        )


# The Tastr app on this machine: the only addresses reached over plain http. 127.0.0.1 and localhost are the machine
# itself; host.docker.internal is how a container reaches its host on Docker Desktop. The connection is also checked
# when it is made (api.py): it goes only to a loopback or private address, never a public one.
LOCAL_APP_HOSTS = ("127.0.0.1", "localhost", "host.docker.internal")
LOCAL_APP_HELP = ("the Tastr app on this machine: http://host.docker.internal:<port> from Docker, or "
                  "http://127.0.0.1:<port>")


def check_site_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ConfigError("TASTR_URL is not set (for example https://tastr.example.com)")
    try:
        parts = urlsplit(raw)
        port = parts.port  # raises ValueError on a bad port
    except ValueError as e:
        raise ConfigError(f"TASTR_URL is not a valid URL: {e}") from None
    if parts.scheme not in ("https", "http"):
        raise ConfigError("TASTR_URL must start with https://")
    if not parts.hostname:
        raise ConfigError("TASTR_URL has no host name")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ConfigError("TASTR_URL must be just the site's address, without a login, query or fragment")
    if parts.scheme == "http":
        # Plain http carries the key in the clear, so it is for this machine only, where nothing else is on the path.
        if parts.hostname.lower() not in LOCAL_APP_HOSTS:
            raise ConfigError(f"TASTR_URL must start with https://. Plain http:// is only for {LOCAL_APP_HELP}")
        if port is None or parts.path.strip("/"):
            raise ConfigError(f"TASTR_URL for the Tastr app is its address and port, nothing more ({LOCAL_APP_HELP})")
        return f"http://{parts.hostname.lower()}:{port}"
    return f"https://{parts.netloc}{parts.path}".rstrip("/")


def is_local_app(url: str) -> bool:
    """Whether a checked TASTR_URL is the Tastr app on this machine instead of a site."""
    return url.startswith("http://")


def clean_name(raw: str) -> str:
    name = "".join(ch for ch in raw if ch.isprintable()).strip()
    return name[:64] or "sorceress"


# --- the config file ---------------------------------------------------------

LOG_LEVELS = ("debug", "info", "warning", "error")
BUILTIN_SOURCES = ("yt-dlp",)
BUILTIN_STEPS = ("copy", "convert")
CONVERT_FORMATS = ("flac", "mp3", "opus", "m4a")

PREFER_CHOICES = ("m4a",)  # what [yt-dlp] prefer may name; leave it out for yt-dlp's own choice (often Opus)

DEFAULT_CANDIDATES = 3  # finds tried per job, over all sources
MAX_CANDIDATES = 10  # the most max_candidates may ask for

SIDECAR_SOCKET = "plugin.sock"  # where a sidecar listens, in the folder it shares with the helper
MAX_SOCKET_PATH = 103  # bytes: the longest path of a Unix socket on macOS (Linux takes 107)
SIDECAR_TIMEOUT_S = 300  # how long one call may take, unless the config says otherwise
MAX_SIDECAR_TIMEOUT_S = 3600

TOP_KEYS = ("log_level", "sources", "steps", "max_candidates", "copy", "convert", "yt-dlp", "soundcloud", "network", "plugins", "sidecars")
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
BITRATE_RE = re.compile(r"[1-9][0-9]{1,3}k")
LOCAL_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")
MAX_OAUTH_TOKEN = 4096


def is_valid_oauth_token(value: object) -> bool:
    """A non-empty printable SoundCloud OAuth token with no whitespace or control characters."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_OAUTH_TOKEN
        and value.isprintable()
        and not any(ch.isspace() for ch in value)
    )


@dataclass(frozen=True)
class SoundCloudAuth:
    """The person's own SoundCloud login, kept on this machine and sent only to soundcloud.com."""

    cookies: str | None = None
    oauth_token: str | None = None
    oauth_token_file: str | None = None

    def __repr__(self) -> str:
        if self.cookies is not None:
            return f"SoundCloudAuth(cookies={self.cookies!r})"
        if self.oauth_token_file is not None:
            return f"SoundCloudAuth(oauth_token_file={self.oauth_token_file!r})"
        if self.oauth_token is not None:
            return "SoundCloudAuth(oauth_token='***')"
        return "SoundCloudAuth()"


@dataclass(frozen=True)
class SidecarConfig:
    """A program beside the helper that offers sources and steps (sidecar.py)."""

    name: str
    folder: str  # shared with it; its socket is SIDECAR_SOCKET in there
    timeout_s: int = SIDECAR_TIMEOUT_S


@dataclass(frozen=True)
class FetcherConfig:
    """How this helper fetches: the sources to try, the steps to run, and their options. The defaults are what
    the helper does with no config file: yt-dlp alone, no steps."""

    log_level: str = "info"
    sources: tuple[str, ...] = ("yt-dlp",)
    steps: tuple[str, ...] = ()
    copy_folder: str | None = None
    convert_format: str | None = None
    convert_bitrate: str | None = None
    ytdlp_prefer: str | None = None
    ytdlp_archive: bool = True  # [yt-dlp] archive: false turns off the Internet Archive fallback in search jobs
    soundcloud: SoundCloudAuth | None = None
    max_candidates: int = DEFAULT_CANDIDATES
    # (host, port) pairs a plugin may reach although they resolve to private addresses; port None means any.
    local_hosts: frozenset[tuple[str, str | None]] = frozenset()
    plugins: dict[str, dict[str, Any]] = field(default_factory=dict)
    sidecars: tuple[SidecarConfig, ...] = ()

    def options_for(self, name: str) -> dict[str, Any]:
        """The options a source or step is started with."""
        if name == "copy":
            return {"folder": self.copy_folder}
        if name == "convert":
            return {"format": self.convert_format, "bitrate": self.convert_bitrate}
        if name == "yt-dlp":
            options: dict[str, Any] = {"prefer": self.ytdlp_prefer} if self.ytdlp_prefer else {}
            if not self.ytdlp_archive:
                options["archive"] = False
            if self.soundcloud is not None:
                options["soundcloud"] = self.soundcloud
            return options
        return dict(self.plugins.get(name, {}))


def check_log_level(value: object, where: str) -> str:
    if not isinstance(value, str) or value.lower() not in LOG_LEVELS:
        raise ConfigError(f"{where} must be one of {', '.join(LOG_LEVELS)}, not {value!r}")
    return value.lower()


def config_file_path(settings: Settings) -> tuple[str, bool]:
    """The config file's path, and whether it was set on purpose (then it must exist)."""
    if settings.config_path:
        return settings.config_path, True
    return os.path.join(settings.data_dir, "config.toml"), False


def load_fetcher_config(settings: Settings) -> FetcherConfig:
    """Read and check the config file. No file at the default path means the defaults."""
    path, required = config_file_path(settings)
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        if required:
            raise ConfigError(f"SORCERESS_CONFIG points to {path}, which does not exist") from None
        raw = {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from None
    except OSError as e:
        raise ConfigError(f"{path} can't be read: {e}") from None
    try:
        config = parse_fetcher_config(raw)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None
    if settings.log_level:
        config = replace(config, log_level=settings.log_level)  # the environment wins over the file
    return config


def parse_fetcher_config(raw: dict[str, Any]) -> FetcherConfig:
    """Check every key of a parsed config file. Anything unknown or of the wrong type is an error, so a typo
    can't silently fall back to the defaults."""
    unknown = sorted(set(raw) - set(TOP_KEYS))
    if unknown:
        raise ConfigError(f"unknown setting {unknown[0]!r}; the settings are {', '.join(TOP_KEYS)}")
    log_level = check_log_level(raw.get("log_level", "info"), "log_level")
    sources = _names(raw.get("sources", ["yt-dlp"]), "sources")
    if not sources:
        raise ConfigError("sources must name at least one source, for example [\"yt-dlp\"]")
    steps = _names(raw.get("steps", []), "steps")
    max_candidates = raw.get("max_candidates", DEFAULT_CANDIDATES)
    if type(max_candidates) is not int or not 1 <= max_candidates <= MAX_CANDIDATES:
        raise ConfigError(f"max_candidates must be a whole number from 1 to {MAX_CANDIDATES}, not {max_candidates!r}")
    copy = _table(raw, "copy", ("folder",))
    convert = _table(raw, "convert", ("format", "bitrate"))
    ytdlp = _table(raw, "yt-dlp", ("prefer", "archive"))
    soundcloud_table = _table(raw, "soundcloud", ("cookies", "oauth_token", "oauth_token_file"))
    network = _table(raw, "network", ("local_hosts",))
    plugins = _plugin_tables(raw.get("plugins", {}), sources, steps)

    copy_folder = None
    if "copy" in steps:
        copy_folder = copy.get("folder")
        if not isinstance(copy_folder, str) or not os.path.isabs(copy_folder):
            raise ConfigError("the copy step needs [copy] folder, an absolute path such as \"/copies\"")
    elif copy:
        raise ConfigError("[copy] is set but \"copy\" is not in steps")

    convert_format = convert_bitrate = None
    if "convert" in steps:
        convert_format = convert.get("format")
        if convert_format not in CONVERT_FORMATS:
            raise ConfigError(f"the convert step needs [convert] format, one of {', '.join(CONVERT_FORMATS)}")
        convert_bitrate = convert.get("bitrate")
        if convert_bitrate is not None:
            if convert_format == "flac":
                raise ConfigError("[convert] bitrate has no meaning for flac, which is lossless; remove it")
            if not isinstance(convert_bitrate, str) or not BITRATE_RE.fullmatch(convert_bitrate):
                raise ConfigError("[convert] bitrate must look like \"192k\"")
    elif convert:
        raise ConfigError("[convert] is set but \"convert\" is not in steps")

    ytdlp_prefer = None
    ytdlp_archive = True
    if ytdlp:
        if "yt-dlp" not in sources:
            raise ConfigError("[yt-dlp] is set but \"yt-dlp\" is not in sources")
        if "prefer" in ytdlp:
            ytdlp_prefer = ytdlp["prefer"]
            if ytdlp_prefer not in PREFER_CHOICES:
                raise ConfigError(f"[yt-dlp] prefer must be one of {', '.join(PREFER_CHOICES)}, not {ytdlp_prefer!r}")
        if "archive" in ytdlp:
            ytdlp_archive = ytdlp["archive"]
            if not isinstance(ytdlp_archive, bool):
                raise ConfigError("[yt-dlp] archive must be true or false")

    soundcloud: SoundCloudAuth | None = None
    if soundcloud_table:
        if "yt-dlp" not in sources:
            raise ConfigError('[soundcloud] is set but "yt-dlp" is not in sources')
        set_keys = [k for k in ("cookies", "oauth_token", "oauth_token_file") if k in soundcloud_table]
        if len(set_keys) > 1:
            raise ConfigError("[soundcloud] takes at most one of cookies, oauth_token or oauth_token_file")
        if "cookies" in soundcloud_table:
            cookies = soundcloud_table["cookies"]
            if not isinstance(cookies, str) or not cookies or not cookies.isprintable() or not os.path.isabs(cookies):
                raise ConfigError('[soundcloud] cookies must be an absolute path such as "/data/soundcloud-cookies.txt"')
            soundcloud = SoundCloudAuth(cookies=cookies)
        elif "oauth_token_file" in soundcloud_table:
            token_file = soundcloud_table["oauth_token_file"]
            if (not isinstance(token_file, str) or not token_file or not token_file.isprintable()
                    or not os.path.isabs(token_file)):
                raise ConfigError('[soundcloud] oauth_token_file must be an absolute path such as "/run/secrets/soundcloud-token"')
            soundcloud = SoundCloudAuth(oauth_token_file=token_file)
        elif "oauth_token" in soundcloud_table:
            token = soundcloud_table["oauth_token"]
            if not is_valid_oauth_token(token):
                raise ConfigError(
                    f"[soundcloud] oauth_token must be a non-empty token with no whitespace (at most {MAX_OAUTH_TOKEN} characters)"
                )
            soundcloud = SoundCloudAuth(oauth_token=token)

    return FetcherConfig(
        log_level=log_level,
        sources=sources,
        steps=steps,
        copy_folder=copy_folder,
        convert_format=convert_format,
        convert_bitrate=convert_bitrate,
        ytdlp_prefer=ytdlp_prefer,
        ytdlp_archive=ytdlp_archive,
        soundcloud=soundcloud,
        max_candidates=max_candidates,
        local_hosts=_local_hosts(network.get("local_hosts", [])),
        plugins=plugins,
        sidecars=_sidecars(raw.get("sidecars", {})),
    )


def _names(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where} must be a list of names, for example [\"yt-dlp\"]")
    for name in value:
        if not NAME_RE.fullmatch(name):
            raise ConfigError(f"{where}: {name!r} is not a valid name (lower-case letters, digits, . _ -)")
    if len(set(value)) != len(value):
        raise ConfigError(f"{where} names something twice")
    return tuple(value)


def _table(raw: dict[str, Any], name: str, keys: tuple[str, ...]) -> dict[str, Any]:
    table = raw.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{name} must be a table, [{name}]")
    unknown = sorted(set(table) - set(keys))
    if unknown:
        raise ConfigError(f"unknown setting {unknown[0]!r} in [{name}]; it takes {', '.join(keys)}")
    return table


def _plugin_tables(value: object, sources: tuple[str, ...], steps: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise ConfigError("plugins must be a table of tables, [plugins.<name>]")
    out: dict[str, dict[str, Any]] = {}
    for name, options in value.items():
        if name in BUILTIN_SOURCES or name in BUILTIN_STEPS:
            hint = f"; use [{name}]" if name in BUILTIN_STEPS else ""
            raise ConfigError(f"[plugins.{name}] is not for a built-in{hint}")
        if name not in sources and name not in steps:
            raise ConfigError(f"[plugins.{name}] is set but {name!r} is not in sources or steps")
        if not isinstance(options, dict):
            raise ConfigError(f"plugins.{name} must be a table, [plugins.{name}]")
        out[name] = options
    return out


def _sidecars(value: object) -> tuple[SidecarConfig, ...]:
    if not isinstance(value, dict):
        raise ConfigError("sidecars must be a table of tables, [sidecars.<name>]")
    out: list[SidecarConfig] = []
    for name, table in value.items():
        where = f"[sidecars.{name}]"
        if not NAME_RE.fullmatch(name):
            raise ConfigError(f"{where}: {name!r} is not a valid name (lower-case letters, digits, . _ -)")
        if not isinstance(table, dict):
            raise ConfigError(f"sidecars.{name} must be a table, {where}")
        unknown = sorted(set(table) - {"folder", "timeout_s"})
        if unknown:
            raise ConfigError(f"unknown setting {unknown[0]!r} in {where}; it takes folder, timeout_s")
        folder = table.get("folder")
        if not isinstance(folder, str) or not os.path.isabs(folder):
            raise ConfigError(f"{where} needs folder, the absolute path of the folder it shares with the helper")
        folder = os.path.normpath(folder)
        if len(os.fsencode(os.path.join(folder, SIDECAR_SOCKET))) > MAX_SOCKET_PATH:
            raise ConfigError(f"{where} folder is too long: with /{SIDECAR_SOCKET} it may have {MAX_SOCKET_PATH} bytes")
        if any(folder == other.folder for other in out):
            raise ConfigError(f"{where} folder is another sidecar's too; each needs its own")
        timeout_s = table.get("timeout_s", SIDECAR_TIMEOUT_S)
        if type(timeout_s) is not int or not 1 <= timeout_s <= MAX_SIDECAR_TIMEOUT_S:
            raise ConfigError(f"{where} timeout_s must be a whole number from 1 to {MAX_SIDECAR_TIMEOUT_S}, not {timeout_s!r}")
        out.append(SidecarConfig(name, folder, timeout_s))
    return tuple(out)


def _local_hosts(value: object) -> frozenset[tuple[str, str | None]]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError("[network] local_hosts must be a list of host names, for example [\"lidarr.lan\"]")
    return frozenset(parse_local_host(entry) for entry in value)


def parse_local_host(entry: str) -> tuple[str, str | None]:
    """"lidarr.lan", "192.168.1.20:8686" or "[fd00::1]:8686" -> (host, port or None). No wildcards."""
    bad = ConfigError(f"[network] local_hosts: {entry!r} is not a host name or address with an optional :port")
    text = entry.strip().lower()
    if not text or "/" in text or "@" in text or "*" in text:
        raise bad
    try:
        parts = urlsplit("//" + text)
        port = parts.port
    except ValueError:
        raise bad from None
    host = (parts.hostname or "").rstrip(".")
    if not host or (parts.netloc.startswith("[") is False and ":" in host):
        raise bad
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not LOCAL_HOST_RE.fullmatch(host):
            raise bad from None
    if port == 0:
        raise bad
    return host, None if port is None else str(port)
