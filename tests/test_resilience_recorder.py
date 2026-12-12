# Rule: plan section 4A, the per-user automatic loop, and the loop's side of
# section 4F (approval items 1, 3, 4, 11, 13, 19, 22, 25, 29 to 32).
# Checks ResilientRecorder: disk full no longer ends the loop, each check
# sweeps first, the stop flag never cuts a recording, the work folder is used
# when CONFIG_DIR is set, and no TikTok call is made while the WAF gate says
# wait, start-up included. Also pins the upstream names the fork relies on.
# A pass means a full disk or a WAF block costs at most the current recording,
# never the user's whole automatic loop.
import errno
import inspect
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from curl_cffi.requests.exceptions import Timeout as CurlTimeout  # noqa: E402

import core.tiktok_recorder as tiktok_recorder  # noqa: E402
from core.tiktok_api import TikTokAPI  # noqa: E402
from core.tiktok_recorder import TikTokRecorder  # noqa: E402
from utils.custom_exceptions import TikRecUnavailableError, UserLiveError  # noqa: E402
from utils.enums import Mode, TikTokError  # noqa: E402
from utils.recorder_config import RecorderConfig  # noqa: E402
from utils.video_management import VideoManagement  # noqa: E402

from resilience.recorder import (  # noqa: E402
    ResilientRecorder,
    build_recorder,
    is_disk_full,
)
from resilience.storage import parse_recording_name  # noqa: E402
from resilience.waf_backoff import (  # noqa: E402
    WafBackoff,
    backoff_from_environment,
    is_waf_block,
)

INTERVAL = 5
BIG_CHUNK = b"F" * (600 * 1024)


def start_due_pause(folder):
    """A real WAF pause in folder whose probe time has long passed."""
    WafBackoff(folder, now=lambda: 0.0).report_blocked("bob", False)


class StopLoop(BaseException):
    """Ends a loop that would otherwise run for ever."""


def waf_block():
    return UserLiveError(TikTokError.WAF_BLOCKED)


def not_live():
    return UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE)


class FakeStop:
    """The stop flag: wait(seconds) returns True once a stop is requested."""

    def __init__(self, events, stop_after_waits=None):
        self.events = events
        self.flag = False
        self.waits = []
        self.stop_after_waits = stop_after_waits

    def is_set(self):
        return self.flag

    def set(self):
        self.flag = True

    def wait(self, seconds):
        self.waits.append(seconds)
        self.events.append("wait")
        if (
            self.stop_after_waits is not None
            and len(self.waits) >= self.stop_after_waits
        ):
            self.flag = True
        if len(self.waits) > 50:
            raise StopLoop
        return self.flag


class FakeSweeper:
    def __init__(self, events, waiting=0, error=None, count_error=None):
        self.events = events
        self.waiting = waiting
        self.error = error
        self.count_error = count_error

    def sweep(self):
        self.events.append("sweep")
        if self.error:
            raise self.error

    def waiting_count(self):
        if self.count_error:
            raise self.count_error
        return self.waiting


class FakeGate:
    """Scripted WAF gate answers; records every report."""

    def __init__(self, events, answers=(), default="check"):
        self.events = events
        self.answers = list(answers)
        self.default = default

    def permission(self):
        return self.answers.pop(0) if self.answers else self.default

    def report_blocked(self, user, probe):
        self.events.append(("blocked", user, probe))

    def report_clear(self, user, probe):
        self.events.append(("clear", user, probe))

    def release_probe(self, *args, **kwargs):
        self.events.append(("release",))

    def status(self):
        return None

    def clear_claim(self):
        pass


class ScriptedAPI:
    """Fake TikTokAPI: scripted room lookups and liveness, one chunk per stream."""

    def __init__(self, events, lookups=(), alive=(), chunk=b"F" * 4096):
        self.events = events
        self.lookups = list(lookups)
        self.alive = list(alive)
        self.chunk = chunk
        self.live_urls = ["https://cdn.example/live.flv"]
        self.on_download = None
        self.room_user = "alice"

    @property
    def lookup_count(self):
        return self.events.count("lookup")

    def get_user_from_room_id(self, room_id):
        self.events.append("user lookup")
        return self.room_user

    def get_room_id_from_user(self, user):
        self.events.append("lookup")
        result = self.lookups.pop(0) if self.lookups else None
        if isinstance(result, BaseException):
            raise result
        return result

    def is_room_alive(self, room_id):
        if not room_id:
            raise not_live()
        return self.alive.pop(0) if self.alive else False

    def is_country_blacklisted(self):
        self.events.append("blacklist")
        return False

    def get_live_url_candidates(self, room_id, user=None):
        return list(self.live_urls)

    @staticmethod
    def is_hls_url(live_url):
        return False

    def get_stream_headers(self):
        return {}

    def download_flv_stream(self, live_url):
        self.events.append("download")
        if self.on_download:
            self.on_download()
        yield self.chunk


