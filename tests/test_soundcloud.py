"""SoundCloud original downloads with the person's own login: config, cookie filtering, scoping and no leaks."""

from __future__ import annotations

import functools
import io
import logging
import os
import stat

import pytest
from yt_dlp.utils import DownloadError

from tastr_sorceress.api import Response
from tastr_sorceress.builtin import YtDlpSource
from tastr_sorceress.cli import main
from tastr_sorceress.config import (
    ConfigError,
    Settings,
    SoundCloudAuth,
    load_fetcher_config,
    parse_fetcher_config,
)
from tastr_sorceress.fetch import (
    DEFAULT_LIMITS,
    FetchFailed,
    fetch,
    is_soundcloud,
    load_soundcloud_cookies,
    read_soundcloud_token,
    soundcloud_format,
    ydl_options,
)
from tastr_sorceress.pipeline import build_pipeline
from tastr_sorceress.plugins import Fetched, Job
from tastr_sorceress.worker import Worker

FAKE_TOKEN = "sc-fake-token-for-tests"
COOKIE_HEADER = "# Netscape HTTP Cookie File\n"


def _write_cookies(tmp_path, lines: list[str], name: str = "cookies.txt"):
    path = tmp_path / name
    path.write_text(COOKIE_HEADER + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def _sc_cookie_line(domain: str = ".soundcloud.com", name: str = "oauth_token", value: str = FAKE_TOKEN,
                    httponly: bool = False) -> str:
    prefix = "#HttpOnly_" if httponly else ""
    include_sub = "TRUE" if domain.startswith(".") else "FALSE"
    return f"{prefix}{domain}\t{include_sub}\t/\tTRUE\t0\t{name}\t{value}"


# --- config parsing ----------------------------------------------------------


def test_config_parses_each_soundcloud_auth_mode():
    c_cookies = parse_fetcher_config({"soundcloud": {"cookies": "/data/sc.txt"}})
    assert c_cookies.soundcloud == SoundCloudAuth(cookies="/data/sc.txt")
    assert c_cookies.options_for("yt-dlp") == {"soundcloud": SoundCloudAuth(cookies="/data/sc.txt")}

    c_token = parse_fetcher_config({"soundcloud": {"oauth_token": FAKE_TOKEN}})
    assert c_token.soundcloud == SoundCloudAuth(oauth_token=FAKE_TOKEN)
    assert c_token.options_for("yt-dlp") == {"soundcloud": SoundCloudAuth(oauth_token=FAKE_TOKEN)}

    c_file = parse_fetcher_config({"soundcloud": {"oauth_token_file": "/run/secrets/sc"}})
    assert c_file.soundcloud == SoundCloudAuth(oauth_token_file="/run/secrets/sc")
    assert c_file.options_for("yt-dlp") == {"soundcloud": SoundCloudAuth(oauth_token_file="/run/secrets/sc")}

    # Empty [soundcloud] table means no auth configured.
    c_empty = parse_fetcher_config({"soundcloud": {}})
    assert c_empty.soundcloud is None
    assert c_empty.options_for("yt-dlp") == {}


def test_soundcloud_options_never_go_to_other_sources_or_steps():
    cfg = parse_fetcher_config({
        "sources": ["my-source", "yt-dlp"],
        "steps": ["copy", "my-step"],
        "copy": {"folder": "/copies"},
        "soundcloud": {"oauth_token": FAKE_TOKEN},
        "plugins": {"my-source": {"k": "v"}, "my-step": {}},
    })
    assert "soundcloud" in cfg.options_for("yt-dlp")
    for name in ("my-source", "copy", "my-step"):
        opts = cfg.options_for(name)
        assert "soundcloud" not in opts
        assert FAKE_TOKEN not in repr(opts)


def test_soundcloud_auth_repr_and_str_redact_token():
    auth = SoundCloudAuth(oauth_token=FAKE_TOKEN)
    assert FAKE_TOKEN not in repr(auth)
    assert FAKE_TOKEN not in str(auth)
    assert "***" in repr(auth)

    cfg = parse_fetcher_config({"soundcloud": {"oauth_token": FAKE_TOKEN}})
    assert FAKE_TOKEN not in repr(cfg)
    assert "***" in repr(cfg)

    assert repr(SoundCloudAuth(cookies="/data/sc.txt")) == "SoundCloudAuth(cookies='/data/sc.txt')"
    assert repr(SoundCloudAuth(oauth_token_file="/run/secrets/sc")) == "SoundCloudAuth(oauth_token_file='/run/secrets/sc')"


@pytest.mark.parametrize(
    "raw,message",
    [
        ({"soundcloud": "bad"}, "must be a table"),
        ({"soundcloud": {"unknown": "x"}}, "unknown setting 'unknown' in \\[soundcloud\\]"),
        ({"sources": ["other"], "soundcloud": {"oauth_token": FAKE_TOKEN}}, 'not in sources'),
        ({"soundcloud": {"cookies": "/a", "oauth_token": FAKE_TOKEN}}, "at most one"),
        ({"soundcloud": {"cookies": "/a", "oauth_token_file": "/b"}}, "at most one"),
        ({"soundcloud": {"oauth_token": FAKE_TOKEN, "oauth_token_file": "/b"}}, "at most one"),
        ({"soundcloud": {"cookies": "/a", "oauth_token": FAKE_TOKEN, "oauth_token_file": "/b"}}, "at most one"),
        ({"soundcloud": {"cookies": "relative/cookies.txt"}}, "absolute path"),
        ({"soundcloud": {"cookies": ""}}, "absolute path"),
        ({"soundcloud": {"cookies": 123}}, "absolute path"),
        ({"soundcloud": {"cookies": "/bad\npath"}}, "absolute path"),
        ({"soundcloud": {"oauth_token_file": "relative/token"}}, "absolute path"),
        ({"soundcloud": {"oauth_token_file": ""}}, "absolute path"),
        ({"soundcloud": {"oauth_token": ""}}, "non-empty token"),
        ({"soundcloud": {"oauth_token": "has space"}}, "no whitespace"),
        ({"soundcloud": {"oauth_token": "has\nnewline"}}, "no whitespace"),
        ({"soundcloud": {"oauth_token": "has\ttab"}}, "no whitespace"),
        ({"soundcloud": {"oauth_token": 42}}, "non-empty token"),
        ({"soundcloud": {"oauth_token": "a" * 4097}}, "at most 4096"),
    ],
)
def test_soundcloud_config_errors(raw, message):
    with pytest.raises(ConfigError, match=message):
        parse_fetcher_config(raw)


def test_load_fetcher_config_from_toml(tmp_path):
    (tmp_path / "config.toml").write_text('[soundcloud]\ncookies = "/data/sc-cookies.txt"\n')
    settings = Settings.from_env({"TASTR_URL": "https://tastr.example.com", "SORCERESS_DATA": str(tmp_path)})
    cfg = load_fetcher_config(settings)
    assert cfg.soundcloud == SoundCloudAuth(cookies="/data/sc-cookies.txt")


# --- startup validation ------------------------------------------------------


def test_startup_validates_cookies_and_token_files(tmp_path):
    # Missing files fail at source startup.
    with pytest.raises(ConfigError, match="can't be read"):
        YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(tmp_path / "missing.txt"))})
    with pytest.raises(ConfigError, match="can't be read"):
        YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(tmp_path / "missing-tok"))})

    # Directory is rejected as not a regular file.
    subdir = tmp_path / "adir"
    subdir.mkdir()
    with pytest.raises(ConfigError, match="not a regular file"):
        YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(subdir))})
    with pytest.raises(ConfigError, match="not a regular file"):
        YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(subdir))})

    # JSON cookies file is rejected clearly.
    for payload in ('{"cookies": []}', '[{"domain": ".soundcloud.com"}]'):
        p = tmp_path / "json_cookies.txt"
        p.write_text(payload)
        with pytest.raises(ConfigError, match="JSON"):
            YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(p))})

    # Non-Netscape plain text file is rejected.
    plain = tmp_path / "not_netscape.txt"
    plain.write_text("just some random text\n")
    with pytest.raises(ConfigError, match="Netscape"):
        YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(plain))})

    # Oversized cookies file (> 1 MiB) is rejected.
    big = tmp_path / "big.txt"
    big.write_bytes(b"# Netscape HTTP Cookie File\n" + b"a" * (1 << 20))
    with pytest.raises(ConfigError, match="larger than 1 MiB"):
        YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(big))})

    # Bad token files: empty, whitespace inside, oversized.
    empty_tok = tmp_path / "empty.tok"
    empty_tok.write_text("   \n")
    with pytest.raises(ConfigError, match="single token"):
        YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(empty_tok))})

    ws_tok = tmp_path / "ws.tok"
    ws_tok.write_text("tok1 tok2\n")
    with pytest.raises(ConfigError, match="single token"):
        YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(ws_tok))})

    big_tok = tmp_path / "big.tok"
    big_tok.write_text("a" * (16 * 1024 + 1))
    with pytest.raises(ConfigError, match="larger than 16 KiB"):
        YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(big_tok))})

    # Valid cookies and token files start cleanly.
    ok_cookies = _write_cookies(tmp_path, [_sc_cookie_line(httponly=True)])
    YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(ok_cookies))})

    ok_tok = tmp_path / "ok.tok"
    ok_tok.write_text(f"  {FAKE_TOKEN}\n")
    YtDlpSource({"soundcloud": SoundCloudAuth(oauth_token_file=str(ok_tok))})
    assert read_soundcloud_token(SoundCloudAuth(oauth_token_file=str(ok_tok))) == FAKE_TOKEN


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0000 files")
def test_startup_rejects_unreadable_files(tmp_path):
    p = _write_cookies(tmp_path, [_sc_cookie_line()])
    p.chmod(0o000)
    try:
        with pytest.raises(ConfigError, match="can't be read"):
            YtDlpSource({"soundcloud": SoundCloudAuth(cookies=str(p))})
    finally:
        p.chmod(0o644)


