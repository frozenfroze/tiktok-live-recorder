"""UserSupervisor: one process per user in users.txt, reread every minute (plan 4D)."""

import multiprocessing
import time

from resilience import paths
from resilience.users_file import ensure_users_file, read_users
from resilience.waf_backoff import backoff_from_environment, format_time
from utils.enums import Mode
from utils.logger_manager import logger

TICK_SECONDS = 60

RUNNING = "running"
DRAINING = "draining"
EXITED = "exited"


def users_file_mode(args, mode) -> bool:
    """True in automatic mode with CONFIG_DIR set and neither -url nor -room_id."""
    return (
        mode == Mode.AUTOMATIC
        and paths.config_dir() is not None
        and not getattr(args, "url", None)
        and not getattr(args, "room_id", None)
    )


def _seed_list(seed) -> list[str]:
    """-user as upstream hands it over: a list, one name as a string, or nothing."""
    if not seed:
        return []
    if isinstance(seed, str):
        return [seed]
    return [name for name in seed if name]


class _UserEntry:
    def __init__(self, worker):
        self.worker = worker
        self.state = RUNNING
        self.exited_at = None


class UserSupervisor:
    def __init__(
        self,
        users_path,
        spawn,
        restart_delay_seconds,
        *,
        now=time.time,
        read=read_users,
        waf_backoff=None,
    ):
        self.users_path = users_path
        self._spawn = spawn
        self.restart_delay_seconds = restart_delay_seconds
        self._now = now
        self._read = read
        self._gate = waf_backoff
        self._entries = {}
        self._listed = []
        self._unreadable = False

    # Public API

    def prepare(self, seed_users) -> None:
        """Create users.txt on first start, report a WAF pause, clear a stale claim."""
        seed = _seed_list(seed_users)
        if not ensure_users_file(self.users_path, seed) and seed:
            logger.info(f"{self.users_path} exists. Ignoring -user / TIKTOK_USER")
        self._warn_if_empty()

        if self._gate is not None:
            next_probe = self._gate.status()
            if next_probe is not None:
                logger.info(
                    "TikTok checks are paused by a WAF block. "
                    f"Next probe at {format_time(next_probe)}"
                )
            self._gate.clear_claim()

    def tick(self) -> None:
        """Apply users.txt: start, drain, forget and restart user processes."""
        listed = self._read_listed()
        for user in list(self._entries):
            self._update(user, user in listed)
        for user in listed:
            if user not in self._entries:
                self._start(user, added=True)

    def run(self, sleep, tick_seconds=TICK_SECONDS) -> None:
        """Tick every tick_seconds until Ctrl+C, then wait for every process."""
        try:
            while True:
                try:
                    self.tick()
                except Exception as ex:
                    logger.error(
                        f"Applying {self.users_path} failed: {ex}. "
                        "Retrying in a minute",
                        exc_info=True,
                    )
                sleep(tick_seconds)
        except KeyboardInterrupt:
            self._wait_for_all()

    # Ticks

    def _read_listed(self) -> list[str]:
        try:
            listed = list(self._read(self.users_path))
        except (OSError, ValueError) as ex:
            if not self._unreadable:
                self._unreadable = True
                logger.warning(
                    f"Cannot read {self.users_path}: {ex}. Keeping the current users"
                )
            return self._listed
        if self._unreadable:
            self._unreadable = False
            logger.info(f"{self.users_path} is readable again")
        self._listed = listed
        return listed

    def _update(self, user, listed) -> None:
        entry = self._entries[user]
        alive = entry.worker.is_alive()

        if entry.state == RUNNING and alive:
            if not listed:
                entry.worker.request_stop()
                entry.state = DRAINING
                logger.info(
                    f"@{user} removed from users.txt. "
                    "Stopping after any recording in progress"
                )
            return

        if entry.state == DRAINING:
            if alive:
                return
            del self._entries[user]
            logger.info(f"@{user} stopped")
            if listed:
                self._start(user, added=True)
            return

        if entry.state == RUNNING:
            if not listed:
                del self._entries[user]
                return
            entry.state = EXITED
            entry.exited_at = self._now()
            logger.warning(
                f"@{user} process exited (code {entry.worker.exitcode}). "
                f"Restarting in {self.restart_delay_seconds / 60:g} minutes"
            )
            return

        # EXITED: waiting out the restart delay.
        if not listed:
            del self._entries[user]
        elif self._now() - entry.exited_at >= self.restart_delay_seconds:
            del self._entries[user]
            self._start(user, added=False)

    def _start(self, user, added) -> None:
        if added:
            logger.info(f"@{user} added. Starting")
        try:
            worker = self._spawn(user)
        except Exception as ex:
            # Not tracked, so the next tick starts it again.
            logger.error(f"Could not start @{user}: {ex}. Retrying in a minute")
            return
        self._entries[user] = _UserEntry(worker)

    def _warn_if_empty(self) -> None:
        try:
            users = list(self._read(self.users_path))
        except (OSError, ValueError):
            return
        if not users:
            logger.warning(f"{self.users_path} has no users. Add one username per line")

    def _wait_for_all(self) -> None:
        workers = [entry.worker for entry in self._entries.values()]
        print("\n[!] Ctrl-C detected.")
        try:
            for worker in workers:
                worker.join()
        except KeyboardInterrupt:
            print("\n[!] Forcefully terminating all processes.")
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()


class _ProcessWorker:
    """A user process and the stop flag the supervisor sets to drain it."""

    def __init__(self, process, stop_flag):
        self.process = process
        self.stop_flag = stop_flag

    @property
    def exitcode(self):
        return self.process.exitcode

    def is_alive(self) -> bool:
        return self.process.is_alive()

    def request_stop(self) -> None:
        self.stop_flag.set()

    def terminate(self) -> None:
        self.process.terminate()

    def join(self, timeout=None) -> None:
        self.process.join(timeout)


def run_supervisor(
    args,
    mode,
    cookies,
    build_config,
    record_user,
    *,
    process_factory=multiprocessing.Process,
    sleep=time.sleep,
):
    """Build the real process spawner and run the supervisor until Ctrl+C."""

    def spawn(user):
        config = build_config(args, mode, cookies, user=user)
        stop_flag = multiprocessing.Event()
        process = process_factory(target=record_user, args=(config, stop_flag))
        process.start()
        return _ProcessWorker(process, stop_flag)

    supervisor = UserSupervisor(
        paths.users_file(),
        spawn,
        args.automatic_interval * 60,
        waf_backoff=backoff_from_environment(),
    )
    supervisor.prepare(args.user)
    supervisor.run(sleep)
