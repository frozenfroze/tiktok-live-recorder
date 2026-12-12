# Rule: plan section 4D, the users.txt format and first-start creation
# (approval items 15 and 16).
# Checks how users.txt is parsed and how it is created when missing.
# A pass means the names a person types into users.txt are the users that get
# recorded, exactly as typed, and an existing file is never rewritten.
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from resilience.users_file import (  # noqa: E402
    ensure_users_file,
    parse_users,
    read_users,
)


class TestParseUsers:
    """One name per line; @, blanks, comments and duplicates handled."""

    def test_one_name_per_line(self):
        assert sorted(parse_users("alice\nbob\n")) == ["alice", "bob"]

    def test_surrounding_spaces_and_one_leading_at_are_removed(self):
        assert sorted(parse_users("  @alice  \n\tbob\n@@carol\n")) == [
            "@carol",
            "alice",
            "bob",
        ]

    def test_blank_lines_and_comment_lines_are_ignored(self):
        text = "# users to record\n\nalice\n   \n#bob\n"

        assert sorted(parse_users(text)) == ["alice"]

    def test_hash_only_starts_a_comment_at_the_start_of_a_line(self):
        assert sorted(parse_users("ali#ce\n")) == ["ali#ce"]

    def test_a_name_listed_twice_counts_once(self):
        assert sorted(parse_users("alice\n@alice\n alice \n")) == ["alice"]

    def test_names_are_used_exactly_as_typed(self):
        assert sorted(parse_users("Alice\nalice\n")) == ["Alice", "alice"]

    def test_empty_text_has_no_users(self):
        assert list(parse_users("")) == []
        assert list(parse_users("# only a comment\n\n")) == []


class TestReadUsers:
    """Reading the file gives the parsed names; a missing file is an error."""

    def test_reads_and_parses_the_file(self, tmp_path):
        path = tmp_path / "users.txt"
        path.write_text("# header\nalice\n@bob\n")

        assert sorted(read_users(path)) == ["alice", "bob"]

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(OSError):
            read_users(tmp_path / "users.txt")


class TestEnsureUsersFile:
    """First-start creation from the seed list; an existing file is untouched."""

    def test_missing_file_is_created_from_the_seed_with_a_header(self, tmp_path):
        path = tmp_path / "users.txt"

        ensure_users_file(path, ["alice", "bob"])

        text = path.read_text()
        assert text.splitlines()[0].startswith("#")
        assert sorted(parse_users(text)) == ["alice", "bob"]
        assert "alice" in text.splitlines()
        assert "bob" in text.splitlines()

    def test_missing_file_with_no_seed_is_created_with_the_header_only(self, tmp_path):
        path = tmp_path / "users.txt"

        ensure_users_file(path, [])

        text = path.read_text()
        assert text.strip().startswith("#")
        assert list(parse_users(text)) == []

    def test_existing_file_is_untouched(self, tmp_path):
        path = tmp_path / "users.txt"
        path.write_text("carol\n")

        ensure_users_file(path, ["alice", "bob"])

        assert path.read_text() == "carol\n"

    def test_existing_empty_file_is_untouched(self, tmp_path):
        path = tmp_path / "users.txt"
        path.write_text("")

        ensure_users_file(path, ["alice"])

        assert path.read_text() == ""
