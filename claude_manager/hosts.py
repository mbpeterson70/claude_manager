"""Other machines: ~/.ssh/config hosts, and live connections to their `cm serve`.

Each remote host gets one long-lived `ssh <host> cm serve` streaming session snapshots, plus a
shared ssh control connection (ControlMaster) so actions (`cm rpc`) and attaching are instant.
ssh runs with BatchMode, so hosts must be reachable without a password prompt (keys / agent).
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Callable

LOCAL = "local"
SSH_DIR = Path.home() / ".ssh"
SSH_CONFIG = SSH_DIR / "config"
CONTROL_DIR = Path.home() / ".cache" / "claude-manager" / "ssh"
STREAM_LIMIT = 16 * 1024 * 1024  # max bytes per snapshot line
TIME_FIELDS = ("last_response_at", "working_since", "eta_at", "eta_asked_at", "last_attached_at",
               "updated_at", "activity_at")
ALIAS_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


# ------------------------------------------------------------------ ~/.ssh/config

def config_hosts(path: Path = SSH_CONFIG) -> list[str]:
    """Concrete Host aliases (no wildcard patterns) in ssh config, following Include."""
    found: list[str] = []
    seen_files: set[str] = set()

    def read(p: Path) -> None:
        if str(p) in seen_files:
            return
        seen_files.add(str(p))
        try:
            lines = p.read_text(errors="replace").splitlines()
        except OSError:
            return
        for line in lines:
            parts = line.strip().split(None, 1)
            if len(parts) < 2 or parts[0].startswith("#"):
                continue
            key, value = parts[0].lower(), parts[1].split("#", 1)[0]
            if key == "host":
                for alias in shlex.split(value):
                    if not any(c in alias for c in "*?!") and alias not in found:
                        found.append(alias)
            elif key == "include":
                for pattern in shlex.split(value):
                    pattern = os.path.expanduser(pattern)
                    if not os.path.isabs(pattern):
                        pattern = str(SSH_DIR / pattern)
                    for inc in sorted(glob.glob(pattern)):
                        read(Path(inc))

    read(path)
    return found


def add_config_host(alias: str, hostname: str, user: str = "", port: str = "",
                    path: Path = SSH_CONFIG) -> None:
    """Append a Host block to ~/.ssh/config (backed up once to config.bak-claude-manager)."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    backup = path.with_name(path.name + ".bak-claude-manager")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    lines = [f"Host {alias}", f"    HostName {hostname}"]
    if user:
        lines.append(f"    User {user}")
    if port:
        lines.append(f"    Port {port}")
    existing = path.read_text() if path.exists() else ""
    sep = "" if not existing or existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
    with open(path, "a") as f:
        f.write(sep + "\n".join(lines) + "\n")
    os.chmod(path, 0o600)


# ------------------------------------------------------------------ ssh plumbing

def _ssh_opts(batch: bool = True, master: bool = False) -> list[str]:
    """ssh first-value-wins options: ours must come before anything they'd conflict with."""
    CONTROL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    control = ["-o", "ControlMaster=yes", "-o", "ControlPersist=600"] if master else ["-o", "ControlMaster=no"]
    opts = ["-o", f"ControlPath={CONTROL_DIR}/%C", *control,
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=10"]
    return (["-o", "BatchMode=yes"] if batch else []) + opts


def remote_cm(*args: str) -> list[str]:
    """argv for running `cm <args>` on the remote host (uv installs it in ~/.local/bin, which
    non-interactive ssh shells often don't have on PATH)."""
    script = 'PATH="$HOME/.local/bin:$PATH"; exec cm ' + shlex.join(args)
    return ["sh", "-c", shlex.quote(script)]


def attach_argv(host: str, session: str) -> list[str]:
    """Interactive ssh straight into a remote tmux session."""
    # Always quote: a bare =name would be expanded by zsh (shlex.quote leaves it as is).
    target = "'=" + session.replace("'", "") + "'"
    return ["ssh", "-t", *_ssh_opts(batch=False), host, "tmux", "attach-session", "-t", target]


def wrapper_name(host: str, session: str) -> str:
    """Local tmux session that holds the ssh into a remote session (tmux forbids . and :, and / breaks =exact targets)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{host}_{session}")


async def _exec(*argv: str, timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "timed out"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


async def cm_bytes(host: str, args: list[str], data: bytes | None = None,
                   timeout: float = 120) -> tuple[bytes | None, str]:
    """Run `cm <args>` on host with data on stdin. Returns (its stdout, or None on failure; why)."""
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-T", *_ssh_opts(), host, *remote_cm(*args),
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None, "timed out"
    if proc.returncode:
        return None, explain(host, proc.returncode, err.decode(errors="replace"))
    return out, ""


async def ensure_master(host: str) -> None:
    """Start a background control connection to host if there isn't one."""
    rc, _, _ = await _exec("ssh", *_ssh_opts(), "-O", "check", host, timeout=5)
    if rc == 0:
        return
    # A stale socket file would make the new master fall back to a plain, never-ending
    # `ssh -N` connection, so clear it first.
    rc, out, _ = await _exec("ssh", "-G", *_ssh_opts(), host, timeout=5)
    for line in out.splitlines():
        if line.startswith("controlpath "):
            Path(line.split(" ", 1)[1]).unlink(missing_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "ssh", *_ssh_opts(master=True), "-fNT", host,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), 20)
    except asyncio.TimeoutError:
        proc.kill()


