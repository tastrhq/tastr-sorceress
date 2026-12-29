import os
import stat
import threading

import pytest

from tastr_sorceress.api import Client, NetworkError
from tastr_sorceress.backoff import Backoff
from tastr_sorceress.cli import main
from tastr_sorceress.config import ConfigError, Settings
from tastr_sorceress.fetch import EXTRACTORS, map_error, url_allowed, ydl_options
from tastr_sorceress.keystore import KeyStore
from tastr_sorceress.upload import MIN_PART, UploadError, plan_parts

MIB = 1 << 20


def test_settings_from_env_defaults():
    s = Settings.from_env({"TASTR_URL": "https://tastr.example.com/"})
    assert s.url == "https://tastr.example.com"
    assert s.data_dir == "/data" and s.tmp_dir == "/tmp"
    assert s.name


@pytest.mark.parametrize("url", ["", "http://tastr.example.com", "ftp://x", "https://", "https://u:p@x.example",
                                 "https://x.example/?a=1"])
def test_settings_reject_bad_url(url):
    with pytest.raises(ConfigError):
        Settings.from_env({"TASTR_URL": url})


def test_settings_name_and_dirs():
    s = Settings.from_env({"TASTR_URL": "https://t.example", "SORCERESS_NAME": "Pi\nin the hall",
                           "SORCERESS_DATA": "/d", "SORCERESS_TMP": "/t"})
    assert (s.name, s.data_dir, s.tmp_dir) == ("Piin the hall", "/d", "/t")


def test_keystore_roundtrip(tmp_path):
    ks = KeyStore(str(tmp_path / "data"))
    assert ks.load() is None
    ks.save("sor_abc")
    assert ks.load() == "sor_abc"
    assert stat.S_IMODE(os.stat(ks.path).st_mode) == 0o600
    ks.delete()
    assert ks.load() is None
    ks.delete()  # no error when already gone


def test_keystore_ignores_garbage(tmp_path):
    ks = KeyStore(str(tmp_path))
    ks.path.write_text("not a key")
    assert ks.load() is None


@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://www.youtube.com/watch?v=abc", True),
        ("https://youtube.com/watch?v=abc", True),
        ("https://youtu.be/abc", True),
        ("https://music.youtube.com/watch?v=abc", True),
        ("https://soundcloud.com/a/b", True),
        ("https://artist.bandcamp.com/track/x", True),
        ("https://www.mixcloud.com/a/b/", True),
        ("https://WWW.YouTube.com./watch?v=abc", True),
        ("http://www.youtube.com/watch?v=abc", False),
        ("https://youtube.com.evil.example/", False),
        ("https://evilyoutube.com/", False),
        ("https://user@youtube.com/", False),
        ("https://youtube.com:444/", False),
        ("https://you tube.com/", False),
        ("javascript:alert(1)", False),
        (None, False),
        # what parsers read differently: a backslash, odd host characters
        ("https://evil.example\\.bandcamp.com/track/x", False),
        ("https://evil.example\\@youtube.com/x", False),
        ("https://y\u00f6utube.com.youtube.com/x", False),
        ("https://youtube.com:443/watch?v=abc", True),
    ],
)
def test_url_allowed(url, ok):
    assert url_allowed(url) is ok


def test_url_allowed_needs_both_lists():
    assert url_allowed("https://soundcloud.com/x", ["soundcloud.com"])
    assert not url_allowed("https://soundcloud.com/x", ["youtube.com"])
    assert not url_allowed("https://example.com/x", ["example.com"])  # not on the helper's own list


@pytest.mark.parametrize(
    "size,part,expect",
    [
        (1, 32 * MIB, [(0, 1)]),
        (32 * MIB, 32 * MIB, [(0, 32 * MIB)]),
        (32 * MIB + 1, 32 * MIB, [(0, 32 * MIB), (32 * MIB, 1)]),
        (11 * MIB, 5 * MIB, [(0, 5 * MIB), (5 * MIB, 5 * MIB), (10 * MIB, MIB)]),
        (MIB, MIB, [(0, MIB)]),  # one small part is fine: it is the last
    ],
)
def test_plan_parts(size, part, expect):
    plan = plan_parts(size, part)
    assert plan == expect
    assert sum(n for _, n in plan) == size
    assert all(n >= MIN_PART for _, n in plan[:-1])
    assert all(n <= part for _, n in plan)