# --- cookie filtering & read-only disk safety --------------------------------


def test_cookie_filtering_keeps_only_soundcloud_and_strips_others(tmp_path):
    raw_lines = [
        "# comment line",
        "",
        _sc_cookie_line(".soundcloud.com", "oauth_token", FAKE_TOKEN, httponly=True),
        _sc_cookie_line("soundcloud.com", "sc_anonymous_id", "anon-123"),
        _sc_cookie_line(".m.soundcloud.com", "m_sess", "m-456"),
        _sc_cookie_line(".api-v2.soundcloud.com", "api_c", "api-789"),
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tyt-secret",
        "#httponly_.google.com\tTRUE\t/\tTRUE\t0\tSID\tgoog-secret",
        ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tyt-login",
        ".example.com\tTRUE\t/\tTRUE\t0\tsession\texample-secret",
        "notsoundcloud.com\tFALSE\t/\tTRUE\t0\tbad\tbad-1",
        ".soundcloud.com.evil.example\tTRUE\t/\tTRUE\t0\tbad\tbad-2",
    ]
    path = tmp_path / "mixed.txt"
    # Include UTF-8 BOM and CRLF line endings to verify normalization.
    path.write_bytes(("\ufeff" + COOKIE_HEADER + "\r\n".join(raw_lines) + "\r\n").encode("utf-8"))

    stream = load_soundcloud_cookies(str(path))
    assert isinstance(stream, io.StringIO)
    content = stream.getvalue()

    assert "# Netscape HTTP Cookie File" in content
    assert "# comment line" in content
    assert f"#HttpOnly_.soundcloud.com\tTRUE\t/\tTRUE\t0\toauth_token\t{FAKE_TOKEN}" in content
    assert "sc_anonymous_id\tanon-123" in content
    assert "m_sess\tm-456" in content
    assert "api_c\tapi-789" in content

    for forbidden in ("youtube.com", "google.com", "example.com", "notsoundcloud.com", "evil.example",
                      "yt-secret", "goog-secret", "yt-login", "example-secret"):
        assert forbidden not in content


