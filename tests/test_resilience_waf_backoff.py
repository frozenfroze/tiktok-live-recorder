# Rule: plan section 4F, the shared WAF backoff (approval items 24 to 33).
# Checks the gate every user process asks before a TikTok lookup: when a pause
# starts, who may probe, what each probe verdict does, restarts, broken state
# files and the two WAF_BACKOFF settings.
# A pass means one WAF block pauses every user for the first wait, exactly one
# user probes after it, and the pause survives restarts without ever being
# shortened, lengthened by later hits, or left stuck by a dead prober.
import datetime
import errno
import logging
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.custom_exceptions import LiveNotFound, UserLiveError  # noqa: E402
from utils.enums import TikTokError  # noqa: E402

import resilience.waf_backoff as waf_module  # noqa: E402
from resilience.waf_backoff import (  # noqa: E402
    WafBackoff,
    backoff_from_environment,
    is_waf_block,
)

BASE = 1_800_000_000.0
FIRST = 6 * 3600
RETRY = 24 * 3600
INCONCLUSIVE = 30 * 60
ABANDONED = 10 * 60
STATE = "waf-backoff.json"
CLAIM = "waf-backoff.probe"
# The errors a filesystem without hard links gives for os.link (they differ on macOS).
NO_HARD_LINKS = {
    "EPERM": errno.EPERM,
    "ENOTSUP": errno.ENOTSUP,
    "EOPNOTSUPP": errno.EOPNOTSUPP,
}


class Clock:
    def __init__(self, start=BASE):
        self.t = start

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def make_gate(tmp_path, clock):
    def make(state_dir=tmp_path):
        return WafBackoff(
            state_dir, first_seconds=FIRST, retry_seconds=RETRY, now=clock
        )

    return make


def _as_epoch(value):
    if isinstance(value, datetime.datetime):
        return value.timestamp()
    if isinstance(value, (int, float)):
        return float(value)
    return datetime.datetime.fromisoformat(str(value)).timestamp()


def _count(caplog, phrase):
    return sum(phrase in r.getMessage() for r in caplog.records)


def _claim_now(tmp_path, clock):
    """Date the probe claim at the fake clock, however its age is measured."""
    claim = tmp_path / CLAIM
    if claim.exists():
        os.utime(claim, (clock.t, clock.t))


class TestBlockDetection:
    """Only the WAF block error from the room lookup counts as a block."""

    def test_waf_block_error_is_a_block(self):
        assert is_waf_block(UserLiveError(TikTokError.WAF_BLOCKED)) is True

    @pytest.mark.parametrize(
        "error",
        [
            UserLiveError(TikTokError.USER_NOT_CURRENTLY_LIVE),
            UserLiveError(TikTokError.LIVE_RESTRICTION),
            UserLiveError(TikTokError.ACCOUNT_PRIVATE),
            LiveNotFound(TikTokError.RETRIEVE_LIVE_URL),
            RuntimeError(str(TikTokError.WAF_BLOCKED)),
        ],
    )
    def test_other_errors_are_not_a_block(self, error):
        assert is_waf_block(error) is False


