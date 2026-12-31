# Rule: plan section 4E, preparing the config folder at start (approval item 18).
# Checks first-start seeding of cookies.json and telegram.json, and the write of
# tiktok_sessionid_ss.txt and TIKTOK_DC into the config folder's cookies.json.
# A pass means a fresh config folder gets working defaults, hand-made files are
# never overwritten, the cookie lands in the config folder (never in a log
# line), and a broken cookies.json or a config folder that cannot be created
# or written stops start-up instead of falling back.
import errno
import json
import logging
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resilience.config_setup import prepare_config_dir  # noqa: E402

DEFAULT_COOKIES = {"sessionid_ss": "", "tt-target-idc": "useast2a"}
DEFAULT_TELEGRAM = {"api_id": "", "api_hash": "", "chat_id": "me"}


@pytest.fixture
def defaults_dir(tmp_path):
    folder = tmp_path / "bundled"
    folder.mkdir()
    (folder / "cookies.json").write_text(json.dumps(DEFAULT_COOKIES))
    (folder / "telegram.json").write_text(json.dumps(DEFAULT_TELEGRAM))
    return folder


@pytest.fixture
def config(monkeypatch, tmp_path):
    folder = tmp_path / "config"
    monkeypatch.setenv("CONFIG_DIR", str(folder))
    monkeypatch.delenv("TIKTOK_COOKIE", raising=False)
    monkeypatch.delenv("TIKTOK_DC", raising=False)
    return folder


def _environ(config, **values):
    return {"CONFIG_DIR": str(config), **values}


def _write_session(config, text):
    config.mkdir(exist_ok=True)
    (config / "tiktok_sessionid_ss.txt").write_text(text, encoding="utf-8")


def _read(path):
    return json.loads(path.read_text())


class TestSeeding:
    """First-start creation of the folder and per-file copy of the defaults."""

    def test_missing_folder_is_created_with_its_recordings_folder(
        self, config, defaults_dir
    ):
        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert config.is_dir()
        assert (config / "recordings").is_dir()

    def test_a_folder_that_cannot_be_created_stops_start_up(self, config, defaults_dir):
        config.write_text("a file where the config folder should be")

        with pytest.raises(OSError):
            prepare_config_dir(defaults_dir, environ=_environ(config))

        assert config.read_text() == "a file where the config folder should be"

    def test_a_default_that_cannot_be_copied_stops_start_up(
        self, config, defaults_dir, monkeypatch
    ):
        def full_disk(src, dst, *args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))

        monkeypatch.setattr(shutil, "copyfile", full_disk)

        with pytest.raises(OSError) as raised:
            prepare_config_dir(defaults_dir, environ=_environ(config))

        assert raised.value.errno == errno.ENOSPC

    def test_missing_files_are_copied_from_the_bundled_defaults(
        self, config, defaults_dir
    ):
        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert _read(config / "cookies.json") == DEFAULT_COOKIES
        assert _read(config / "telegram.json") == DEFAULT_TELEGRAM

    def test_each_file_is_seeded_on_its_own(self, config, defaults_dir):
        config.mkdir()
        (config / "telegram.json").write_text(json.dumps({"chat_id": "mine"}))

        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert _read(config / "cookies.json") == DEFAULT_COOKIES
        assert _read(config / "telegram.json") == {"chat_id": "mine"}

    def test_existing_files_are_not_overwritten(self, config, defaults_dir):
        config.mkdir()
        (config / "cookies.json").write_text(json.dumps({"sessionid_ss": "kept"}))
        (config / "telegram.json").write_text(json.dumps({"chat_id": "kept"}))

        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert _read(config / "cookies.json") == {"sessionid_ss": "kept"}
        assert _read(config / "telegram.json") == {"chat_id": "kept"}

    def test_unset_config_dir_changes_nothing(
        self, monkeypatch, tmp_path, defaults_dir
    ):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        monkeypatch.chdir(tmp_path)
        before = sorted(p.name for p in tmp_path.iterdir())

        prepare_config_dir(defaults_dir, environ={"TIKTOK_COOKIE": "secret"})

        assert sorted(p.name for p in tmp_path.iterdir()) == before
        assert _read(defaults_dir / "cookies.json") == DEFAULT_COOKIES


