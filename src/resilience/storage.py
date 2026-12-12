"""File-level primitives: recording names, the safe move, failed/, attempt counts."""

import errno
import logging
import os
import re
import shutil
from pathlib import Path
from typing import NamedTuple

# The same logger as utils.logger_manager, without importing it.
logger = logging.getLogger("logger")

_NAME = re.compile(
    r"^TK_(?P<user>.+)_(?P<timestamp>\d{4}\.\d{2}\.\d{2}_\d{2}-\d{2}-\d{2})"
    r"(?P<suffix>_flv\.mp4|_hls\.ts|\.mp4)$"
)


class RecordingName(NamedTuple):
    user: str
    timestamp: str
    kind: str  # "raw" or "mp4"


def parse_recording_name(name) -> RecordingName | None:
    """User, timestamp and kind of a TK_<user>_<timestamp><suffix> name, else None."""
    match = _NAME.match(name)
    if not match:
        return None
    kind = "mp4" if match["suffix"] == ".mp4" else "raw"
    return RecordingName(match["user"], match["timestamp"], kind)


def mp4_name_for(raw_name) -> str:
    """The name upstream's converter gives the .mp4 of a raw recording."""
    for suffix in ("_flv.mp4", "_hls.ts"):
        if raw_name.endswith(suffix):
            return raw_name.removesuffix(suffix) + ".mp4"
    return str(Path(raw_name).with_suffix(".mp4"))


def _remove_quietly(path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as ex:
        logger.debug(f"Could not remove {path}: {ex}")


def _same_file(a, b) -> bool:
    return Path(a).resolve() == Path(b).resolve()


# Errors from a folder that cannot be synced at all (Windows, some network mounts).
_FOLDER_SYNC_UNSUPPORTED = {
    errno.EINVAL,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.EBADF,
    errno.EACCES,
    errno.EPERM,
    errno.EISDIR,
}


def _sync_file(path) -> None:
    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_folder(path) -> None:
    """Make a rename in path durable; skipped where folders cannot be synced."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as ex:
        if ex.errno in _FOLDER_SYNC_UNSUPPORTED:
            return
        raise
    try:
        os.fsync(fd)
    except OSError as ex:
        if ex.errno not in _FOLDER_SYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def try_safe_move(src, dest, copy=shutil.copy2) -> OSError | None:
    """Copy to <dest>.partial, check the size, sync, rename, sync the folder,
    delete the source.

    Returns None when dest holds the file for good, else the error that
    stopped it. The source is kept on any failure.
    """
    src, dest = Path(src), Path(dest)
    if _same_file(src, dest):
        return None

    partial = Path(str(dest) + ".partial")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _remove_quietly(partial)
        expected = os.stat(src).st_size
        copy(str(src), str(partial))
        copied = os.stat(partial).st_size
        if copied != expected:
            raise OSError(
                errno.EIO, f"copied {copied} of {expected} bytes", str(partial)
            )
        _sync_file(partial)
        os.replace(partial, dest)
    except Exception as ex:
        _remove_quietly(partial)
        return ex if isinstance(ex, OSError) else OSError(str(ex))

    try:
        _sync_folder(dest.parent)
    except OSError as ex:
        return ex

    try:
        os.unlink(src)
    except FileNotFoundError:
        pass
    except OSError as ex:
        logger.warning(
            f"Could not delete {src} after copying it to {dest}: {ex}. "
            "Will retry on the next check"
        )
    return None


def safe_move(src, dest, copy=shutil.copy2) -> bool:
    """True when dest holds the file; section 4C of the plan."""
    return try_safe_move(src, dest, copy) is None


def try_move_to_failed(src, failed_dir, copy=shutil.copy2) -> OSError | None:
    """Rename into failed_dir on the same disk, else the safe move.

    Returns None on success, else the error. The source is kept on failure.
    """
    src, failed_dir = Path(src), Path(failed_dir)
    dest = failed_dir / src.name
    try:
        failed_dir.mkdir(parents=True, exist_ok=True)
        same_disk = os.stat(src.parent).st_dev == os.stat(failed_dir).st_dev
    except OSError as ex:
        return ex

    if same_disk:
        try:
            os.replace(src, dest)
            return None
        except OSError as ex:
            if ex.errno != errno.EXDEV:
                return ex
    return try_safe_move(src, dest, copy)


def move_to_failed(src, failed_dir, copy=shutil.copy2) -> bool:
    """True when the file is now in failed_dir."""
    return try_move_to_failed(src, failed_dir, copy) is None


class AttemptStore:
    """Conversion attempt counts, as <directory>/<raw name>.attempts or in memory."""

    def __init__(self, directory):
        self.directory = Path(directory) if directory is not None else None
        self._memory = {}

    def _path(self, name) -> Path:
        return self.directory / f"{name}.attempts"

    def get(self, name) -> int:
        if self.directory is None:
            return self._memory.get(name, 0)
        try:
            return int(self._path(name).read_text().strip() or 0)
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as ex:
            logger.debug(f"Unreadable attempt count for {name}: {ex}")
            return 0

    def increment(self, name) -> int:
        count = self.get(name) + 1
        if self.directory is None:
            self._memory[name] = count
        else:
            self._path(name).write_text(str(count))
        return count

    def names(self) -> list[str]:
        """The raw file names that have a count."""
        if self.directory is None:
            return list(self._memory)
        return [
            entry.removesuffix(".attempts")
            for entry in os.listdir(self.directory)
            if entry.endswith(".attempts")
        ]

    def clear(self, name) -> None:
        if self.directory is None:
            self._memory.pop(name, None)
        else:
            _remove_quietly(self._path(name))
