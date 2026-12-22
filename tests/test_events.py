"""Reading event lines from another program: what is taken over, what is ignored, and what is thinned."""

import json
import logging

import pytest

from tastr_sorceress.events import MAX_LINE, LineReader, ProgressLog, parse_event


def line(**fields):
    return json.dumps(fields).encode()


@pytest.mark.parametrize("raw", [b"", b"hello", b"[1]", b"3", b"null", b'{"event": ', b'{"event": "other"}', b'{"type": "progress"}',
                                 b"[" * 60000, b"\xff\xfe"])
def test_anything_else_is_ignored(raw):
    assert parse_event(raw) is None


@pytest.mark.parametrize("given, expect", [
    ({"message": "converting", "percent": 40}, {"message": "converting", "percent": 40.0}),
    ({"phase": "convert"}, {"message": "convert"}),
    ({}, {"message": "working"}),
    ({"message": 5, "percent": "40"}, {"message": "working"}),
    ({"message": "a\nb\x1b[31mc", "percent": 400}, {"message": "a b [31mc", "percent": 100.0}),
    ({"message": "x" * 1000, "percent": -5}, {"message": "x" * 300, "percent": 0.0}),
    ({"message": "x", "percent": True}, {"message": "x"}),
    ({"message": "x", "percent": 10 ** 400}, {"message": "x"}),
])
def test_progress(given, expect):
    assert parse_event(line(event="progress", **given)) == {"event": "progress", **expect}


def test_a_number_json_does_not_have_is_no_percent():
    assert parse_event(b'{"event": "progress", "message": "x", "percent": NaN}') == {"event": "progress", "message": "x"}


@pytest.mark.parametrize("reason, expect", [("bot_check", "bot_check"), ("made up", "error"), (None, "error"), (["x"], "error")])
def test_error_has_a_reason_the_site_knows(reason, expect):
    assert parse_event(line(event="error", reason=reason, detail="no\nluck")) == {
        "event": "error", "reason": expect, "detail": "no luck"}


def test_result_keeps_its_fields():
    assert parse_event(line(event="result", path="a.flac", more=1)) == {"event": "result", "path": "a.flac", "more": 1}


# --- cutting lines ------------------------------------------------------------------


def test_lines_come_whole_however_the_bytes_arrive():
    data = "one\nzwei ü\n\nlast".encode()
    for size in (1, 2, 3, 100):
        reader, got = LineReader(), []
        for i in range(0, len(data), size):
            got += reader.feed(data[i:i + size])
        assert got == [b"one", "zwei ü".encode(), b""], size  # "last" has no end yet


def test_a_line_that_is_too_long_is_dropped_and_the_next_one_is_read():
    for size in (1000, MAX_LINE - 1, MAX_LINE * 3):
        reader, got, data = LineReader(), [], b"a" * (MAX_LINE + 1) + b"\nnext\n" + b"b" * MAX_LINE + b"\n"
        for i in range(0, len(data), size):
            got += reader.feed(data[i:i + size])
            assert len(reader._rest) <= MAX_LINE  # never keeps more than one line's worth
        assert got == [b"next", b"b" * MAX_LINE], size


# --- the job's log -------------------------------------------------------------------


def test_progress_is_thinned(caplog):
    now = [0.0]
    show = ProgressLog(logging.getLogger("t"), clock=lambda: now[0])
    with caplog.at_level(logging.INFO, "t"):
        for percent in range(0, 101):
            now[0] += 0.01
            show({"event": "progress", "message": "converting", "percent": float(percent)})
        assert [r.getMessage() for r in caplog.records] == [f"converting ({p}%)" for p in (0, 25, 50, 75, 100)]
        caplog.clear()
        for _ in range(30):  # no percent: one every 10 seconds
            now[0] += 1
            show({"event": "progress", "message": "tagging"})
        assert len(caplog.records) == 3
