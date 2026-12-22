"""The folder shared with a sidecar: the sidecar can write there, so nothing in it is taken for what it looks like."""

import os
import stat

import pytest

from tastr_sorceress.plugins import FetchFailed
from tastr_sorceress.shared import CALL_RE, SharedFolder, is_bare_name


@pytest.fixture
def shared(tmp_path):
    (tmp_path / "shared").mkdir()
    return SharedFolder(str(tmp_path / "shared"))


@pytest.fixture
def secret(tmp_path):
    path = tmp_path / "key"
    path.write_text("sor_secret")
    return path


def inside(shared, folder, name=""):
    return os.path.join(shared.path, folder.name, name)


def test_a_file_goes_in_and_a_file_comes_out(shared, tmp_path):
    (tmp_path / "song.m4a").write_bytes(b"audio" * 1000)
    out = tmp_path / "out.flac"
    with shared.call() as folder:
        assert CALL_RE.fullmatch(folder.name)
        assert stat.S_IMODE(os.stat(inside(shared, folder)).st_mode) == 0o700
        folder.put(str(tmp_path / "song.m4a"), "in.m4a")
        assert open(inside(shared, folder, "in.m4a"), "rb").read() == b"audio" * 1000
        open(inside(shared, folder, "new.flac"), "wb").write(b"flac" * 10)
        folder.take("new.flac", str(out), 40, "step")
    assert out.read_bytes() == b"flac" * 10
    assert (tmp_path / "song.m4a").exists() and os.listdir(shared.path) == []


def test_the_folder_goes_whatever_happens(shared):
    with pytest.raises(RuntimeError), shared.call() as folder:
        os.makedirs(inside(shared, folder, "deep/er"))
        raise RuntimeError
    assert os.listdir(shared.path) == []


def test_a_link_never_comes_out(shared, secret, tmp_path):
    out = tmp_path / "out"
    with shared.call() as folder:
        os.symlink(secret, inside(shared, folder, "audio.m4a"))
        os.symlink("real.m4a", inside(shared, folder, "own.m4a"))  # not even one to its own file
        open(inside(shared, folder, "real.m4a"), "wb").write(b"x")
        for name in ("audio.m4a", "own.m4a"):
            with pytest.raises(FetchFailed, match="named a link, not a file") as e:
                folder.take(name, str(out), 1000, "step")
            assert e.value.reason == "error"
    assert not out.exists() and secret.read_text() == "sor_secret"


@pytest.mark.parametrize("name", ["../key", "/etc/hosts", "sub/file", "..", ".", "", "a\0b", "a\nb", None, 5, ["a"], "\ud800",
                                  "x" * 300])
def test_only_a_bare_name_is_taken(shared, secret, tmp_path, name):
    assert not is_bare_name(name)
    with shared.call() as folder:
        os.mkdir(inside(shared, folder, "sub"))
        open(inside(shared, folder, "sub/file"), "wb").write(b"x")
        with pytest.raises(FetchFailed, match="not a plain name"):
            folder.take(name, str(tmp_path / "out"), 1000, "step")


def test_only_a_plain_file_is_taken(shared, tmp_path):
    with shared.call() as folder:
        os.mkdir(inside(shared, folder, "folder"))
        os.mkfifo(inside(shared, folder, "pipe"))  # opening one the usual way would wait forever
        before = len(os.listdir("/dev/fd"))
        for name in ("folder", "pipe"):
            with pytest.raises(FetchFailed, match="not a plain file"):
                folder.take(name, str(tmp_path / "out"), 1000, "step")
        assert len(os.listdir("/dev/fd")) == before  # nothing is left open
        with pytest.raises(FetchFailed, match="can't be opened"):
            folder.take("missing", str(tmp_path / "out"), 1000, "step")


def test_no_more_than_the_limit_is_copied(shared, tmp_path):
    out = tmp_path / "out"
    with shared.call() as folder:
        with open(inside(shared, folder, "big"), "wb") as f:
            f.truncate(50 << 20)
        with pytest.raises(FetchFailed) as e:
            folder.take("big", str(out), 3 << 20, "step")
    assert e.value.reason == "too_big" and out.stat().st_size <= 3 << 20


def test_a_file_never_goes_in_over_or_through_one_that_is_there(shared, secret, tmp_path):
    (tmp_path / "song").write_bytes(b"audio")
    with shared.call() as folder:
        os.symlink(secret, inside(shared, folder, "in.m4a"))
        with pytest.raises(FileExistsError):
            folder.put(str(tmp_path / "song"), "in.m4a")
    assert secret.read_text() == "sor_secret"


def test_swapping_the_folder_for_a_link_changes_nothing(shared, tmp_path):
    """The sidecar moves the call's folder away and leaves a link to the helper's own folder with the same name."""
    own = tmp_path / "own"
    own.mkdir()
    (own / "audio.m4a").write_text("sor_secret")
    (tmp_path / "song").write_bytes(b"audio")
    out = tmp_path / "out"
    with shared.call() as folder:
        os.rename(inside(shared, folder), os.path.join(shared.path, "moved"))
        os.symlink(own, os.path.join(shared.path, folder.name))
        folder.put(str(tmp_path / "song"), "in.m4a")
        with pytest.raises(FetchFailed, match="can't be opened"):
            folder.take("audio.m4a", str(out), 1000, "step")
    assert os.listdir(own) == ["audio.m4a"] and not out.exists()
    assert os.listdir(shared.path) == ["moved"]  # the link is gone, what it led to is not


def test_leftovers_are_cleared_and_nothing_else(shared, tmp_path):
    own = tmp_path / "own"
    own.mkdir()
    (own / "keep").write_text("x")
    os.makedirs(os.path.join(shared.path, "call-0123456789abcdef", "sub"))
    os.symlink(own, os.path.join(shared.path, "call-fedcba9876543210"))
    for name in ("music", "call-me", "call-0123456789ABCDEE"):
        os.mkdir(os.path.join(shared.path, name))
    open(os.path.join(shared.path, "plugin.sock"), "w").close()
    shared.clear()
    assert sorted(os.listdir(shared.path)) == sorted(["music", "call-me", "call-0123456789ABCDEE", "plugin.sock"])
    assert (own / "keep").exists()
    SharedFolder(str(tmp_path / "nope")).clear()  # not there: nothing to do


def test_a_folder_that_cannot_be_used_is_explained(shared, tmp_path):
    assert shared.problem() is None
    assert "is not a folder" in SharedFolder(str(tmp_path / "nope")).problem()
    if os.getuid() != 0:
        os.chmod(shared.path, 0o500)
        assert "is not writable by this helper" in shared.problem()
        os.chmod(shared.path, 0o700)
