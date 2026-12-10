"""Per-session state files shared between the Claude Code hook and the TUI.

One JSON file per tmux session: ~/.claude/manager/state/<tmux-session>.json
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

SESSION_PREFIX = "claude-"
STATE_DIR = Path(
    os.environ.get("CLAUDE_MANAGER_STATE_DIR", Path.home() / ".claude" / "manager" / "state")
)

# Raw statuses written by the hook.
WORKING = "working"
WAITING = "waiting"  # blocked on a permission prompt / question
DONE = "done"
ENDED = "ended"  # Claude process exited (tmux session may still be alive)

PRUNE_GRACE_S = 10


def _path(session: str) -> Path:
    return STATE_DIR / f"{session}.json"


def load(session: str) -> dict:
    try:
        return json.loads(_path(session).read_text())
    except (OSError, ValueError):
        return {}


def _write(session: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _path(session))


@contextmanager
def edit(session: str):
    """Locked read-modify-write of a session's state. Yields a mutable dict."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / f".{session}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load(session)
        yield data
        data["updated_at"] = time.time()
        _write(session, data)


def mark_checked(session: str) -> None:
    """User has looked at the session: done+unchecked -> done+checked."""
    if not session.startswith(SESSION_PREFIX) or not _path(session).exists():
        return
    with edit(session) as s:
        if s.get("status") == DONE:
            s["checked"] = True
        s["last_attached_at"] = time.time()
        sid, cwd = s.get("session_id"), s.get("cwd")
    from . import history  # (history imports state)

    history.record(sid, tmux=session, cwd=cwd, last_attached_at=time.time())


def touch(session: str) -> None:
    """Mark a session's state fresh so prune() leaves it alone for a few seconds."""
    try:
        os.utime(_path(session))
    except OSError:
        pass


def rename(session: str, new: str) -> None:
    """Move a session's state to its new tmux name (after the tmux session was renamed). A hook
    that fired in between may have started a file under the new name; its fields win."""
    with open(STATE_DIR / f".{session}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load(session)
        with edit(new) as s:
            for k, v in old.items():
                s.setdefault(k, v)
        _path(session).unlink(missing_ok=True)
    (STATE_DIR / f".{session}.lock").unlink(missing_ok=True)


def mark_unseen(session: str) -> bool:
    """Flag a finished session to come back to: done+checked -> done+unchecked.

    Returns False if the session isn't in a done state (nothing to mark).
    """
    if not _path(session).exists():
        return False
    with edit(session) as s:
        if s.get("status") != DONE:
            return False
        s["checked"] = False
    return True


def display_status(info: dict) -> str:
    """Collapse raw state into what the TUI colors by."""
    status = info.get("status")
    if status == DONE and info.get("bg_shells"):
        return "background"  # turn ended but background shells are still running
    if status == DONE:
        return "checked" if info.get("checked") else "unchecked"
    if status in (WORKING, WAITING, ENDED):
        return status
    return "unknown"


def prune(live_sessions: set[str]) -> None:
    """Delete state files for tmux sessions that no longer exist. Files written in the last few
    seconds are left alone: a session being renamed is briefly gone under its old name before
    rename() moves its file."""
    if not STATE_DIR.exists():
        return
    for p in STATE_DIR.glob(f"{SESSION_PREFIX}*.json"):
        try:
            recent = time.time() - p.stat().st_mtime < PRUNE_GRACE_S
        except OSError:
            continue
        if p.stem not in live_sessions and not recent:
            p.unlink(missing_ok=True)
            (STATE_DIR / f".{p.stem}.lock").unlink(missing_ok=True)


def find_by_session_id(session_id: str) -> str | None:
    """tmux session whose state already recorded this Claude session_id."""
    if not STATE_DIR.exists():
        return None
    for p in STATE_DIR.glob(f"{SESSION_PREFIX}*.json"):
        try:
            if json.loads(p.read_text()).get("session_id") == session_id:
                return p.stem
        except (OSError, ValueError):
            continue
    return None
