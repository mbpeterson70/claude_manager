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

    def background_shells(self, claude_pid: int | None) -> int:
        """Number of live tool shells under this claude process (0 if it's gone)."""
        if not claude_pid or not self.is_claude(claude_pid):
            return 0
        return sum(
            1 for c in self.children.get(claude_pid, []) if SNAPSHOT_MARKER in self.args.get(c, "")
        )


def own_claude_pid() -> int | None:
    """PID of the claude process that (indirectly) launched us, e.g. from a hook."""
    return ProcTable().claude_ancestor(os.getppid())
