# Rule: plan section 4D, the users supervisor (approval items 12 to 17), and its
# part of section 4F at container start (items 25 and 31).
# Checks how UserSupervisor follows users.txt each tick: start, stop by flag,
# drain, restart after an exit, an unreadable file, Ctrl+C, and the WAF pause
# found at start.
# A pass means editing users.txt starts and stops users within a minute
# without a restart, a removed user's recording is never cut, and a user whose
# process dies is brought back after the interval.
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.enums import Mode  # noqa: E402
from utils.recorder_config import RecorderConfig  # noqa: E402

from resilience.recorder import build_recorder  # noqa: E402
from resilience.supervisor import (  # noqa: E402
    UserSupervisor,
    run_supervisor,
    users_file_mode,
)
from resilience.users_file import parse_users, read_users  # noqa: E402
from resilience.waf_backoff import WafBackoff, backoff_from_environment  # noqa: E402

DELAY = 300
BASE = 1_800_000_000.0


def build_child_recorder(user, stop_flag):
    """What a supervised user process builds first: its recorder."""
    return build_recorder(
        RecorderConfig(mode=Mode.AUTOMATIC, user=user, cookies={}), stop_flag
    )


class Clock:
    def __init__(self):
        self.t = BASE

    def __call__(self):
        return self.t


class FakeWorker:
    def __init__(self, user):
        self.user = user
        self.alive = True
        self.exitcode = None
        self.stop_requests = 0
        self.terminated = False
        self.joins = 0
        self.join_error = None

    def is_alive(self):
        return self.alive

    def request_stop(self):
        self.stop_requests += 1

    def terminate(self):
        self.terminated = True
        self.alive = False

    def join(self, timeout=None):
        self.joins += 1
        if self.join_error:
            error, self.join_error = self.join_error, None
            raise error

    def end(self, code=0):
        self.alive = False
        self.exitcode = code


class Spawner:
    def __init__(self):
        self.workers = []

    def __call__(self, user):
        worker = FakeWorker(user)
        self.workers.append(worker)
        return worker

    def users(self):
        return [w.user for w in self.workers]

    def of(self, user):
        return [w for w in self.workers if w.user == user]


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def spawner():
    return Spawner()


@pytest.fixture
def users_path(tmp_path):
    return tmp_path / "users.txt"


@pytest.fixture
def make_supervisor(users_path, spawner, clock):
    def make(read=read_users, gate=None):
        return UserSupervisor(
            users_path, spawner, DELAY, now=clock, read=read, waf_backoff=gate
        )

    return make


def _write(path, *names):
    path.write_text("".join(f"{n}\n" for n in names))


def _count(caplog, phrase):
    return sum(phrase in r.getMessage() for r in caplog.records)