class UrlAPI(ScriptedAPI):
    """ScriptedAPI whose -url helper makes the room lookup itself, as upstream's does."""

    def get_room_and_user_from_url(self, live_url):
        return "alice", self.get_room_id_from_user("alice")


LIVE_URL = "https://www.tiktok.com/@alice/live"


class FailingWriteFile:
    """A real file whose write fails with the given errno, like a full disk."""

    def __init__(self, path, mode, err):
        self._file = open(path, mode)
        self.err = err

    def write(self, data):
        raise OSError(self.err, os.strerror(self.err))

    def flush(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()
        return False


def fail_writes(monkeypatch, err=errno.ENOSPC):
    monkeypatch.setattr(
        tiktok_recorder,
        "open",
        lambda path, mode="r", *a, **k: FailingWriteFile(path, mode, err),
        raising=False,
    )


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in ("CONFIG_DIR", "WAF_BACKOFF_FIRST", "WAF_BACKOFF_RETRY"):
        monkeypatch.delenv(name, raising=False)
    events = []
    converted = []
    sleeps = []

    def fake_convert(file, bitrate=None, ffmpeg_path=None):
        events.append("convert")
        converted.append(str(file))

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 20:
            raise StopLoop

    monkeypatch.setattr(VideoManagement, "convert_to_mp4", fake_convert)
    monkeypatch.setattr(tiktok_recorder.time, "sleep", fake_sleep)
    out = tmp_path / "out"
    out.mkdir()
    return SimpleNamespace(
        events=events, converted=converted, sleeps=sleeps, out=out, tmp=tmp_path
    )


def make_recorder(
    env,
    api,
    *,
    stop=None,
    sweeper=None,
    gate=None,
    output="out",
    interval=INTERVAL,
    room_id=None,
    user="alice",
    mode=Mode.AUTOMATIC,
    proxy=None,
    url=None,
):
    config = RecorderConfig(
        mode=mode,
        url=url,
        user=user,
        room_id=room_id,
        cookies={},
        automatic_interval=interval,
        output=str(env.out) if output == "out" else output,
        proxy=proxy,
    )
    recorder = ResilientRecorder(
        config, stop_event=stop, sweeper=sweeper, waf_backoff=gate
    )
    recorder.tiktok = api
    return recorder


def _loop_events(events):
    kept = ("sweep", "lookup", "wait", "download", "convert")
    return [e for e in events if e in kept]


class TestDiskFull:
    """A full disk ends the recording, keeps the raw file, and the loop goes on."""

    def test_disk_full_keeps_the_loop_checking(self, monkeypatch, env, caplog):
        fail_writes(monkeypatch)
        api = ScriptedAPI(
            env.events, lookups=["room1", "room1"], alive=[True] * 10, chunk=BIG_CHUNK
        )
        stop = FakeStop(env.events, stop_after_waits=2)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert api.lookup_count == 2
        assert stop.waits == [INTERVAL * 60, INTERVAL * 60]
        assert "Disk full while recording" in caplog.text

    def test_disk_full_keeps_the_raw_file_and_starts_no_conversion(
        self, monkeypatch, env
    ):
        fail_writes(monkeypatch)
        api = ScriptedAPI(
            env.events, lookups=["room1"], alive=[True] * 10, chunk=BIG_CHUNK
        )
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        raw = [p for p in env.out.iterdir() if p.name.endswith("_flv.mp4")]
        assert len(raw) == 1
        assert env.converted == []

    def test_quota_exceeded_is_handled_like_a_full_disk(self, monkeypatch, env):
        fail_writes(monkeypatch, errno.EDQUOT)
        api = ScriptedAPI(
            env.events, lookups=["room1"], alive=[True] * 10, chunk=BIG_CHUNK
        )
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert stop.waits == [INTERVAL * 60]

    def test_upstream_loop_still_ends_on_disk_full(self, monkeypatch, env):
        # The bug the fork works around: if this stops raising, upstream fixed
        # the double write in start_recording's finally (FORK.md re-check list).
        fail_writes(monkeypatch)
        recorder = TikTokRecorder(
            RecorderConfig(
                mode=Mode.AUTOMATIC, user="alice", cookies={}, output=str(env.out)
            )
        )
        recorder.tiktok = ScriptedAPI(
            env.events, lookups=["room1"], alive=[True] * 10, chunk=BIG_CHUNK
        )

        with pytest.raises(OSError) as raised:
            recorder.automatic_mode()

        assert raised.value.errno == errno.ENOSPC


class TestDiskFullDetection:
    """is_disk_full: no space or quota only, never a network error."""

    @pytest.mark.parametrize(
        "error",
        [
            OSError(errno.ENOSPC, "No space left on device"),
            OSError(errno.EDQUOT, "Disk quota exceeded"),
        ],
    )
    def test_no_space_and_quota_errors_are_disk_full(self, error):
        assert is_disk_full(error) is True

    @pytest.mark.parametrize(
        "make_error",
        [
            lambda: CurlTimeout("curl: (28) timed out", 28),
            lambda: ConnectionError(errno.ENOSPC, "connection error numbered 28"),
            lambda: PermissionError(errno.EACCES, "Permission denied"),
            lambda: OSError(errno.EIO, "Input/output error"),
            lambda: OSError(errno.EROFS, "Read-only file system"),
            lambda: ValueError("not an OSError"),
        ],
    )
    def test_network_and_other_write_errors_are_not_disk_full(self, make_error):
        assert is_disk_full(make_error()) is False

    def test_curl_error_carrying_errno_28_is_not_disk_full(self):
        error = CurlTimeout("curl: (28) timed out", 28)
        error.errno = errno.ENOSPC

        assert is_disk_full(error) is False


class TestCheckLoop:
    """Each check sweeps first, then looks the user up, then waits as upstream."""

    def test_every_check_starts_with_a_sweep(self, env):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=3)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert _loop_events(env.events) == ["sweep", "lookup", "wait"] * 3

    def test_a_sweep_that_raises_is_logged_and_the_check_still_runs(self, env, caplog):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=2)
        sweeper = FakeSweeper(env.events, error=RuntimeError("sweep broke"))

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert api.lookup_count == 2
        assert "sweep broke" in caplog.text

    def test_user_not_live_is_rechecked_after_the_interval(self, env):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper, interval=7).automatic_mode()

        assert stop.waits == [7 * 60]

    def test_live_url_not_found_is_rechecked_after_the_interval(self, env):
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True])
        api.live_urls = []
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert stop.waits == [INTERVAL * 60]

    @pytest.mark.parametrize(
        "error",
        [
            CurlTimeout("curl: (28) timed out"),
            TikRecUnavailableError("TikRec down"),
        ],
    )
    def test_transient_error_is_retried_after_2_minutes(self, env, error):
        api = ScriptedAPI(env.events, lookups=[error])
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert stop.waits == [2 * 60]

    def test_other_errors_still_leave_the_loop(self, env):
        api = ScriptedAPI(env.events, lookups=[ValueError("boom")])
        recorder = make_recorder(
            env, api, stop=FakeStop(env.events), sweeper=FakeSweeper(env.events)
        )

        with pytest.raises(ValueError, match="boom"):
            recorder.automatic_mode()

    @pytest.mark.parametrize("err", [errno.EIO, errno.EACCES, errno.EROFS])
    def test_write_errors_other_than_disk_full_still_leave_the_loop(
        self, monkeypatch, env, err
    ):
        fail_writes(monkeypatch, err)
        api = ScriptedAPI(
            env.events, lookups=["room1"], alive=[True] * 10, chunk=BIG_CHUNK
        )
        recorder = make_recorder(
            env, api, stop=FakeStop(env.events), sweeper=FakeSweeper(env.events)
        )

        with pytest.raises(OSError) as raised:
            recorder.automatic_mode()

        assert raised.value.errno == err

    def test_after_a_recording_the_next_check_starts_at_once(self, env):
        api = ScriptedAPI(
            env.events, lookups=["room1", None], alive=[True, True, False]
        )
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert _loop_events(env.events) == [
            "sweep",
            "lookup",
            "download",
            "convert",
            "sweep",
            "lookup",
            "wait",
        ]


