"""Long-lived per-Claude-session history: ~/.claude/manager/history.json.

Unlike the per-tmux-session state files (deleted when the tmux session closes), this survives so
the "Recent" list can show when you last prompted / attached to sessions that aren't running.

    {session_id: {"tmux": "claude-x", "cwd": "...", "last_prompt_at": t, "last_attached_at": t}}
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile

from . import state

MAX_ENTRIES = 500


def _path():
    return state.STATE_DIR.parent / "history.json"


def load() -> dict[str, dict]:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def rename_tmux(session: str, new: str) -> None:
    """Point entries recorded under a tmux session's old name at its new one (Recent shows it)."""
    for session_id, entry in load().items():
        if entry.get("tmux") == session:
            record(session_id, tmux=new)


def record(session_id: str | None, **fields) -> None:
    """Merge fields into a session's entry (None values are ignored)."""
    if not session_id:
        return
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(".history.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load()
        entry = data.setdefault(session_id, {})
        entry.update({k: v for k, v in fields.items() if v is not None})
        if len(data) > MAX_ENTRIES:  # drop the least recently touched
            def touched(e: dict) -> float:
                return max(e.get("last_prompt_at") or 0, e.get("last_attached_at") or 0)
            data = dict(sorted(data.items(), key=lambda kv: touched(kv[1]), reverse=True)[:MAX_ENTRIES])
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
