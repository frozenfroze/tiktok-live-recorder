"""Start-up preparation of the CONFIG_DIR config folder."""

import json
import os
import shutil
from pathlib import Path

from resilience.paths import config_dir
from utils.logger_manager import logger

DEFAULT_FILES = ("cookies.json", "telegram.json")
SESSION_COOKIE_FILE = "tiktok_sessionid_ss.txt"


def _read_session_cookie(folder):
    """The cookie in tiktok_sessionid_ss.txt, or "" with a warning when there is none."""
    path = folder / SESSION_COOKIE_FILE
    value = path.read_text(encoding="utf-8-sig").strip() if path.exists() else ""
    if not value:
        logger.warning(
            f"{path} is missing or empty: keeping the sessionid_ss in cookies.json"
        )
    return value


def prepare_config_dir(defaults_dir, environ=os.environ):
    """Create the config folder, seed missing defaults, write the cookie values.

    sessionid_ss comes from tiktok_sessionid_ss.txt in the config folder and
    tt-target-idc from TIKTOK_DC; an empty value leaves its key unchanged.
    Does nothing when CONFIG_DIR is unset. A cookies.json in the config folder
    that is not valid JSON raises and is left untouched.
    """
    folder = config_dir(environ)
    if folder is None:
        return

    (folder / "recordings").mkdir(parents=True, exist_ok=True)

    for name in DEFAULT_FILES:
        target = folder / name
        if not target.exists():
            shutil.copyfile(Path(defaults_dir) / name, target)
            logger.info(f"Copied default {name} to {folder}")

    cookies_path = folder / "cookies.json"
    cookies = json.loads(cookies_path.read_text(encoding="utf-8"))

    values = {
        "sessionid_ss": _read_session_cookie(folder),
        "tt-target-idc": environ.get("TIKTOK_DC"),
    }
    updated = []
    for key, value in values.items():
        if value:
            cookies[key] = value
            updated.append(key)

    if not updated:
        return

    temporary = cookies_path.with_name(cookies_path.name + ".tmp")
    temporary.write_text(json.dumps(cookies, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, cookies_path)
    for key in updated:
        logger.info(f"Updated {key} in {cookies_path}")