def test_plan_parts_refuses_small_parts():
    with pytest.raises(UploadError):
        plan_parts(2 * MIB, MIB)
    with pytest.raises(UploadError):
        plan_parts(0, 5 * MIB)


@pytest.mark.parametrize(
    "msg,reason",
    [
        ("Sign in to confirm you're not a bot", "bot_check"),
        ("Sign in to confirm you’re not a bot", "bot_check"),
        ("HTTP Error 429: Too Many Requests", "bot_check"),
        ("Sign in to confirm your age. This video may be inappropriate", "unavailable"),
        ("Video unavailable", "unavailable"),
        ("This video has been removed for violating YouTube's Terms of Service", "unavailable"),
        ("This live stream recording is not available.", "unavailable"),
        ("This live event will begin in a few moments.", "live"),
        ("Requested format is not available", "error"),
        ("No suitable extractor (Generic) found for URL https://x", "not_allowed"),
        ("\x1b[0;31mERROR:\x1b[0m Video unavailable", "unavailable"),
        ("Something else", "error"),
    ],
)
def test_map_error(msg, reason):
    assert map_error(msg) == reason


def test_real_yt_dlp_loads_only_allowed_extractors(tmp_path):
    """Builds a real YoutubeDL with our options (no network) and checks which extractors it has."""
    import yt_dlp
    from yt_dlp.utils import DownloadError

    with yt_dlp.YoutubeDL(ydl_options(str(tmp_path), None, 1 << 30, lambda d: None)) as ydl:
        names = {ie.IE_NAME.lower() for ie in ydl._ies.values()}
        assert "youtube" in names and "soundcloud" in names and "bandcamp" in names and "mixcloud" in names
        assert "generic" not in names
        assert all(any(__import__("re").fullmatch(p, n) for p in EXTRACTORS) for n in names)
        with pytest.raises(DownloadError) as e:
            ydl.extract_info("https://example.com/song.mp3", download=False)
        assert map_error(str(e.value)) == "not_allowed"


@pytest.mark.parametrize(
    "url, target",
    [
        ("https://synthetix.bandcamp.com/track/automated-chaos", "firefox"),
        ("https://bandcamp.com/track/x", "firefox"),
        ("https://www.youtube.com/watch?v=abc", None),
        ("https://notbandcamp.com/track/x", None),
    ],
)
def test_bandcamp_links_imitate_firefox(url, target):
    from tastr_sorceress.fetch import impersonate_for

    assert impersonate_for(url) == target


def test_impersonate_option_reaches_yt_dlp(tmp_path):
    """--impersonate firefox: yt-dlp sends every request of the job as Firefox, through curl_cffi."""
    pytest.importorskip("curl_cffi")
    import yt_dlp

    with yt_dlp.YoutubeDL(ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, "firefox")) as ydl:
        assert str(ydl.params["impersonate"]) == "firefox"
        assert str(ydl._request_director.handlers["CurlCFFI"].impersonate) == "firefox"
    assert "impersonate" not in ydl_options(str(tmp_path), None, 1 << 30, lambda d: None)


def test_prefer_m4a_changes_only_the_format(tmp_path):
    plain = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None)
    m4a = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, prefer="m4a")
    assert plain["format"] == "bestaudio/best"
    assert m4a["format"] == "bestaudio[ext=m4a]/bestaudio/best"
    same = [k for k in plain if k not in ("format", "logger", "progress_hooks")]
    assert all(plain[k] == m4a[k] for k in same) and plain.keys() == m4a.keys()
    assert m4a["postprocessors"] == [] and m4a["allowed_extractors"] == plain["allowed_extractors"]