class TestStopRequest:
    """The stop flag is read between recordings only and never cuts one."""

    def test_stop_during_a_recording_lets_it_finish_sweeps_once_and_ends(self, env):
        api = ScriptedAPI(
            env.events, lookups=["room1"], alive=[True, True, True, False]
        )
        stop = FakeStop(env.events)
        api.on_download = stop.set
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert _loop_events(env.events) == [
            "sweep",
            "lookup",
            "download",
            "download",
            "convert",
            "sweep",
        ]
        assert Path(env.converted[0]).stat().st_size == 2 * 4096

    def test_stop_during_a_wait_ends_at_once_without_another_sweep(self, env):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert _loop_events(env.events) == ["sweep", "lookup", "wait"]

    def test_stop_already_requested_ends_after_the_sweep_with_no_lookup(self, env):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events)
        stop.set()
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert _loop_events(env.events) == ["sweep"]

    def test_stop_during_a_lookup_ends_when_the_call_returns(self, env):
        stop = FakeStop(env.events)
        api = ScriptedAPI(env.events)
        real_lookup = api.get_room_id_from_user

        def lookup_then_stop(user):
            stop.set()
            return real_lookup(user)

        api.get_room_id_from_user = lookup_then_stop
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert api.lookup_count == 1
        assert env.events.count("sweep") == 1

    def test_ending_with_files_left_in_the_work_folder_logs_the_count(
        self, env, caplog
    ):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events, waiting=2)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        warnings = [
            r for r in caplog.records if "stopped with 2 file(s)" in r.getMessage()
        ]
        assert [r.levelno for r in warnings] == [logging.WARNING]

    def test_ending_with_no_files_left_logs_no_count(self, env, caplog):
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events, waiting=0)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert "stopped with" not in caplog.text

    def test_a_waiting_count_that_fails_still_ends_quietly(self, env, caplog):
        caplog.set_level(logging.DEBUG)
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events)
        stop.set()
        sweeper = FakeSweeper(env.events, count_error=OSError(errno.EIO, "io"))

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert "Could not count waiting files for @alice" in caplog.text
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    def test_a_stop_before_the_username_is_known_ends_without_a_sweep_error(
        self, env, caplog
    ):
        # -room_id without -user: no username, so no sweeper, until start-up.
        caplog.set_level(logging.DEBUG)
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events)
        stop.set()
        recorder = make_recorder(env, api, stop=stop, user=None, room_id="room9")

        recorder.run()

        assert api.events == []
        assert "Sweep for" not in caplog.text
        assert "Could not count" not in caplog.text


