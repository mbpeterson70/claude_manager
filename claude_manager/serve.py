"""What one machine reports about its Claude sessions, locally or to a remote manager over ssh.

    cm serve           # stream JSON snapshots on stdout (one line each time something changes)
    cm rpc '<json>'    # do one thing to a session here and print a JSON result
    cm export <id>     # a conversation's files as a tar on stdout (fork to another host)
    cm import <cwd>    # unpack that tar on stdin as a conversation in folder <cwd> here

The manager runs these on other hosts through ssh (see hosts.py), so a remote host needs `cm`
installed and `cm install` run there too (its hooks are what record session status).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import io
import subprocess
import sys
import tarfile
import time

from . import groups, history, pins, procs, projects, state, tmux, version

PROTOCOL = 1
HEARTBEAT_S = 5
RECENT_EVERY_S = 30
MAX_MESSAGE_CHARS = 4000
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def sessions() -> dict[str, dict]:
    """{tmux session name: state info + live background-shell counts + last transcript activity}."""
    names = tmux.list_claude_sessions()
    state.prune(set(names))
    table = procs.ProcTable()
    out = {}
    for name in names:
        info = state.load(name)
        info.pop("bg_scan", None)  # hook bookkeeping, not for display
        info["bg_shells"], info["bg_untracked"] = table.background_shells(
            info.get("claude_pid"), info.get("bg_tasks")
        )
        info["activity_at"] = projects.last_activity(info.get("session_id"), info.get("cwd"))
        out[name] = info
    return out


def running_ids(snapshot: dict[str, dict]) -> set[str]:
    """Claude session ids running here: in claude-* tmux sessions or any `claude --resume <id>`."""
    ids = {sid for info in snapshot.values() if (sid := info.get("session_id"))}
    table = procs.ProcTable()
    for pid, args in table.args.items():
        if table.is_claude(pid):
            ids.update(UUID_RE.findall(args))
    return ids


def recent(snapshot: dict[str, dict], limit: int) -> list[projects.RecentSession]:
    return projects.recent_sessions(running_ids(snapshot), limit)


# ------------------------------------------------------------------ cm serve

def _trim(snapshot: dict[str, dict]) -> dict[str, dict]:
    for info in snapshot.values():
        if len(info.get("last_message") or "") > MAX_MESSAGE_CHARS:
            info["last_message"] = info["last_message"][:MAX_MESSAGE_CHARS]
    return snapshot


def serve(limit: int = 15) -> None:
    """Print {"v", "now", "version", "sessions", "pins", "groups"[, "recent"]} whenever sessions,
    pins or groups change (and a heartbeat); "recent" is included when it changes."""
    version.record()
    commit = version.commit()
    last_sent, last_at = None, 0.0
    recent_at, last_recent = 0.0, None
    try:
        while True:
            now = time.time()
            snap = _trim(sessions())
            msg: dict = {"v": PROTOCOL, "now": now, "version": commit}
            pinned, members = sorted(pins.load()), groups.load_members()
            body = json.dumps([snap, pinned, members], sort_keys=True)
            if body != last_sent or now - last_at >= HEARTBEAT_S:
                msg["sessions"], msg["pins"], msg["groups"] = snap, pinned, members
            if now - recent_at >= RECENT_EVERY_S:
                recent_at = now
                found = [dataclasses.asdict(r) for r in recent(snap, limit)]
                for r in found:
                    r["last_reply"] = (r.get("last_reply") or "")[:MAX_MESSAGE_CHARS]
                if found != last_recent:
                    msg["recent"] = last_recent = found
            if "sessions" in msg or "recent" in msg:
                sys.stdout.write(json.dumps(msg) + "\n")
                sys.stdout.flush()
                last_sent, last_at = body, now
            time.sleep(1)
    except (BrokenPipeError, KeyboardInterrupt):
        try:
            sys.stdout = open(os.devnull, "w")  # don't complain about the closed pipe at exit
        except OSError:
            pass


# ------------------------------------------------------------------ fork to another host

def git_summary(cwd: str) -> str:
    """e.g. "main @ a1b2c3d, 3 files changed" (or why there's no such summary)."""
    def git(*args: str) -> str | None:
        try:
            done = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout if done.returncode == 0 else None

    head = git("rev-parse", "--short", "HEAD")
    if head is None:
        return "not a git repo"
    branch = (git("rev-parse", "--abbrev-ref", "HEAD") or "?").strip()
    changed = len((git("status", "--porcelain") or "").splitlines())
    return f"{branch} @ {head.strip()}, " + (f"{changed} file{'s' if changed != 1 else ''} changed"
                                             if changed else "clean")


def probe(cwd: str, session_id: str) -> dict:
    """What forking session_id in cwd to or from this machine needs to know."""
    folder = os.path.isdir(cwd)
    return {"ok": True, "folder": folder, "git": git_summary(cwd) if folder else None,
            "transcript": _transcript(session_id) is not None}


def _transcript(session_id: str):
    if not UUID_RE.fullmatch(session_id or ""):
        return None
    return next(projects.PROJECTS.glob(f"*/{session_id}.jsonl"), None)


def export_session(session_id: str) -> bytes | None:
    """A conversation's transcript, plus its folder of subagent logs and saved tool output, as a
    tar (names relative to its project folder). None if it isn't here."""
    path = _transcript(session_id)
    if path is None:
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(path, arcname=path.name)
        if (extra := path.with_suffix("")).is_dir():
            tar.add(extra, arcname=extra.name)
    return buf.getvalue()


def import_session(cwd: str, data: bytes) -> str | None:
    """Unpack export_session()'s tar as a conversation of folder cwd, where `claude --resume`
    looks for it. Returns why it couldn't, or None."""
    if not os.path.isdir(cwd):
        return f"folder {cwd} doesn't exist"
    dest = projects.PROJECTS / projects.mangle(cwd)
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            members = tar.getmembers()
            ids = {m.name.split("/", 1)[0].removesuffix(".jsonl") for m in members}
            if len(ids) != 1 or not UUID_RE.fullmatch(next(iter(ids))) or not any(
                    m.name.endswith(".jsonl") and "/" not in m.name for m in members):
                return "not a conversation export"
            for m in members:
                if not (m.isfile() or m.isdir()) or m.name.startswith("/") or ".." in m.name.split("/"):
                    return f"unexpected file {m.name!r} in export"
            dest.mkdir(parents=True, exist_ok=True)
            tar.extractall(dest, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    except (tarfile.TarError, OSError) as e:
        return f"couldn't unpack it: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
    return None


# ------------------------------------------------------------------ cm rpc

NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def rename(session: str, new: str) -> tuple[str | None, bool]:
    """Rename a claude-* tmux session, carry its state, pin, group and history over, and, if
    Claude is idle in it, rename Claude's session too (/rename). Returns (why it couldn't or
    None, whether Claude was told)."""
    if not new.startswith(state.SESSION_PREFIX) or not NAME_RE.fullmatch(new.removeprefix(state.SESSION_PREFIX)):
        return "use letters, digits, - and _ only", False
    if not tmux.session_exists(session):
        return f"{session} isn't running", False
    if tmux.session_exists(new):
        return f"{new} already exists", False
    state.touch(session)  # so a `cm serve` pruning in between doesn't drop it
    if not tmux.rename_session(session, new):
        return "tmux couldn't rename it", False
    state.rename(session, new)
    pins.rename(session, new)
    groups.rename_member(session, new)
    history.rename_tmux(session, new)
    if state.load(new).get("status") == state.WAITING or not tmux.claude_idle(new):
        return None, False
    return None, tmux.type_line(new, "/rename " + new.removeprefix(state.SESSION_PREFIX))


def rpc(request: dict) -> dict:
    """One action on a session on this machine. Mirrors what the TUI does locally."""
    op = request.get("op")
    session = request.get("session") or ""
    if op == "search":
        from . import search

        stems = [s for s in request.get("terms") or [] if isinstance(s, str)]
        return {"ok": True, "candidates": search.candidates(stems, int(request.get("limit") or 8))}
    if op == "dirs":  # for the folder picker (n / r) on another host: recent, then all
        from . import config

        cfg = config.load()
        walked = (projects.walk_dirs(list(cfg["search_roots"]), int(cfg["search_depth"]))
                  if request.get("walk") else None)
        return {"ok": True, "home": os.path.expanduser("~"), "recent": projects.recent_project_dirs(),
                "walked": walked}
    if op == "past":  # for r on another host: past Claude sessions in one folder
        return {"ok": True, "sessions": [dataclasses.asdict(s) for s in
                                         projects.sessions_in(request.get("cwd") or "")]}
    if op == "probe":
        return probe(request.get("cwd") or "", request.get("session_id") or "")
    if op != "launch" and not session.startswith(state.SESSION_PREFIX):
        return {"ok": False, "error": "bad session name"}
    if op == "unseen":
        return {"ok": state.mark_unseen(session)}
    if op == "pin":
        pins.set_pinned(session, bool(request.get("pinned")))
        return {"ok": True}
    if op == "group":
        group = request.get("group")
        if group is not None and not groups.valid(group):
            return {"ok": False, "error": "bad group name"}
        groups.set_member(session, group)
        return {"ok": True}
    if op == "rename":
        error, told = rename(session, request.get("to") or "")
        return {"ok": False, "error": error} if error else {"ok": True, "claude": told}
    if op == "kill":
        return {"ok": tmux.kill_session(session)}
    if op == "launch":
        cwd, command = request.get("cwd") or "", request.get("command") or []
        if not session.startswith(state.SESSION_PREFIX):
            return {"ok": False, "error": "bad session name"}
        if tmux.session_exists(session):
            return {"ok": False, "error": f"{session} already exists"}
        if not os.path.isdir(cwd):
            return {"ok": False, "error": f"folder {cwd} doesn't exist"}
        return {"ok": tmux.new_session(session, cwd, command)}
    if op == "eta":
        return asyncio.run(run_eta(session))
    return {"ok": False, "error": f"unknown op {op!r}"}


async def run_eta(session: str) -> dict:
    """Ask the session for a time estimate and store the answer in its state file."""
    from . import eta

    info = state.load(session)
    sid, cwd = info.get("session_id"), info.get("cwd")
    if not sid or not cwd:
        return {"ok": False, "error": "session id / folder unknown"}
    with state.edit(session) as s:
        s["eta_asked_at"] = time.time()
    result = await eta.ask(sid, cwd, info.get("working_since") or time.time())
    if tmux.session_exists(session):
        with state.edit(session) as s:
            s.update(result)
            if result.get("eta_minutes") is not None:
                s["eta_at"] = time.time()
    return {"ok": result.get("eta_minutes") is not None, **result}


def main(args: list[str]) -> None:
    if args[:1] == ["serve"]:
        serve(int(args[1]) if len(args) > 1 else 15)
    elif args[:1] == ["rpc"] and len(args) == 2:
        try:
            result = rpc(json.loads(args[1]))
        except Exception as e:  # noqa: BLE001 - report, don't traceback over ssh
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        print(json.dumps(result))
    elif args[:1] == ["export"] and len(args) == 2:
        data = export_session(args[1])
        if data is None:
            sys.exit(f"no conversation {args[1]} here")
        sys.stdout.buffer.write(data)
    elif args[:1] == ["import"] and len(args) == 2:
        error = import_session(args[1], sys.stdin.buffer.read())
        print(json.dumps({"ok": False, "error": error} if error else {"ok": True}))
