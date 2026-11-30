"""Pinned sessions: ~/.claude/manager/pins.json, a list of tmux session names.

Kept by name (not pruned when a session closes) so re-creating a session with the same name
keeps its pin.
"""

from __future__ import annotations

import json

from . import state


def _path():
    return state.STATE_DIR.parent / "pins.json"


def load() -> set[str]:
    try:
        return set(json.loads(_path().read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def toggle(session: str) -> bool:
    """Flip a session's pin. Returns True if it's now pinned."""
    pins = load()
    pinned = session not in pins
    (pins.add if pinned else pins.discard)(session)
    _path().parent.mkdir(parents=True, exist_ok=True)
    _path().write_text(json.dumps(sorted(pins), indent=2) + "\n")
    return pinned
