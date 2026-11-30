"""Settings toggled from the in-app menu, saved to ~/.config/claude-manager/prefs.json.

Kept separate from config.toml (which is hand-edited) so the app never rewrites your TOML.
"""

from __future__ import annotations

import json
from pathlib import Path

PREFS_PATH = Path.home() / ".config" / "claude-manager" / "prefs.json"

# key -> (default, menu label, menu description)
TOGGLES: dict[str, tuple[bool, str, str]] = {
    "eta_enabled": (
        True,
        "Time estimates",
        "Periodically ask working sessions how long they have left (a forked side question, "
        "~$0.02–0.10 each)",
    ),
}


def load() -> dict:
    prefs = {k: default for k, (default, _, _) in TOGGLES.items()}
    try:
        prefs.update(json.loads(PREFS_PATH.read_text()))
    except (OSError, ValueError):
        pass
    return prefs


def save(prefs: dict) -> None:
    PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
    PREFS_PATH.write_text(json.dumps(prefs, indent=2) + "\n")