class TestPauseStart:
    """The first hit starts the pause; later hits neither reset nor lengthen it."""

    def test_no_state_means_every_check_may_run(self, make_gate):
        assert make_gate().permission() == "check"
        assert make_gate().status() is None

    def test_first_hit_pauses_for_the_first_wait(self, make_gate, clock, caplog):
        gate = make_gate()

        gate.report_blocked("alice", False)

        assert gate.permission() == "wait"
        pause = [
            r for r in caplog.records if "All users stop checking" in r.getMessage()
        ]
        assert [r.levelno for r in pause] == [logging.WARNING]
        clock.t = BASE + FIRST - 1
        assert gate.permission() == "wait"
        clock.t = BASE + FIRST
        assert gate.permission() == "probe"

    def test_later_hits_do_not_reset_or_lengthen_the_wait(
        self, make_gate, clock, caplog
    ):
        alice, bob = make_gate(), make_gate()
        alice.report_blocked("alice", False)
        first_status = alice.status()

        clock.t = BASE + 60
        bob.report_blocked("bob", False)
        clock.t = BASE + 3 * 3600
        alice.report_blocked("alice", False)

        assert bob.status() == first_status
        assert _count(caplog, "All users stop checking TikTok until") == 1
        clock.t = BASE + FIRST
        assert bob.permission() == "probe"

    def test_new_block_after_a_release_starts_with_the_first_wait(
        self, make_gate, clock
    ):
        gate = make_gate()
        gate.report_blocked("alice", False)
        clock.t = BASE + FIRST
        assert gate.permission() == "probe"
        gate.report_clear("alice", True)

        restart = clock.t = BASE + FIRST + 3600
        gate.report_blocked("alice", False)

        clock.t = restart + FIRST - 1
        assert gate.permission() == "wait"
        clock.t = restart + FIRST
        assert gate.permission() == "probe"

    @pytest.mark.parametrize("hard_links", [True, False], ids=["links", "no-links"])
    def test_a_pause_another_gate_starts_mid_report_is_not_started_twice(
        self, hard_links, make_gate, tmp_path, monkeypatch, caplog
    ):
        alice, bob = make_gate(), make_gate()
        real_link = os.link
        raced = []

        def link(src, dst, *args, **kwargs):
            if not raced:
                # Alice read no pause; bob starts one before alice places hers.
                raced.append(True)
                bob.report_blocked("bob", False)
            if hard_links:
                return real_link(src, dst, *args, **kwargs)
            raise OSError(errno.EPERM, os.strerror(errno.EPERM))

        monkeypatch.setattr(os, "link", link)

        alice.report_blocked("alice", False)

        pause_lines = [
            r.getMessage()
            for r in caplog.records
            if "All users stop checking TikTok until" in r.getMessage()
        ]
        assert len(pause_lines) == 1
        assert "@bob" in pause_lines[0]
        assert _count(caplog, "Could not save the WAF pause") == 0
        assert alice.permission() == "wait"
        assert list(tmp_path.glob("*.tmp")) == []

    def test_a_pause_that_cannot_be_placed_pauses_only_the_reporting_gate(
        self, make_gate, tmp_path, monkeypatch, caplog
    ):
        def link(*args, **kwargs):
            raise OSError(errno.EIO, os.strerror(errno.EIO))

        monkeypatch.setattr(os, "link", link)
        alice, bob = make_gate(), make_gate()

        alice.report_blocked("alice", False)

        assert _count(caplog, "Could not save the WAF pause") == 1
        assert not (tmp_path / STATE).exists()
        assert alice.permission() == "wait"
        assert bob.permission() == "check"
        assert list(tmp_path.glob("*.tmp")) == []


class TestPausedChecks:
    """Until the wait is over every gate on the folder answers wait."""

    def test_every_gate_sharing_the_folder_waits(self, make_gate, clock):
        alice, bob = make_gate(), make_gate()
        alice.report_blocked("alice", False)
        latecomer = make_gate()

        for t in (BASE, BASE + 3600, BASE + FIRST - 1):
            clock.t = t
            assert alice.permission() == "wait"
            assert bob.permission() == "wait"
            assert latecomer.permission() == "wait"

    def test_every_gate_reports_the_same_next_probe_time(self, make_gate):
        alice, bob = make_gate(), make_gate()
        alice.report_blocked("alice", False)

        assert alice.status() is not None
        assert bob.status() == alice.status()
        # status() may be rounded to the minute, as in the log lines.
        assert _as_epoch(bob.status()) == pytest.approx(BASE + FIRST, abs=60)


