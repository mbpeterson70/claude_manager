"""`cm-hook`: called by Claude Code hooks (JSON on stdin) and by tmux hooks.

Claude Code usage (configured in ~/.claude/settings.json):
    cm-hook                    # reads hook JSON from stdin
tmux usage (configured in ~/.tmux.conf):
    cm-hook --checked <tmux-session-name>

Must never break Claude: all errors are swallowed and we always exit 0 silently.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from . import history, procs, state, tmux

WAITING_NOTIFICATIONS = {"permission_prompt", "elicitation_dialog"}
TRANSCRIPT_TAIL_BYTES = 512 * 1024


def last_assistant_text(transcript_path: str | None) -> str:
    """Text of the most recent assistant message that contains text."""
    if not transcript_path:
        return ""
    try:
        with open(transcript_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TRANSCRIPT_TAIL_BYTES))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        content = entry.get("message", {}).get("content", [])
        if isinstance(content, str):
            return content.strip()
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        text = "\n".join(t for t in texts if t).strip()
        if text:
            return text
    return ""


def _job_name() -> str | None:
    """Session name recorded by Claude Code's background daemon for this job, if any."""
    job_dir = os.environ.get("CLAUDE_JOB_DIR")
    if not job_dir:
        return None
    try:
        return json.loads((Path(job_dir) / "state.json").read_text()).get("name")
    except (OSError, ValueError):
        return None


def find_session(event: dict) -> str | None:
    """Which claude-* tmux session this Claude process belongs to.

    1. The tmux pane Claude was started in ($TMUX_PANE).
    Fallbacks for sessions Claude Code has moved to its background daemon, which run outside
    tmux, mapping Claude session name <name> -> tmux session claude-<name>:
    2. $CLAUDE_CODE_SESSION_NAME
    3. the name in the daemon's job state ($CLAUDE_JOB_DIR/state.json)
    4. a state file that already recorded this Claude session_id
    """
    pane = os.environ.get("TMUX_PANE")
    if pane:
        session = tmux.session_of_pane(pane)
        if session and session.startswith(state.SESSION_PREFIX):
            return session
    for name in (os.environ.get("CLAUDE_CODE_SESSION_NAME"), _job_name()):
        if name and tmux.session_exists(state.SESSION_PREFIX + name):
            return state.SESSION_PREFIX + name
    if event.get("session_id"):
        return state.find_by_session_id(event["session_id"])
    return None


def handle_claude_event(event: dict, session: str) -> None:
    name = event.get("hook_event_name")
    now = time.time()

    # Remember where/which Claude session this is (used by fork). Only on events that write anyway.
    ident = {k: event[k] for k in ("session_id", "cwd") if event.get(k)}
    if name in ("SessionStart", "UserPromptSubmit", "Stop") and (pid := procs.own_claude_pid()):
        ident["claude_pid"] = pid  # lets the TUI spot background shells after Stop

    if name == "SessionStart":
        if event.get("source") == "compact":
            return
        with state.edit(session) as s:
            s.update(status=state.DONE, checked=True, waiting_message=None, **ident)
            s.setdefault("last_message", "(new session)")
            s.setdefault("last_response_at", now)

    elif name == "UserPromptSubmit":
        with state.edit(session) as s:
            s.update(
                status=state.WORKING, checked=True, waiting_message=None, working_since=now, **ident
            )
        history.record(event.get("session_id"), tmux=session, cwd=event.get("cwd"), last_prompt_at=now)

    elif name == "PreToolUse":
        # Configured only for AskUserQuestion: Claude is about to block on the user.
        with state.edit(session) as s:
            s.update(status=state.WAITING, waiting_message="Claude is asking a question")

    elif name == "PostToolUse":
        # A tool finished, so any permission prompt / question has been answered.
        if state.load(session).get("status") != state.WORKING:
            with state.edit(session) as s:
                s.update(status=state.WORKING, waiting_message=None)

    elif name == "Notification":
        ntype = event.get("notification_type")
        msg = event.get("message", "")
        if ntype in WAITING_NOTIFICATIONS or (ntype is None and "permission" in msg.lower()):
            with state.edit(session) as s:
                s.update(status=state.WAITING, waiting_message=msg or "Waiting for input")

    elif name == "Stop":
        text = event.get("last_assistant_message") or last_assistant_text(
            event.get("transcript_path")
        )
        checked = tmux.has_focused_client(session)
        with state.edit(session) as s:
            tasks, s["bg_scan"] = procs.outstanding_tasks(event.get("transcript_path"), s.get("bg_scan"))
            s.update(
                bg_tasks=tasks,  # tracked background tasks still running (Claude will be woken)
                status=state.DONE,
                checked=checked,
                waiting_message=None,
                last_response_at=now,
                last_message=text or s.get("last_message", ""),
                **ident,
            )

    elif name == "StopFailure":
        # The turn died on an API error (usage limit, overload, auth, ...); Stop doesn't fire then.
        code = event.get("error") if isinstance(event.get("error"), str) else None
        detail = event.get("last_assistant_message")
        text = "⚠ Turn ended by an API error" + (f" ({code})" if code else "")
        text += f": {detail}" if isinstance(detail, str) and detail else ""
        with state.edit(session) as s:
            s.update(
                status=state.DONE,
                checked=tmux.has_focused_client(session),
                waiting_message=None,
                last_response_at=now,
                last_message=text,
            )

    elif name == "SessionEnd":
        with state.edit(session) as s:
            s.update(status=state.ENDED, waiting_message=None)


DEBUG_FLAG = state.STATE_DIR.parent / "debug"  # touch this file to log every hook call


def _debug_log(event: dict, session: str | None) -> None:
    if not DEBUG_FLAG.exists():
        return
    env = {k: v for k, v in os.environ.items()
           if k.startswith(("TMUX", "CLAUDE")) and not any(s in k for s in ("TOKEN", "SOCK", "AUTH"))}
    entry = {"t": time.time(), "session": session, "env": env,
             "event": {k: v for k, v in event.items() if k != "last_assistant_message"}}
    with open(state.STATE_DIR.parent / "hook-debug.jsonl", "a") as f:
        f.write(json.dumps(entry) + "\n")


def main() -> None:
    try:
        if len(sys.argv) >= 3 and sys.argv[1] == "--checked":
            state.mark_checked(sys.argv[2])
            return
        event = json.load(sys.stdin)
        session = find_session(event)
        _debug_log(event, session)
        if session:
            handle_claude_event(event, session)
    except Exception:  # noqa: BLE001 - never interfere with Claude
        if os.environ.get("CM_HOOK_DEBUG"):
            raise


if __name__ == "__main__":
    main()