def test_prefer_quality_lossless_uses_lossless_format_over_prefer_m4a(tmp_path):
    from yt_dlp.utils import DownloadError

    from tastr_sorceress.fetch import DEFAULT_LIMITS, LOSSLESS_FORMAT, FetchFailed, fetch

    lossless = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, prefer="m4a", prefer_quality="lossless")
    high = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, prefer="m4a", prefer_quality="high")
    high_plain = ydl_options(str(tmp_path), None, 1 << 30, lambda d: None, prefer_quality="high")
    assert lossless["format"] == LOSSLESS_FORMAT == "bestaudio[ext=flac]/bestaudio[ext=wav]/bestaudio/best"
    assert high["format"] == "bestaudio[ext=m4a]/bestaudio/best"
    assert high_plain["format"] == "bestaudio/best"

    seen = []

    class Ydl:
        def __init__(self, options):
            seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            raise DownloadError("stop")

    with pytest.raises(FetchFailed):
        fetch("https://archive.org/details/lumen-park", dict(DEFAULT_LIMITS), str(tmp_path),
              ydl_class=Ydl, prefer="m4a", prefer_quality="lossless")
    assert seen[0]["format"] == LOSSLESS_FORMAT


def test_clean_hints_upgrade_fields():
    from tastr_sorceress.plugins import clean_hints

    valid = "https://youtu.be/abc12345678"
    other = "https://archive.org/details/lumen-park"
    raw = {
        "title": "Lumen Park",
        "exclude_urls": [
            f"  {valid}  ",
            valid,  # duplicate
            "http://youtu.be/abc12345678",  # non-https
            "ftp://example.com/a",
            "https://",  # no host
            "https://youtu.be/with space",  # internal whitespace
            "https://youtu.be/with\ttab",  # control / whitespace
            "\nhttps://youtu.be/abc12345678",  # control char
            "https://youtu.be/with\\slash",  # backslash
            "https://youtu.be/ctrl\x00char",  # control char
            "https://example.com/" + "a" * 2040,  # > 2048 chars
            123,
            None,
            {"url": valid},
            other,
        ],
        "prefer_quality": "  LOSSLESS  ",
    }
    cleaned = clean_hints(raw)
    assert cleaned == {"title": "Lumen Park", "exclude_urls": [valid, other], "prefer_quality": "lossless"}

    # cap at 20 unique entries, preserving order
    many = [f"https://youtu.be/vid{n:08d}" for n in range(25)]
    many_with_dups = [many[0], many[1], many[0], *many[2:]]
    assert clean_hints({"exclude_urls": many_with_dups})["exclude_urls"] == many[:20]

    # empty / invalid values omit the keys
    assert clean_hints({"exclude_urls": [], "prefer_quality": "medium"}) == {}
    assert clean_hints({"exclude_urls": "https://youtu.be/abc12345678", "prefer_quality": True}) == {}
    assert clean_hints({"exclude_urls": ["http://only-http.example"], "prefer_quality": 1}) == {}
    assert clean_hints({"prefer_quality": "High"}) == {"prefer_quality": "high"}


def test_sidecar_job_roundtrip_preserves_upgrade_hints():
    import json

    from tastr_sorceress import serve, sidecar
    from tastr_sorceress.plugins import Job

    original = Job(
        id="job-9",
        url=None,
        search=True,
        limits={"max_seconds": 600, "max_bytes": 1000, "part_bytes": 5 << 20},
        hints={
            "title": "Lumen Park",
            "artist": "Lumen",
            "exclude_urls": ["https://youtu.be/abc12345678", "https://archive.org/details/lumen-park"],
            "prefer_quality": "lossless",
        },
        allow_hosts=("youtube.com", "archive.org"),
    )
    wire = json.loads(json.dumps(sidecar._job(original)))
    rebuilt = serve._job(wire)
    assert rebuilt.hints == original.hints


def test_backoff_grows_and_caps():
    b = Backoff(base=5, cap=300)
    delays = [b.next_delay() for _ in range(10)]
    assert delays[0] <= 5 and delays[1] > delays[0] * 1.4
    assert max(delays) <= 300
    b.reset()
    assert b.next_delay() <= 5