class TestRecordingFolder:
    """Raw files go to CONFIG_DIR/recordings when set, else the output folder."""

    def test_config_dir_set_records_into_the_work_folder(self, monkeypatch, env):
        work = env.tmp / "config" / "recordings"
        work.mkdir(parents=True)
        monkeypatch.setenv("CONFIG_DIR", str(env.tmp / "config"))
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True, True, False])
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert len(env.converted) == 1
        assert Path(env.converted[0]).parent == work
        assert list(env.out.iterdir()) == []

    def test_telegram_uploads_the_mp4_from_the_work_folder_before_it_is_moved(
        self, monkeypatch, env
    ):
        work = env.tmp / "config" / "recordings"
        work.mkdir(parents=True)
        monkeypatch.setenv("CONFIG_DIR", str(env.tmp / "config"))

        def convert(file, bitrate=None, ffmpeg_path=None):
            mp4 = Path(file).with_name(Path(file).name.replace("_flv.mp4", ".mp4"))
            mp4.write_bytes(b"video")
            return str(mp4)

        uploads = []

        class FakeTelegram:
            def upload(self, path):
                uploads.append(
                    (Path(path), Path(path).exists(), list(env.out.iterdir()))
                )

        monkeypatch.setattr(VideoManagement, "convert_to_mp4", convert)
        monkeypatch.setitem(
            sys.modules, "upload.telegram", SimpleNamespace(Telegram=FakeTelegram)
        )
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True, True, False])
        stop = FakeStop(env.events, stop_after_waits=1)
        recorder = make_recorder(env, api, stop=stop, sweeper=FakeSweeper(env.events))
        recorder.use_telegram = True

        recorder.automatic_mode()

        assert len(uploads) == 1
        path, existed, output_files = uploads[0]
        assert path.parent == work
        assert existed
        assert output_files == []

    def test_config_dir_unset_records_into_the_output_folder(self, env):
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True, True, False])
        stop = FakeStop(env.events, stop_after_waits=1)
        sweeper = FakeSweeper(env.events)

        make_recorder(env, api, stop=stop, sweeper=sweeper).automatic_mode()

        assert len(env.converted) == 1
        assert Path(env.converted[0]).parent == env.out

    def test_without_stop_flag_or_output_it_sleeps_and_sweeps_the_working_folder(
        self, monkeypatch, env
    ):
        monkeypatch.chdir(env.tmp)
        stamp = "2026.01.02_03-04-05"
        (env.tmp / f"TK_alice_{stamp}_flv.mp4").write_bytes(b"raw")
        (env.tmp / f"TK_alice_{stamp}.mp4").write_bytes(b"broken")

        def sleep(seconds):
            env.sleeps.append(seconds)
            raise StopLoop

        monkeypatch.setattr(tiktok_recorder.time, "sleep", sleep)
        recorder = make_recorder(env, ScriptedAPI(env.events), output=None)

        with pytest.raises(StopLoop):
            recorder.automatic_mode()

        assert env.sleeps == [INTERVAL * 60]
        assert not (env.tmp / f"TK_alice_{stamp}.mp4").exists()
        assert (env.tmp / f"TK_alice_{stamp}_flv.mp4").exists()


