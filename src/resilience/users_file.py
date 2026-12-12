"""The users.txt format and its first-start creation."""

from pathlib import Path

HEADER = (
    "# TikTok users to record, one username per line.\n"
    "# A leading @ is optional. Lines starting with # are ignored.\n"
    "# Changes are picked up within a minute, no restart needed.\n"
)


def parse_users(text) -> list[str]:
    """Names in file order, each once, exactly as typed."""
    users = []
    for line in text.splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        name = name.removeprefix("@").strip()
        if name and name not in users:
            users.append(name)
    return users


def read_users(path) -> list[str]:
    """Parsed names of the users file; raises OSError when it cannot be read."""
    return parse_users(Path(path).read_text(encoding="utf-8"))


def ensure_users_file(path, seed_users) -> bool:
    """Create the users file from seed_users when missing. True when created."""
    path = Path(path)
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(f"{name}\n" for name in seed_users)
    path.write_text(HEADER + lines, encoding="utf-8")
    return True