def test_client_does_not_follow_redirects(site):
    site.override["GET /jobs/next"] = (302, {})
    # http.server sends no Location; set one by using a raw handler instead
    c = Client(site.url, key="sor_x")
    resp = c.call("GET", "/jobs/next?wait=0", auth=False)
    assert resp.status == 302


def test_client_redirect_with_location_not_followed():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        c = Client(f"http://127.0.0.1:{srv.server_address[1]}", key="sor_x")
        resp = c.call("GET", "/jobs/next")
        assert resp.status == 307
        assert len(hits) == 1  # never went to /elsewhere
    finally:
        srv.shutdown()
        srv.server_close()


def test_client_network_error():
    c = Client("http://127.0.0.1:9", key="sor_x", timeout=2)
    with pytest.raises(NetworkError):
        c.call("GET", "/jobs/next")


def test_next_job_backs_off_on_5xx(site, settings, make_worker, rec):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    site.override["GET /jobs/next"] = (500, {"error": "busy"})
    w = make_worker()
    for _ in range(4):
        w.step()
    waits = [s for s in rec.sleeps if s > 0]
    assert len(waits) == 4
    assert waits == sorted(waits) and waits[-1] > waits[0] * 4


def test_next_job_waits_when_site_answers_at_once(site, settings, make_worker, rec):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    w = make_worker(min_poll_gap=5.0)
    w.step()
    assert rec.sleeps[-1] == 5.0
    assert "wait=0" in [p for p in site.paths("GET") if "/jobs/next" in p][0]


def test_next_job_waits_out_a_quiet_answer(site, settings, make_worker, rec):
    from tastr_sorceress.worker import MAX_QUIET_WAIT

    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    site.override["GET /jobs/next"] = (204, None, 300)  # the site's quiet mode: nothing for a while
    w = make_worker()
    w.step()
    assert [s for s in rec.sleeps if s > 0] == [300.0]
    site.override["GET /jobs/next"] = (204, None, 3600)  # never longer than MAX_QUIET_WAIT, whatever it says
    w.step()
    assert [s for s in rec.sleeps if s > 0][-1] == MAX_QUIET_WAIT


def test_cli_requires_url(monkeypatch, capsys):
    monkeypatch.delenv("TASTR_URL", raising=False)
    assert main(["status"]) == 2
    assert "TASTR_URL" in capsys.readouterr().err


def test_cli_unpair_deletes_key(monkeypatch, tmp_path, capsys):
    ks = KeyStore(str(tmp_path))
    ks.save("sor_abc")
    monkeypatch.setenv("TASTR_URL", "https://tastr.example.com")
    monkeypatch.setenv("SORCERESS_DATA", str(tmp_path))
    assert main(["unpair"]) == 0
    assert ks.load() is None
    assert "/bank/sorceress" in capsys.readouterr().out