class TestProbe:
    """One probe at a time, and what each probe verdict does."""

    @pytest.fixture
    def due(self, make_gate, clock):
        make_gate().report_blocked("alice", False)
        clock.t = BASE + FIRST

    def test_exactly_one_gate_gets_the_probe(self, due, make_gate):
        alice, bob = make_gate(), make_gate()

        assert alice.permission() == "probe"
        assert bob.permission() == "wait"
        assert bob.permission() == "wait"

    def test_released_probe_ends_the_pause_for_everyone(
        self, due, make_gate, tmp_path, caplog
    ):
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"

        alice.report_clear("alice", True)

        assert alice.permission() == "check"
        assert bob.permission() == "check"
        assert bob.status() is None
        assert not (tmp_path / STATE).exists()
        assert not (tmp_path / CLAIM).exists()
        assert _count(caplog, "released") == 1

    def test_still_blocked_probe_waits_the_retry_time_and_repeats(
        self, due, make_gate, clock, tmp_path, caplog
    ):
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"

        alice.report_blocked("alice", True)

        probed_at = clock.t
        assert _count(caplog, "still blocked") == 1
        assert not (tmp_path / CLAIM).exists()
        clock.t = probed_at + RETRY - 1
        assert alice.permission() == "wait"
        assert bob.permission() == "wait"
        clock.t = probed_at + RETRY
        assert bob.permission() == "probe"
        assert alice.permission() == "wait"

        bob.report_blocked("bob", True)

        assert _count(caplog, "still blocked") == 2
        clock.t = probed_at + 2 * RETRY - 1
        assert alice.permission() == "wait"
        clock.t = probed_at + 2 * RETRY
        assert alice.permission() == "probe"

    def test_inconclusive_probe_sets_the_next_probe_30_minutes_ahead(
        self, due, make_gate, clock, tmp_path
    ):
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"

        alice.release_probe()

        assert (tmp_path / STATE).exists()
        assert not (tmp_path / CLAIM).exists()
        clock.t = BASE + FIRST + INCONCLUSIVE - 1
        assert alice.permission() == "wait"
        assert bob.permission() == "wait"
        clock.t = BASE + FIRST + INCONCLUSIVE
        assert bob.permission() == "probe"
        assert alice.permission() == "wait"

    def test_abandoned_claim_is_taken_over_after_10_minutes(
        self, due, make_gate, clock, tmp_path
    ):
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"
        _claim_now(tmp_path, clock)
        claimed_at = clock.t

        clock.t = claimed_at + ABANDONED - 1
        assert bob.permission() == "wait"
        clock.t = claimed_at + ABANDONED + 1
        assert bob.permission() == "probe"

    def test_clear_claim_frees_the_probe_at_once(self, due, make_gate, tmp_path):
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"

        bob.clear_claim()

        assert not (tmp_path / CLAIM).exists()
        assert bob.permission() == "probe"

    def test_a_clear_lookup_that_was_not_a_probe_changes_nothing(
        self, due, make_gate, tmp_path, caplog
    ):
        gate = make_gate()

        gate.report_clear("alice", False)

        assert (tmp_path / STATE).exists()
        assert _count(caplog, "released") == 0
        assert gate.permission() == "probe"

    def test_an_inconclusive_probe_after_the_pause_ended_only_frees_the_claim(
        self, due, make_gate, tmp_path, caplog
    ):
        alice = make_gate()
        assert alice.permission() == "probe"
        (tmp_path / STATE).unlink()

        alice.release_probe("alice", TimeoutError("timed out"))

        assert not (tmp_path / STATE).exists()
        assert not (tmp_path / CLAIM).exists()
        assert _count(caplog, "no clear answer") == 0
        assert alice.permission() == "check"

    @pytest.mark.parametrize(
        "age, answer",
        [(ABANDONED + 60, "probe"), (60, "wait")],
        ids=["abandoned", "live"],
    )
    def test_a_claim_with_no_time_in_it_is_judged_by_the_file_age(
        self, due, make_gate, tmp_path, age, answer
    ):
        # A prober that died between creating the claim and writing its time.
        claim = tmp_path / CLAIM
        claim.write_bytes(b"")
        written = time.time() - age
        os.utime(claim, (written, written))

        assert make_gate().permission() == answer

    def test_a_claim_that_cannot_be_created_means_wait(
        self, due, make_gate, tmp_path, monkeypatch
    ):
        real_open = os.open

        def open_(path, flags, *args, **kwargs):
            if Path(path) == tmp_path / CLAIM:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_)

        assert make_gate().permission() == "wait"
        assert (tmp_path / STATE).exists()

    def test_a_claim_that_cannot_be_written_means_wait_and_leaves_no_claim(
        self, due, make_gate, tmp_path, monkeypatch, caplog
    ):
        # A full config disk: the claim is created, but its time cannot be written.
        real_fdopen = os.fdopen

        class FullDiskFile:
            def __init__(self, fd):
                self._file = real_fdopen(fd, "w")

            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._file.close()
                return False

        monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: FullDiskFile(fd))
        gate = make_gate()

        assert gate.permission() == "wait"
        assert not (tmp_path / CLAIM).exists()
        assert (tmp_path / STATE).exists()
        assert _count(caplog, "Could not write the WAF probe claim") == 1

        monkeypatch.setattr(os, "fdopen", real_fdopen)
        assert gate.permission() == "probe"


