"""The fork's automatic loop: sweep each check, survive disk full, obey the stop
flag, and make no TikTok call while the WAF gate says wait (plan 4A and 4F).

Upstream's TikTokRecorder is subclassed, not edited: start_recording,
manual_mode and _build_output_path run unchanged.
"""

import errno

import core.tiktok_recorder as upstream
from core.tiktok_recorder import (
    _NETWORK_ERRORS,
    _RETRYABLE_ERRORS,
    TikTokRecorder,
    proxy_hint,
)
from resilience import paths
from resilience.sweep import Sweeper
from resilience.waf_backoff import PROBE, WAIT, backoff_from_environment, is_waf_block
from utils.custom_exceptions import LiveNotFound, UserLiveError
from utils.enums import Mode, TimeOut
from utils.logger_manager import logger

_DISK_FULL_ERRNOS = tuple(
    number
    for number in (errno.ENOSPC, getattr(errno, "EDQUOT", None))
    if number is not None
)


def is_disk_full(error) -> bool:
    """True for a no-space or quota OSError that is not a network error."""
    return (
        isinstance(error, OSError)
        and not isinstance(error, _NETWORK_ERRORS)
        and error.errno in _DISK_FULL_ERRNOS
    )


def build_recorder(config, stop_event=None):
    """ResilientRecorder for automatic mode, upstream's TikTokRecorder otherwise."""
    if config.mode == Mode.AUTOMATIC:
        return ResilientRecorder(config, stop_event=stop_event)
    return TikTokRecorder(config)


class _ReportedLookups:
    """Stands in for the API during upstream's _setup to route its room lookups,
    the one upstream's -url helper makes inside itself included."""

    def __init__(self, api, lookup):
        self._api = api
        self._lookup = lookup

    def __getattr__(self, name):
        return getattr(self._api, name)

    def get_room_id_from_user(self, user):
        return self._lookup(user)

    def get_room_and_user_from_url(self, live_url):
        # Run with self as the API, so its room lookup comes back through here.
        return type(self._api).get_room_and_user_from_url(self, live_url)