def test_cli_status_unpaired(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TASTR_URL", "https://tastr.example.com")
    monkeypatch.setenv("SORCERESS_DATA", str(tmp_path))
    assert main(["status"]) == 1
    assert "not paired" in capsys.readouterr().out


def test_run_loop_stops(site, settings, make_worker):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    stop = threading.Event()
    calls = {"n": 0}

    def sleep(s):
        calls["n"] += 1
        if calls["n"] >= 3:
            stop.set()

    stale = os.path.join(settings.tmp_dir, "sorceress-job-old")
    os.mkdir(stale)
    w = make_worker(sleep=sleep, heartbeat_s=0.05)
    w.run(stop)
    assert not os.path.exists(stale)
    assert site.heartbeats


def test_fetch_thread_cannot_resolve_private_addresses():
    import socket
    import threading

    from tastr_sorceress.fetch import PRIVATE_REFUSED, public_addresses_only

    with public_addresses_only():
        for host in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"):
            with pytest.raises(socket.gaierror, match=PRIVATE_REFUSED):
                socket.getaddrinfo(host, 443)
        seen = []
        other = threading.Thread(target=lambda: seen.append(socket.getaddrinfo("127.0.0.1", 443)))
        other.start()
        other.join()
        assert seen and seen[0]  # other threads (the heartbeat, the site's own calls) are not limited
    assert socket.getaddrinfo("127.0.0.1", 443)  # and the limit ends with the fetch


def test_private_address_refusal_maps_to_not_allowed():
    from tastr_sorceress.fetch import PRIVATE_REFUSED, map_error

    assert map_error(f"ERROR: Unable to download webpage: [Errno -2] {PRIVATE_REFUSED} (router.lan)") == "not_allowed"


def test_next_job_waits_long_when_switched_off(site, settings, make_worker, rec):
    from tastr_sorceress.worker import NOT_ON_WAIT

    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    site.override["GET /jobs/next"] = (403, {"error": "not_allowed"})
    w = make_worker()
    w.step()
    assert [s for s in rec.sleeps if s > 0] == [NOT_ON_WAIT]
    assert KeyStore(settings.data_dir).load() == "sor_good"  # the key is kept: it works again once switched on


def test_fetch_asks_yt_dlp_to_imitate_firefox_for_bandcamp(tmp_path):
    from yt_dlp.utils import DownloadError

    from tastr_sorceress.fetch import DEFAULT_LIMITS, FetchFailed, fetch

    seen = []

    class Ydl:
        def __init__(self, options):
            seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download):
            raise DownloadError("stop here")

    for url in ("https://synthetix.bandcamp.com/track/automated-chaos", "https://soundcloud.com/a/b"):
        with pytest.raises(FetchFailed):
            fetch(url, dict(DEFAULT_LIMITS), str(tmp_path), ydl_class=Ydl)
    assert str(seen[0].get("impersonate")) == "firefox" and "impersonate" not in seen[1]


def test_a_restarting_site_is_logged_quietly_and_waited_for(site, settings, make_worker, rec, caplog):
    import logging

    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    w = make_worker()
    w.step()  # the site has answered
    site.override["GET /jobs/next"] = (503, {"error": "restarting"}, 7)
    rec.sleeps.clear()
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        w.step()
    assert [s for s in rec.sleeps if s > 0] == [7.0]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("restarting" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)


def test_a_restart_that_goes_on_shows_as_a_warning(site, settings, make_worker, rec, caplog):
    import logging

    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    w = make_worker()
    w.step()
    site.override["GET /jobs/next"] = (502, {"error": "bad_gateway"})
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        for _ in range(3):
            w.step()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "Asking for a job failed" in warnings[0].getMessage()


def test_a_restart_that_goes_on_still_waits_as_long_as_the_site_asks(site, settings, make_worker, rec):
    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    w = make_worker()
    w.step()
    site.override["GET /jobs/next"] = (503, {"error": "restarting"}, 60)
    rec.sleeps.clear()
    for _ in range(4):
        w.step()
    assert [s for s in rec.sleeps if s > 0] == [60.0] * 4


def test_other_5xx_stay_warnings_and_a_dropped_connection_is_quiet_only_after_an_answer(
        site, settings, make_worker, rec, caplog, monkeypatch):
    import logging

    KeyStore(settings.data_dir).save("sor_good")
    site.valid_keys.add("sor_good")
    w = make_worker()
    site.override["GET /jobs/next"] = (500, {"error": "boom"})
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        w.step()
    assert [r.levelno for r in caplog.records if "failed" in r.getMessage()] == [logging.WARNING]
    caplog.clear()

    def drop(*a, **k):
        raise NetworkError("connection reset")

    monkeypatch.setattr(w.client, "call", drop)
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        w.step()  # it has answered before: a restart
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    caplog.clear()
    fresh = make_worker()  # never reached the site: a warning
    monkeypatch.setattr(fresh.client, "call", drop)
    with caplog.at_level(logging.INFO, logger="tastr_sorceress"):
        fresh.step()
    assert [r for r in caplog.records if r.levelno == logging.WARNING and "reach" in r.getMessage()]