class TestClaimRaces:
    """Two gates racing for one claim never both probe."""

    @pytest.fixture
    def stale_claim(self, make_gate, clock, tmp_path):
        make_gate().report_blocked("old", False)
        claimed_at = BASE + FIRST
        (tmp_path / CLAIM).write_text(repr(claimed_at))
        os.utime(tmp_path / CLAIM, (claimed_at, claimed_at))
        clock.t = claimed_at + ABANDONED + 1

    def test_two_gates_taking_over_one_abandoned_claim_give_one_probe(
        self, stale_claim, make_gate, tmp_path, monkeypatch
    ):
        alice, bob, carol = make_gate(), make_gate(), make_gate()
        answers = {}
        real_rename = os.rename

        def rename(src, dst, *args, **kwargs):
            # Bob judged the claim abandoned; alice takes it over before his move.
            if not answers:
                answers["alice"] = "running"
                answers["alice"] = alice.permission()
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "rename", rename)

        answers["bob"] = bob.permission()
        monkeypatch.setattr(os, "rename", real_rename)

        assert answers == {"alice": "probe", "bob": "wait"}
        assert (tmp_path / CLAIM).exists()
        assert carol.permission() == "wait"
        assert list(tmp_path.glob("*.abandoned")) == []

    @pytest.mark.parametrize(
        "verdict, answer",
        [("clear", "check"), ("blocked", "wait")],
    )
    def test_a_probe_ending_while_another_gate_claims_gives_no_second_probe(
        self, verdict, answer, make_gate, clock, tmp_path
    ):
        make_gate().report_blocked("old", False)
        clock.t = BASE + FIRST
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"
        real_take = bob._take_claim

        def take_after_alice_finishes(now):
            # Bob has read the due state; alice's probe ends before his claim.
            if verdict == "clear":
                alice.report_clear("alice", True)
            else:
                alice.report_blocked("alice", True)
            return real_take(now)

        bob._take_claim = take_after_alice_finishes

        assert bob.permission() == answer
        assert not (tmp_path / CLAIM).exists()

    def test_a_claim_freed_while_it_is_judged_is_taken_at_once(
        self, make_gate, clock, tmp_path, monkeypatch
    ):
        make_gate().report_blocked("old", False)
        clock.t = BASE + FIRST
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"
        real_stat = os.stat
        freed = []

        def stat(path, *args, **kwargs):
            if Path(path) == tmp_path / CLAIM and not freed:
                # Bob found the claim taken; alice frees it before he reads it.
                freed.append(True)
                alice.clear_claim()
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)

        assert bob.permission() == "probe"
        assert (tmp_path / CLAIM).exists()

    def test_a_claim_that_keeps_coming_back_is_tried_twice_then_waited_for(
        self, make_gate, clock, tmp_path, monkeypatch
    ):
        make_gate().report_blocked("old", False)
        clock.t = BASE + FIRST
        real_open = os.open
        tries = []

        def open_(path, flags, *args, **kwargs):
            if Path(path) == tmp_path / CLAIM:
                tries.append(path)
                raise FileExistsError(errno.EEXIST, "File exists")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_)

        assert make_gate().permission() == "wait"
        assert len(tries) == 2

    def test_an_abandoned_claim_that_cannot_be_moved_means_wait(
        self, stale_claim, make_gate, tmp_path, monkeypatch
    ):
        def rename(src, dst, *args, **kwargs):
            raise PermissionError(errno.EACCES, "Permission denied")

        monkeypatch.setattr(os, "rename", rename)

        assert make_gate().permission() == "wait"
        assert (tmp_path / CLAIM).exists()

    def test_an_abandoned_claim_that_vanishes_once_moved_means_wait(
        self, stale_claim, make_gate, tmp_path, monkeypatch
    ):
        real_rename = os.rename

        def rename(src, dst, *args, **kwargs):
            real_rename(src, dst, *args, **kwargs)
            os.unlink(dst)

        monkeypatch.setattr(os, "rename", rename)

        assert make_gate().permission() == "wait"
        assert not (tmp_path / CLAIM).exists()