class ResilientRecorder(TikTokRecorder):
    def __init__(self, config, stop_event=None, sweeper=None, waf_backoff=None):
        super().__init__(config)
        # Not upstream's self._stop_event: that one cuts a recording mid-stream.
        self._stop_flag = stop_event
        self._sweeper = sweeper
        # A stop flag means the supervisor started this process and has already
        # warned about bad WAF settings.
        self._gate = (
            waf_backoff
            if waf_backoff is not None
            else backoff_from_environment(quiet=stop_event is not None)
        )
        self._final_output = config.output
        self._staging = paths.staging_dir()
        if self._staging is not None:
            self._staging.mkdir(parents=True, exist_ok=True)
            # Upstream records and converts into self.output: the work folder.
            self.output = str(self._staging)
        self._stopped_in_setup = False
        self._swept_in_setup = False
        # A probe granted at start-up that made no room lookup: the first check makes it.
        self._probe_pending = False

    # Start-up: wait in front of upstream's lookups while the gate says wait

    def _setup(self):
        if self.mode != Mode.AUTOMATIC:
            return super()._setup()
        while True:
            self._sweep()
            if self._stop_requested():
                self._stopped_in_setup = True
                return
            permission = self._gate.permission()
            if permission == WAIT:
                if self._wait(self._interval_seconds()):
                    self._stopped_in_setup = True
                    return
                continue
            if self._setup_once(permission == PROBE):
                # Only a sweeper built before upstream's _setup has swept this turn.
                self._swept_in_setup = self._sweeper is not None
                return
            if self._wait(self._interval_seconds()):
                self._stopped_in_setup = True
                return

    def _setup_once(self, probe) -> bool:
        """Run upstream's _setup in full. False when its room lookup hit the WAF block.

        The room lookup's verdict reaches the gate as soon as the lookup
        returns, -url's lookup inside upstream's URL helper included. When
        _setup makes no room lookup (-room_id), a probe stays pending for the
        loop's first check.
        """
        api = self.tiktok
        looked_up = False

        def lookup(user):
            nonlocal looked_up
            looked_up = True
            return self._reported_lookup(probe, api.get_room_id_from_user, user)

        reporter = _ReportedLookups(api, lookup)
        self.tiktok = reporter
        try:
            super()._setup()
        except BaseException as ex:
            if probe and not looked_up:
                self._gate.release_probe(self.user, ex)
            # Without CONFIG_DIR there is no WAF backoff: the process ends, as upstream.
            if not is_waf_block(ex) or self._staging is None:
                raise
            self._log_not_live(ex)
            return False
        finally:
            # Upstream swaps in a direct-connection API at the end when a proxy is set.
            if self.tiktok is reporter:
                self.tiktok = api
        self._probe_pending = probe and not looked_up
        return True

    # The automatic loop

    def automatic_mode(self):
        if self._stopped_in_setup:
            self._warn_waiting_files()
            return
        try:
            self._loop()
        finally:
            if self._probe_pending:
                self._probe_pending = False
                self._gate.clear_claim()
        self._warn_waiting_files()

    def _loop(self):
        skip_sweep = self._swept_in_setup
        while True:
            if not skip_sweep:
                self._sweep()
            skip_sweep = False
            if self._stop_requested():
                return
            if self._probe_pending:
                self._probe_pending = False
                permission = PROBE
            else:
                permission = self._gate.permission()
            if permission == WAIT:
                if self._wait(self._interval_seconds()):
                    return
                continue
            delay = self._check(permission == PROBE)
            if delay is None:
                continue
            if self._stop_requested() or self._wait(delay):
                return

    def _check(self, probe):
        """One live check. Seconds to wait before the next, or None to go on at once."""
        try:
            self.room_id = self._lookup_room(probe)
            self.manual_mode()
        except (UserLiveError, LiveNotFound) as ex:
            self._log_not_live(ex)
            return self._interval_seconds()
        except _RETRYABLE_ERRORS as ex:
            logger.error(
                f"{str(ex).rstrip('.')}. Retrying in {TimeOut.CONNECTION_CLOSED} minutes"
            )
            proxy_hint(self._proxy, ex)
            return TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE
        except OSError as ex:
            if not is_disk_full(ex):
                raise
            logger.error(
                f"Disk full while recording @{self.user}: {ex}. Recording stopped, "
                f"raw file kept. Checking again in {self.automatic_interval} minutes"
            )
            return self._interval_seconds()
        return None

    def _lookup_room(self, probe):
        """The room lookup, with its verdict reported to the WAF gate."""
        return self._reported_lookup(
            probe, self.tiktok.get_room_id_from_user, self.user
        )

    def _reported_lookup(self, probe, lookup, user):
        """Run a room lookup and report its verdict to the WAF gate at once."""
        try:
            room_id = lookup(user)
        except UserLiveError as ex:
            if is_waf_block(ex):
                self._gate.report_blocked(user, probe)
            elif probe:
                self._gate.release_probe(user, ex)
            raise
        except BaseException as ex:
            if probe:
                self._gate.release_probe(user, ex)
            raise
        if probe:
            self._gate.report_clear(user, True)
        return room_id

    # Helpers

    def _log_not_live(self, ex):
        logger.info(ex)
        logger.info(f"Waiting {self.automatic_interval} minutes before recheck\n")
        proxy_hint(self._proxy, ex)

    def _interval_seconds(self):
        return self.automatic_interval * TimeOut.ONE_MINUTE

    def _stop_requested(self) -> bool:
        return self._stop_flag is not None and self._stop_flag.is_set()

    def _wait(self, seconds) -> bool:
        """Wait; True when a stop was requested. Without a stop flag, upstream's sleep."""
        if self._stop_flag is None:
            upstream.time.sleep(seconds)
            return False
        return bool(self._stop_flag.wait(seconds))

    def _work_folder(self) -> str:
        return str(self._staging or self._final_output or ".")

    def _get_sweeper(self):
        if self._sweeper is None and self.user:
            self._sweeper = Sweeper(
                self.user,
                self._final_output or ".",
                self._staging,
                bitrate=self.bitrate,
                ffmpeg_path=self.ffmpeg_path,
            )
        return self._sweeper

    def _sweep(self):
        sweeper = self._get_sweeper()
        if sweeper is None:
            return
        try:
            sweeper.sweep()
        except Exception as ex:
            logger.error(f"Sweep for @{self.user} failed: {ex}", exc_info=True)

    def _warn_waiting_files(self):
        sweeper = self._get_sweeper()
        if sweeper is None:
            return
        try:
            count = sweeper.waiting_count()
        except Exception as ex:
            logger.debug(f"Could not count waiting files for @{self.user}: {ex}")
            return
        if count:
            logger.warning(
                f"@{self.user} stopped with {count} file(s) still in "
                f"{self._work_folder()}. They are handled when the user is added back"
            )
