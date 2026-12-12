# Rule: plan section 4B, the per-user sweep on each check (approval items 1, 4
# to 12, 23).
# Checks what one sweep does to each of a user's files in the work folder and
# the output folder: broken outputs, idle raw files, failed conversions,
# quarantine, finished files and other users' files.
# A pass means nothing a failed recording or conversion leaves behind is lost
# or stranded: it is converted, delivered, or parked in failed/, and only by
# the process that owns it.
import errno
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resilience.storage import AttemptStore  # noqa: E402
from resilience.sweep import Sweeper  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 3600
STAMP = "2026.01.02_03-04-05"
RAW = f"TK_alice_{STAMP}_flv.mp4"
MP4 = f"TK_alice_{STAMP}.mp4"
RAW_2 = "TK_alice_2026.02.02_03-04-05_flv.mp4"
MP4_2 = "TK_alice_2026.02.02_03-04-05.mp4"
RAW_BYTES = b"raw-stream" * 100


def _make(path, data=RAW_BYTES, age=2 * HOUR):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (NOW - age, NOW - age))
    return path


def _mp4_name(raw):
    raw = str(raw)
    for suffix in ("_flv.mp4", "_hls.ts"):
        if raw.endswith(suffix):
            return raw.removesuffix(suffix) + ".mp4"
    raise AssertionError(f"not a raw name: {raw}")


def _warned(caplog):
    return any(r.levelno >= logging.WARNING for r in caplog.records)


class FakeConverter:
    """Stands in for VideoManagement.convert_to_mp4(file, bitrate, ffmpeg_path)."""

    def __init__(self, outcome="ok"):
        self.outcome = outcome
        self.calls = []

    def __call__(self, file, bitrate=None, ffmpeg_path=None):
        self.calls.append(str(file))
        out = _mp4_name(file)
        if self.outcome == "ok":
            Path(out).write_bytes(b"converted:" + Path(file).read_bytes())
            os.remove(file)
            return out
        if self.outcome == "empty":
            os.remove(file)
            return None
        Path(out).write_bytes(b"half-written")
        if self.outcome == "raise":
            raise RuntimeError("ffmpeg crashed")
        return None


class Folders:
    def __init__(self, tmp_path):
        self.output = tmp_path / "out"
        self.work = tmp_path / "config" / "recordings"
        self.output.mkdir()
        self.work.mkdir(parents=True)


@pytest.fixture
def folders(tmp_path):
    return Folders(tmp_path)


@pytest.fixture
def make_sweeper(folders):
    def make(**overrides):
        staging = overrides.pop("staging_dir", folders.work)
        options = dict(
            convert=FakeConverter(),
            bitrate=None,
            ffmpeg_path=None,
            now=lambda: NOW,
            free_bytes=lambda folder: 10**12,
            copy=shutil.copy2,
        )
        options.update(overrides)
        if "attempts" not in options:
            options["attempts"] = AttemptStore(staging)
        user = options.pop("user", "alice")
        output = options.pop("output_dir", folders.output)
        return Sweeper(user, output, staging, **options)

    return make


def _names(folder):
    return sorted(p.name for p in Path(folder).iterdir())


class TestBrokenOutput:
    """An .mp4 beside its own raw file is a broken conversion: deleted, never moved."""

    @pytest.mark.parametrize("where", ["work", "output"])
    def test_mp4_beside_its_raw_file_is_deleted_and_not_moved(
        self, folders, make_sweeper, caplog, where
    ):
        folder = getattr(folders, where)
        _make(folder / RAW, age=60)
        _make(folder / MP4, b"broken", age=60)

        make_sweeper().sweep()

        assert not (folder / MP4).exists()
        assert (folder / RAW).exists()
        assert MP4 not in _names(folders.output)
        assert "Deleted incomplete" in caplog.text

    def test_mp4_beside_an_hls_raw_file_is_deleted(self, folders, make_sweeper):
        _make(folders.work / f"TK_alice_{STAMP}_hls.ts", age=60)
        _make(folders.work / MP4, b"broken", age=60)

        make_sweeper().sweep()

        assert _names(folders.work) == [f"TK_alice_{STAMP}_hls.ts"]
        assert _names(folders.output) == []

    def test_broken_output_is_deleted_before_the_raw_file_is_converted(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        _make(folders.output / MP4, b"broken")
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == [str(folders.output / RAW)]
        assert (folders.output / MP4).read_bytes() == b"converted:" + RAW_BYTES

    def test_a_broken_output_that_cannot_be_deleted_is_never_delivered(
        self, monkeypatch, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW, age=60)
        broken = _make(folders.work / MP4, b"broken", age=60)
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path) == broken:
                raise PermissionError(errno.EACCES, "busy")
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", unlink)

        make_sweeper().sweep()

        assert _names(folders.work) == [MP4, RAW]
        assert _names(folders.output) == []
        assert f"Could not handle {MP4}" in caplog.text