class TestBuildRecorder:
    """Automatic mode gets the fork's recorder; other modes keep upstream's."""

    def test_automatic_mode_gets_the_resilient_recorder(self, env):
        config = RecorderConfig(mode=Mode.AUTOMATIC, user="alice", cookies={})

        assert isinstance(build_recorder(config), ResilientRecorder)

    @pytest.mark.parametrize("mode", [Mode.MANUAL, Mode.FOLLOWERS])
    def test_other_modes_get_upstreams_recorder(self, env, mode):
        config = RecorderConfig(mode=mode, user="alice", cookies={})

        assert type(build_recorder(config)) is TikTokRecorder

    def test_the_stop_flag_reaches_the_loop(self, env):
        config = RecorderConfig(
            mode=Mode.AUTOMATIC, user="alice", cookies={}, output=str(env.out)
        )
        stop = FakeStop(env.events)
        stop.set()
        recorder = build_recorder(config, stop)
        api = ScriptedAPI(env.events)
        recorder.tiktok = api

        recorder.automatic_mode()

        assert api.lookup_count == 0

    def test_the_gate_is_built_from_the_environment(self, monkeypatch, env):
        config_dir = env.tmp / "config"
        (config_dir / "recordings").mkdir(parents=True)
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        backoff_from_environment().report_blocked("bob", False)
        config = RecorderConfig(
            mode=Mode.AUTOMATIC, user="alice", cookies={}, output=str(env.out)
        )
        stop = FakeStop(env.events, stop_after_waits=2)
        recorder = build_recorder(config, stop)
        api = ScriptedAPI(env.events)
        recorder.tiktok = api

        recorder.automatic_mode()

        assert api.lookup_count == 0
        assert stop.waits == [INTERVAL * 60, INTERVAL * 60]

    @pytest.fixture
    def bad_settings(self, monkeypatch, env):
        monkeypatch.setenv("CONFIG_DIR", str(env.tmp / "config"))
        monkeypatch.setenv("WAF_BACKOFF_FIRST", "abc")
        monkeypatch.setenv("WAF_BACKOFF_RETRY", "-2")
        return RecorderConfig(mode=Mode.AUTOMATIC, user="alice", cookies={})

    def test_a_supervised_process_parses_bad_waf_settings_quietly(
        self, bad_settings, env, caplog
    ):
        build_recorder(bad_settings, FakeStop(env.events))

        assert "is not a positive number of hours" not in caplog.text

    def test_a_process_running_alone_warns_about_bad_waf_settings(
        self, bad_settings, caplog
    ):
        build_recorder(bad_settings)

        warnings = [
            r.getMessage()
            for r in caplog.records
            if "is not a positive number of hours" in r.getMessage()
        ]
        assert len(warnings) == 2


