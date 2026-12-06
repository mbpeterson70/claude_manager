"""Discover directories and past Claude sessions (for the n / r pickers)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
SKIP_DIRS = {
    "node_modules", "__pycache__", "venv", "env", "build", "install", "log", "dist",
    "target", "site-packages", "snap",
}
_CWD_RE = re.compile(r'"cwd":"((?:[^"\\]|\\.)*)"')
_TS_RE = re.compile(r'"timestamp":"([^"]+)"')


def mangle(path: str) -> str:
    """How Claude Code names a project's folder under ~/.claude/projects."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _cwd_of(transcript: Path) -> str | None:
    try:
        with open(transcript, "rb") as f:
            head = f.read(256 * 1024).decode("utf-8", errors="replace")
    except OSError:
        return None
    m = _CWD_RE.search(head)
    return json.loads(f'"{m.group(1)}"') if m else None


def recent_project_dirs() -> list[str]:
    """Directories Claude has been used in, most recently used first."""
    found: dict[str, float] = {}
    if not PROJECTS.is_dir():
        return []
    for proj in PROJECTS.iterdir():
        try:
            transcripts = sorted(proj.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for t in transcripts[:3]:  # newest few, in case one lacks a cwd
            cwd = _cwd_of(t)
            if cwd and os.path.isdir(cwd):
                found[cwd] = max(found.get(cwd, 0), t.stat().st_mtime)
                break
    return sorted(found, key=found.get, reverse=True)


def walk_dirs(roots: list[str], max_depth: int, limit: int = 50_000) -> list[str]:
    """All non-hidden directories under roots, breadth-first, up to max_depth."""
    out: list[str] = []
    frontier = [(os.path.expanduser(r), 0) for r in roots]
    while frontier and len(out) < limit:
        nxt = []
        for path, depth in frontier:
            try:
                with os.scandir(path) as it:
                    for e in it:
                        if e.name.startswith(".") or e.name in SKIP_DIRS:
                            continue
                        if e.is_dir(follow_symlinks=False):
                            out.append(e.path)
                            if depth + 1 < max_depth:
                                nxt.append((e.path, depth + 1))
            except OSError:
                continue
        frontier = nxt
    return out


def fuzzy_score(query: str, path: str) -> float | None:
    """fzf-ish score: every space-separated term must be a subsequence of the path."""
    p = path.lower()
    base_start = p.rstrip("/").rfind("/") + 1
    total = 0.0
    for term in query.lower().split():
        pos, prev, score = 0, -2, 0.0
        for ch in term:
            i = p.find(ch, pos)
            if i < 0:
                return None
            score += 1
            if i == prev + 1:
                score += 3
            if i == 0 or p[i - 1] in "/-_. ":
                score += 2
            prev, pos = i, i + 1
        if prev >= base_start:
            score += 4  # match ends in the last path component
        if term in p[base_start:]:
            score += 6  # exact substring of the folder name
        total += score
    return total - len(p) * 0.02


@dataclass
class PastSession:
    session_id: str
    title: str  # custom name, or first prompt if unnamed
    named: bool
    mtime: float


def sessions_in(directory: str, limit: int = 40) -> list[PastSession]:
    """Past Claude sessions started in `directory`, newest first."""
    folder = PROJECTS / mangle(directory)
    if not folder.is_dir():
        return []
    transcripts = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for t in transcripts[:limit]:
        title, prompt = None, None
        try:
            with open(t, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"custom-title"' in line:
                        try:
                            title = json.loads(line).get("customTitle") or title
                        except ValueError:
                            pass
                    elif prompt is None and '"type":"user"' in line:
                        prompt = _user_text(line)
        except OSError:
            continue
        if title is None and prompt is None:
            continue  # empty / aborted session
        out.append(PastSession(t.stem, title or prompt or "", title is not None, t.stat().st_mtime))
    return out


def _user_text(line: str) -> str | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if entry.get("isMeta") or entry.get("isSidechain"):
        return None
    content = entry.get("message", {}).get("content")
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
    if not isinstance(content, str) or not content.strip() or content.lstrip().startswith("<"):
        return None
    return " ".join(content.split())[:80]


# ------------------------------------------------------------------ recent (not running) sessions

@dataclass
class RecentSession:
    session_id: str
    title: str  # custom name > tmux name it last ran under > first prompt
    named: bool
    cwd: str | None
    tmux_name: str | None  # e.g. "claude-foo", if the manager has seen it
    last_prompt_at: float | None
    last_attached_at: float | None
    last_reply: str


def _iso(ts: str | None) -> float | None:
    from datetime import datetime

    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() if ts else None
    except ValueError:
        return None


def _scan(transcript: Path) -> tuple[str | None, str | None, float | None]:
    """(custom title, first prompt, time of last real prompt) from one transcript."""
    title = first = None
    last_at = None
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"custom-title"' in line:
                    try:
                        title = json.loads(line).get("customTitle") or title
                    except ValueError:
                        pass
                elif '"type":"user"' in line and (text := _user_text(line)):
                    first = first or text
                    try:
                        last_at = _iso(json.loads(line).get("timestamp")) or last_at
                    except ValueError:
                        pass
    except OSError:
        pass
    return title, first, last_at


def recent_sessions(exclude_ids: set[str], limit: int = 15) -> list[RecentSession]:
    """Most recently active Claude sessions that aren't running, newest activity first."""
    from . import history  # (history imports state, which is fine; avoid import at module load)
    from .hook import last_assistant_text

    hist = history.load()
    candidates = []
    for t in PROJECTS.glob("*/*.jsonl") if PROJECTS.is_dir() else []:
        if t.stem in exclude_ids:
            continue
        h = hist.get(t.stem, {})
        try:
            mtime = t.stat().st_mtime
        except OSError:
            continue
        candidates.append((max(mtime, h.get("last_attached_at") or 0), t, h))
    candidates.sort(key=lambda c: c[0], reverse=True)

    out: list[RecentSession] = []
    for _, t, h in candidates:
        title, first, last_prompt = _scan(t)
        if not (title or first):
            continue  # empty / aborted session
        tmux_name = h.get("tmux")
        short_tmux = tmux_name.removeprefix("claude-") if tmux_name else None
        out.append(RecentSession(
            session_id=t.stem,
            title=title or short_tmux or first or "",
            named=bool(title or short_tmux),
            cwd=h.get("cwd") or _cwd_of(t),
            tmux_name=tmux_name,
            last_prompt_at=h.get("last_prompt_at") or last_prompt,
            last_attached_at=h.get("last_attached_at"),
            last_reply=last_assistant_text(str(t)),
        ))
        if len(out) >= limit * 2:  # extra so the other sort order still has enough
            break
    return out


def last_used(s: RecentSession) -> float:
    return max(s.last_prompt_at or 0, s.last_attached_at or 0)


def sort_recent(sessions: list[RecentSession], by: str, limit: int) -> list[RecentSession]:
    """The `limit` most recently used, ordered by last use or by name."""
    top = sorted(sessions, key=last_used, reverse=True)[:limit]
    return sorted(top, key=lambda s: s.title.lower()) if by == "name" else top


_transcripts: dict[str, Path] = {}
_activity: dict[Path, tuple[tuple[float, int], float | None]] = {}  # path -> ((mtime, size), result)
ACTIVITY_TAIL_BYTES = 256 * 1024


def _last_timestamp(path: Path) -> float | None:
    """Time of the newest timestamped entry (messages, tool results, progress). Claude Code also
    appends untimestamped bookkeeping lines (mode, last-prompt, ...) while idle, so the file's
    mtime alone would say a session is active when it isn't."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_mtime, st.st_size)
    if (hit := _activity.get(path)) and hit[0] == key:
        return hit[1]
    found = None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - ACTIVITY_TAIL_BYTES))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        m = _TS_RE.search(line)
        if m and (found := _iso(m.group(1))):
            break
    if found is None and hit:
        found = hit[1]  # tail was all bookkeeping: keep what we knew
    _activity[path] = (key, found)
    return found


def last_activity(session_id: str | None, cwd: str | None = None) -> float | None:
    """When a Claude session (or one of its subagents) last recorded a message, or None if unknown.

    Time-estimate forks run with --no-session-persistence, so asking for an ETA doesn't count.
    """
    if not session_id:
        return None
    path = _transcripts.get(session_id)
    if not path or not path.exists():
        guess = PROJECTS / mangle(cwd) / f"{session_id}.jsonl" if cwd else None
        path = guess if guess and guess.exists() else next(PROJECTS.glob(f"*/{session_id}.jsonl"), None)
        if not path:
            return None
        _transcripts[session_id] = path
    times = [_last_timestamp(p) for p in (path, *path.with_suffix("").joinpath("subagents").glob("*.jsonl"))]
    return max((t for t in times if t), default=None)