class TestRawConversion:
    """Idle raw files are converted after 1 hour; space is checked first."""

    def test_raw_file_modified_less_than_an_hour_ago_is_untouched(
        self, folders, make_sweeper
    ):
        _make(folders.work / RAW, age=HOUR - 1)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == []
        assert _names(folders.work) == [RAW]

    def test_raw_file_idle_exactly_an_hour_is_converted(self, folders, make_sweeper):
        _make(folders.work / RAW, age=HOUR)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == [str(folders.work / RAW)]

    def test_idle_raw_file_in_the_work_folder_is_delivered_in_the_same_sweep(
        self, folders, make_sweeper
    ):
        _make(folders.work / RAW)

        make_sweeper().sweep()

        assert _names(folders.work) == []
        assert (folders.output / MP4).read_bytes() == b"converted:" + RAW_BYTES

    def test_idle_raw_file_in_the_output_folder_is_converted_in_place(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == [str(folders.output / RAW)]
        assert _names(folders.output) == [MP4]
        assert _names(folders.work) == []

    def test_conversion_passes_the_bitrate_and_ffmpeg_path(self, folders, make_sweeper):
        _make(folders.work / RAW)
        seen = []

        def convert(file, bitrate=None, ffmpeg_path=None):
            seen.append((bitrate, ffmpeg_path))
            return FakeConverter()(file, bitrate, ffmpeg_path)

        make_sweeper(convert=convert, bitrate="1M", ffmpeg_path="/bin/ff").sweep()

        assert seen == [("1M", "/bin/ff")]

    def test_success_clears_the_counter(self, folders, make_sweeper):
        _make(folders.work / RAW)
        attempts = AttemptStore(folders.work)
        attempts.increment(RAW)
        attempts.increment(RAW)

        make_sweeper(attempts=attempts).sweep()

        assert attempts.get(RAW) == 0
        assert not (folders.work / f"{RAW}.attempts").exists()

    def test_empty_raw_file_removed_by_the_converter_is_not_a_failure(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW, b"")
        attempts = AttemptStore(folders.work)

        make_sweeper(convert=FakeConverter("empty"), attempts=attempts).sweep()

        assert attempts.get(RAW) == 0
        assert _names(folders.work) == []
        assert "attempt" not in caplog.text

    def test_raw_file_is_not_converted_while_its_folder_lacks_space(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW)
        convert = FakeConverter()
        asked = []
        attempts = AttemptStore(folders.work)

        def free_bytes(folder):
            asked.append(Path(folder))
            return len(RAW_BYTES) - 1

        make_sweeper(convert=convert, free_bytes=free_bytes, attempts=attempts).sweep()

        assert convert.calls == []
        assert folders.work in asked
        assert attempts.get(RAW) == 0
        assert _names(folders.work) == [RAW]
        assert "Not enough free space" in caplog.text

    def test_raw_file_waiting_for_space_is_converted_once_there_is_room(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        space = [0]
        sweeper = make_sweeper(free_bytes=lambda folder: space[0])

        sweeper.sweep()
        space[0] = 10**12
        sweeper.sweep()

        assert _names(folders.output) == [MP4]

    def test_without_a_work_folder_only_the_output_folder_is_swept(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        _make(folders.work / RAW_2)
        convert = FakeConverter()

        make_sweeper(
            staging_dir=None, convert=convert, attempts=AttemptStore(None)
        ).sweep()

        assert convert.calls == [str(folders.output / RAW)]
        assert _names(folders.output) == [MP4]
        assert _names(folders.work) == [RAW_2]

    def test_free_space_is_read_from_the_disk_by_default(
        self, monkeypatch, folders, caplog
    ):
        _make(folders.output / RAW)
        asked = []
        real_disk_usage = shutil.disk_usage

        def disk_usage(folder):
            asked.append(Path(folder))
            return real_disk_usage(folder)._replace(free=len(RAW_BYTES) - 1)

        monkeypatch.setattr(shutil, "disk_usage", disk_usage)
        convert = FakeConverter()

        Sweeper("alice", folders.output, None, convert=convert, now=lambda: NOW).sweep()

        assert convert.calls == []
        assert folders.output in asked
        assert "Not enough free space" in caplog.text

    def test_the_default_converter_is_upstreams_at_the_time_of_the_sweep(
        self, monkeypatch, folders
    ):
        _make(folders.output / RAW)
        sweeper = Sweeper(
            "alice",
            folders.output,
            None,
            bitrate="1M",
            ffmpeg_path="/bin/ff",
            now=lambda: NOW,
            free_bytes=lambda folder: 10**12,
        )
        seen = []

        def convert(file, bitrate=None, ffmpeg_path=None):
            seen.append((file, bitrate, ffmpeg_path))
            return FakeConverter()(file, bitrate, ffmpeg_path)

        monkeypatch.setattr(
            "utils.video_management.VideoManagement.convert_to_mp4", convert
        )

        sweeper.sweep()

        assert seen == [(str(folders.output / RAW), "1M", "/bin/ff")]
        assert _names(folders.output) == [MP4]


class TestFailedConversion:
    """A failed conversion deletes its broken output, keeps the raw file, and counts."""

    @pytest.mark.parametrize("outcome", ["fail", "raise"])
    def test_failed_conversion_keeps_the_raw_file_and_counts_one(
        self, folders, make_sweeper, caplog, outcome
    ):
        _make(folders.work / RAW)
        attempts = AttemptStore(folders.work)

        make_sweeper(convert=FakeConverter(outcome), attempts=attempts).sweep()

        assert (folders.work / RAW).read_bytes() == RAW_BYTES
        assert not (folders.work / MP4).exists()
        assert MP4 not in _names(folders.output)
        assert attempts.get(RAW) == 1
        assert "attempt 1 of 3" in caplog.text

    def test_failed_conversion_is_retried_on_the_next_check(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW)
        convert = FakeConverter("fail")
        attempts = AttemptStore(folders.work)
        sweeper = make_sweeper(convert=convert, attempts=attempts)

        sweeper.sweep()
        sweeper.sweep()

        assert len(convert.calls) == 2
        assert attempts.get(RAW) == 2
        assert "attempt 2 of 3" in caplog.text

    def test_failure_while_the_folder_is_out_of_space_is_not_counted(
        self, folders, make_sweeper
    ):
        _make(folders.work / RAW)
        attempts = AttemptStore(folders.work)
        convert = FakeConverter("fail")

        def free_bytes(folder):
            return 0 if convert.calls else 10**12

        make_sweeper(convert=convert, free_bytes=free_bytes, attempts=attempts).sweep()

        assert convert.calls == [str(folders.work / RAW)]
        assert attempts.get(RAW) == 0
        assert (folders.work / RAW).exists()
        assert not (folders.work / MP4).exists()

    def test_count_survives_a_new_sweeper_when_kept_in_the_work_folder(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW)

        make_sweeper(
            convert=FakeConverter("fail"), attempts=AttemptStore(folders.work)
        ).sweep()
        make_sweeper(
            convert=FakeConverter("fail"), attempts=AttemptStore(folders.work)
        ).sweep()

        assert AttemptStore(folders.work).get(RAW) == 2
        assert "attempt 2 of 3" in caplog.text

    def test_no_counter_file_is_written_to_the_output_folder(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)

        make_sweeper(
            convert=FakeConverter("fail"), attempts=AttemptStore(folders.work)
        ).sweep()

        assert _names(folders.output) == [RAW]
        assert AttemptStore(folders.work).get(RAW) == 1

    def test_a_failed_hls_conversion_deletes_its_broken_output(
        self, folders, make_sweeper
    ):
        hls = f"TK_alice_{STAMP}_hls.ts"
        _make(folders.output / hls)

        make_sweeper(
            convert=FakeConverter("fail"), attempts=AttemptStore(folders.work)
        ).sweep()

        assert _names(folders.output) == [hls]
        assert AttemptStore(folders.work).get(hls) == 1

    def test_a_converter_that_fails_before_writing_anything_counts_one(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.output / RAW)
        attempts = AttemptStore(folders.work)

        def convert(file, bitrate=None, ffmpeg_path=None):
            raise RuntimeError("ffmpeg not found")

        make_sweeper(convert=convert, attempts=attempts).sweep()

        assert _names(folders.output) == [RAW]
        assert attempts.get(RAW) == 1
        assert "attempt 1 of 3" in caplog.text
        assert "Could not handle" not in caplog.text

    def test_a_counter_whose_raw_file_is_gone_is_removed(self, folders, make_sweeper):
        # The raw file was removed by hand between checks.
        _make(folders.work / f"{RAW}.attempts", b"2")

        make_sweeper(attempts=AttemptStore(folders.work)).sweep()

        assert _names(folders.work) == []

    @pytest.mark.parametrize("where", ["work", "output"])
    def test_a_counter_whose_raw_file_is_still_there_is_kept(
        self, folders, make_sweeper, where
    ):
        _make(getattr(folders, where) / RAW, age=60)
        _make(folders.work / f"{RAW}.attempts", b"2")

        make_sweeper(attempts=AttemptStore(folders.work)).sweep()

        assert AttemptStore(folders.work).get(RAW) == 2

    def test_another_users_counter_is_kept_when_its_raw_file_is_gone(
        self, folders, make_sweeper
    ):
        counter = f"TK_bob_{STAMP}_flv.mp4.attempts"
        _make(folders.work / counter, b"2")

        make_sweeper(attempts=AttemptStore(folders.work)).sweep()

        assert _names(folders.work) == [counter]

    def test_counters_are_kept_while_the_output_folder_cannot_be_listed(
        self, tmp_path, folders, make_sweeper
    ):
        not_a_folder = tmp_path / "out-file"
        not_a_folder.write_bytes(b"x")
        _make(folders.work / f"{RAW}.attempts", b"2")

        make_sweeper(
            output_dir=not_a_folder, attempts=AttemptStore(folders.work)
        ).sweep()

        assert AttemptStore(folders.work).get(RAW) == 2


class TestQuarantine:
    """The third counted failure parks the raw file in <output>/failed/ for good."""

    @pytest.mark.parametrize("where", ["work", "output"])
    def test_third_failure_moves_the_raw_file_to_failed(
        self, folders, make_sweeper, caplog, where
    ):
        folder = getattr(folders, where)
        _make(folder / RAW)
        attempts = AttemptStore(folders.work)
        sweeper = make_sweeper(convert=FakeConverter("fail"), attempts=attempts)

        for _ in range(3):
            sweeper.sweep()

        assert (folders.output / "failed" / RAW).read_bytes() == RAW_BYTES
        assert not (folder / RAW).exists()
        assert attempts.get(RAW) == 0
        assert "could not be converted after 3 attempts" in caplog.text

    def test_quarantined_file_is_never_converted_again(self, folders, make_sweeper):
        _make(folders.work / RAW)
        convert = FakeConverter("fail")
        sweeper = make_sweeper(convert=convert)

        for _ in range(5):
            sweeper.sweep()

        assert len(convert.calls) == 3
        assert (folders.output / "failed" / RAW).exists()

    def test_quarantine_without_a_work_folder_uses_the_output_folder(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        sweeper = make_sweeper(
            staging_dir=None,
            convert=FakeConverter("fail"),
            attempts=AttemptStore(None),
        )

        for _ in range(3):
            sweeper.sweep()

        assert _names(folders.output) == ["failed"]
        assert (folders.output / "failed" / RAW).exists()

    def test_failed_move_to_failed_keeps_the_file_and_retries_without_converting(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW)
        blocker = folders.output / "failed"
        blocker.write_bytes(b"a file where the failed folder should be")
        convert = FakeConverter("fail")
        attempts = AttemptStore(folders.work)
        sweeper = make_sweeper(convert=convert, attempts=attempts)

        for _ in range(3):
            sweeper.sweep()
        caplog.clear()
        sweeper.sweep()

        assert (folders.work / RAW).read_bytes() == RAW_BYTES
        assert attempts.get(RAW) == 3
        assert len(convert.calls) == 3
        assert "Could not move" in caplog.text

        blocker.unlink()
        sweeper.sweep()

        assert (folders.output / "failed" / RAW).exists()
        assert not (folders.work / RAW).exists()
        assert len(convert.calls) == 3


def _disk_full_copy(src, dst, *args, **kwargs):
    Path(dst).write_bytes(b"half")
    raise OSError(errno.ENOSPC, "No space left on device")


class TestMoveFinished:
    """A finished .mp4 in the work folder is delivered on every check, forever."""

    def test_finished_mp4_is_moved_on_every_check_with_no_wait(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / MP4, b"finished", age=0)
        sweeper = make_sweeper()

        sweeper.sweep()
        _make(folders.work / MP4_2, b"second", age=0)
        sweeper.sweep()

        assert (folders.output / MP4).read_bytes() == b"finished"
        assert (folders.output / MP4_2).read_bytes() == b"second"
        assert _names(folders.work) == []
        assert "Moved" in caplog.text

    def test_failed_delivery_keeps_the_file_and_never_counts_it(
        self, folders, make_sweeper, caplog
    ):
        _make(folders.work / MP4, b"finished", age=0)
        attempts = AttemptStore(folders.work)
        sweeper = make_sweeper(copy=_disk_full_copy, attempts=attempts)

        for _ in range(4):
            sweeper.sweep()

        assert _names(folders.work) == [MP4]
        assert (folders.work / MP4).read_bytes() == b"finished"
        assert _names(folders.output) == []
        assert attempts.get(MP4) == 0
        assert caplog.text.count("Could not move") == 4

    def test_delivery_is_retried_after_space_returns(self, folders, make_sweeper):
        _make(folders.work / MP4, b"finished", age=0)
        copies = [_disk_full_copy]

        def copy(src, dst, *args, **kwargs):
            return copies[0](src, dst)

        sweeper = make_sweeper(copy=copy)
        sweeper.sweep()
        copies[0] = shutil.copy2
        sweeper.sweep()

        assert (folders.output / MP4).read_bytes() == b"finished"
        assert _names(folders.work) == []

    def test_mp4_in_the_output_folder_with_no_raw_file_is_untouched(
        self, folders, make_sweeper
    ):
        _make(folders.output / MP4, b"delivered", age=10 * HOUR)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert (folders.output / MP4).read_bytes() == b"delivered"
        assert convert.calls == []

    def test_same_work_and_output_folder_moves_nothing(self, folders, make_sweeper):
        _make(folders.output / MP4, b"finished", age=0)

        def no_copy(*args, **kwargs):
            pytest.fail("a file was copied onto itself")

        make_sweeper(staging_dir=folders.output, copy=no_copy).sweep()

        assert (folders.output / MP4).read_bytes() == b"finished"


class TestOwnership:
    """Only this user's recordings are touched; failed/ and unknown names are not."""

    OTHER_RAW = f"TK_bob_{STAMP}_flv.mp4"
    PREFIX_RAW = f"TK_alice_bar_{STAMP}_flv.mp4"
    PREFIX_MP4 = f"TK_alice_bar_{STAMP}.mp4"

    def test_other_users_files_are_untouched(self, folders, make_sweeper):
        for folder in (folders.work, folders.output):
            _make(folder / self.OTHER_RAW)
            _make(folder / self.PREFIX_RAW)
            _make(folder / self.PREFIX_MP4, b"broken")
        _make(folders.work / f"TK_bob_{STAMP}.mp4", b"bob finished", age=0)
        before_work, before_out = _names(folders.work), _names(folders.output)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == []
        assert _names(folders.work) == before_work
        assert _names(folders.output) == before_out

    def test_a_shorter_user_does_not_claim_a_longer_users_files(
        self, folders, make_sweeper
    ):
        _make(folders.output / RAW)
        convert = FakeConverter()

        make_sweeper(user="ali", convert=convert).sweep()

        assert convert.calls == []
        assert _names(folders.output) == [RAW]

    def test_unknown_names_are_untouched(self, folders, make_sweeper):
        names = [
            f"{MP4}.partial",
            f"{self.OTHER_RAW}.attempts",
            "notes.txt",
            "alice.mp4",
        ]
        for name in names:
            _make(folders.work / name, b"x")
            _make(folders.output / name, b"x")

        make_sweeper().sweep()

        assert _names(folders.work) == sorted(names)
        assert _names(folders.output) == sorted(names)

    def test_failed_folder_is_never_scanned(self, folders, make_sweeper):
        _make(folders.output / "failed" / RAW)
        convert = FakeConverter()

        make_sweeper(convert=convert).sweep()

        assert convert.calls == []
        assert _names(folders.output / "failed") == [RAW]

    def test_waiting_count_is_the_users_files_in_the_work_folder(
        self, folders, make_sweeper
    ):
        _make(folders.work / RAW, age=60)
        _make(folders.work / MP4_2)
        _make(folders.work / self.OTHER_RAW)
        _make(folders.work / "notes.txt")
        _make(folders.output / "TK_alice_2026.03.02_03-04-05_flv.mp4", age=60)

        assert make_sweeper().waiting_count() == 2

    def test_a_folder_named_like_a_recording_is_not_a_recording(
        self, folders, make_sweeper, caplog
    ):
        (folders.work / RAW).mkdir()
        _make(folders.work / RAW_2, age=60)
        convert = FakeConverter()
        sweeper = make_sweeper(convert=convert)

        sweeper.sweep()

        assert sweeper.waiting_count() == 1
        assert convert.calls == []
        assert (folders.work / RAW).is_dir()
        assert not _warned(caplog)


class FailingAttempts(AttemptStore):
    def __init__(self, bad_name):
        super().__init__(None)
        self.bad_name = bad_name

    def get(self, name):
        if name == self.bad_name:
            raise RuntimeError("unexpected counter error")
        return super().get(name)


class TestSweepNeverRaises:
    """Errors are logged and skipped; the sweep goes on and never raises."""

    def test_unlistable_work_folder_is_logged_and_the_output_folder_still_swept(
        self, tmp_path, folders, make_sweeper, caplog
    ):
        not_a_folder = tmp_path / "recordings-file"
        not_a_folder.write_bytes(b"x")
        _make(folders.output / RAW)

        make_sweeper(staging_dir=not_a_folder, attempts=AttemptStore(None)).sweep()

        assert _names(folders.output) == [MP4]
        assert _warned(caplog)

    def test_unlistable_output_folder_is_logged_and_the_work_folder_still_swept(
        self, tmp_path, folders, make_sweeper, caplog
    ):
        not_a_folder = tmp_path / "out-file"
        not_a_folder.write_bytes(b"x")
        _make(folders.work / RAW, age=60)
        _make(folders.work / MP4, b"broken", age=60)

        make_sweeper(output_dir=not_a_folder).sweep()

        assert _names(folders.work) == [RAW]
        assert _warned(caplog)

    def test_error_on_one_file_does_not_stop_the_others(
        self, folders, make_sweeper, caplog
    ):
        bad = "TK_alice_2026.01.01_00-00-00_flv.mp4"
        _make(folders.output / bad)
        _make(folders.output / RAW)

        make_sweeper(attempts=FailingAttempts(bad)).sweep()

        assert (folders.output / MP4).exists()
        assert (folders.output / bad).exists()
        assert "unexpected counter error" in caplog.text

    def test_a_folder_that_stops_listing_mid_sweep_leaves_the_other_swept(
        self, monkeypatch, folders, make_sweeper, caplog
    ):
        _make(folders.work / RAW_2)
        _make(folders.output / RAW)
        real_listdir = os.listdir
        work_listings = []

        def listdir(path):
            if Path(path) == folders.work:
                work_listings.append(path)
                if len(work_listings) > 1:
                    raise PermissionError(errno.EACCES, "Permission denied")
            return real_listdir(path)

        monkeypatch.setattr(os, "listdir", listdir)

        make_sweeper().sweep()

        assert _names(folders.output) == [MP4]
        assert (folders.work / RAW_2).read_bytes() == RAW_BYTES
        assert f"Cannot list {folders.work}" in caplog.text
        assert "Sweep for" not in caplog.text

    def test_an_unexpected_error_outside_one_file_is_logged_and_not_raised(
        self, monkeypatch, folders, make_sweeper, caplog
    ):
        def listdir(path):
            raise RuntimeError("unexpected listing error")

        monkeypatch.setattr(os, "listdir", listdir)

        make_sweeper().sweep()

        assert "Sweep for @alice failed: unexpected listing error" in caplog.text

    def test_waiting_count_of_an_unlistable_work_folder_is_zero(
        self, tmp_path, make_sweeper
    ):
        not_a_folder = tmp_path / "recordings-file"
        not_a_folder.write_bytes(b"x")

        sweeper = make_sweeper(staging_dir=not_a_folder, attempts=AttemptStore(None))

        assert sweeper.waiting_count() == 0