class TestUpstreamContracts:
    """The upstream names and behaviours the fork depends on still hold."""

    @pytest.mark.parametrize("protocol", ["flv", "hls"])
    @pytest.mark.parametrize("user", ["alice", "foo_bar"])
    def test_upstream_file_names_parse_as_the_users_raw_files(self, protocol, user):
        recorder = TikTokRecorder(RecorderConfig(mode=Mode.MANUAL, cookies={}))

        name = Path(recorder._build_output_path(user, protocol=protocol)).name
        parsed = parse_recording_name(name)

        assert parsed is not None
        if hasattr(parsed, "user"):
            fields = (parsed.user, parsed.kind)
        else:
            fields = (parsed[0], parsed[2])
        assert fields == (user, "raw")

    def test_upstream_error_tuples_still_exist(self):
        assert isinstance(tiktok_recorder._RETRYABLE_ERRORS, tuple)
        assert isinstance(tiktok_recorder._NETWORK_ERRORS, tuple)
        assert TikRecUnavailableError in tiktok_recorder._RETRYABLE_ERRORS
        assert ConnectionError in tiktok_recorder._NETWORK_ERRORS

    def test_upstream_converter_signature_is_unchanged(self):
        params = list(inspect.signature(VideoManagement.convert_to_mp4).parameters)

        assert params == ["file", "bitrate", "ffmpeg_path"]

    def test_upstream_setup_takes_no_arguments(self):
        assert list(inspect.signature(TikTokRecorder._setup).parameters) == ["self"]

    @pytest.mark.parametrize("body", ["", "<html>Please wait...</html>"])
    def test_upstream_room_lookup_raises_the_waf_block(self, body):
        api = TikTokAPI(proxy=None, cookies={})
        api._tikrec_get_room_id_signed_url = lambda user: "https://example/signed"
        api.http_client = SimpleNamespace(
            get=lambda url, **k: SimpleNamespace(text=body)
        )

        with pytest.raises(UserLiveError) as raised:
            api.get_room_id_from_user("alice")

        assert str(raised.value) == str(TikTokError.WAF_BLOCKED)
        assert is_waf_block(raised.value) is True


@pytest.fixture
def waf_env(monkeypatch, env):
    config_dir = env.tmp / "config"
    (config_dir / "recordings").mkdir(parents=True)
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    return env


def _run(env, api, gate, stop, start_up=False, room_id=None, url=None):
    recorder = make_recorder(
        env,
        api,
        stop=stop,
        sweeper=FakeSweeper(env.events),
        gate=gate,
        room_id=room_id,
        user=None if url else "alice",
        url=url,
    )
    if start_up:
        recorder.run()
    else:
        recorder.automatic_mode()


