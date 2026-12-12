"""User config: ~/.config/claude-manager/config.toml (all keys optional)."""

from __future__ import annotations

import tomllib
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "claude-manager" / "config.toml"

DEFAULTS = {
    "preview_lines": 10,  # lines from the start of the latest reply shown in the bottom panel
    "search_roots": ["~"],  # where the directory picker looks for folders
    "search_depth": 4,  # how deep below each root to scan
    "eta_interval_minutes": 5,  # how often to re-ask a working session for a time estimate
    "eta_first_after_seconds": 60,  # skip short requests: first ask once working this long
    "eta_idle_minutes": 30,  # stop auto-asking once a session's transcript hasn't changed this long
    "recent_limit": 15,  # how many not-running sessions the Recent section lists
    "search_model": "sonnet",  # model that picks the best matches in Search sessions by description
    "search_candidates": 15,  # how many keyword hits (across hosts) it gets to look at
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(tomllib.loads(CONFIG_PATH.read_text()))
    except FileNotFoundError:
        pass
    except (OSError, tomllib.TOMLDecodeError) as e:
        print(f"claude-manager: ignoring bad config {CONFIG_PATH}: {e}")
    return cfg
