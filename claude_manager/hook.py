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

from . import state, tmux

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


def handle_claude_event(event: dict, session: str) -> None:
    name = event.get("hook_event_name")
    now = time.time()

    if name == "SessionStart":
        if event.get("source") == "compact":
            return
        with state.edit(session) as s:
            s.update(status=state.DONE, checked=True, waiting_message=None)
            s.setdefault("last_message", "(new session)")
            s.setdefault("last_response_at", now)

    elif name == "UserPromptSubmit":
        with state.edit(session) as s:
            s.update(status=state.WORKING, checked=True, waiting_message=None, working_since=now)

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
            s.update(
                status=state.DONE,
                checked=checked,
                waiting_message=None,
                last_response_at=now,
                last_message=text or s.get("last_message", ""),
            )

    elif name == "SessionEnd":
        with state.edit(session) as s:
            s.update(status=state.ENDED, waiting_message=None)


def main() -> None:
    try:
        if len(sys.argv) >= 3 and sys.argv[1] == "--checked":
            state.mark_checked(sys.argv[2])
            return
        event = json.load(sys.stdin)
        pane = os.environ.get("TMUX_PANE")
        if not pane:
            return
        session = tmux.session_of_pane(pane)
        if not session or not session.startswith(state.SESSION_PREFIX):
            return
        handle_claude_event(event, session)
    except Exception:  # noqa: BLE001 - never interfere with Claude
        if os.environ.get("CM_HOOK_DEBUG"):
            raise


if __name__ == "__main__":
    main()
