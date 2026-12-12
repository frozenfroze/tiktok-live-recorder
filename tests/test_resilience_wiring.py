# Rule: plan sections 1, 3 and 4F, the hooks in src/main.py (approval items 1,
# 2, 20, 22, 24), proven through the real entry points.
# Checks the root cause (a full disk ended the user's process), the WAF repeat
# (every interval hit TikTok again while blocked), the three main.py hooks, and
# that nothing changes when CONFIG_DIR is unset.
# A pass means the reported failures are fixed where users meet them, and a
# container without CONFIG_DIR behaves exactly as before.
# This file never imports resilience at module level, so its GREEN locks run
# before the package exists.
import errno
import importlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

import core.tiktok_recorder as tiktok_recorder  # noqa: E402
import main  # noqa: E402
from utils.custom_exceptions import UserLiveError  # noqa: E402
from utils.enums import Mode, TikTokError  # noqa: E402
from utils.recorder_config import RecorderConfig  # noqa: E402
from utils.video_management import VideoManagement  # noqa: E402

INTERVAL = 5
BIG_CHUNK = b"F" * (600 * 1024)


class StopLoop(BaseException):
    """Ends an endless loop; not an Exception, so record_user cannot swallow it."""


class WiringAPI:
    """Fake TikTokAPI patched in as the recorder module's TikTokAPI."""

    def __init__(self, lookups=(), default_lookup="room1", alive=True, chunk=b""):
        self.lookups = list(lookups)
        self.default_lookup = default_lookup
        self.alive = alive
        self.chunk = chunk
        self.lookup_count = 0

    def get_room_id_from_user(self, user):
        self.lookup_count += 1
        result = self.lookups.pop(0) if self.lookups else self.default_lookup
        if isinstance(result, BaseException):
            raise result
        return result

    def is_country_blacklisted(self):
        return False

    def is_room_alive(self, room_id):
        return self.alive

    def get_live_url_candidates(self, room_id, user=None):
        return ["https://cdn.example/live.flv"]

    @staticmethod
    def is_hls_url(live_url):
        return False

    def get_stream_headers(self):
        return {}

    def download_flv_stream(self, live_url):
        yield self.chunk


