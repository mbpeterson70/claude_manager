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