class TestWafPause:
    """The loop asks the WAF gate before every TikTok call, start-up included."""

    def test_no_lookup_while_the_gate_says_wait_but_the_sweep_still_runs(
        self, waf_env, caplog
    ):
        env = waf_env
        caplog.set_level(logging.INFO)
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=3)

        _run(env, api, FakeGate(env.events, default="wait"), stop)

        assert _loop_events(env.events) == ["sweep", "wait"] * 3
        assert stop.waits == [INTERVAL * 60] * 3
        assert [r for r in caplog.records if r.levelno >= logging.INFO] == []

    def test_a_block_hit_is_reported_and_the_loop_goes_on(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=[waf_block()])
        stop = FakeStop(env.events, stop_after_waits=2)
        gate = FakeGate(env.events, answers=["check"], default="wait")

        _run(env, api, gate, stop)

        assert ("blocked", "alice", False) in env.events
        assert api.lookup_count == 1
        assert stop.waits == [INTERVAL * 60, INTERVAL * 60]

    def test_a_released_probe_goes_on_to_record(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True, True, False])
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, answers=["probe"]), stop)

        cleared = ("clear", "alice", True)
        assert cleared in env.events
        assert "download" in env.events
        assert env.events.index(cleared) < env.events.index("download")

    def test_a_still_blocked_probe_is_reported_as_a_probe(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=[waf_block()])
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, answers=["probe"]), stop)

        assert ("blocked", "alice", True) in env.events
        assert stop.waits == [INTERVAL * 60]

    def test_an_inconclusive_probe_releases_the_claim(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=[CurlTimeout("curl: (28) timed out")])
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, answers=["probe"]), stop)

        reports = [e for e in env.events if isinstance(e, tuple)]
        assert reports == [("release",)]
        assert stop.waits == [2 * 60]

    def test_no_new_lookup_after_a_recording_that_ends_during_a_pause(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=["room1"], alive=[True, True, False])
        stop = FakeStop(env.events, stop_after_waits=2)
        gate = FakeGate(env.events, answers=["check"], default="wait")

        _run(env, api, gate, stop)

        assert api.lookup_count == 1
        assert "convert" in env.events

    def test_start_up_lookups_wait_for_the_gate_and_sweep_each_interval(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=3)
        gate = FakeGate(env.events, answers=["wait", "wait"])

        _run(env, api, gate, stop, start_up=True)

        events = _loop_events(env.events)
        assert events[:4] == ["sweep", "wait", "sweep", "wait"]
        assert "lookup" in events
        assert "blacklist" in env.events

    def test_a_block_during_start_up_keeps_the_process_and_reruns_start_up(
        self, waf_env
    ):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=[waf_block(), None, None])
        stop = FakeStop(env.events, stop_after_waits=2)

        _run(env, api, FakeGate(env.events), stop, start_up=True)

        assert ("blocked", "alice", False) in env.events
        assert api.lookup_count == 3
        assert env.events.count("blacklist") == 1
        assert stop.waits[0] == INTERVAL * 60

    def test_a_released_probe_at_start_up_is_reported(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, answers=["probe"]), stop, start_up=True)

        assert ("clear", "alice", True) in env.events

    def test_a_start_up_probe_without_a_room_lookup_is_made_by_the_first_check(
        self, waf_env
    ):
        # -room_id: upstream's start-up looks no room up, so it proves nothing.
        env = waf_env
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)
        gate = FakeGate(env.events, answers=["probe"], default="wait")

        _run(env, api, gate, stop, start_up=True, room_id="room9")

        cleared = ("clear", "alice", True)
        assert api.lookup_count == 1
        assert cleared in env.events
        assert env.events.index("lookup") < env.events.index(cleared)

    def test_a_start_up_probe_without_a_room_lookup_ends_a_real_pause(self, waf_env):
        env = waf_env
        config_dir = env.tmp / "config"
        start_due_pause(config_dir)
        state = config_dir / "waf-backoff.json"
        pause_at_lookup = []
        api = ScriptedAPI(env.events)
        real_lookup = api.get_room_id_from_user

        def lookup(user):
            pause_at_lookup.append(state.exists())
            return real_lookup(user)

        api.get_room_id_from_user = lookup
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, WafBackoff(config_dir), stop, start_up=True, room_id="room9")

        assert pause_at_lookup == [True]
        assert not state.exists()
        assert not (config_dir / "waf-backoff.probe").exists()

    def test_a_stop_before_the_pending_probe_frees_the_claim(self, waf_env):
        env = waf_env
        config_dir = env.tmp / "config"
        start_due_pause(config_dir)
        stop = FakeStop(env.events)
        api = ScriptedAPI(env.events)
        real_alive = api.is_room_alive

        def alive_then_stop(room_id):
            stop.set()
            return real_alive(room_id)

        api.is_room_alive = alive_then_stop

        _run(env, api, WafBackoff(config_dir), stop, start_up=True, room_id="room9")

        assert api.lookup_count == 0
        assert not (config_dir / "waf-backoff.probe").exists()
        assert (config_dir / "waf-backoff.json").exists()
        assert WafBackoff(config_dir).permission() == "probe"

    def test_a_clean_start_up_lookup_stays_clear_when_start_up_then_fails(
        self, waf_env
    ):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=["room1"])

        def alive(room_id):
            raise ConnectionError("network down")

        api.is_room_alive = alive
        stop = FakeStop(env.events)

        with pytest.raises(ConnectionError):
            _run(env, api, FakeGate(env.events, answers=["probe"]), stop, start_up=True)

        reports = [e for e in env.events if isinstance(e, tuple)]
        assert reports == [("clear", "alice", True)]

    def test_a_stop_request_ends_a_paused_process_at_once(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, default="wait"), stop)

        assert _loop_events(env.events) == ["sweep", "wait"]

    def test_a_stop_request_ends_a_process_waiting_to_start(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events)
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, default="wait"), stop, start_up=True)

        assert api.lookup_count == 0
        assert "blacklist" not in env.events

    def test_a_stop_while_waiting_after_a_start_up_block_ends_at_once(self, waf_env):
        env = waf_env
        api = ScriptedAPI(env.events, lookups=[waf_block()])
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events), stop, start_up=True)

        assert _loop_events(env.events) == ["sweep", "lookup", "wait"]
        assert ("blocked", "alice", False) in env.events

    def test_a_start_up_probe_that_fails_before_any_room_lookup_is_released(
        self, waf_env
    ):
        # -room_id: start-up makes no room lookup, then fails on the network.
        env = waf_env
        api = ScriptedAPI(env.events)

        def alive(room_id):
            raise ConnectionError("network down")

        api.is_room_alive = alive
        stop = FakeStop(env.events)

        with pytest.raises(ConnectionError):
            _run(
                env,
                api,
                FakeGate(env.events, answers=["probe"]),
                stop,
                start_up=True,
                room_id="room9",
            )

        reports = [e for e in env.events if isinstance(e, tuple)]
        assert reports == [("release",)]
        assert api.lookup_count == 0

    @pytest.mark.parametrize(
        "answer, probe", [("check", False), ("probe", True)], ids=["check", "probe"]
    )
    def test_a_block_in_the_start_up_lookup_of_a_url_is_reported(
        self, waf_env, answer, probe
    ):
        # -url: upstream's URL helper makes the room lookup itself.
        env = waf_env
        api = UrlAPI(env.events, lookups=[waf_block()])
        stop = FakeStop(env.events, stop_after_waits=1)

        _run(env, api, FakeGate(env.events, answers=[answer]), stop, True, url=LIVE_URL)

        reports = [e for e in env.events if isinstance(e, tuple)]
        assert reports == [("blocked", "alice", probe)]
        assert api.lookup_count == 1

    def test_a_clean_start_up_probe_of_a_url_makes_one_lookup(self, waf_env):
        env = waf_env
        api = UrlAPI(env.events, lookups=["room1"])
        stop = FakeStop(env.events, stop_after_waits=1)
        gate = FakeGate(env.events, answers=["probe"], default="wait")

        _run(env, api, gate, stop, start_up=True, url=LIVE_URL)

        reports = [e for e in env.events if isinstance(e, tuple)]
        assert reports == [("clear", "alice", True)]
        assert api.lookup_count == 1