@pytest.mark.parametrize(
    "bad_line",
    [
        # More than 7 tab-separated fields
        f".soundcloud.com\tTRUE\t/\tTRUE\t0\toauth_token\t{FAKE_TOKEN}\textra",
        # Fewer than 7 tab-separated fields
        f".soundcloud.com\tTRUE\t/\tTRUE\t0\t{FAKE_TOKEN}",
        # Invalid expiry (non-numeric)
        f".soundcloud.com\tTRUE\t/\tTRUE\tnot-a-number\toauth_token\t{FAKE_TOKEN}",
        # Invalid boolean flag
        f".soundcloud.com\tYES\t/\tTRUE\t0\toauth_token\t{FAKE_TOKEN}",
        # Empty cookie name
        f".soundcloud.com\tTRUE\t/\tTRUE\t0\t\t{FAKE_TOKEN}",
        # Non-printable control character
        f".soundcloud.com\tTRUE\t/\tTRUE\t0\toauth_token\t{FAKE_TOKEN}\x00",
    ],
)
def test_malformed_soundcloud_cookie_entries_rejected_without_leaking_secret(tmp_path, bad_line):
    path = _write_cookies(tmp_path, [bad_line])
    with pytest.raises(ConfigError, match="malformed SoundCloud cookie entry on line 2") as exc:
        load_soundcloud_cookies(str(path))
    assert FAKE_TOKEN not in str(exc.value)