class TestCookieSources:
    """The session cookie file and TIKTOK_DC are written into cookies.json."""

    def test_cookie_and_data_center_are_written_keeping_other_keys(
        self, config, defaults_dir
    ):
        _write_session(config, "new-cookie")
        (config / "cookies.json").write_text(
            json.dumps({"sessionid_ss": "old", "tt-target-idc": "old", "other": "x"})
        )

        prepare_config_dir(defaults_dir, environ=_environ(config, TIKTOK_DC="alisg"))

        assert _read(config / "cookies.json") == {
            "sessionid_ss": "new-cookie",
            "tt-target-idc": "alisg",
            "other": "x",
        }

    def test_cookie_is_written_into_a_freshly_seeded_file(self, config, defaults_dir):
        _write_session(config, "new-cookie")

        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert _read(config / "cookies.json") == {
            "sessionid_ss": "new-cookie",
            "tt-target-idc": "useast2a",
        }

    def test_bundled_cookies_file_is_not_modified(self, config, defaults_dir):
        _write_session(config, "new-cookie")

        prepare_config_dir(defaults_dir, environ=_environ(config, TIKTOK_DC="alisg"))

        assert _read(defaults_dir / "cookies.json") == DEFAULT_COOKIES

    def test_empty_values_leave_their_keys_unchanged(self, config, defaults_dir):
        _write_session(config, " \n")
        (config / "cookies.json").write_text(
            json.dumps({"sessionid_ss": "hand", "tt-target-idc": "hand-dc"})
        )

        prepare_config_dir(defaults_dir, environ=_environ(config, TIKTOK_DC=""))

        assert _read(config / "cookies.json") == {
            "sessionid_ss": "hand",
            "tt-target-idc": "hand-dc",
        }

    def test_cookie_value_never_appears_in_the_log(self, config, defaults_dir, caplog):
        caplog.set_level(logging.DEBUG)

        _write_session(config, "very-secret-cookie-value")

        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert "Updated sessionid_ss" in caplog.text
        assert "very-secret-cookie-value" not in caplog.text

    def test_a_cookie_that_cannot_be_written_stops_start_up(
        self, config, defaults_dir, monkeypatch
    ):
        prepare_config_dir(defaults_dir, environ=_environ(config))

        _write_session(config, "new-cookie")

        def full_disk(self, *args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device", str(self))

        monkeypatch.setattr(Path, "write_text", full_disk)

        with pytest.raises(OSError) as raised:
            prepare_config_dir(defaults_dir, environ=_environ(config))

        assert raised.value.errno == errno.ENOSPC
        assert json.loads((config / "cookies.json").read_bytes()) == DEFAULT_COOKIES

    def test_invalid_cookies_file_stops_start_up_and_is_left_untouched(
        self, config, defaults_dir
    ):
        _write_session(config, "new-cookie")
        broken = '{"sessionid_ss": "x",'
        (config / "cookies.json").write_text(broken)

        with pytest.raises(ValueError):
            prepare_config_dir(defaults_dir, environ=_environ(config))

        assert (config / "cookies.json").read_text() == broken

    @pytest.mark.parametrize(
        "text", ["new-cookie\n", "  new-cookie\r\n", "\ufeffnew-cookie"]
    )
    def test_surrounding_whitespace_and_bom_are_removed(
        self, config, defaults_dir, text
    ):
        _write_session(config, text)

        prepare_config_dir(defaults_dir, environ=_environ(config))

        assert _read(config / "cookies.json")["sessionid_ss"] == "new-cookie"

    def test_file_wins_and_the_env_cookie_is_ignored(self, config, defaults_dir):
        _write_session(config, "from-file")

        prepare_config_dir(
            defaults_dir, environ=_environ(config, TIKTOK_COOKIE="from-env")
        )

        assert _read(config / "cookies.json")["sessionid_ss"] == "from-file"

    def test_missing_file_keeps_the_cookie_and_warns(
        self, config, defaults_dir, caplog
    ):
        config.mkdir()
        (config / "cookies.json").write_text(json.dumps({"sessionid_ss": "kept"}))

        prepare_config_dir(
            defaults_dir, environ=_environ(config, TIKTOK_COOKIE="from-env")
        )

        assert _read(config / "cookies.json") == {"sessionid_ss": "kept"}
        assert "tiktok_sessionid_ss.txt" in caplog.text
        assert "from-env" not in caplog.text
