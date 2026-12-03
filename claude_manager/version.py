"""Where this machine's cm lives and which version it is; syncing other hosts to it.

Every machine records its install in ~/.config/claude-manager/install.json:

    {"source": "/path/to/claude_manager checkout", "editable": true}

`cm`, `cm serve` and `cm install` keep it current. "Sync cm versions" (Hosts → manage) runs
SYNC_SCRIPT on each host over ssh: find that host's checkout (install.json, else uv's install
receipt for hosts whose cm predates the record), `git pull --ff-only` it, reinstall if needed,
and re-run `cm install`. So hosts get what's committed and pushed, not local edits.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

RECORD = Path.home() / ".config" / "claude-manager" / "install.json"
PACKAGE_DIR = Path(__file__).resolve().parent


def source_dir() -> Path | None:
    """The checkout this cm runs from (editable install), or None for a plain install."""
    root = PACKAGE_DIR.parent
    return root if (root / "pyproject.toml").exists() else None


def _git(*args: str) -> str | None:
    src = source_dir()
    if not src:
        return None
    try:
        r = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def commit() -> str | None:
    return _git("rev-parse", "--short", "HEAD")


def local_info() -> dict:
    """{"commit", "dirty", "unpushed"} for this machine's checkout (values None if unknown)."""
    status = _git("status", "--porcelain", "--untracked-files=no")
    ahead = _git("rev-list", "--count", "@{upstream}..HEAD")
    return {
        "commit": commit(),
        "dirty": bool(status) if status is not None else None,
        "unpushed": int(ahead) if ahead and ahead.isdigit() else None,
    }


def record() -> None:
    """Write install.json for this machine (best effort, only when it changed)."""
    src = source_dir()
    if not src:
        return
    data = {"source": str(src), "editable": True}
    try:
        if RECORD.exists() and json.loads(RECORD.read_text()) == data:
            return
        RECORD.parent.mkdir(parents=True, exist_ok=True)
        RECORD.write_text(json.dumps(data, indent=2) + "\n")
    except (OSError, ValueError):
        pass


# Runs on the remote host (POSIX sh). Prints one "CMSYNC-OK <old> <new>" or "CMSYNC-ERR <why>".
SYNC_SCRIPT = r'''
PATH="$HOME/.local/bin:$PATH"
REC="$HOME/.config/claude-manager/install.json"
RCPT="$HOME/.local/share/uv/tools/claude-manager/uv-receipt.toml"
SRC=""
if [ -f "$REC" ]; then
  SRC=$(sed -n 's/^ *"source": *"\(.*\)",\{0,1\} *$/\1/p' "$REC" | head -n 1)
fi
EDITABLE=1
if [ -f "$RCPT" ]; then
  R=$(sed -n 's/.*editable = "\([^"]*\)".*/\1/p' "$RCPT" | head -n 1)
  if [ -z "$R" ]; then EDITABLE=0; fi
  if [ -z "$SRC" ]; then SRC="$R"; fi
fi
if [ -z "$SRC" ] || [ ! -d "$SRC/.git" ]; then
  echo "CMSYNC-ERR no git checkout of cm found (install.json / uv receipt)"; exit 3
fi
OLD=$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null)
OUT=$(GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes" git -C "$SRC" pull --ff-only -q 2>&1)
if [ $? -ne 0 ]; then
  echo "CMSYNC-ERR git pull in $SRC failed: $(printf '%s' "$OUT" | tail -n 1)"; exit 4
fi
NEW=$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null)
if [ "$EDITABLE" = 0 ] || ! git -C "$SRC" diff --quiet "$OLD" "$NEW" -- pyproject.toml; then
  if [ "$EDITABLE" = 1 ]; then FLAG="--editable"; else FLAG=""; fi
  OUT=$(uv tool install --force $FLAG "$SRC" 2>&1)
  if [ $? -ne 0 ]; then
    echo "CMSYNC-ERR pulled $NEW but reinstall failed: $(printf '%s' "$OUT" | tail -n 1)"; exit 5
  fi
fi
OUT=$(cm install 2>&1)
if [ $? -ne 0 ]; then
  echo "CMSYNC-ERR pulled $NEW but cm install failed: $(printf '%s' "$OUT" | tail -n 1)"; exit 6
fi
echo "CMSYNC-OK $OLD $NEW"
'''