def test_lowercase_httponly_soundcloud_cookie_normalized_for_yt_dlp(tmp_path):
    path = _write_cookies(tmp_path, [
        f"#httponly_.soundcloud.com\tTRUE\t/\tTRUE\t1735689600.5\toauth_token\t{FAKE_TOKEN}",
        ".example.com\tBAD\tBROKEN\tLINE",  # malformed non-SoundCloud line is ignored silently
    ])
    stream = load_soundcloud_cookies(str(path))
    assert f"#HttpOnly_.soundcloud.com\tTRUE\t/\tTRUE\t1735689600.5\toauth_token\t{FAKE_TOKEN}" in stream.getvalue()


def test_real_yt_dlp_loads_filtered_stringio_cookies_without_touching_readonly_file(tmp_path):
    import yt_dlp

    path = _write_cookies(tmp_path, [
        _sc_cookie_line(".soundcloud.com", "oauth_token", FAKE_TOKEN, httponly=True),
        ".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tyt-should-be-stripped",
    ])
    original = path.read_bytes()
    path.chmod(0o444)
    before_mtime = os.stat(path).st_mtime_ns
    try:
        auth = SoundCloudAuth(cookies=str(path))
        opts = ydl_options(
            str(tmp_path), None, 1 << 30, lambda d: None,
            url="https://soundcloud.com/artist/track",
            soundcloud_auth=auth,
        )
        assert isinstance(opts["cookiefile"], io.StringIO)
        assert "username" not in opts and "password" not in opts
        with yt_dlp.YoutubeDL(opts) as ydl:
            domains = {c.domain for c in ydl.cookiejar}
            assert domains == {".soundcloud.com"}
            ie = ydl.get_info_extractor("Soundcloud")
            sc_cookies = ie._get_cookies("https://soundcloud.com/")
            assert sc_cookies["oauth_token"].value == FAKE_TOKEN
        # File on disk stayed untouched even though YoutubeDL.close() ran save_cookies().
        assert path.read_bytes() == original
        assert os.stat(path).st_mtime_ns == before_mtime
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o444
    finally:
        path.chmod(0o644)


# --- real yt-dlp format selection -------------------------------------------


@pytest.mark.parametrize(
    "prefer,allow_other_ext,dl_ext,expect_id,expect_ext",
    [
        (None, False, "wav", "download", "wav"),
        (None, False, "flac", "download", "flac"),
        (None, False, "mp3", "download", "mp3"),
        (None, False, "m4a", "download", "m4a"),
        # Without a converting step, unsupported .aiff original is skipped for the streaming fallback.
        (None, False, "aiff", "hls_opus_64", "opus"),
        ("m4a", False, "aiff", "hls_aac_160k", "m4a"),
        # With a converting step, .aiff original is selected so the step can convert it.
        (None, True, "aiff", "download", "aiff"),
        ("m4a", True, "aiff", "download", "aiff"),
        # When no original download exists, normal streaming fallback applies.
        (None, False, None, "hls_opus_64", "opus"),
        ("m4a", False, None, "hls_aac_160k", "m4a"),
    ],
)
def test_real_yt_dlp_soundcloud_format_selection(prefer, allow_other_ext, dl_ext, expect_id, expect_ext):
    import yt_dlp

    fmt = soundcloud_format(prefer, allow_other_ext=allow_other_ext)
    formats = [
        {"format_id": "hls_opus_64", "ext": "opus", "url": "https://a/1", "vcodec": "none", "acodec": "opus", "abr": 64},
        {"format_id": "hls_aac_160k", "ext": "m4a", "url": "https://a/2", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 160},
        {"format_id": "http_mp3_128", "ext": "mp3", "url": "https://a/3", "vcodec": "none", "acodec": "mp3", "abr": 128},
    ]
    if dl_ext is not None:
        formats.append({
            "format_id": "download", "ext": dl_ext, "url": "https://a/dl",
            "vcodec": "none", "quality": 10, "format_note": "Original",
        })
    info = {"id": "1", "title": "Song", "formats": formats}
    with yt_dlp.YoutubeDL({"format": fmt, "quiet": True}) as ydl:
        ydl.sort_formats(info)
        selector = ydl.build_format_selector(fmt)
        chosen = list(selector({"formats": info["formats"], "incomplete_formats": False}))
    assert chosen[0]["format_id"] == expect_id
    assert chosen[0]["ext"] == expect_ext


