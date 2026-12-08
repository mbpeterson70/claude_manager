"""Thin wrappers around the tmux CLI."""

from __future__ import annotations

import os
import subprocess

from .state import SESSION_PREFIX


def _run(*args: str) -> str | None:
    try:
        r = subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def list_claude_sessions() -> list[str]:
    out = _run("list-sessions", "-F", "#{session_name}") or ""
    return sorted(n for n in out.splitlines() if n.startswith(SESSION_PREFIX))


def session_of_pane(pane: str) -> str | None:
    out = _run("display-message", "-p", "-t", pane, "#{session_name}")
    return out.strip() if out else None


def has_focused_client(session: str) -> bool:
    """True if a terminal showing this session currently has focus.

    Needs `focus-events on` in tmux; otherwise the flag is never set.
    """
    out = _run("list-clients", "-t", f"={session}", "-F", "#{client_flags}") or ""
    return any("focused" in line.split(",") for line in out.splitlines())


def inside_tmux() -> bool:
    return bool(os.environ.get("TMUX"))


def viewing_client(session: str | None = None) -> str | None:
    """The terminal (tmux client) looking at `session`, by default the session this process runs
    in; the most recently active one if several, None if nobody is looking."""
    session = session or current_session()
    if not session:
        return None
    out = _run("list-clients", "-t", f"={session}", "-F", "#{client_activity} #{client_name}") or ""
    clients = [line.split(" ", 1) for line in out.splitlines() if " " in line]
    clients.sort(key=lambda c: int(c[0]) if c[0].isdigit() else 0, reverse=True)
    return clients[0][1] if clients else None


def switch_to(session: str) -> bool:
    """Switch the terminal that's looking at this process's session over to `session`.

    Always names that client: without -c, tmux switches whichever client it judges "best", and
    when nobody is viewing our session that can be any other terminal on the machine (e.g. the
    remote end of another manager's ssh view, which then silently shows the wrong session).
    Returns False, switching nothing, if no terminal is looking at our session.
    """
    client = viewing_client()
    if not client:
        return False
    return _run("switch-client", "-c", client, "-t", f"={session}") is not None


def respawn(session: str, argv: list[str]) -> bool:
    """Restart the program in a session's (active) pane, keeping the session itself."""
    return _run("respawn-pane", "-k", "-t", f"={session}:", *argv) is not None


def kill_session(session: str) -> bool:
    return _run("kill-session", "-t", f"={session}") is not None


def session_exists(session: str) -> bool:
    return _run("has-session", "-t", f"={session}") is not None


def pane_path(session: str) -> str | None:
    """Current directory of the session's first pane."""
    out = _run("display-message", "-p", "-t", f"={session}:", "#{pane_current_path}")
    return out.strip() if out else None


def new_session(session: str, cwd: str, command: list[str]) -> bool:
    """Start a detached session running a shell in cwd, then type `command` into it.

    Typing it (rather than making it the pane's process) means exiting Claude leaves you at a
    shell instead of killing the session.
    """
    import shlex

    if _run("new-session", "-d", "-s", session, "-c", cwd) is None:
        return False
    if command:
        _run("send-keys", "-t", f"={session}:", shlex.join(command), "Enter")
    return True


def new_session_running(session: str, argv: list[str], hide_status: bool = True) -> bool:
    """Start a detached session whose pane runs argv directly (it closes when argv exits).

    Used to hold an ssh into a remote session (its own status bar is hidden so only the remote
    tmux's shows) and to start the manager's own session.
    """
    if _run("new-session", "-d", "-s", session, *argv) is None:
        return False
    if hide_status:
        _run("set-option", "-t", f"={session}:", "status", "off")  # -t is a pane target here
    return True


def current_session() -> str | None:
    """Name of the tmux session this process's pane is in (None outside tmux)."""
    if not inside_tmux():
        return None
    pane = os.environ.get("TMUX_PANE")
    out = _run("display-message", "-p", *(["-t", pane] if pane else []), "#{session_name}")
    return out.strip() if out else None