class DiskFullFile:
    """A real file whose every write fails with errno 28."""

    def __init__(self, path, mode):
        self._file = open(path, mode)

    def write(self, data):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def flush(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()
        return False


class FakeStop:
    def __init__(self):
        self.flag = False
        self.is_set_calls = 0
        self.waits = []

    def is_set(self):
        self.is_set_calls += 1
        return self.flag

    def set(self):
        self.flag = True

    def wait(self, seconds):
        self.waits.append(seconds)
        if len(self.waits) > 20:
            raise StopLoop
        return self.flag


class FakeProcess:
    created = []

    def __init__(self, target=None, args=(), **kwargs):
        self.target = target
        self.args = args
        self.started = False
        FakeProcess.created.append(self)

    def start(self):
        self.started = True

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False

    def terminate(self):
        pass


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for name in (
        "CONFIG_DIR",
        "WAF_BACKOFF_FIRST",
        "WAF_BACKOFF_RETRY",
        "TIKTOK_COOKIE",
        "TIKTOK_DC",
    ):
        monkeypatch.delenv(name, raising=False)
    converted = []
    monkeypatch.setattr(
        VideoManagement,
        "convert_to_mp4",
        lambda file, bitrate=None, ffmpeg_path=None: converted.append(file),
    )
    out = tmp_path / "out"
    out.mkdir()
    return SimpleNamespace(tmp=tmp_path, out=out, converted=converted)


def _use_api(monkeypatch, api):
    monkeypatch.setattr(tiktok_recorder, "TikTokAPI", lambda *a, **k: api)


def _sleeps_until(monkeypatch, count):
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= count:
            raise StopLoop

    monkeypatch.setattr(tiktok_recorder.time, "sleep", sleep)
    return sleeps


def _automatic_config(out):
    return RecorderConfig(
        mode=Mode.AUTOMATIC,
        user="alice",
        cookies={},
        automatic_interval=INTERVAL,
        output=str(out),
    )


def _run_record_user(*args):
    try:
        main.record_user(*args)
    except StopLoop:
        pass


def _args(**values):
    defaults = dict(
        user=None,
        url=None,
        room_id=None,
        automatic_interval=INTERVAL,
        proxy=None,
        output=None,
        duration=None,
        telegram=False,
        bitrate=None,
        ffmpeg_path=None,
        update_check=False,
    )
    defaults.update(values)
    return SimpleNamespace(**defaults)


class TestRootCause:
    """The incident: a write failing with errno 28 ended the user's process."""

    def test_record_user_keeps_checking_after_a_disk_full_error(
        self, monkeypatch, clean_env, caplog
    ):
        api = WiringAPI(chunk=BIG_CHUNK)
        _use_api(monkeypatch, api)
        monkeypatch.setattr(
            tiktok_recorder,
            "open",
            lambda path, mode="r", *a, **k: DiskFullFile(path, mode),
            raising=False,
        )
        sleeps = _sleeps_until(monkeypatch, 2)

        _run_record_user(_automatic_config(clean_env.out))

        assert "No space left on device" in caplog.text
        assert api.lookup_count >= 3
        assert sleeps[:1] == [INTERVAL * 60]
        assert clean_env.converted == []


class TestWafRootCause:
    """Point 10: while blocked, the room lookup must not repeat every interval."""

    def test_room_lookup_stops_repeating_after_a_waf_block(
        self, monkeypatch, clean_env
    ):
        config_dir = clean_env.tmp / "config"
        (config_dir / "recordings").mkdir(parents=True)
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        api = WiringAPI(
            lookups=["room1"],
            default_lookup=UserLiveError(TikTokError.WAF_BLOCKED),
            alive=False,
        )
        _use_api(monkeypatch, api)
        sleeps = _sleeps_until(monkeypatch, 4)

        _run_record_user(_automatic_config(clean_env.out))

        assert len(sleeps) == 4
        assert api.lookup_count == 2


class TestRecordUser:
    """record_user builds the fork's recorder and hands it the stop flag."""

    def test_record_user_passes_the_stop_flag_to_the_loop(self, monkeypatch, clean_env):
        api = WiringAPI()
        _use_api(monkeypatch, api)
        _sleeps_until(monkeypatch, 1)
        stop = FakeStop()
        stop.set()

        _run_record_user(_automatic_config(clean_env.out), stop)

        assert stop.is_set_calls >= 1
        assert api.lookup_count == 0


class TestRunRecordings:
    """Users-file mode hands every user over to the supervisor."""

    def test_users_file_mode_hands_over_to_the_supervisor(self, monkeypatch, clean_env):
        monkeypatch.setenv("CONFIG_DIR", str(clean_env.tmp / "config"))
        supervisor = importlib.import_module("resilience.supervisor")
        calls = []

        def fake_run_supervisor(*args, **kwargs):
            calls.append(args)

        monkeypatch.setattr(supervisor, "run_supervisor", fake_run_supervisor)
        monkeypatch.setattr(main, "run_supervisor", fake_run_supervisor, raising=False)
        FakeProcess.created = []
        monkeypatch.setattr(main.multiprocessing, "Process", FakeProcess)
        args = _args(user=["alice", "bob"])

        main.run_recordings(args, Mode.AUTOMATIC, {"c": 1})

        assert len(calls) == 1
        assert calls[0][:3] == (args, Mode.AUTOMATIC, {"c": 1})
        assert calls[0][3] is main._build_config
        assert calls[0][4] is main.record_user
        assert FakeProcess.created == []


class TestMainStartup:
    """main prepares the config folder before the cookies are read."""

    def test_config_folder_is_prepared_before_cookies_are_read(
        self, monkeypatch, clean_env
    ):
        import utils.args_handler
        import utils.dependencies
        import utils.utils

        config_dir = clean_env.tmp / "config"
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        monkeypatch.setattr(
            utils.args_handler,
            "validate_and_parse_args",
            lambda: (_args(user="alice"), Mode.AUTOMATIC),
        )
        monkeypatch.setattr(utils.dependencies, "check_ffmpeg", lambda path: None)
        seen = []

        def read_cookies():
            seen.append((config_dir / "cookies.json").exists())
            return {}

        monkeypatch.setattr(utils.utils, "read_cookies", read_cookies)
        ran = []
        monkeypatch.setattr(main, "run_recordings", lambda *a: ran.append(a))

        main.main()

        assert seen == [True]
        assert json.loads((config_dir / "cookies.json").read_text()) == json.loads(
            (SRC / "cookies.json").read_text()
        )
        assert len(ran) == 1

    def test_a_config_folder_that_cannot_be_created_stops_start_up(
        self, monkeypatch, clean_env, caplog
    ):
        import utils.args_handler
        import utils.dependencies
        import utils.utils

        blocker = clean_env.tmp / "config"
        blocker.write_text("a file where the config folder should be")
        monkeypatch.setenv("CONFIG_DIR", str(blocker))
        monkeypatch.setattr(
            utils.args_handler,
            "validate_and_parse_args",
            lambda: (_args(user="alice"), Mode.AUTOMATIC),
        )
        monkeypatch.setattr(utils.dependencies, "check_ffmpeg", lambda path: None)
        read = []
        monkeypatch.setattr(utils.utils, "read_cookies", lambda: read.append(1) or {})
        ran = []
        monkeypatch.setattr(main, "run_recordings", lambda *a: ran.append(a))

        main.main()

        assert read == []
        assert ran == []
        assert str(blocker) in caplog.text


class TestUnsetIsUnchanged:
    """With CONFIG_DIR unset, the upstream paths behave exactly as before."""

    def test_a_user_list_still_starts_one_process_per_user(
        self, monkeypatch, clean_env
    ):
        FakeProcess.created = []
        monkeypatch.setattr(main.multiprocessing, "Process", FakeProcess)

        main.run_recordings(_args(user=["alice", "bob"]), Mode.AUTOMATIC, {})

        processes = FakeProcess.created
        assert [p.args[0].user for p in processes] == ["alice", "bob"]
        assert all(p.target is main.record_user for p in processes)
        assert all(p.started for p in processes)

    def test_a_single_user_still_runs_in_process(self, monkeypatch, clean_env):
        FakeProcess.created = []
        monkeypatch.setattr(main.multiprocessing, "Process", FakeProcess)
        calls = []
        monkeypatch.setattr(main, "record_user", lambda *a: calls.append(a))

        main.run_recordings(_args(user="alice"), Mode.AUTOMATIC, {})

        assert [c[0].user for c in calls] == ["alice"]
        assert FakeProcess.created == []

    def test_cookies_are_read_from_the_bundled_file(self, clean_env):
        from utils.utils import read_cookies

        assert read_cookies() == json.loads((SRC / "cookies.json").read_text())

    def test_a_waf_block_is_rechecked_after_every_interval(
        self, monkeypatch, clean_env
    ):
        api = WiringAPI(
            lookups=["room1"],
            default_lookup=UserLiveError(TikTokError.WAF_BLOCKED),
            alive=False,
        )
        _use_api(monkeypatch, api)
        sleeps = _sleeps_until(monkeypatch, 3)

        _run_record_user(_automatic_config(clean_env.out))

        assert sleeps == [INTERVAL * 60] * 3
        assert api.lookup_count == 4
