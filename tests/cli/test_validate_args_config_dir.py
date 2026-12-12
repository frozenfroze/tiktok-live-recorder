# Rule: plan section 4E, the argument check for automatic mode without -user.
# Checks that automatic mode may start with no -user, -url or -room_id when
# CONFIG_DIR is set (users.txt is then the source of users), and is still
# rejected otherwise.
# A pass means the Docker image starts with an empty TIKTOK_USER once a config
# folder is mounted, while every other missing-target case fails as before.
# Kept apart from test_validate_args.py so the upstream test file is not edited.
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from utils.args_handler import validate_and_parse_args  # noqa: E402
from utils.custom_exceptions import ArgsParseError  # noqa: E402
from utils.enums import Mode  # noqa: E402

MISSING = "Missing URL, username, or room ID"


def _argv(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["tiktok-live-recorder", *args])


class TestAutomaticWithoutUser:
    """Automatic mode with CONFIG_DIR set needs no -user."""

    def test_automatic_mode_without_user_is_accepted(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        _argv(monkeypatch, "-mode", "automatic")

        args, mode = validate_and_parse_args()

        assert mode == Mode.AUTOMATIC
        assert not args.user

    def test_automatic_mode_with_an_empty_user_is_accepted(self, monkeypatch, tmp_path):
        # entrypoint.sh always passes -user "$TIKTOK_USER", which may be empty.
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        _argv(monkeypatch, "-mode", "automatic", "-user", "")

        args, mode = validate_and_parse_args()

        assert mode == Mode.AUTOMATIC
        assert not args.user


class TestStillRejected:
    """Without CONFIG_DIR, or in manual mode, a missing target is still an error."""

    @pytest.mark.parametrize("value", [None, ""])
    def test_automatic_mode_without_user_is_rejected_when_config_dir_is_unset(
        self, monkeypatch, value
    ):
        if value is None:
            monkeypatch.delenv("CONFIG_DIR", raising=False)
        else:
            monkeypatch.setenv("CONFIG_DIR", value)
        _argv(monkeypatch, "-mode", "automatic")

        with pytest.raises(ArgsParseError, match=MISSING):
            validate_and_parse_args()

    def test_manual_mode_without_a_target_is_rejected_even_with_config_dir(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        _argv(monkeypatch, "-mode", "manual")

        with pytest.raises(ArgsParseError, match=MISSING):
            validate_and_parse_args()
