"""The shared WAF pause every user process asks before a TikTok lookup (plan 4F).

State lives in CONFIG_DIR/waf-backoff.json (pause start, next probe time,
probes made). No file means normal. The right to probe is the exclusive-create
claim file CONFIG_DIR/waf-backoff.probe.
"""

import datetime
import errno
import json
import math
import os
import time
import uuid
from pathlib import Path

from resilience.paths import config_dir
from utils.custom_exceptions import UserLiveError
from utils.enums import TikTokError
from utils.logger_manager import logger

STATE_NAME = "waf-backoff.json"
CLAIM_NAME = "waf-backoff.probe"
DEFAULT_FIRST_HOURS = 24
DEFAULT_RETRY_HOURS = 24
INCONCLUSIVE_SECONDS = 30 * 60
ABANDONED_CLAIM_SECONDS = 10 * 60
SECONDS_PER_HOUR = 3600

CHECK = "check"
PROBE = "probe"
WAIT = "wait"

# os.link errors from a filesystem without hard links (ENOTSUP differs on macOS).
_NO_HARD_LINKS = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}
# What a claim judged abandoned held when it had already vanished.
_GONE = object()


def is_waf_block(error) -> bool:
    """True only for upstream's 'Your IP is blocked by TikTok WAF' lookup error."""
    return isinstance(error, UserLiveError) and str(error) == str(
        TikTokError.WAF_BLOCKED
    )


def format_time(value) -> str:
    """Local wall-clock time as YYYY-MM-DD HH:MM, for log lines."""
    if isinstance(value, datetime.datetime):
        value = value.timestamp()
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))


def _to_iso(epoch) -> str:
    moment = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return moment.astimezone().isoformat(timespec="seconds")


