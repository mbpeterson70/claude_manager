"""User config: ~/.config/claude-manager/config.toml (all keys optional)."""

from __future__ import annotations

import tomllib
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "claude-manager" / "config.toml"

DEFAULTS = {
    "preview_lines": 10,  # lines from the start of the latest reply shown in the bottom panel
    "search_roots": ["~"],  # where the directory picker looks for folders
    "search_depth": 4,  # how deep below each root to scan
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