# --- strict SoundCloud URL scoping ------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://soundcloud.com/artist/track", True),
        ("https://www.soundcloud.com/artist/track", True),
        ("https://m.soundcloud.com/artist/track", True),
        ("https://on.soundcloud.com/abc123", True),
        ("https://SOUNDCLOUD.COM./artist/track", True),
        ("https://www.youtube.com/watch?v=abc", False),
        ("https://music.youtube.com/watch?v=abc", False),
        ("https://artist.bandcamp.com/track/x", False),
        ("https://www.mixcloud.com/a/b/", False),
        ("https://archive.org/details/x", False),
        ("https://notsoundcloud.com/a/b", False),
        ("https://soundcloud.com.evil.example/a/b", False),
        ("", False),
    ],
)
def test_is_soundcloud(url, expected):
    assert is_soundcloud(url) is expected


@pytest.mark.parametrize(
    "other_url",
    [
        "https://www.youtube.com/watch?v=abc",
        "https://music.youtube.com/watch?v=abc",
        "https://artist.bandcamp.com/track/song",
        "https://www.mixcloud.com/dj/mix/",
        "https://archive.org/details/item",
    ],
)
def test_credentials_never_attached_to_non_soundcloud_urls(tmp_path, other_url):
    cookies_path = _write_cookies(tmp_path, [_sc_cookie_line(httponly=True)])
    for auth in (SoundCloudAuth(cookies=str(cookies_path)), SoundCloudAuth(oauth_token=FAKE_TOKEN)):
        opts = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, url=other_url, soundcloud_auth=auth)
        assert "cookiefile" not in opts
        assert "username" not in opts
        assert "password" not in opts
        assert opts["format"] == "bestaudio/best"


def test_fetch_scopes_auth_to_soundcloud_and_uses_fresh_cookie_stream(tmp_path):
    cookies_path = _write_cookies(tmp_path, [_sc_cookie_line(httponly=True)])
    seen = []

    class FakeYdl:
        def __init__(self, options):
            seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            return {"id": "1", "extractor": "soundcloud" if "soundcloud" in url else "youtube",
                    "title": "Song", "duration": 100, "webpage_url": url, "format_id": "download", "ext": "wav"}

        def process_ie_result(self, info, download):
            path = seen[-1]["outtmpl"]["default"].replace("%(ext)s", "wav")
            with open(path, "wb") as f:
                f.write(b"RIFF" + b"0" * 100)

    auth_cookies = SoundCloudAuth(cookies=str(cookies_path))
    for sub in ("yt", "sc1", "sc2", "sc3"):
        os.makedirs(tmp_path / sub, exist_ok=True)
    fetch("https://www.youtube.com/watch?v=abc", dict(DEFAULT_LIMITS), str(tmp_path / "yt"),
          ydl_class=FakeYdl, soundcloud_auth=auth_cookies)
    fetch("https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(tmp_path / "sc1"),
          ydl_class=FakeYdl, soundcloud_auth=auth_cookies)
    fetch("https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(tmp_path / "sc2"),
          ydl_class=FakeYdl, soundcloud_auth=auth_cookies)
    fetch("https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(tmp_path / "sc3"),
          ydl_class=FakeYdl, soundcloud_auth=SoundCloudAuth(oauth_token=FAKE_TOKEN))

    yt_opts, sc1_opts, sc2_opts, sc3_opts = seen
    assert "cookiefile" not in yt_opts and "username" not in yt_opts and "password" not in yt_opts
    assert yt_opts["format"] == "bestaudio/best"

    assert isinstance(sc1_opts["cookiefile"], io.StringIO)
    assert isinstance(sc2_opts["cookiefile"], io.StringIO)
    assert sc1_opts["cookiefile"] is not sc2_opts["cookiefile"]  # fresh StringIO per fetch
    assert sc1_opts["format"].startswith("download[ext=")

    assert sc3_opts["username"] == "oauth"
    assert sc3_opts["password"] == FAKE_TOKEN
    assert "cookiefile" not in sc3_opts


