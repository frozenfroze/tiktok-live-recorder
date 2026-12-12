# Rule: plan section 4E, the CONFIG_DIR config folder (approval items 18, 20).
# Checks where cookies.json, telegram.json and the log are read and written,
# with CONFIG_DIR unset and set.
# A pass means an unset CONFIG_DIR keeps today's paths, and a set one moves the
# config files and the log into the config folder without touching the bundled
# files beside the code.
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from utils.utils import read_cookies, read_telegram_config  # noqa: E402

from resilience import paths  # noqa: E402


class TestConfigDir:
    """CONFIG_DIR and the paths derived from it, unset, empty and set."""

    def test_unset_config_dir_gives_no_folder(self, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)

        assert paths.config_dir() is None
        assert paths.staging_dir() is None
        assert paths.users_file() is None

    def test_empty_config_dir_counts_as_unset(self, monkeypatch):
        monkeypatch.setenv("CONFIG_DIR", "")

        assert paths.config_dir() is None
        assert paths.staging_dir() is None
        assert paths.users_file() is None

    def test_set_config_dir_derives_every_folder_from_it(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))

        assert paths.config_dir() == tmp_path / "config"
        assert paths.staging_dir() == tmp_path / "config" / "recordings"
        assert paths.users_file() == tmp_path / "config" / "users.txt"

    def test_config_file_falls_back_to_the_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)

        assert Path(paths.config_file("cookies.json", "/app/cookies.json")) == Path(
            "/app/cookies.json"
        )

    def test_config_file_is_inside_the_config_folder_when_set(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))

        assert Path(paths.config_file("cookies.json", "/app/cookies.json")) == (
            tmp_path / "cookies.json"
        )


class TestConfigFileLocations:
    """cookies.json and telegram.json are read from the config folder when set."""

    def test_cookies_are_read_from_the_config_folder(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        (tmp_path / "cookies.json").write_text(json.dumps({"sessionid_ss": "abc"}))

        assert read_cookies() == {"sessionid_ss": "abc"}

    def test_telegram_config_is_read_from_the_config_folder(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        (tmp_path / "telegram.json").write_text(json.dumps({"chat_id": "42"}))

        assert read_telegram_config() == {"chat_id": "42"}

    def test_unset_config_dir_reads_the_bundled_files(self, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)

        assert read_cookies() == json.loads((SRC / "cookies.json").read_text())
        assert read_telegram_config() == json.loads((SRC / "telegram.json").read_text())


class TestLogFile:
    """The rotating log file lives in the config folder when CONFIG_DIR is set."""

    def test_unset_config_dir_keeps_the_log_in_the_working_folder(self, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)

        assert Path(paths.log_file_path()) == Path("tiktok-recorder.log")

    def test_set_config_dir_puts_the_log_in_it_and_creates_the_folder(
        self, monkeypatch, tmp_path
    ):
        config = tmp_path / "missing" / "config"
        monkeypatch.setenv("CONFIG_DIR", str(config))

        assert Path(paths.log_file_path()) == config / "tiktok-recorder.log"
        assert config.is_dir()

    def test_a_config_folder_that_cannot_be_created_stops_start_up(
        self, monkeypatch, tmp_path
    ):
        blocker = tmp_path / "config"
        blocker.write_text("a file where the config folder should be")
        monkeypatch.setenv("CONFIG_DIR", str(blocker))

        with pytest.raises(OSError):
            paths.log_file_path()

    def test_the_logger_does_not_fall_back_when_its_folder_cannot_be_created(
        self, tmp_path
    ):
        # The logger is created once per process, so it is imported fresh here.
        blocker = tmp_path / "config"
        blocker.write_text("a file where the config folder should be")
        work = tmp_path / "work"
        work.mkdir()
        env = dict(os.environ, CONFIG_DIR=str(blocker), PYTHONPATH=str(SRC))
        code = "from utils.logger_manager import logger"

        result = subprocess.run(
            [sys.executable, "-c", code], cwd=work, env=env, capture_output=True
        )

        assert result.returncode != 0
        assert not (work / "tiktok-recorder.log").exists()

    def test_logger_writes_into_the_config_folder(self, tmp_path):
        # The logger is created once per process, so it is imported fresh here.
        config = tmp_path / "config"
        work = tmp_path / "work"
        work.mkdir()
        env = dict(os.environ, CONFIG_DIR=str(config), PYTHONPATH=str(SRC))
        code = (
            "from utils.logger_manager import logger; "
            "logger.info('resilience log check')"
        )

        subprocess.run([sys.executable, "-c", code], cwd=work, env=env, check=True)

        log = config / "tiktok-recorder.log"
        assert "resilience log check" in log.read_text(encoding="utf-8")
        assert not (work / "tiktok-recorder.log").exists()
