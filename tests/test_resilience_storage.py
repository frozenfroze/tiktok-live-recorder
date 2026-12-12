# Rule: plan sections 4B and 4C, file ownership and the safe move (approval
# items 7, 10, 23).
# Checks recording name parsing, the copy-then-rename move, the move to failed/
# and the conversion attempt counter.
# A pass means a user's process only ever touches its own files, a finished
# file reaches the output folder whole or not at all, and the attempt count
# survives a restart when it is kept on disk.
import errno
import logging
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resilience.storage import (  # noqa: E402
    AttemptStore,
    move_to_failed,
    parse_recording_name,
    safe_move,
)

STAMP = "2026.01.02_03-04-05"


def _fields(parsed):
    """(user, timestamp, kind) from a named tuple, a plain tuple or an object."""
    if hasattr(parsed, "user"):
        return parsed.user, parsed.timestamp, parsed.kind
    return tuple(parsed)


def _make(path, data=b"video-bytes" * 100):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _disk_full_copy(src, dst, *args, **kwargs):
    Path(dst).write_bytes(b"half")
    raise OSError(errno.ENOSPC, "No space left on device")


def _short_copy(src, dst, *args, **kwargs):
    Path(dst).write_bytes(Path(src).read_bytes()[:-1])


class RecordingCopy:
    def __init__(self):
        self.calls = []
        self.partial_existed = []

    def __call__(self, src, dst, *args, **kwargs):
        self.calls.append((str(src), str(dst)))
        self.partial_existed.append(Path(dst).exists())
        return shutil.copy2(src, dst)


class DurabilitySpy:
    """Records each fsync (inode, is a folder) and the replaces and deletes around it.

    fail_file / fail_folder: an errno the fsync of a file / folder raises.
    """

    def __init__(self, monkeypatch, fail_file=None, fail_folder=None):
        self.events = []
        real_fsync, real_replace, real_unlink = os.fsync, os.replace, os.unlink

        def fsync(fd):
            info = os.fstat(fd)
            is_folder = stat.S_ISDIR(info.st_mode)
            self.events.append(("fsync", info.st_ino, is_folder))
            err = fail_folder if is_folder else fail_file
            if err is not None:
                raise OSError(err, os.strerror(err))
            return real_fsync(fd)

        def replace(a, b, *args, **kwargs):
            self.events.append(("replace", str(a), str(b)))
            return real_replace(a, b, *args, **kwargs)

        def unlink(path, *args, **kwargs):
            self.events.append(("unlink", str(path)))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(os, "unlink", unlink)

    def assert_durable_before_delete(self, src, dest):
        """The copy is synced before its rename, the folder before the source goes."""
        partial = str(dest) + ".partial"
        synced_copy = self.events.index(("fsync", dest.stat().st_ino, False))
        renamed = self.events.index(("replace", partial, str(dest)))
        synced_folder = self.events.index(("fsync", dest.parent.stat().st_ino, True))
        deleted = self.events.index(("unlink", str(src)))
        assert synced_copy < renamed < synced_folder < deleted


class TestRecordingNames:
    """Name parsing and ownership: user, timestamp and raw or finished."""

    @pytest.mark.parametrize(
        "name, expected",
        [
            (f"TK_alice_{STAMP}_flv.mp4", ("alice", STAMP, "raw")),
            (f"TK_alice_{STAMP}_hls.ts", ("alice", STAMP, "raw")),
            (f"TK_alice_{STAMP}.mp4", ("alice", STAMP, "mp4")),
            (f"TK_foo_bar_{STAMP}_flv.mp4", ("foo_bar", STAMP, "raw")),
            (f"TK_foo_bar_{STAMP}.mp4", ("foo_bar", STAMP, "mp4")),
        ],
    )
    def test_recording_names_give_user_timestamp_and_kind(self, name, expected):
        assert _fields(parse_recording_name(name)) == expected

    def test_raw_flv_file_is_never_read_as_a_finished_mp4(self):
        assert _fields(parse_recording_name(f"TK_alice_{STAMP}_flv.mp4"))[2] == "raw"

    def test_ownership_is_by_exact_user(self):
        user = _fields(parse_recording_name(f"TK_foo_{STAMP}_flv.mp4"))[0]

        assert user == "foo"
        assert user != "fo"
        assert _fields(parse_recording_name(f"TK_foo_bar_{STAMP}.mp4"))[0] != "foo"

    @pytest.mark.parametrize(
        "name",
        [
            f"TK_alice_{STAMP}_flv.mp4.partial",
            f"TK_alice_{STAMP}.mp4.partial",
            f"TK_alice_{STAMP}_flv.mp4.attempts",
            "notes.txt",
            f"alice_{STAMP}.mp4",
            "TK_alice_2026-01-02.mp4",
            "tiktok-recorder.log",
        ],
    )
    def test_other_names_are_not_recordings(self, name):
        assert parse_recording_name(name) is None


