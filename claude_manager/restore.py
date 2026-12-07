"""Menu → "Close all sessions": close every local Claude session (e.g. before a reboot) and
bring back the ones you picked the next time cm starts.

The picks are saved to ~/.config/claude-manager/restore.json:

    {"closed_at": 1765000000.0,
     "sessions": [{"name": "claude-x", "cwd": "/path", "session_id": "<uuid or null>"}, ...]}

and the file is removed once cm has started them again.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import state, tmux

RESTORE_PATH = Path.home() / ".config" / "claude-manager" / "restore.json"


def save(picked: list[dict]) -> None:
    """Remember sessions to start again (an empty list clears any older pending restore)."""
    if not picked:
        clear()
        return
    RESTORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = RESTORE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"closed_at": time.time(), "sessions": picked}, indent=2) + "\n")
    os.replace(tmp, RESTORE_PATH)


def pending() -> list[dict]:
    try:
        data = json.loads(RESTORE_PATH.read_text())
    except (OSError, ValueError):
        return []
    return [s for s in data.get("sessions", []) if isinstance(s, dict) and s.get("name")]


def clear() -> None:
    RESTORE_PATH.unlink(missing_ok=True)


def command(entry: dict) -> list[str]:
    """What to type into the restored session: resume its conversation, or nothing (a plain
    shell in its folder) if no conversation was known."""
    return ["claude", "--resume", entry["session_id"]] if entry.get("session_id") else []


def close_all(names: list[str]) -> list[str]:
    """Kill these tmux sessions. Returns the ones that couldn't be closed."""
    return [n for n in names if not tmux.kill_session(n) and tmux.session_exists(n)]


def restore() -> tuple[list[str], list[str]]:
    """Start every pending session again. Returns (started names, problems), and clears the file."""
    started, problems = [], []
    for entry in pending():
        name, cwd = entry["name"], entry.get("cwd") or ""
        short = name.removeprefix(state.SESSION_PREFIX)
        if not name.startswith(state.SESSION_PREFIX):
            continue
        if tmux.session_exists(name):
            problems.append(f"{short} is already running")
        elif not os.path.isdir(cwd):
            problems.append(f"{short}: folder {cwd or '(unknown)'} is gone")
        elif tmux.new_session(name, cwd, command(entry)):
            started.append(short)
        else:
            problems.append(f"{short}: couldn't create the tmux session")
    clear()
    return started, problems