class TestUsersFileMode:
    """The supervisor runs only in automatic mode with CONFIG_DIR and no url/room."""

    def _args(self, **values):
        return SimpleNamespace(
            **{"user": "alice", "url": None, "room_id": None, **values}
        )

    def test_automatic_mode_with_config_dir_uses_the_supervisor(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        assert users_file_mode(self._args(), Mode.AUTOMATIC) is True
        assert users_file_mode(self._args(user=None), Mode.AUTOMATIC) is True

    @pytest.mark.parametrize("mode", [Mode.MANUAL, Mode.FOLLOWERS])
    def test_other_modes_do_not(self, monkeypatch, tmp_path, mode):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        assert users_file_mode(self._args(), mode) is False

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_config_dir_does_not(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("CONFIG_DIR", raising=False)
        else:
            monkeypatch.setenv("CONFIG_DIR", value)

        assert users_file_mode(self._args(), Mode.AUTOMATIC) is False

    @pytest.mark.parametrize(
        "values",
        [
            {"user": None, "url": "https://www.tiktok.com/@alice/live"},
            {"user": None, "room_id": "123"},
        ],
    )
    def test_url_or_room_id_does_not(self, monkeypatch, tmp_path, values):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        assert users_file_mode(self._args(**values), Mode.AUTOMATIC) is False


class TestStartup:
    """First start creates users.txt from -user; afterwards the file is the only source."""

    def test_missing_file_is_created_from_the_user_list(
        self, make_supervisor, users_path, spawner
    ):
        supervisor = make_supervisor()

        supervisor.prepare(["alice", "bob"])

        text = users_path.read_text()
        assert text.lstrip().startswith("#")
        assert sorted(parse_users(text)) == ["alice", "bob"]
        supervisor.tick()
        assert sorted(spawner.users()) == ["alice", "bob"]

    def test_a_single_name_given_as_a_string_is_one_line(
        self, make_supervisor, users_path
    ):
        make_supervisor().prepare("alice")

        assert sorted(parse_users(users_path.read_text())) == ["alice"]

    @pytest.mark.parametrize("seed", [None, ""])
    def test_no_user_creates_an_empty_file_with_a_warning_and_keeps_running(
        self, make_supervisor, users_path, spawner, caplog, seed
    ):
        supervisor = make_supervisor()

        supervisor.prepare(seed)
        supervisor.tick()

        assert users_path.exists()
        assert list(parse_users(users_path.read_text())) == []
        assert _count(caplog, "has no users") == 1
        assert spawner.users() == []

    def test_existing_file_is_the_only_source_and_user_is_ignored(
        self, make_supervisor, users_path, spawner, caplog
    ):
        _write(users_path, "carol")
        supervisor = make_supervisor()

        supervisor.prepare(["alice", "bob"])
        supervisor.tick()

        assert users_path.read_text() == "carol\n"
        assert spawner.users() == ["carol"]
        assert _count(caplog, "Ignoring -user") == 1

    def test_existing_file_without_user_logs_nothing_about_it(
        self, make_supervisor, users_path, caplog
    ):
        _write(users_path, "carol")

        make_supervisor().prepare(None)

        assert "Ignoring -user" not in caplog.text

    def test_a_file_unreadable_at_start_gives_no_empty_file_warning(
        self, make_supervisor, users_path, caplog
    ):
        def read(path):
            raise OSError("users file broke")

        make_supervisor(read=read).prepare(["alice"])

        assert users_path.exists()
        assert "has no users" not in caplog.text


@pytest.fixture
def running(make_supervisor, users_path):
    _write(users_path, "alice", "bob")
    supervisor = make_supervisor()
    supervisor.prepare(None)
    supervisor.tick()
    return supervisor


class TestAddAndRemove:
    """Adding starts a process on the next tick; removing only sets the stop flag."""

    def test_every_listed_user_gets_one_process(self, running, spawner):
        running.tick()

        assert sorted(spawner.users()) == ["alice", "bob"]

    def test_a_user_added_to_the_file_starts_on_the_next_tick(
        self, running, users_path, spawner, caplog
    ):
        _write(users_path, "alice", "bob", "carol")

        running.tick()

        assert sorted(spawner.users()) == ["alice", "bob", "carol"]
        assert "@carol added" in caplog.text

    def test_a_removed_user_is_told_to_stop_and_never_terminated(
        self, running, users_path, spawner, caplog
    ):
        _write(users_path, "bob")

        running.tick()

        alice = spawner.of("alice")[0]
        assert alice.stop_requests == 1
        assert alice.terminated is False
        assert spawner.of("bob")[0].stop_requests == 0
        assert "@alice removed from users.txt" in caplog.text

    def test_an_empty_file_stops_every_user(self, running, users_path, spawner):
        users_path.write_text("")

        running.tick()

        assert all(w.stop_requests == 1 for w in spawner.workers)
        assert not any(w.terminated for w in spawner.workers)


class TestDraining:
    """A removed user's process is waited for, then forgotten or restarted."""

    def test_draining_process_still_alive_is_left_alone(
        self, running, users_path, spawner
    ):
        _write(users_path, "bob")
        running.tick()

        running.tick()
        running.tick()

        alice = spawner.of("alice")[0]
        assert alice.terminated is False
        assert len(spawner.of("alice")) == 1

    def test_drained_process_is_forgotten_once_it_ends(
        self, running, users_path, spawner, caplog
    ):
        _write(users_path, "bob")
        running.tick()
        spawner.of("alice")[0].end(0)

        running.tick()
        running.tick()

        assert len(spawner.of("alice")) == 1
        assert _count(caplog, "@alice stopped") == 1

    def test_re_added_while_draining_gets_no_second_process(
        self, running, users_path, spawner
    ):
        _write(users_path, "bob")
        running.tick()
        _write(users_path, "alice", "bob")

        running.tick()
        running.tick()

        assert len(spawner.of("alice")) == 1

    def test_re_added_gets_a_new_process_on_the_tick_the_old_one_has_ended(
        self, running, users_path, spawner
    ):
        _write(users_path, "bob")
        running.tick()
        _write(users_path, "alice", "bob")
        running.tick()
        spawner.of("alice")[0].end(0)

        running.tick()

        assert len(spawner.of("alice")) == 2
        assert spawner.of("alice")[1].alive is True


class TestProcessExit:
    """A listed user's process that ends on its own is restarted after the interval."""

    def test_restarted_after_the_interval_and_not_before(
        self, running, spawner, clock, caplog
    ):
        spawner.of("alice")[0].end(1)

        running.tick()
        assert len(spawner.of("alice")) == 1
        assert "@alice process exited (code 1)" in caplog.text

        clock.t = BASE + DELAY - 1
        running.tick()
        assert len(spawner.of("alice")) == 1

        clock.t = BASE + DELAY
        running.tick()
        assert len(spawner.of("alice")) == 2
        assert len(spawner.of("bob")) == 1

    def test_exit_warning_is_logged_once(self, running, spawner, clock, caplog):
        spawner.of("alice")[0].end(1)

        running.tick()
        clock.t = BASE + 60
        running.tick()

        assert _count(caplog, "process exited") == 1

    def test_not_restarted_when_no_longer_listed(
        self, running, users_path, spawner, clock
    ):
        spawner.of("alice")[0].end(1)
        running.tick()
        _write(users_path, "bob")

        clock.t = BASE + DELAY
        running.tick()
        clock.t = BASE + 2 * DELAY
        running.tick()

        assert len(spawner.of("alice")) == 1

    def test_forgotten_user_added_back_starts_at_once(
        self, running, users_path, spawner, clock
    ):
        spawner.of("alice")[0].end(1)
        running.tick()
        _write(users_path, "bob")
        running.tick()
        _write(users_path, "alice", "bob")

        running.tick()

        assert len(spawner.of("alice")) == 2

    def test_exit_and_removal_seen_on_one_tick_forget_the_user_quietly(
        self, running, users_path, spawner, caplog
    ):
        spawner.of("alice")[0].end(1)
        _write(users_path, "bob")

        running.tick()
        assert "process exited" not in caplog.text
        _write(users_path, "alice", "bob")
        running.tick()

        assert len(spawner.of("alice")) == 2


class TestUnreadableFile:
    """An unreadable users.txt keeps the current users; logged once per outage."""

    def test_unreadable_file_keeps_users_and_warns_once(
        self, make_supervisor, users_path, spawner, caplog
    ):
        _write(users_path, "alice", "bob")
        broken = [False]

        def read(path):
            if broken[0]:
                raise PermissionError(13, "Permission denied")
            return read_users(path)

        supervisor = make_supervisor(read=read)
        supervisor.prepare(None)
        supervisor.tick()
        broken[0] = True

        for _ in range(3):
            supervisor.tick()

        assert not any(w.stop_requests for w in spawner.workers)
        assert len(spawner.workers) == 2
        assert _count(caplog, "Cannot read") == 1

        broken[0] = False
        _write(users_path, "bob")
        supervisor.tick()
        supervisor.tick()

        assert _count(caplog, "is readable again") == 1
        assert spawner.of("alice")[0].stop_requests == 1

    def test_missing_file_keeps_users_and_warns_once(
        self, running, users_path, spawner, caplog
    ):
        users_path.unlink()

        running.tick()
        running.tick()

        assert not any(w.stop_requests for w in spawner.workers)
        assert _count(caplog, "Cannot read") == 1

    def test_a_new_outage_warns_again(self, running, users_path, caplog):
        users_path.unlink()
        running.tick()
        _write(users_path, "alice", "bob")
        running.tick()
        users_path.unlink()

        running.tick()

        assert _count(caplog, "Cannot read") == 2

    def test_restarts_still_happen_while_the_file_is_unreadable(
        self, running, users_path, spawner, clock
    ):
        users_path.unlink()
        spawner.of("alice")[0].end(1)
        running.tick()

        clock.t = BASE + DELAY
        running.tick()

        assert len(spawner.of("alice")) == 2


class TestInterrupt:
    """Ctrl+C waits for every process; a second Ctrl+C terminates the living ones."""

    def test_ctrl_c_waits_for_every_process(self, make_supervisor, users_path, spawner):
        _write(users_path, "alice", "bob")
        supervisor = make_supervisor()
        supervisor.prepare(None)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            raise KeyboardInterrupt

        supervisor.run(sleep)

        assert sleeps == [60]
        assert sorted(spawner.users()) == ["alice", "bob"]
        assert all(w.joins >= 1 for w in spawner.workers)
        assert not any(w.terminated for w in spawner.workers)

    def test_second_ctrl_c_terminates_the_living_processes(
        self, make_supervisor, users_path, spawner
    ):
        _write(users_path, "alice", "bob")
        supervisor = make_supervisor()
        supervisor.prepare(None)

        def sleep(seconds):
            for worker in spawner.workers:
                if worker.user == "bob":
                    worker.end(0)
                else:
                    worker.join_error = KeyboardInterrupt()
            raise KeyboardInterrupt

        supervisor.run(sleep)

        assert spawner.of("alice")[0].terminated is True
        assert spawner.of("bob")[0].terminated is False


class TestFailedTick:
    """A failure in one tick or one spawn never ends the supervisor."""

    def test_a_failed_spawn_does_not_stop_other_users_and_is_retried(
        self, users_path, clock, caplog
    ):
        _write(users_path, "alice", "bob")
        started = []
        failures = ["alice"]

        def spawn(user):
            if user in failures:
                failures.remove(user)
                raise OSError(24, "Too many open files")
            started.append(user)
            return FakeWorker(user)

        supervisor = UserSupervisor(users_path, spawn, DELAY, now=clock)

        supervisor.tick()
        assert started == ["bob"]
        assert "Too many open files" in caplog.text

        supervisor.tick()
        assert sorted(started) == ["alice", "bob"]

    def test_a_tick_that_raises_is_logged_and_the_next_tick_runs(
        self, make_supervisor, users_path, spawner, caplog
    ):
        _write(users_path, "alice")
        reads = []

        def read(path):
            reads.append(path)
            if len(reads) == 1:
                raise RuntimeError("users file broke")
            return read_users(path)

        supervisor = make_supervisor(read=read)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise KeyboardInterrupt

        supervisor.run(sleep)

        assert sleeps == [60, 60]
        assert "users file broke" in caplog.text
        assert spawner.users() == ["alice"]


class FakeProcess:
    def __init__(self, target=None, args=(), **kwargs):
        self.target = target
        self.args = args
        self.started = False
        self.exitcode = None

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started

    def join(self, timeout=None):
        pass

    def terminate(self):
        self.started = False


class TestSpawn:
    """Each process gets its own RecorderConfig and its own stop flag."""

    @pytest.fixture
    def setup(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.delenv("WAF_BACKOFF_FIRST", raising=False)
        monkeypatch.delenv("WAF_BACKOFF_RETRY", raising=False)
        processes, configs = [], []

        def factory(*args, **kwargs):
            process = FakeProcess(**kwargs)
            processes.append(process)
            return process

        def build_config(args, mode, cookies, user=None):
            configs.append((mode, cookies, user))
            return SimpleNamespace(user=user)

        def record_user(config, stop_event=None):
            pass

        args = SimpleNamespace(
            user=["alice", "bob"], url=None, room_id=None, automatic_interval=5
        )
        return SimpleNamespace(
            tmp=tmp_path,
            processes=processes,
            configs=configs,
            factory=factory,
            build_config=build_config,
            record_user=record_user,
            args=args,
        )

    def _run(self, s, sleep):
        run_supervisor(
            s.args,
            Mode.AUTOMATIC,
            {"sessionid_ss": "x"},
            s.build_config,
            s.record_user,
            process_factory=s.factory,
            sleep=sleep,
        )

    def test_each_process_gets_its_own_config_and_stop_flag(self, setup):
        def sleep(seconds):
            raise KeyboardInterrupt

        self._run(setup, sleep)

        assert sorted(p.args[0].user for p in setup.processes) == ["alice", "bob"]
        assert all(p.target is setup.record_user for p in setup.processes)
        assert all(p.started for p in setup.processes)
        flags = [p.args[1] for p in setup.processes]
        assert flags[0] is not flags[1]
        assert not any(flag.is_set() for flag in flags)
        assert sorted(c[2] for c in setup.configs) == ["alice", "bob"]
        assert all(
            c[:2] == (Mode.AUTOMATIC, {"sessionid_ss": "x"}) for c in setup.configs
        )

    def test_bad_waf_settings_are_warned_about_once_for_all_processes(
        self, setup, monkeypatch, caplog
    ):
        monkeypatch.setenv("WAF_BACKOFF_FIRST", "abc")
        monkeypatch.setenv("WAF_BACKOFF_RETRY", "0")

        def factory(target=None, args=(), **kwargs):
            # FakeProcess never runs its target: build each child's recorder here.
            config, stop_flag = args
            build_child_recorder(config.user, stop_flag)
            return FakeProcess(target=target, args=args)

        setup.factory = factory

        def sleep(seconds):
            raise KeyboardInterrupt

        self._run(setup, sleep)

        assert _count(caplog, "WAF_BACKOFF_FIRST=abc is not a positive number") == 1
        assert _count(caplog, "WAF_BACKOFF_RETRY=0 is not a positive number") == 1

    def test_removing_a_user_sets_that_processs_stop_flag(self, setup):
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            if len(calls) == 1:
                _write(setup.tmp / "users.txt", "bob")
                return
            raise KeyboardInterrupt

        self._run(setup, sleep)

        flags = {p.args[0].user: p.args[1] for p in setup.processes}
        assert flags["alice"].is_set() is True
        assert flags["bob"].is_set() is False
        assert calls == [60, 60]

    def test_a_process_that_exits_is_reported_with_its_exit_code(self, setup, caplog):
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            if len(calls) == 1:
                alice = next(p for p in setup.processes if p.args[0].user == "alice")
                alice.started = False
                alice.exitcode = 3
                return
            raise KeyboardInterrupt

        self._run(setup, sleep)

        assert "@alice process exited (code 3)" in caplog.text

    def test_a_second_ctrl_c_terminates_the_living_processes(self, setup):
        class StuckProcess(FakeProcess):
            def join(self, timeout=None):
                raise KeyboardInterrupt

        def factory(*args, **kwargs):
            process = StuckProcess(**kwargs)
            setup.processes.append(process)
            return process

        setup.factory = factory

        def sleep(seconds):
            raise KeyboardInterrupt

        self._run(setup, sleep)

        assert len(setup.processes) == 2
        assert not any(p.started for p in setup.processes)


class TestWafPauseAtStart:
    """A WAF pause found at start is logged once; users still get their processes."""

    def _gate(self, tmp_path, clock):
        return WafBackoff(
            tmp_path, first_seconds=6 * 3600, retry_seconds=24 * 3600, now=clock
        )

    def test_a_pause_found_at_start_is_logged_once_and_users_still_start(
        self, make_supervisor, users_path, spawner, tmp_path, clock, caplog
    ):
        self._gate(tmp_path, clock).report_blocked("bob", False)
        caplog.clear()
        _write(users_path, "alice", "bob")
        supervisor = make_supervisor(gate=self._gate(tmp_path, clock))

        supervisor.prepare(None)
        supervisor.tick()
        supervisor.tick()

        paused = [
            r
            for r in caplog.records
            if "TikTok checks are paused by a WAF block" in r.getMessage()
        ]
        assert [r.levelno for r in paused] == [logging.INFO]
        assert "Next probe at" in paused[0].getMessage()
        assert sorted(spawner.users()) == ["alice", "bob"]

    def test_no_pause_logs_nothing_about_it(
        self, make_supervisor, users_path, tmp_path, clock, caplog
    ):
        _write(users_path, "alice")

        make_supervisor(gate=self._gate(tmp_path, clock)).prepare(None)

        assert "paused by a WAF block" not in caplog.text

    def test_a_leftover_probe_claim_is_cleared(
        self, make_supervisor, users_path, tmp_path, clock
    ):
        gate = self._gate(tmp_path, clock)
        gate.report_blocked("bob", False)
        clock.t = BASE + 6 * 3600
        assert gate.permission() == "probe"
        assert (tmp_path / "waf-backoff.probe").exists()
        _write(users_path, "alice")

        make_supervisor(gate=self._gate(tmp_path, clock)).prepare(None)

        assert not (tmp_path / "waf-backoff.probe").exists()
        assert self._gate(tmp_path, clock).permission() == "probe"

    def test_run_supervisor_builds_its_gate_from_the_environment(
        self, monkeypatch, tmp_path, caplog
    ):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.delenv("WAF_BACKOFF_FIRST", raising=False)
        monkeypatch.delenv("WAF_BACKOFF_RETRY", raising=False)
        backoff_from_environment().report_blocked("bob", False)
        caplog.clear()

        def sleep(seconds):
            raise KeyboardInterrupt

        run_supervisor(
            SimpleNamespace(user="alice", url=None, room_id=None, automatic_interval=5),
            Mode.AUTOMATIC,
            {},
            lambda args, mode, cookies, user=None: SimpleNamespace(user=user),
            lambda config, stop_event=None: None,
            process_factory=lambda *a, **k: FakeProcess(**k),
            sleep=sleep,
        )

        assert _count(caplog, "TikTok checks are paused by a WAF block") == 1
