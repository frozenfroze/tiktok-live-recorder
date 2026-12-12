"""Start-up preparation of the CONFIG_DIR config folder."""

import json
import os
import shutil
from pathlib import Path

from resilience.paths import config_dir
from utils.logger_manager import logger

DEFAULT_FILES = ("cookies.json", "telegram.json")
COOKIE_ENV_KEYS = (("TIKTOK_COOKIE", "sessionid_ss"), ("TIKTOK_DC", "tt-target-idc"))


def prepare_config_dir(defaults_dir, environ=os.environ):
    """Create the config folder, seed missing defaults, write the cookie env values.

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

    updated = []
    for env_name, key in COOKIE_ENV_KEYS:
        value = environ.get(env_name)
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