def test_yt_dlp_source_and_build_pipeline_wiring(tmp_path):
    # Backward compatibility: a custom fetcher that does not accept soundcloud_auth still works when [soundcloud] is unset.
    calls = []

    def legacy_fetcher(url, limits, workdir, *, server_hosts=None, cache_dir=None):
        calls.append(url)
        p = os.path.join(workdir, "audio.mp3")
        with open(p, "wb") as f:
            f.write(b"x" * 10)
        return Fetched(path=p, ext="mp3", info={"title": "T"})

    src_plain = YtDlpSource({}, fetcher=legacy_fetcher)
    job_sc = Job(id="j1", url="https://soundcloud.com/a/b", limits=dict(DEFAULT_LIMITS))
    src_plain.fetch(job_sc, str(tmp_path), logging.getLogger("test"))
    assert calls == ["https://soundcloud.com/a/b"]

    # With [soundcloud] set, YtDlpSource passes soundcloud_auth ONLY on SoundCloud URLs.
    seen_kwargs = []

    def recording_fetcher(url, limits, workdir, **kwargs):
        seen_kwargs.append((url, kwargs))
        p = os.path.join(workdir, "audio.wav")
        with open(p, "wb") as f:
            f.write(b"x" * 10)
        return Fetched(path=p, ext="wav", info={"title": "T"})

    cfg_plain = parse_fetcher_config({"soundcloud": {"oauth_token": FAKE_TOKEN}})
    pipe_plain = build_pipeline(cfg_plain, fetcher=recording_fetcher)
    assert pipe_plain.sources[0][1].allow_other_ext is False

    # Copy-only step cannot convert .aiff, so allow_other_ext stays False.
    copy_dir = tmp_path / "copies"
    cfg_copy = parse_fetcher_config({
        "steps": ["copy"],
        "copy": {"folder": str(copy_dir)},
        "soundcloud": {"oauth_token": FAKE_TOKEN},
    })
    pipe_copy = build_pipeline(cfg_copy, fetcher=recording_fetcher)
    assert pipe_copy.sources[0][1].allow_other_ext is False

    # A non-converting plugin step (like a tagger/checker) must also keep allow_other_ext=False.
    class NoOpStep:
        def __init__(self, options):
            pass

        def run(self, fetched, job, log):
            return fetched

    cfg_plugin_step = parse_fetcher_config({
        "steps": ["check-length"],
        "soundcloud": {"oauth_token": FAKE_TOKEN},
    })
    from unittest.mock import patch as mock_patch

    with mock_patch("tastr_sorceress.pipeline.make_plugin", return_value=NoOpStep({})):
        pipe_plugin = build_pipeline(cfg_plugin_step, fetcher=recording_fetcher)
    assert pipe_plugin.sources[0][1].allow_other_ext is False

    # The built-in convert step explicitly enables allow_other_ext=True.
    cfg_convert = parse_fetcher_config({
        "steps": ["convert"],
        "convert": {"format": "flac"},
        "soundcloud": {"oauth_token": FAKE_TOKEN},
    })
    with mock_patch("tastr_sorceress.builtin.shutil.which", return_value="/usr/bin/ffmpeg"):
        pipe_convert = build_pipeline(cfg_convert, fetcher=recording_fetcher)
    assert pipe_convert.sources[0][1].allow_other_ext is True

    # Convert step sets allow_other_ext=True and scopes it to SoundCloud links only.
    src_with_convert = YtDlpSource(
        {"soundcloud": SoundCloudAuth(oauth_token=FAKE_TOKEN)},
        fetcher=recording_fetcher,
        allow_other_ext=True,
    )
    job_yt = Job(id="j2", url="https://www.youtube.com/watch?v=abc", limits=dict(DEFAULT_LIMITS))
    src_with_convert.fetch(job_yt, str(tmp_path), logging.getLogger("test"))
    src_with_convert.fetch(job_sc, str(tmp_path), logging.getLogger("test"))

    assert "soundcloud_auth" not in seen_kwargs[0][1]
    assert "allow_other_ext" not in seen_kwargs[0][1]
    assert seen_kwargs[1][1]["soundcloud_auth"] == SoundCloudAuth(oauth_token=FAKE_TOKEN)
    assert seen_kwargs[1][1]["allow_other_ext"] is True


# --- logging: original download confirmation & unauthenticated hint ----------