def explain(host: str, rc: int, stderr: str) -> str:
    """Short human reason a remote command failed."""
    text = stderr.strip()
    if rc == 127 or "cm: not found" in text or "cm: command not found" in text:
        return f"cm isn't installed on {host} (install it there and run `cm install`)"
    if "usage: cm" in text:
        return f"cm on {host} is too old for remote use; update it there"
    last = text.splitlines()[-1] if text else ""
    if rc == 255:
        if "Permission denied" in text or "Host key verification failed" in text:
            return f"ssh to {host} needs a password or host-key prompt; set up key login first ({last})"
        return f"can't reach {host}: {last or 'ssh failed'}"
    return last or f"exited with code {rc}"


async def rpc(host: str, request: dict, timeout: float = 30) -> dict:
    """Run `cm rpc` on host. Returns its JSON reply, or {"ok": False, "error": ...}."""
    rc, out, err = await _exec("ssh", "-T", *_ssh_opts(), host, *remote_cm("rpc", json.dumps(request)),
                               timeout=timeout)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "error": explain(host, rc, err)}


def rpc_error(reply: dict) -> str:
    """Why an rpc failed, saying so plainly when the host's cm predates the op."""
    error = reply.get("error") or "failed"
    if error == "bad session name" or error.startswith("unknown op"):
        return "cm there is too old: sync it (Hosts → manage)"
    return error


async def sync(host: str) -> tuple[bool, str]:
    """git pull + reinstall cm on host (see version.SYNC_SCRIPT). Returns (ok, message)."""
    from .version import SYNC_SCRIPT

    rc, out, err = await _exec("ssh", "-T", *_ssh_opts(), host, "sh", "-c", shlex.quote(SYNC_SCRIPT),
                               timeout=180)
    for line in reversed(out.splitlines()):
        if line.startswith("CMSYNC-OK "):
            old, _, new = line.split(" ", 1)[1].partition(" ")
            return True, f"already at {new}" if old == new else f"updated {old} → {new}"
        if line.startswith("CMSYNC-ERR "):
            return False, line.split(" ", 1)[1]
    return False, explain(host, rc, err)


# ------------------------------------------------------------------ live connection

class Remote:
    """Keeps `ssh host cm serve` running and holds the latest sessions/recent it reported."""

    def __init__(self, host: str, recent_limit: int, on_change: Callable[[], None]) -> None:
        self.host, self.recent_limit, self.on_change = host, recent_limit, on_change
        self.sessions: dict[str, dict] = {}
        self.recent: list[dict] = []
        self.pins: set[str] | None = None  # that host's pins (None: unknown / old cm)
        self.groups: dict[str, str] | None = None  # that host's {session: group} (None: same)
        self.version: str | None = None  # commit of cm on that host (None: unknown / too old)
        self.status = "connecting"  # connecting | connected | error
        self.error: str | None = None
        self.since = time.time()
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.get_running_loop().create_task(self._run())

    def restart(self) -> None:
        """Reconnect now (e.g. after its cm was updated, so the new `cm serve` runs)."""
        self.stop()
        self.sessions, self.recent, self.version, self.error = {}, [], None, None
        self.pins = self.groups = None
        self.start()

    def stop(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.kill()
        if self._task:
            self._task.cancel()
            self._task = None

    def _set(self, status: str, error: str | None = None) -> None:
        if (status, error) != (self.status, self.error):
            self.status, self.error, self.since = status, error, time.time()
            self.on_change()

    async def _run(self) -> None:
        delay = 3.0
        while True:
            self._set("connecting", self.error)
            await ensure_master(self.host)
            self._proc = proc = await asyncio.create_subprocess_exec(
                "ssh", "-T", *_ssh_opts(), self.host, *remote_cm("serve", str(self.recent_limit)),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=STREAM_LIMIT,
            )
            err_tail = bytearray()

            async def drain_stderr() -> None:
                async for chunk in proc.stderr:
                    err_tail.extend(chunk)
                    del err_tail[:-4096]

            drain = asyncio.get_running_loop().create_task(drain_stderr())
            try:
                async for line in proc.stdout:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    self._receive(msg)
                    delay = 3.0
            except (asyncio.LimitOverrunError, ValueError):
                proc.kill()
            except asyncio.CancelledError:
                proc.kill()
                drain.cancel()
                raise
            rc = await proc.wait()
            await drain
            self.sessions, self.recent, self.pins, self.groups = {}, [], None, None
            self._set("error", explain(self.host, rc, err_tail.decode(errors="replace"))
                      if rc else "connection closed")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def _receive(self, msg: dict) -> None:
        skew = time.time() - float(msg.get("now") or time.time())  # remote clock → ours
        self.version = msg.get("version") or self.version
        if "sessions" in msg:
            sessions = msg["sessions"]
            if abs(skew) > 2:
                for info in sessions.values():
                    for k in TIME_FIELDS:
                        if isinstance(info.get(k), (int, float)):
                            info[k] += skew
            self.sessions = sessions
            if isinstance(msg.get("pins"), list):
                self.pins = set(msg["pins"])
            if isinstance(msg.get("groups"), dict):
                self.groups = dict(msg["groups"])
        if "recent" in msg:
            recent = msg["recent"]
            if abs(skew) > 2:
                for r in recent:
                    for k in ("last_prompt_at", "last_attached_at"):
                        if isinstance(r.get(k), (int, float)):
                            r[k] += skew
            self.recent = recent
        self._set("connected")