class TestSafeMove:
    """Copy to .partial, check the size, rename, then delete the source."""

    def test_move_copies_to_partial_renames_and_deletes_the_source(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()
        copy = RecordingCopy()

        assert safe_move(src, dest, copy=copy) is True

        assert copy.calls and copy.calls[0][1] == str(dest) + ".partial"
        assert dest.read_bytes() == b"video-bytes" * 100
        assert not src.exists()
        assert not Path(str(dest) + ".partial").exists()

    def test_stale_partial_is_removed_before_the_copy(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        _make(Path(str(dest) + ".partial"), b"stale")
        copy = RecordingCopy()

        assert safe_move(src, dest, copy=copy) is True

        assert copy.partial_existed == [False]
        assert dest.read_bytes() == b"video-bytes" * 100
        assert not Path(str(dest) + ".partial").exists()

    def test_failed_copy_removes_the_partial_and_keeps_the_source(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()

        assert safe_move(src, dest, copy=_disk_full_copy) is False

        assert src.read_bytes() == b"video-bytes" * 100
        assert not dest.exists()
        assert not Path(str(dest) + ".partial").exists()

    def test_copy_of_the_wrong_size_counts_as_a_failed_copy(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()

        assert safe_move(src, dest, copy=_short_copy) is False

        assert src.exists()
        assert not dest.exists()
        assert not Path(str(dest) + ".partial").exists()

    def test_failed_rename_removes_the_partial_and_keeps_the_source(
        self, monkeypatch, tmp_path
    ):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()
        real_replace, real_rename = os.replace, os.rename

        def refuse_partial(real):
            def rename(a, b, *args, **kwargs):
                if str(a).endswith(".partial"):
                    raise OSError(errno.EIO, "rename failed")
                return real(a, b, *args, **kwargs)

            return rename

        monkeypatch.setattr(os, "replace", refuse_partial(real_replace))
        monkeypatch.setattr(os, "rename", refuse_partial(real_rename))

        assert safe_move(src, dest, copy=shutil.copy2) is False

        assert src.exists()
        assert not dest.exists()
        assert not Path(str(dest) + ".partial").exists()

    def test_existing_destination_is_replaced(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4", b"new-complete")
        dest = _make(tmp_path / "out" / src.name, b"old")

        assert safe_move(src, dest, copy=shutil.copy2) is True

        assert dest.read_bytes() == b"new-complete"
        assert not src.exists()

    def test_source_that_cannot_be_deleted_still_reports_success(
        self, monkeypatch, tmp_path, caplog
    ):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()
        real_unlink, real_remove = os.unlink, os.remove

        def refuse_source(real):
            def delete(path, *args, **kwargs):
                if Path(path) == src:
                    raise PermissionError(errno.EACCES, "busy")
                return real(path, *args, **kwargs)

            return delete

        monkeypatch.setattr(os, "unlink", refuse_source(real_unlink))
        monkeypatch.setattr(os, "remove", refuse_source(real_remove))

        assert safe_move(src, dest, copy=shutil.copy2) is True

        assert dest.read_bytes() == b"video-bytes" * 100
        assert src.exists()
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_same_source_and_destination_copies_and_deletes_nothing(self, tmp_path):
        src = _make(tmp_path / "out" / f"TK_alice_{STAMP}.mp4")
        copy = RecordingCopy()

        assert safe_move(src, tmp_path / "out" / src.name, copy=copy) is True

        assert copy.calls == []
        assert src.read_bytes() == b"video-bytes" * 100

    def test_missing_destination_folder_is_created(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / "deeper" / src.name

        assert safe_move(src, dest, copy=shutil.copy2) is True

        assert dest.exists()
        assert not src.exists()

    def test_source_gone_before_its_delete_reports_success_without_a_warning(
        self, tmp_path, caplog
    ):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()

        def copy_then_lose_source(a, b, *args, **kwargs):
            shutil.copy2(a, b)
            os.remove(a)

        assert safe_move(src, dest, copy=copy_then_lose_source) is True

        assert dest.read_bytes() == b"video-bytes" * 100
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


class TestDurableMove:
    """The copy and its folder reach the disk before the source is deleted."""

    @pytest.fixture
    def move(self, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}.mp4")
        dest = tmp_path / "out" / src.name
        dest.parent.mkdir()
        return src, dest

    def test_copy_and_folder_are_synced_before_the_source_is_deleted(
        self, monkeypatch, move
    ):
        src, dest = move
        spy = DurabilitySpy(monkeypatch)

        assert safe_move(src, dest, copy=shutil.copy2) is True

        spy.assert_durable_before_delete(src, dest)

    def test_a_copy_that_cannot_be_synced_is_a_failed_copy(self, monkeypatch, move):
        src, dest = move
        DurabilitySpy(monkeypatch, fail_file=errno.EIO)

        assert safe_move(src, dest, copy=shutil.copy2) is False

        assert src.exists()
        assert not dest.exists()
        assert not Path(str(dest) + ".partial").exists()

    def test_a_folder_that_fails_to_sync_keeps_the_source(self, monkeypatch, move):
        src, dest = move
        DurabilitySpy(monkeypatch, fail_folder=errno.EIO)

        assert safe_move(src, dest, copy=shutil.copy2) is False

        assert src.exists()
        assert dest.read_bytes() == b"video-bytes" * 100

    @pytest.mark.parametrize("err", [errno.EINVAL, errno.ENOTSUP, errno.EACCES])
    def test_a_folder_that_cannot_be_synced_at_all_still_completes_the_move(
        self, monkeypatch, move, err
    ):
        # Some mounts refuse a folder fsync for good; refusing the move would
        # copy the same file again on every check for ever.
        src, dest = move
        DurabilitySpy(monkeypatch, fail_folder=err)

        assert safe_move(src, dest, copy=shutil.copy2) is True

        assert not src.exists()
        assert dest.read_bytes() == b"video-bytes" * 100

    def _refuse_folder_open(self, monkeypatch, folder, err):
        real_open = os.open

        def open_(path, flags, *args, **kwargs):
            if Path(path) == folder:
                raise OSError(err, os.strerror(err))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_)

    def test_a_folder_that_cannot_be_opened_for_sync_still_completes_the_move(
        self, monkeypatch, move
    ):
        src, dest = move
        self._refuse_folder_open(monkeypatch, dest.parent, errno.EACCES)

        assert safe_move(src, dest, copy=shutil.copy2) is True

        assert not src.exists()
        assert dest.read_bytes() == b"video-bytes" * 100

    def test_a_folder_that_fails_to_open_for_sync_keeps_the_source(
        self, monkeypatch, move
    ):
        src, dest = move
        self._refuse_folder_open(monkeypatch, dest.parent, errno.EIO)

        assert safe_move(src, dest, copy=shutil.copy2) is False

        assert src.exists()
        assert dest.read_bytes() == b"video-bytes" * 100


_VISIBLE_STAT_FIELDS = {
    "st_mode",
    "st_ino",
    "st_dev",
    "st_nlink",
    "st_uid",
    "st_gid",
    "st_size",
}


def _pretend_other_disk(monkeypatch, src, failed_dir):
    """Make the failed folder look like another device and refuse a direct rename."""
    real_stat, real_replace, real_rename = os.stat, os.replace, os.rename
    failed_root = str(failed_dir)

    def stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if str(path).startswith(failed_root):
            values = list(result)
            values[2] = result.st_dev + 1
            extra = {
                name: getattr(result, name)
                for name in dir(result)
                if name.startswith("st_") and name not in _VISIBLE_STAT_FIELDS
            }
            return os.stat_result(values, extra)
        return result

    def cross_device(real):
        def rename(a, b, *args, **kwargs):
            if Path(a) == src and str(b).startswith(failed_root):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(a, b, *args, **kwargs)

        return rename

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "replace", cross_device(real_replace))
    monkeypatch.setattr(os, "rename", cross_device(real_rename))


class TestMoveToFailed:
    """Rename on the same disk, safe move across disks, source kept on failure."""

    def test_same_disk_is_a_rename_without_a_copy(self, tmp_path):
        src = _make(tmp_path / "out" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"

        def no_copy(*args, **kwargs):
            pytest.fail("a second copy was made on the same disk")

        assert move_to_failed(src, failed, copy=no_copy) is True

        assert (failed / src.name).read_bytes() == b"video-bytes" * 100
        assert not src.exists()

    def test_across_disks_uses_the_safe_move(self, monkeypatch, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"
        failed.mkdir(parents=True)
        _pretend_other_disk(monkeypatch, src, failed)
        copy = RecordingCopy()

        assert move_to_failed(src, failed, copy=copy) is True

        assert copy.calls
        assert (failed / src.name).read_bytes() == b"video-bytes" * 100
        assert not src.exists()

    def test_across_disks_the_copy_is_synced_before_the_source_is_deleted(
        self, monkeypatch, tmp_path
    ):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"
        failed.mkdir(parents=True)
        _pretend_other_disk(monkeypatch, src, failed)
        spy = DurabilitySpy(monkeypatch)

        assert move_to_failed(src, failed, copy=shutil.copy2) is True

        spy.assert_durable_before_delete(src, failed / src.name)

    def test_failed_move_keeps_the_source(self, monkeypatch, tmp_path):
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"
        failed.mkdir(parents=True)
        _pretend_other_disk(monkeypatch, src, failed)

        assert move_to_failed(src, failed, copy=_disk_full_copy) is False

        assert src.read_bytes() == b"video-bytes" * 100
        assert not (failed / src.name).exists()

    def test_unusable_failed_folder_keeps_the_source(self, tmp_path):
        src = _make(tmp_path / "out" / f"TK_alice_{STAMP}_flv.mp4")
        failed = _make(tmp_path / "out" / "failed", b"a file, not a folder")

        assert move_to_failed(src, failed, copy=shutil.copy2) is False

        assert src.exists()

    def _refuse_rename_of(self, monkeypatch, src, err):
        real_replace = os.replace

        def replace(a, b, *args, **kwargs):
            if Path(a) == src:
                raise OSError(err, os.strerror(err))
            return real_replace(a, b, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)

    def test_a_failed_rename_on_the_same_disk_keeps_the_source_without_a_copy(
        self, monkeypatch, tmp_path
    ):
        src = _make(tmp_path / "out" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"
        self._refuse_rename_of(monkeypatch, src, errno.EIO)

        def no_copy(*args, **kwargs):
            pytest.fail("a second copy was made after a failed rename")

        assert move_to_failed(src, failed, copy=no_copy) is False

        assert src.read_bytes() == b"video-bytes" * 100
        assert not (failed / src.name).exists()

    def test_a_cross_device_rename_on_the_same_disk_uses_the_safe_move(
        self, monkeypatch, tmp_path
    ):
        # Two mounts of one device: st_dev matches, the rename still says EXDEV.
        src = _make(tmp_path / "work" / f"TK_alice_{STAMP}_flv.mp4")
        failed = tmp_path / "out" / "failed"
        self._refuse_rename_of(monkeypatch, src, errno.EXDEV)
        copy = RecordingCopy()

        assert move_to_failed(src, failed, copy=copy) is True

        assert copy.calls
        assert (failed / src.name).read_bytes() == b"video-bytes" * 100
        assert not src.exists()


class TestAttemptStore:
    """The conversion attempt counter, on disk or in memory."""

    NAME = f"TK_alice_{STAMP}_flv.mp4"
    OTHER = "TK_alice_2026.02.02_03-04-05_flv.mp4"

    def test_count_starts_at_zero_and_rises(self, tmp_path):
        store = AttemptStore(tmp_path)

        assert store.get(self.NAME) == 0
        store.increment(self.NAME)
        store.increment(self.NAME)
        assert store.get(self.NAME) == 2

    def test_count_is_kept_in_a_file_beside_the_recordings(self, tmp_path):
        AttemptStore(tmp_path).increment(self.NAME)

        assert (tmp_path / f"{self.NAME}.attempts").exists()

    def test_count_survives_a_new_instance(self, tmp_path):
        AttemptStore(tmp_path).increment(self.NAME)
        AttemptStore(tmp_path).increment(self.NAME)

        assert AttemptStore(tmp_path).get(self.NAME) == 2

    def test_clear_resets_the_count_and_removes_the_file(self, tmp_path):
        store = AttemptStore(tmp_path)
        store.increment(self.NAME)

        store.clear(self.NAME)

        assert store.get(self.NAME) == 0
        assert not (tmp_path / f"{self.NAME}.attempts").exists()

    def test_counts_are_per_file(self, tmp_path):
        store = AttemptStore(tmp_path)
        store.increment(self.NAME)

        assert store.get(self.OTHER) == 0

    def test_in_memory_mode_counts_without_writing_files(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        store = AttemptStore(None)

        store.increment(self.NAME)
        store.increment(self.NAME)

        assert store.get(self.NAME) == 2
        assert list(tmp_path.rglob("*")) == []
        store.clear(self.NAME)
        assert store.get(self.NAME) == 0
        assert AttemptStore(None).get(self.NAME) == 0

    @pytest.mark.parametrize("on_disk", [True, False], ids=["file", "memory"])
    def test_names_lists_every_counted_raw_file(self, tmp_path, on_disk):
        store = AttemptStore(tmp_path if on_disk else None)
        (tmp_path / "notes.txt").write_text("x")
        store.increment(self.NAME)
        store.increment(self.OTHER)

        assert sorted(store.names()) == sorted([self.NAME, self.OTHER])

    def test_an_unreadable_count_starts_again_from_zero(self, tmp_path):
        (tmp_path / f"{self.NAME}.attempts").write_text("not a number")
        store = AttemptStore(tmp_path)

        assert store.get(self.NAME) == 0
        assert store.increment(self.NAME) == 1