def _from_iso(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return datetime.datetime.fromisoformat(str(value)).timestamp()


def _remove(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _place_exclusively(source, dest, data) -> bool:
    """Put source (holding data) at dest only if dest does not exist. True if placed.

    A hard link when the filesystem has them, else an exclusive create and one
    write of data.
    """
    try:
        os.link(source, dest)
        return True
    except FileExistsError:
        return False
    except OSError as ex:
        if ex.errno not in _NO_HARD_LINKS:
            raise
    try:
        fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


def _snapshot(path) -> tuple:
    """A file's bytes and modification time, each None when unreadable.

    Raises FileNotFoundError when the file is absent.
    """
    try:
        mtime = os.stat(path).st_mtime_ns
    except FileNotFoundError:
        raise
    except OSError:
        mtime = None
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        raise
    except OSError:
        data = None
    return data, mtime


class WafBackoff:
    """The WAF gate. With state_dir None it always answers check and reports do nothing."""

    def __init__(
        self,
        state_dir,
        *,
        first_seconds=DEFAULT_FIRST_HOURS * SECONDS_PER_HOUR,
        retry_seconds=DEFAULT_RETRY_HOURS * SECONDS_PER_HOUR,
        now=time.time,
    ):
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.first_seconds = first_seconds
        self.retry_seconds = retry_seconds
        self._now = now
        # Set only when the state file could not be written: this process alone pauses.
        self._memory_until = None

    @property
    def state_path(self) -> Path:
        return self.state_dir / STATE_NAME

    @property
    def claim_path(self) -> Path:
        return self.state_dir / CLAIM_NAME

    # Public API

    def permission(self) -> str:
        """check (no pause), probe (this caller makes the one probe) or wait."""
        if self.state_dir is None:
            return CHECK
        now = self._now()
        if self._memory_until is not None:
            if now < self._memory_until:
                return WAIT
            self._memory_until = None
        state = self._read_state()
        if state is None:
            return CHECK
        if now < state["next_probe"]:
            return WAIT
        if not self._take_claim(now):
            return WAIT
        # The last prober may have finished between the read and the claim.
        state = self._read_state()
        if state is None:
            self.clear_claim()
            return CHECK
        if now < state["next_probe"]:
            self.clear_claim()
            return WAIT
        return PROBE

    def report_blocked(self, user, probe) -> None:
        """A room lookup hit the WAF block: start the pause, or reschedule the probe."""
        if self.state_dir is None:
            return
        if probe:
            self._probe_still_blocked(user)
            return
        if self._read_state() is not None:
            return
        now = self._now()
        next_probe = now + self.first_seconds
        state = {"paused_at": now, "next_probe": next_probe, "probes": 0}
        try:
            created = self._create_state(state)
        except OSError as ex:
            self._pause_in_memory(user, next_probe, ex)
            return
        if created:
            hours = f"{self.first_seconds / SECONDS_PER_HOUR:g}"
            logger.warning(
                f"TikTok WAF block hit by @{user}. All users stop checking TikTok "
                f"until {format_time(next_probe)} ({hours} hours)"
            )

    def report_clear(self, user, probe) -> None:
        """A probe's lookup returned without the block: end the pause for everyone."""
        if self.state_dir is None or not probe:
            return
        _remove(self.state_path)
        self.clear_claim()
        self._memory_until = None
        logger.info(f"WAF probe by @{user}: released. All users resume checks")

    def release_probe(self, user=None, error=None) -> None:
        """A probe gave no clear answer: next probe in 30 minutes, claim freed."""
        if self.state_dir is None:
            return
        state = self._read_state()
        if state is not None:
            next_probe = self._now() + INCONCLUSIVE_SECONDS
            state.update(next_probe=next_probe, probes=state["probes"] + 1)
            try:
                self._replace_state(state)
            except OSError as ex:
                self._pause_in_memory(user, next_probe, ex)
            prober = f"WAF probe by @{user}" if user else "WAF probe"
            logger.warning(
                f"{prober}: no clear answer ({error}). "
                f"Next probe at {format_time(next_probe)}"
            )
        self.clear_claim()

    def status(self) -> datetime.datetime | None:
        """The next probe time while a pause is on, else None."""
        if self.state_dir is None:
            return None
        if self._memory_until is not None and self._now() < self._memory_until:
            return datetime.datetime.fromtimestamp(self._memory_until).astimezone()
        state = self._read_state()
        if state is None:
            return None
        return datetime.datetime.fromtimestamp(state["next_probe"]).astimezone()

    def clear_claim(self) -> None:
        """Free the probe claim, whoever holds it."""
        if self.state_dir is not None:
            _remove(self.claim_path)

    # State file

    def _read_state(self) -> dict | None:
        try:
            text = self.state_path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as ex:
            self._discard_unreadable(ex)
            return None
        try:
            data = json.loads(text)
            next_probe = _from_iso(data["next_probe"])
            paused_at = _from_iso(data.get("paused_at", data["next_probe"]))
            probes = int(data.get("probes", 0))
        except (ValueError, KeyError, TypeError, AttributeError) as ex:
            self._discard_unreadable(ex)
            return None
        return {"paused_at": paused_at, "next_probe": next_probe, "probes": probes}

    def _discard_unreadable(self, error) -> None:
        _remove(self.state_path)
        logger.warning(f"Ignoring unreadable {self.state_path}: {error}. Removed it")

    @staticmethod
    def _serialise(state) -> str:
        return json.dumps(
            {
                "paused_at": _to_iso(state["paused_at"]),
                "next_probe": _to_iso(state["next_probe"]),
                "probes": state["probes"],
            },
            indent=2,
        )

    def _temporary_path(self) -> Path:
        return self.state_dir / f"{STATE_NAME}.{os.getpid()}.{uuid.uuid4().hex}.tmp"

    def _create_state(self, state) -> bool:
        """Put a complete state file in place only if none exists. True if created."""
        temporary = self._temporary_path()
        data = self._serialise(state).encode("utf-8")
        try:
            temporary.write_bytes(data)
            return _place_exclusively(temporary, self.state_path, data)
        finally:
            _remove(temporary)

    def _replace_state(self, state) -> None:
        temporary = self._temporary_path()
        try:
            temporary.write_text(self._serialise(state), encoding="utf-8")
            os.replace(temporary, self.state_path)
        finally:
            _remove(temporary)

    def _pause_in_memory(self, user, until, error) -> None:
        self._memory_until = until
        logger.warning(
            f"Could not save the WAF pause to {self.state_path}: {error}. "
            f"Only @{user} pauses until {format_time(until)}"
        )

    def _probe_still_blocked(self, user) -> None:
        now = self._now()
        state = self._read_state() or {"paused_at": now, "probes": 0}
        next_probe = now + self.retry_seconds
        state.update(next_probe=next_probe, probes=state["probes"] + 1)
        try:
            self._replace_state(state)
        except OSError as ex:
            self._pause_in_memory(user, next_probe, ex)
        self.clear_claim()
        logger.warning(
            f"WAF probe by @{user}: still blocked. "
            f"Next probe at {format_time(next_probe)}"
        )

    # Probe claim

    def _take_claim(self, now) -> bool:
        for _ in range(2):
            try:
                fd = os.open(self.claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                seen = self._abandoned_claim(now)
                if seen is None or not self._set_aside_claim(seen):
                    return False
                continue
            except OSError:
                return False
            try:
                with os.fdopen(fd, "w") as claim:
                    claim.write(repr(now))
            except OSError as ex:
                _remove(self.claim_path)
                logger.warning(
                    f"Could not write the WAF probe claim {self.claim_path}: {ex}. "
                    "Waiting"
                )
                return False
            return True
        return False

    def _abandoned_claim(self, now):
        """What an abandoned claim holds (as _snapshot gives it), None while it is live."""
        try:
            data, mtime = _snapshot(self.claim_path)
        except FileNotFoundError:
            return _GONE
        try:
            age = now - float(data)
        except (TypeError, ValueError):
            # No readable time yet: fall back to the file's age on the real clock.
            if mtime is None:
                return data, mtime
            age = time.time() - mtime / 1e9
        return (data, mtime) if age > ABANDONED_CLAIM_SECONDS else None

    def _set_aside_claim(self, seen) -> bool:
        """Move the claim judged abandoned out of the way. False if it was not that one.

        Another process may have taken the abandoned claim over between the
        judgement and the move: its fresh claim is put back, and this one waits.
        """
        aside = self.state_dir / f"{CLAIM_NAME}.{uuid.uuid4().hex}.abandoned"
        try:
            os.rename(self.claim_path, aside)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        try:
            moved = _snapshot(aside)
        except FileNotFoundError:
            return False
        if moved != seen:
            try:
                _place_exclusively(aside, self.claim_path, moved[0] or b"")
            except OSError:
                pass
            _remove(aside)
            return False
        _remove(aside)
        return True


def _hours_setting(environ, name, default, quiet) -> float:
    value = (environ.get(name) or "").strip()
    if not value:
        return default
    try:
        hours = float(value)
    except ValueError:
        hours = -1
    if not math.isfinite(hours) or hours <= 0:
        if not quiet:
            logger.warning(
                f"{name}={value} is not a positive number of hours. Using {default}"
            )
        return default
    return hours


def backoff_from_environment(environ=os.environ, *, quiet=False) -> WafBackoff:
    """A gate on CONFIG_DIR with WAF_BACKOFF_FIRST and WAF_BACKOFF_RETRY in hours.

    quiet: a bad value falls back to its default without the warning, for a
    process whose supervisor has already warned.
    """
    first = _hours_setting(environ, "WAF_BACKOFF_FIRST", DEFAULT_FIRST_HOURS, quiet)
    retry = _hours_setting(environ, "WAF_BACKOFF_RETRY", DEFAULT_RETRY_HOURS, quiet)
    return WafBackoff(
        config_dir(environ),
        first_seconds=first * SECONDS_PER_HOUR,
        retry_seconds=retry * SECONDS_PER_HOUR,
    )