def test_logs_original_download_and_unauthenticated_hint(tmp_path, caplog):
    def make_ydl(info_dict, warn_msg=None):
        class FakeYdl:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):
                if warn_msg:
                    self.options["logger"].warning(warn_msg)
                return dict(info_dict)

            def process_ie_result(self, info, download):
                ext = info.get("ext", "mp3")
                path = self.options["outtmpl"]["default"].replace("%(ext)s", ext)
                with open(path, "wb") as f:
                    f.write(b"audio" * 20)

        return FakeYdl

    # 1. Authenticated download picking `download` format logs confirmation.
    d1 = tmp_path / "d1"
    d1.mkdir()
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        fetch(
            "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(d1),
            ydl_class=make_ydl({"id": "1", "extractor": "soundcloud", "title": "Track", "duration": 120,
                                "webpage_url": "https://soundcloud.com/a/b", "format_id": "download", "ext": "flac"}),
            soundcloud_auth=SoundCloudAuth(oauth_token=FAKE_TOKEN),
        )
    assert any("Using SoundCloud original download (.flac)" in r.getMessage() for r in caplog.records)
    assert all(FAKE_TOKEN not in r.getMessage() for r in caplog.records)
    caplog.clear()

    # 2. Unauthenticated SoundCloud track with yt-dlp warning logs one clear hint.
    d2 = tmp_path / "d2"
    d2.mkdir()
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        fetch(
            "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(d2),
            ydl_class=make_ydl(
                {"id": "1", "extractor": "soundcloud", "title": "Track", "duration": 120,
                 "webpage_url": "https://soundcloud.com/a/b", "format_id": "hls_opus_64", "ext": "opus"},
                warn_msg="[soundcloud] 1: Original download format is only available for registered users. Use --cookies...",
            ),
        )
    hints = [r.getMessage() for r in caplog.records if "add a [soundcloud] login in config.toml" in r.getMessage()]
    assert len(hints) == 1
    caplog.clear()

    # 3. Unauthenticated SoundCloud track with downloadable + has_downloads_left metadata also logs hint once.
    d3 = tmp_path / "d3"
    d3.mkdir()
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        fetch(
            "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(d3),
            ydl_class=make_ydl({
                "id": "1", "extractor": "soundcloud", "title": "Track", "duration": 120,
                "webpage_url": "https://soundcloud.com/a/b", "format_id": "hls_opus_64", "ext": "opus",
                "downloadable": True, "has_downloads_left": True,
            }),
        )
    hints = [r.getMessage() for r in caplog.records if "add a [soundcloud] login in config.toml" in r.getMessage()]
    assert len(hints) == 1
    caplog.clear()

    # 4. Authenticated SoundCloud track that falls back to a stream does NOT log "add a [soundcloud] login".
    d4 = tmp_path / "d4"
    d4.mkdir()
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        fetch(
            "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(d4),
            ydl_class=make_ydl({
                "id": "1", "extractor": "soundcloud", "title": "Track", "duration": 120,
                "webpage_url": "https://soundcloud.com/a/b", "format_id": "hls_opus_64", "ext": "opus",
                "downloadable": True, "has_downloads_left": True,
            }),
            soundcloud_auth=SoundCloudAuth(oauth_token=FAKE_TOKEN),
        )
    assert not any("add a [soundcloud] login" in r.getMessage() for r in caplog.records)


# --- no credential leaks in logs, errors, status, or site reports ------------


def test_no_token_leak_in_logs_errors_status_or_site_reports(tmp_path, monkeypatch, capsys, caplog):
    # 1. `tastr-sorceress status` never prints the token.
    (tmp_path / "config.toml").write_text(f'[soundcloud]\noauth_token = "{FAKE_TOKEN}"\n')
    monkeypatch.setenv("TASTR_URL", "https://tastr.example.com")
    monkeypatch.setenv("SORCERESS_DATA", str(tmp_path))
    monkeypatch.delenv("SORCERESS_CONFIG", raising=False)
    assert main(["status"]) == 1  # unpaired
    out = capsys.readouterr()
    assert FAKE_TOKEN not in out.out and FAKE_TOKEN not in out.err

    # 2. Even if yt-dlp echoes the token in log messages and DownloadError, it is redacted everywhere.
    class LeakyYdl:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            lg = self.options["logger"]
            lg.debug(f"Auth OAuth {FAKE_TOKEN}")
            lg.warning(f"Token {FAKE_TOKEN} warning")
            lg.error(f"Token {FAKE_TOKEN} error")
            raise DownloadError(f"ERROR: failed with token {FAKE_TOKEN}")

    with caplog.at_level(logging.DEBUG, logger="tastr_sorceress"):
        with pytest.raises(FetchFailed) as exc:
            fetch(
                "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(tmp_path),
                ydl_class=LeakyYdl, soundcloud_auth=SoundCloudAuth(oauth_token=FAKE_TOKEN),
            )
    assert FAKE_TOKEN not in exc.value.detail
    assert "***" in exc.value.detail
    assert all(FAKE_TOKEN not in r.getMessage() for r in caplog.records)
    caplog.clear()

    # 3. End-to-end Worker.handle with an in-memory fake Client: no token in /log, /done, or /failed.
    sent: list[tuple[str, str, object]] = []

    class FakeClient:
        key = "sor_test"

        def call(self, method, path, body=None, **kwargs):
            sent.append((method, path, body))
            if path.endswith("/done"):
                return Response(200, {"deposit_id": "dep1"}, {})
            return Response(200, {}, {})

    class OkYdl:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            self.options["logger"].warning(f"debug echo {FAKE_TOKEN}")
            return {"id": "sc1", "extractor": "soundcloud", "title": "Original", "duration": 120.0,
                    "uploader": "Artist", "artist": "Artist", "webpage_url": url,
                    "format_id": "download", "ext": "wav"}

        def process_ie_result(self, info, download):
            p = self.options["outtmpl"]["default"].replace("%(ext)s", "wav")
            with open(p, "wb") as f:
                f.write(b"RIFF" + b"0" * 64)

    cfg = parse_fetcher_config({"soundcloud": {"oauth_token": FAKE_TOKEN}})
    pipe = build_pipeline(cfg, fetcher=functools.partial(fetch, ydl_class=OkYdl))
    settings = Settings(url="https://tastr.example.com", name="test", data_dir=str(tmp_path), tmp_dir=str(tmp_path / "tmp"))
    worker = Worker(settings, client=FakeClient(), pipeline=pipe, sleep=lambda s: None)
    worker.handle({
        "job_id": "job-sc-1",
        "url": "https://soundcloud.com/artist/track",
        "limits": dict(DEFAULT_LIMITS),
    })

    done_calls = [body for _, path, body in sent if path.endswith("/done")]
    assert len(done_calls) == 1
    assert done_calls[0]["ext"] == "wav"
    log_calls = [body for _, path, body in sent if path.endswith("/log")]
    assert log_calls  # job logs were actually sent to the site
    for method, path, body in sent:
        assert FAKE_TOKEN not in repr((method, path, body))

    # 4. Cookie-based oauth_token value is also redacted if yt-dlp echoes it.
    cookie_path = _write_cookies(tmp_path, [_sc_cookie_line(httponly=True)])
    with caplog.at_level(logging.DEBUG, logger="tastr_sorceress"):
        with pytest.raises(FetchFailed) as exc2:
            fetch(
                "https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(tmp_path),
                ydl_class=LeakyYdl, soundcloud_auth=SoundCloudAuth(cookies=str(cookie_path)),
            )
    assert FAKE_TOKEN not in exc2.value.detail
    assert all(FAKE_TOKEN not in r.getMessage() for r in caplog.records)


