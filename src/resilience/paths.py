"""CONFIG_DIR and every path derived from it.

Standard library only: utils.logger_manager imports this module to place the
log file, so it must not import the logger.
"""

import os
from pathlib import Path

LOG_FILE_NAME = "tiktok-recorder.log"


def config_dir(environ=None) -> Path | None:
    """The config folder from CONFIG_DIR, or None when it is unset or empty."""
    value = (os.environ if environ is None else environ).get("CONFIG_DIR")
    return Path(value) if value else None


def staging_dir() -> Path | None:
    """The work folder for raw files and conversions, or None."""
    folder = config_dir()
    return folder / "recordings" if folder else None


def users_file() -> Path | None:
    """The users.txt the supervisor follows, or None."""
    folder = config_dir()
    return folder / "users.txt" if folder else None


def config_file(name, default):
    """Path of `name` inside the config folder when set, else `default`."""
    folder = config_dir()
    return folder / name if folder else default


def log_file_path() -> str:
    """The rotating log file, inside the config folder when it is set."""
    folder = config_dir()
    if folder is None:
        return LOG_FILE_NAME
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder / LOG_FILE_NAME)
