"""Process-tree helpers: find a session's `claude` process and its background shells.

Claude Code runs each Bash tool call as a direct child shell of the `claude` process, launched
as `<shell> -c source ~/.claude/shell-snapshots/snapshot-…`. Once a turn has ended (Stop),
any such child still alive is a background shell (run_in_background / Monitor).

Uses `ps` rather than /proc so it works on macOS too.
"""

from __future__ import annotations

import os
import subprocess

SNAPSHOT_MARKER = "/shell-snapshots/snapshot-"


class ProcTable:
    def __init__(self) -> None:
        self.ppid: dict[int, int] = {}
        self.args: dict[int, str] = {}
        self.children: dict[int, list[int]] = {}
        try:
            out = subprocess.run(
                ["ps", "-A", "-o", "pid=,ppid=,args="], capture_output=True, text=True, timeout=3
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            return
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            pid, ppid = int(parts[0]), int(parts[1])
            self.ppid[pid] = ppid
            self.args[pid] = parts[2] if len(parts) > 2 else ""
            self.children.setdefault(ppid, []).append(pid)

    def is_claude(self, pid: int) -> bool:
        argv0 = self.args.get(pid, "").split(" ", 1)[0]
        return os.path.basename(argv0) == "claude"

    def claude_ancestor(self, pid: int) -> int | None:
        for _ in range(10):
            if pid <= 1 or pid not in self.ppid:
                return None
            if self.is_claude(pid):
                return pid
            pid = self.ppid[pid]
        return None

    def tool_shells(self, claude_pid: int | None) -> list[int]:
        """Live tool shells under this claude process ([] if it's gone)."""
        if not claude_pid or not self.is_claude(claude_pid):
            return []
        return [c for c in self.children.get(claude_pid, []) if SNAPSHOT_MARKER in self.args.get(c, "")]

    def background_shells(self, claude_pid: int | None, open_tasks: list[str] | None = None) -> tuple[int, int]:
        """(shells running tracked background tasks, other leftover shells).

        open_tasks: task ids Claude is still waiting on (from the transcript, see
        outstanding_tasks); None means unknown, so every live shell counts.
        Linux: a shell's stdout is ~/.../tasks/<task-id>.output, which ties it to its exact task.
        Elsewhere: assume up to len(open_tasks) of the live shells are the tracked ones.
        """
        shells = self.tool_shells(claude_pid)
        if open_tasks is None:
            return len(shells), 0
        wanted = set(open_tasks)
        tracked, unknown = 0, 0
        for pid in shells:
            tid = _shell_task_id(pid)
            if tid is None:
                unknown += 1
            elif tid in wanted:
                tracked += 1
        tracked += min(unknown, max(0, len(wanted) - tracked))  # no /proc: best guess
        return tracked, len(shells) - tracked


def _shell_task_id(pid: int) -> str | None:
    try:
        target = os.readlink(f"/proc/{pid}/fd/1")
    except OSError:
        return None
    name = os.path.basename(target)
    return name[: -len(".output")] if name.endswith(".output") else None


def own_claude_pid() -> int | None:
    """PID of the claude process that (indirectly) launched us, e.g. from a hook."""
    return ProcTable().claude_ancestor(os.getppid())


# ------------------------------------------------------------------ tracked background tasks

import re  # noqa: E402

# Only match Claude Code's own tool-result text (a JSON string starting "Command ..."), not prose
# that merely quotes it.
_LAUNCH_RE = re.compile(
    r'"(?:content|text)":"Command (?:running in background with ID: |was moved to the background \(ID: |'
    r'did not complete within its \d+s timeout and was moved to the background \(ID: )(\w+)'
)
_DONE_RE = re.compile(r"<task-id>(\w+)</task-id>")


def outstanding_tasks(transcript: str | None, cache: dict | None) -> tuple[list[str], dict]:
    """Background tasks Claude launched and hasn't been notified about yet.

    Claude Code reports a launch as "...in background with ID: X" (or "moved to the background
    (ID: X") and its end as a <task-notification> with <task-id>X</task-id> (completed, failed,
    killed or stopped). Shells that aren't tracked tasks (e.g. `cmd &` / nohup leftovers) never
    appear here, which is the point.

    Scans incrementally: `cache` = {"path", "offset", "open"} from the previous call.
    """
    if not transcript:
        return [], {}
    cache = cache if cache and cache.get("path") == transcript else {}
    offset, open_ids = cache.get("offset", 0), list(cache.get("open", []))
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            if f.tell() < offset:  # file replaced/truncated: rescan
                offset, open_ids = 0, []
            f.seek(offset)
            data = f.read()
    except OSError:
        return open_ids, cache
    end = data.rfind(b"\n") + 1  # only whole lines; a partial last line is re-read next time
    for line in data[:end].decode("utf-8", errors="replace").splitlines():
        if "ID: " in line:
            for tid in _LAUNCH_RE.findall(line):
                if tid not in open_ids:
                    open_ids.append(tid)
        if "<task-id>" in line:
            done = set(_DONE_RE.findall(line))
            open_ids = [t for t in open_ids if t not in done]
    return open_ids, {"path": transcript, "offset": offset + end, "open": open_ids}