class TestUpstreamStartUp:
    """Start-up outside the fork's loop, and what upstream's _setup leaves behind."""

    def test_a_non_automatic_recorder_runs_upstreams_start_up_without_the_gate(
        self, env
    ):
        api = ScriptedAPI(env.events, lookups=["room1"])
        recorder = make_recorder(
            env,
            api,
            mode=Mode.MANUAL,
            sweeper=FakeSweeper(env.events),
            gate=FakeGate(env.events, default="wait"),
        )

        recorder._setup()

        assert _loop_events(env.events) == ["lookup"]
        assert recorder.room_id == "room1"
        assert env.sleeps == []

    def test_the_direct_connection_upstream_builds_for_a_proxy_is_kept(
        self, monkeypatch, env
    ):
        built = []

        def build_api(proxy=None, cookies=None):
            built.append(SimpleNamespace(proxy=proxy))
            return built[-1]

        monkeypatch.setattr(tiktok_recorder, "TikTokAPI", build_api)
        api = ScriptedAPI(env.events, lookups=["room1"])
        recorder = make_recorder(
            env,
            api,
            proxy="http://proxy.example:8080",
            sweeper=FakeSweeper(env.events),
            gate=FakeGate(env.events),
        )

        recorder._setup()

        assert api.lookup_count == 1
        assert recorder.tiktok is built[-1]
        assert recorder.tiktok.proxy is None

    def test_a_user_known_only_after_start_up_is_swept_from_the_first_check(
        self, env, caplog
    ):
        # -room_id without -user: upstream's start-up resolves the username.
        stale = env.out / "TK_bob_2026.01.02_03-04-05_flv.mp4"
        stale.write_bytes(b"raw")
        idle_since = stale.stat().st_mtime - 2 * 3600
        os.utime(stale, (idle_since, idle_since))
        api = ScriptedAPI(env.events)
        api.room_user = "bob"
        stop = FakeStop(env.events, stop_after_waits=1)
        recorder = make_recorder(
            env, api, stop=stop, user=None, room_id="room9", gate=FakeGate(env.events)
        )

        recorder.run()

        assert recorder.user == "bob"
        assert env.converted == [str(stale)]
        assert env.events.index("user lookup") < env.events.index("convert")
        assert "Sweep for" not in caplog.text