def test_soundcloud_extractor_cached_auth_cleared_between_fetches(tmp_path):
    """Rotating oauth_token_file takes effect immediately because SoundcloudBaseIE._HEADERS is cleared around fetches."""
    from yt_dlp.extractor.soundcloud import SoundcloudBaseIE

    tok_file = tmp_path / "sc.tok"
    tok_file.write_text("first-tok\n")
    seen_before: list[dict[str, str]] = []
    seen_passwords: list[str | None] = []

    class CachingYdl:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            seen_before.append(dict(SoundcloudBaseIE._HEADERS))
            seen_passwords.append(self.options.get("password"))
            # Simulate yt-dlp's SoundcloudBaseIE._verify_oauth_token mutating the class dict.
            SoundcloudBaseIE._HEADERS["Authorization"] = f"OAuth {self.options['password']}"
            return {"id": "sc1", "extractor": "soundcloud", "title": "Song", "duration": 60.0,
                    "uploader": "Artist", "webpage_url": url, "format_id": "download", "ext": "wav"}

        def process_ie_result(self, info, download):
            p = self.options["outtmpl"]["default"].replace("%(ext)s", "wav")
            with open(p, "wb") as f:
                f.write(b"RIFF" + b"0" * 32)

    auth = SoundCloudAuth(oauth_token_file=str(tok_file))
    w1, w2 = tmp_path / "w1", tmp_path / "w2"
    w1.mkdir()
    w2.mkdir()
    fetch("https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(w1), ydl_class=CachingYdl, soundcloud_auth=auth)
    assert "Authorization" not in SoundcloudBaseIE._HEADERS

    # Rotate token on disk: second fetch sees an empty Authorization header and uses the new token.
    tok_file.write_text("second-tok\n")
    fetch("https://soundcloud.com/a/b", dict(DEFAULT_LIMITS), str(w2), ydl_class=CachingYdl, soundcloud_auth=auth)
    assert "Authorization" not in SoundcloudBaseIE._HEADERS
    assert seen_before == [{}, {}]
    assert seen_passwords == ["first-tok", "second-tok"]


def test_soundcloud_auth_composes_with_prefer_quality_lossless(tmp_path):
    opts = ydl_options(
        str(tmp_path), None, 1000, lambda d: None,
        prefer="m4a", prefer_quality="lossless",
        url="https://soundcloud.com/a/b",
        soundcloud_auth=SoundCloudAuth(oauth_token=FAKE_TOKEN),
    )
    assert opts["username"] == "oauth"
    assert opts["format"].startswith("download[ext=flac]/download[ext=wav]/")
    assert "bestaudio[ext=flac][format_id!=download]" in opts["format"]
    assert "bestaudio[ext=m4a]" not in opts["format"]
