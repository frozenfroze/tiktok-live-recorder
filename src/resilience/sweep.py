"""The per-user sweep run at the start of every check (plan section 4B)."""

import os
import shutil
import time
from pathlib import Path

from resilience.storage import (
    AttemptStore,
    mp4_name_for,
    parse_recording_name,
    try_move_to_failed,
    try_safe_move,
)
from utils.logger_manager import logger

IDLE_SECONDS = 3600
MAX_ATTEMPTS = 3
FAILED_FOLDER = "failed"


def _free_bytes(folder) -> int:
    return shutil.disk_usage(folder).free


class Sweeper:
    """Repairs one user's leftover files in the work folder and the output folder."""

    def __init__(
        self,
        user,
        output_dir,
        staging_dir=None,
        *,
        convert=None,
        bitrate=None,
        ffmpeg_path=None,
        now=time.time,
        free_bytes=_free_bytes,
        copy=shutil.copy2,
        attempts=None,
    ):
        self.user = user
        self.output_dir = Path(output_dir)
        self.staging_dir = Path(staging_dir) if staging_dir is not None else None
        self._convert = convert
        self.bitrate = bitrate
        self.ffmpeg_path = ffmpeg_path
        self._now = now
        self._free_bytes = free_bytes
        self._copy = copy
        self.attempts = attempts if attempts is not None else AttemptStore(staging_dir)

    # Public API

    def sweep(self) -> None:
        """Delete broken outputs, convert idle raw files, move finished files,
        forget the attempt counts of raw files that are gone."""
        try:
            folders = self._listable_folders()
            for folder in folders:
                self._for_each_own_file(folder, self._delete_if_broken)
            for folder in folders:
                self._for_each_own_file(folder, self._handle_raw)
            if self._work_folder_moves() and self.staging_dir in folders:
                self._for_each_own_file(self.staging_dir, self._deliver_if_finished)
            self._forget_counts_of_missing_files()
        except Exception as ex:
            logger.error(f"Sweep for @{self.user} failed: {ex}", exc_info=True)

    def waiting_count(self) -> int:
        """Number of this user's recordings still in the work folder."""
        if self.staging_dir is None:
            return 0
        try:
            return len(self._own_files(self.staging_dir))
        except OSError:
            return 0

    # Folders and files

    def _folders(self) -> list[Path]:
        folders = []
        for folder in (self.staging_dir, self.output_dir):
            if folder is not None and not any(
                _same_folder(folder, seen) for seen in folders
            ):
                folders.append(folder)
        return folders

    def _listable_folders(self) -> list[Path]:
        listable = []
        for folder in self._folders():
            try:
                os.listdir(folder)
            except OSError as ex:
                logger.warning(f"Cannot list {folder}: {ex}. Skipping it this check")
                continue
            listable.append(folder)
        return listable

    def _work_folder_moves(self) -> bool:
        return self.staging_dir is not None and not _same_folder(
            self.staging_dir, self.output_dir
        )

    def _own_files(self, folder) -> list[tuple[Path, object]]:
        own = []
        for name in sorted(os.listdir(folder)):
            parsed = parse_recording_name(name)
            if parsed is None or parsed.user != self.user:
                continue
            path = Path(folder) / name
            if path.is_file():
                own.append((path, parsed))
        return own

    def _for_each_own_file(self, folder, handle) -> None:
        try:
            files = self._own_files(folder)
        except OSError as ex:
            logger.warning(f"Cannot list {folder}: {ex}. Skipping it this check")
            return
        for path, parsed in files:
            try:
                handle(path, parsed)
            except Exception as ex:
                logger.error(f"Could not handle {path.name}: {ex}", exc_info=True)

    def _has_raw_sibling(self, path, parsed) -> bool:
        for suffix in ("_flv.mp4", "_hls.ts"):
            name = f"TK_{parsed.user}_{parsed.timestamp}{suffix}"
            if (path.parent / name).exists():
                return True
        return False

    # Step 1: broken outputs

    def _delete_if_broken(self, path, parsed) -> None:
        if parsed.kind != "mp4" or not path.exists():
            return
        if self._has_raw_sibling(path, parsed):
            os.unlink(path)
            logger.warning(
                f"Deleted incomplete {path.name}: its raw recording is still present"
            )

    # Step 2: raw files

    def _handle_raw(self, raw, parsed) -> None:
        if parsed.kind != "raw" or not raw.exists():
            return
        name = raw.name
        if self.attempts.get(name) >= MAX_ATTEMPTS:
            self._quarantine(raw)
            return
        stat = raw.stat()
        if self._now() - stat.st_mtime < IDLE_SECONDS:
            return
        folder = raw.parent
        if self._free_bytes(folder) < stat.st_size:
            self._warn_no_space(folder, name)
            return
        self._convert_raw(raw, stat.st_size)

    def _convert_raw(self, raw, size) -> None:
        name = raw.name
        convert = self._convert or _default_converter()
        try:
            convert(str(raw), self.bitrate, self.ffmpeg_path)
        except Exception as ex:
            logger.debug(f"Converter raised for {name}: {ex}", exc_info=True)

        if not raw.exists():
            self.attempts.clear(name)
            return

        broken = raw.parent / mp4_name_for(name)
        if broken.exists():
            os.unlink(broken)
        if self._free_bytes(raw.parent) < size:
            self._warn_no_space(raw.parent, name)
            return
        count = self.attempts.increment(name)
        if count >= MAX_ATTEMPTS:
            self._quarantine(raw)
            return
        logger.warning(
            f"Conversion of {name} failed (attempt {count} of {MAX_ATTEMPTS}). "
            "Raw file kept"
        )

    def _quarantine(self, raw) -> None:
        name = raw.name
        failed = self.output_dir / FAILED_FOLDER
        error = try_move_to_failed(raw, failed, copy=self._copy)
        if error is not None:
            logger.warning(
                f"Could not move {name} to {failed}: {error}. "
                "Will retry on the next check"
            )
            return
        self.attempts.clear(name)
        logger.error(
            f"{name} could not be converted after {MAX_ATTEMPTS} attempts. "
            f"Moved to {failed}. It will not be retried"
        )

    def _warn_no_space(self, folder, name) -> None:
        logger.warning(
            f"Not enough free space in {folder} to convert {name}. Waiting for space"
        )

    # Step 3: finished files in the work folder

    def _deliver_if_finished(self, path, parsed) -> None:
        if parsed.kind != "mp4" or not path.exists():
            return
        if self._has_raw_sibling(path, parsed):
            return
        error = try_safe_move(path, self.output_dir / path.name, copy=self._copy)
        if error is not None:
            logger.warning(
                f"Could not move {path.name} to {self.output_dir}: {error}. "
                f"It stays in {self.staging_dir}. Will retry on the next check"
            )
            return
        logger.info(f"Moved {path.name} to {self.output_dir}")

    # Step 4: attempt counts of raw files that are gone

    def _forget_counts_of_missing_files(self) -> None:
        try:
            present = set()
            for folder in self._folders():
                present.update(os.listdir(folder))
            counted = self.attempts.names()
        except OSError:
            return
        for name in counted:
            parsed = parse_recording_name(name)
            if parsed is None or parsed.user != self.user or parsed.kind != "raw":
                continue
            if name not in present:
                self.attempts.clear(name)


def _same_folder(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def _default_converter():
    # Read at call time, so the converter upstream ships today is the one used.
    from utils.video_management import VideoManagement

    return VideoManagement.convert_to_mp4