class TestFilesystemWithoutHardLinks:
    """A config folder that refuses hard links still holds a shared pause."""

    @pytest.mark.parametrize("err", NO_HARD_LINKS.values(), ids=NO_HARD_LINKS.keys())
    def test_the_pause_is_created_once_without_hard_links(
        self, err, make_gate, clock, tmp_path, monkeypatch, caplog
    ):
        def no_link(*args, **kwargs):
            raise OSError(err, os.strerror(err))

        monkeypatch.setattr(os, "link", no_link)
        alice, bob = make_gate(), make_gate()

        alice.report_blocked("alice", False)
        clock.t = BASE + 60
        bob.report_blocked("bob", False)

        assert (tmp_path / STATE).exists()
        assert _count(caplog, "Could not save the WAF pause") == 0
        assert _count(caplog, "All users stop checking TikTok until") == 1
        assert _as_epoch(bob.status()) == pytest.approx(BASE + FIRST, abs=60)
        assert list(tmp_path.glob("*.tmp")) == []

    @pytest.mark.parametrize("err", NO_HARD_LINKS.values(), ids=NO_HARD_LINKS.keys())
    def test_a_claim_put_back_without_hard_links_survives(
        self, err, make_gate, clock, tmp_path, monkeypatch
    ):
        make_gate().report_blocked("old", False)
        claimed_at = BASE + FIRST
        (tmp_path / CLAIM).write_text(repr(claimed_at))
        clock.t = claimed_at + ABANDONED + 1
        alice, bob, carol = make_gate(), make_gate(), make_gate()
        answers = {}
        real_rename = os.rename

        def no_link(*args, **kwargs):
            raise OSError(err, os.strerror(err))

        def rename(src, dst, *args, **kwargs):
            if not answers:
                answers["alice"] = "running"
                answers["alice"] = alice.permission()
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "link", no_link)
        monkeypatch.setattr(os, "rename", rename)
        answers["bob"] = bob.permission()
        monkeypatch.setattr(os, "rename", real_rename)

        assert answers == {"alice": "probe", "bob": "wait"}
        assert carol.permission() == "wait"


class TestRestart:
    """The pause outlives a restart; broken state files never end the loop."""

    def test_new_gate_on_the_same_folder_sees_the_same_pause(self, make_gate, clock):
        make_gate().report_blocked("alice", False)
        before = make_gate().status()

        restarted = make_gate()

        assert restarted.status() == before
        assert restarted.permission() == "wait"
        clock.t = BASE + FIRST
        assert restarted.permission() == "probe"

    def test_unreadable_state_file_is_no_pause_and_removed(
        self, make_gate, tmp_path, caplog
    ):
        (tmp_path / STATE).write_text("{not json")

        assert make_gate().permission() == "check"
        assert not (tmp_path / STATE).exists()
        assert _count(caplog, "Ignoring unreadable") == 1

    def test_unwritable_state_pauses_only_the_reporting_gate(
        self, tmp_path, clock, caplog
    ):
        not_a_folder = tmp_path / "config-file"
        not_a_folder.write_text("x")

        def make():
            return WafBackoff(
                not_a_folder, first_seconds=FIRST, retry_seconds=RETRY, now=clock
            )

        reporter, other = make(), make()

        reporter.report_blocked("alice", False)

        assert _count(caplog, "Could not save the WAF pause") == 1
        assert reporter.permission() == "wait"
        assert other.permission() == "check"
        clock.t = BASE + FIRST - 1
        assert reporter.permission() == "wait"
        clock.t = BASE + FIRST
        assert reporter.permission() in ("check", "probe")

    def test_a_state_file_that_cannot_be_read_is_no_pause_and_removed(
        self, make_gate, tmp_path, monkeypatch, caplog
    ):
        make_gate().report_blocked("alice", False)
        real_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == tmp_path / STATE:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

        assert make_gate().permission() == "check"
        assert not (tmp_path / STATE).exists()
        assert _count(caplog, "Ignoring unreadable") == 1

    @pytest.mark.parametrize(
        "verdict, phrase, wait",
        [
            ("inconclusive", "no clear answer", INCONCLUSIVE),
            ("still blocked", "still blocked", RETRY),
        ],
    )
    def test_a_probe_verdict_that_cannot_be_saved_pauses_only_the_prober(
        self, verdict, phrase, wait, make_gate, clock, tmp_path, monkeypatch, caplog
    ):
        make_gate().report_blocked("old", False)
        clock.t = BASE + FIRST
        alice, bob = make_gate(), make_gate()
        assert alice.permission() == "probe"
        real_replace = os.replace

        def replace(a, b, *args, **kwargs):
            if Path(b) == tmp_path / STATE:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_replace(a, b, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)

        if verdict == "inconclusive":
            alice.release_probe("alice", TimeoutError("timed out"))
        else:
            alice.report_blocked("alice", True)

        assert _count(caplog, "Could not save the WAF pause") == 1
        assert _count(caplog, phrase) == 1
        assert not (tmp_path / CLAIM).exists()
        assert list(tmp_path.glob("*.tmp")) == []
        assert _as_epoch(alice.status()) == BASE + FIRST + wait
        assert alice.permission() == "wait"
        assert bob.permission() == "probe"


