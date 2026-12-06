"""`cm install` / `cm uninstall`.

Idempotent setup of:
  * Claude Code hooks in ~/.claude/settings.json (each pointing at cm-hook)
  * tmux integration: renders tmux.conf.in to ~/.config/claude-manager/tmux.conf and adds a
    marked `source-file` block to the user's tmux config.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

MANAGER_SESSION = "cm"  # must NOT start with "claude-" or the manager would list itself

HOME = Path.home()
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
RENDERED_TMUX_CONF = HOME / ".config" / "claude-manager" / "tmux.conf"
BEGIN = "# >>> claude-manager >>>"
END = "# <<< claude-manager <<<"

# event -> matcher (None = no matcher)
CLAUDE_EVENTS: dict[str, str | None] = {
    "SessionStart": None,
    "UserPromptSubmit": None,
    "Notification": None,
    "Stop": None,
    "StopFailure": None,  # turn ended by an API error (e.g. usage limit): not working any more
    "SessionEnd": None,
    "PreToolUse": "AskUserQuestion",
    "PostToolUse": "*",
}


def _exe(name: str) -> str:
    """Absolute path of an installed entry point (tmux/Claude may not share our PATH)."""
    found = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    if not found:
        sys.exit(f"error: can't find `{name}` on PATH -- install the package first (uv tool install .)")
    return str(Path(found).absolute())  # keep the ~/.local/bin link: stable across reinstalls


def _tmux_conf_path() -> Path:
    for p in (HOME / ".tmux.conf", HOME / ".config" / "tmux" / "tmux.conf"):
        if p.exists():
            return p
    return HOME / ".tmux.conf"


def _is_ours(entry: dict) -> bool:
    return any("cm-hook" in h.get("command", "") for h in entry.get("hooks", []))


def _tmux(*args: str) -> bool:
    try:
        return subprocess.run(["tmux", *args], capture_output=True).returncode == 0
    except OSError:
        return False


# ---------------------------------------------------------------- Claude settings

def install_claude_hooks(cm_hook: str) -> None:
    settings = json.loads(CLAUDE_SETTINGS.read_text()) if CLAUDE_SETTINGS.exists() else {}
    hooks = settings.setdefault("hooks", {})
    command = {"type": "command", "command": cm_hook, "timeout": 5}
    added = []
    for event, matcher in CLAUDE_EVENTS.items():
        entries = hooks.setdefault(event, [])
        if any(_is_ours(e) for e in entries):
            # refresh the command path in case the install location moved
            for e in entries:
                if _is_ours(e):
                    e["hooks"] = [command]
            continue
        entry = {"hooks": [command]}
        if matcher:
            entry = {"matcher": matcher, **entry}
        entries.append(entry)
        added.append(event)
    _write_settings(settings)
    print(f"Claude hooks: {'added ' + ', '.join(added) if added else 'already installed'} ({CLAUDE_SETTINGS})")


def uninstall_claude_hooks() -> None:
    if not CLAUDE_SETTINGS.exists():
        return
    settings = json.loads(CLAUDE_SETTINGS.read_text())
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [e for e in hooks[event] if not _is_ours(e)]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        settings.pop("hooks", None)
    _write_settings(settings)
    print(f"Claude hooks: removed ({CLAUDE_SETTINGS})")


def _write_settings(settings: dict) -> None:
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    backup = CLAUDE_SETTINGS.with_name("settings.json.bak-claude-manager")
    if CLAUDE_SETTINGS.exists() and not backup.exists():
        shutil.copy2(CLAUDE_SETTINGS, backup)
    CLAUDE_SETTINGS.write_text(json.dumps(settings, indent=2) + "\n")


# ---------------------------------------------------------------- tmux

def install_tmux(cm_hook: str, manager: str) -> None:
    template = files("claude_manager").joinpath("tmux.conf.in").read_text()
    rendered = (
        template.replace("@CM_HOOK@", cm_hook)
        .replace("@CLAUDE_MANAGER@", manager)
        .replace("@SESSION@", MANAGER_SESSION)
    )
    RENDERED_TMUX_CONF.parent.mkdir(parents=True, exist_ok=True)
    RENDERED_TMUX_CONF.write_text(rendered)

    conf = _tmux_conf_path()
    text = conf.read_text() if conf.exists() else ""
    block = f'{BEGIN}\nsource-file -q "{RENDERED_TMUX_CONF}"\n{END}\n'
    if BEGIN in text:
        print(f"tmux: block already present in {conf}")
    else:
        sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
        conf.write_text(text + sep + block)
        print(f"tmux: added source-file block to {conf}")
    print(f"tmux: wrote {RENDERED_TMUX_CONF}")

    if _tmux("source-file", str(RENDERED_TMUX_CONF)):
        print("tmux: loaded into running server")


def uninstall_tmux() -> None:
    conf = _tmux_conf_path()
    if conf.exists():
        text = conf.read_text()
        if BEGIN in text and END in text:
            start, end = text.index(BEGIN), text.index(END) + len(END)
            conf.write_text((text[:start].rstrip("\n") + "\n" + text[end:].lstrip("\n")).lstrip("\n"))
            print(f"tmux: removed block from {conf}")
    RENDERED_TMUX_CONF.unlink(missing_ok=True)
    for hook in ("client-attached[90]", "client-session-changed[90]"):
        _tmux("set-hook", "-gu", hook)
    _tmux("set-hook", "-gwu", "pane-focus-in[90]")
    _tmux("unbind-key", "C")
    _tmux("bind-key", "C", "customize-mode", "-Z")  # tmux default
    print("tmux: removed hooks and prefix+C from running server (focus-events left as-is)")


# ---------------------------------------------------------------- entry

def install() -> None:
    cm_hook, manager = _exe("cm-hook"), _exe("cm")
    install_claude_hooks(cm_hook)
    install_tmux(cm_hook, manager)
    from . import version

    version.record()  # where this checkout lives, for "Sync cm versions" from other machines
    print(
        "\nDone. Already-running Claude sessions may need a restart to pick up hooks.\n"
        "Press prefix + C in tmux to open the manager."
    )


def uninstall() -> None:
    uninstall_claude_hooks()
    uninstall_tmux()