class TestSettings:
    """WAF_BACKOFF_FIRST and WAF_BACKOFF_RETRY: hours, defaults, bad values."""

    @pytest.fixture
    def config(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.delenv("WAF_BACKOFF_FIRST", raising=False)
        monkeypatch.delenv("WAF_BACKOFF_RETRY", raising=False)
        return tmp_path

    @pytest.fixture
    def built(self, monkeypatch):
        """Captures the WafBackoff that backoff_from_environment builds."""
        real = waf_module.WafBackoff
        calls = []

        def capture(*args, **kwargs):
            calls.append((args, kwargs))
            return real(*args, **kwargs)

        monkeypatch.setattr(waf_module, "WafBackoff", capture)
        return calls

    @staticmethod
    def _waits(config, built, **values):
        backoff_from_environment({"CONFIG_DIR": str(config), **values})
        args, kwargs = built[-1]
        state_dir = args[0] if args else kwargs["state_dir"]
        return Path(state_dir), kwargs["first_seconds"], kwargs["retry_seconds"]

    @pytest.mark.parametrize("value", [None, ""])
    def test_empty_values_default_to_6_and_24_hours(self, config, built, value):
        values = (
            {}
            if value is None
            else {"WAF_BACKOFF_FIRST": value, "WAF_BACKOFF_RETRY": value}
        )

        state_dir, first, retry = self._waits(config, built, **values)

        assert state_dir == config
        assert first == pytest.approx(6 * 3600)
        assert retry == pytest.approx(24 * 3600)

    def test_values_are_hours_with_decimals_allowed(self, config, built):
        _, first, retry = self._waits(
            config, built, WAF_BACKOFF_FIRST="0.5", WAF_BACKOFF_RETRY="1.5"
        )

        assert first == pytest.approx(1800)
        assert retry == pytest.approx(5400)

    @pytest.mark.parametrize("value", ["abc", "0", "-2"])
    def test_bad_values_fall_back_to_the_defaults_with_a_warning(
        self, config, built, caplog, value
    ):
        _, first, retry = self._waits(
            config, built, WAF_BACKOFF_FIRST=value, WAF_BACKOFF_RETRY=value
        )

        assert first == pytest.approx(6 * 3600)
        assert retry == pytest.approx(24 * 3600)
        assert _count(caplog, "is not a positive number of hours") == 2

    def test_a_built_gate_pauses_for_the_first_wait(self, config):
        gate = backoff_from_environment({"CONFIG_DIR": str(config)})
        started = time.time()

        gate.report_blocked("alice", False)

        assert gate.permission() == "wait"
        hours = (_as_epoch(gate.status()) - started) / 3600
        assert hours == pytest.approx(6, abs=0.02)

    def test_config_dir_is_read_from_the_given_environment(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "process-env"))
        given = tmp_path / "given"

        gate = backoff_from_environment({"CONFIG_DIR": str(given)})

        assert gate.state_dir == given

    def test_quiet_parsing_uses_the_defaults_without_a_warning(
        self, config, built, caplog
    ):
        backoff_from_environment(
            {
                "CONFIG_DIR": str(config),
                "WAF_BACKOFF_FIRST": "abc",
                "WAF_BACKOFF_RETRY": "-2",
            },
            quiet=True,
        )

        _, kwargs = built[-1]
        assert kwargs["first_seconds"] == pytest.approx(6 * 3600)
        assert kwargs["retry_seconds"] == pytest.approx(24 * 3600)
        assert _count(caplog, "is not a positive number of hours") == 0

    def test_unset_config_dir_disables_the_backoff(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        monkeypatch.chdir(tmp_path)

        gate = backoff_from_environment({})
        gate.report_blocked("alice", False)

        assert gate.permission() == "check"
        assert gate.status() is None
        assert list(tmp_path.iterdir()) == []

    def test_gate_without_a_folder_always_allows_checks(self, clock):
        gate = WafBackoff(None, first_seconds=FIRST, retry_seconds=RETRY, now=clock)

        gate.report_blocked("alice", False)

        assert gate.permission() == "check"

    def test_gate_without_a_folder_ignores_every_probe_report(
        self, monkeypatch, tmp_path, clock, caplog
    ):
        monkeypatch.chdir(tmp_path)
        gate = WafBackoff(None, first_seconds=FIRST, retry_seconds=RETRY, now=clock)

        gate.report_blocked("alice", True)
        gate.release_probe("alice", TimeoutError("timed out"))
        gate.report_clear("alice", True)
        gate.clear_claim()

        assert list(tmp_path.iterdir()) == []
        assert caplog.records == []
