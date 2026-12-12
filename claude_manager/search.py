"""Search past sessions by description (Menu → Search sessions by description…).

Cheap by design, in three steps:
1. keywords(): one small Claude call turns the description into short search stems.
2. candidates(): on each host (`cm rpc` op "search" for remotes), no Claude at all: skip any
   transcript that doesn't contain a stem anywhere, then score the rest on the user's own prompts
   (plus title and folder) and keep the best few with short excerpts around the matches.
3. rank(): one Claude call, without tools or the default system prompt, reads just those excerpts
   and picks the sessions that match, saying why.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import tempfile
import time

from . import history, projects, state

TIMEOUT_S = 120
KEYWORD_MODEL = "haiku"
MAX_STEMS = 16
SNIPPET = 160  # characters of context per matching prompt
SNIPPETS_PER_SESSION = 4

SYSTEM = "You help find past Claude Code sessions. Answer with JSON only, no prose, no code fences."

KEYWORDS_PROMPT = """\
A user is looking for one of their past Claude Code sessions and describes it as:

{description}

List up to {n} short lowercase search strings to substring-match against the user's own messages in
those sessions. Prefer stems and fragments over whole words (e.g. "locali" not "localization"),
include common abbreviations, alternative spellings and related terms they might have typed, and
names written with _ or - instead of spaces. Leave out words that would match almost any session
(session, look, result, work, where, code...) and these host names, which only say where it ran:
{hosts}. Each string 2-20 characters.
Reply as a JSON array of strings."""

RANK_PROMPT = """\
A user is looking for one of their past Claude Code sessions and describes it as:

{description}

Below are candidate sessions found by keyword search, with excerpts of what the user typed in each.
Pick the sessions that plausibly match (at most {n}), best first; leave out ones that don't.
Reply as a JSON array of objects: {{"key": "<the candidate's key>", "why": "<under 20 words>"}}.

{candidates}"""


# ------------------------------------------------------------------ on each host (no Claude)

def _user_prompts(transcript) -> tuple[list[str], str | None, str | None, float | None]:
    """(the user's own messages, custom title, cwd, time of the last one) from one transcript."""
    prompts: list[str] = []
    title = cwd = None
    last_at = None
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"custom-title"' in line:
                try:
                    title = json.loads(line).get("customTitle") or title
                except ValueError:
                    pass
                continue
            if '"type":"user"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("isMeta") or entry.get("isSidechain"):
                continue
            cwd = cwd or entry.get("cwd")
            content = entry.get("message", {}).get("content")
            if isinstance(content, list):
                content = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
            if isinstance(content, str) and content.strip() and not content.lstrip().startswith("<"):
                prompts.append(" ".join(content.split()))
                last_at = projects._iso(entry.get("timestamp")) or last_at
    return prompts, title, cwd, last_at


def _snippet(text: str, start: int, end: int) -> str:
    lo = max(0, start - SNIPPET // 2)
    hi = min(len(text), end + SNIPPET // 2)
    return ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")


def _pattern(stem: str) -> re.Pattern:
    """Short stems (abbreviations like gt) only count as whole words, not inside others."""
    s = re.escape(stem)
    return re.compile(rf"(?<![a-z0-9]){s}(?![a-z0-9])" if len(stem) <= 3 else s)


def candidates(stems: list[str], limit: int = 8) -> list[dict]:
    """This machine's sessions that best match the stems, best first, with excerpts."""
    stems = [s.lower() for s in stems if s.strip()][:MAX_STEMS]
    if not stems or not projects.PROJECTS.is_dir():
        return []
    needles = [s.encode() for s in stems]
    patterns = {s: _pattern(s) for s in stems}
    hist = history.load()
    scored = []
    for t in projects.PROJECTS.glob("*/*.jsonl"):
        try:
            raw = t.read_bytes().lower()
        except OSError:
            continue
        if not any(n in raw for n in needles):  # the grep: most transcripts stop here
            continue
        try:
            prompts, title, cwd, last_at = _user_prompts(t)
        except OSError:
            continue
        if not prompts:
            continue
        h = hist.get(t.stem, {})
        where = " ".join(filter(None, [title, h.get("tmux"), cwd])).lower()
        lows = [p.lower() for p in prompts]
        counts = {s: sum(len(pat.findall(low)) for low in lows) + 3 * len(pat.findall(where))
                  for s, pat in patterns.items()}
        matched = [s for s, n in counts.items() if n]
        if not matched:
            continue
        # Distinct stems matter most; repeats add a little (log, so one pasted log doesn't win).
        score = len(matched) + sum(math.log1p(n) for n in counts.values()) / 4
        snippets = []
        for p, low in zip(prompts, lows):
            if m := next((m for s in matched if (m := patterns[s].search(low))), None):
                snippets.append(_snippet(p, m.start(), m.end()))
                if len(snippets) >= SNIPPETS_PER_SESSION:
                    break
        tmux_name = h.get("tmux")
        scored.append((score, {
            "session_id": t.stem,
            "title": title or (tmux_name or "").removeprefix(state.SESSION_PREFIX) or prompts[0][:80],
            "named": bool(title or tmux_name),
            "cwd": h.get("cwd") or cwd,
            "tmux_name": tmux_name,
            "running_as": state.find_by_session_id(t.stem),
            "last_prompt_at": h.get("last_prompt_at") or last_at,
            "last_attached_at": h.get("last_attached_at"),
            "matched": matched,
            "first": prompts[0][:SNIPPET],
            "last": prompts[-1][:SNIPPET],
            "snippets": snippets,
            "score": round(score, 2),
        }))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [c for _, c in scored[:limit]]


# ------------------------------------------------------------------ in the manager (Claude)

async def _ask(prompt: str, model: str) -> tuple[object | None, str | None]:
    """One tool-less, settings-less, unsaved Claude call. Returns (parsed JSON, error)."""
    cmd = ["claude", "-p", "--model", model, "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--no-session-persistence", "--system-prompt", SYSTEM,
           "--output-format", "json", prompt]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=tempfile.gettempdir(),  # no project's CLAUDE.md
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            return None, "timed out"
    except OSError as e:
        return None, f"couldn't run claude: {e}"
    try:
        result = json.loads(out).get("result", "")
    except ValueError:
        return None, (err.decode(errors="replace").strip() or "no output")[:200]
    match = re.search(r"[\[{].*[\]}]", result or "", re.S)
    try:
        return json.loads(match.group(0)), None
    except (AttributeError, ValueError):
        return None, f"unexpected reply: {(result or '')[:120]}"


def _plain_stems(description: str) -> list[str]:
    """Fallback stems: the description's longer words, cut to a stem."""
    words = re.findall(r"[a-z0-9]{4,}", description.lower())
    return list(dict.fromkeys(w[:7] for w in words))[:MAX_STEMS]


async def keywords(description: str, host_names: list[str]) -> tuple[list[str], str | None]:
    """Search stems for a description (the description's own words if Claude can't be asked)."""
    found, error = await _ask(KEYWORDS_PROMPT.format(description=description, n=MAX_STEMS,
                                                     hosts=", ".join(host_names)), KEYWORD_MODEL)
    hosts = {h.lower() for h in host_names}
    stems = [s.strip().lower() for s in found if isinstance(s, str) and 2 <= len(s.strip()) <= 20] \
        if isinstance(found, list) else []
    stems = [s for s in dict.fromkeys(stems) if s not in hosts]
    return (stems or _plain_stems(description))[:MAX_STEMS], error


def _describe(key: str, c: dict) -> str:
    used = max(c.get("last_prompt_at") or 0, c.get("last_attached_at") or 0)
    lines = [f"## key: {key}",
             f"title: {c.get('title')} | folder: {c.get('cwd')} | host: {c.get('host')} | "
             f"last used: {time.strftime('%Y-%m-%d', time.localtime(used)) if used else 'unknown'}",
             f"first message: {c.get('first')}"]
    lines += [f"- {s}" for s in c.get("snippets") or []]
    lines.append(f"latest message: {c.get('last')}")
    return "\n".join(lines)


async def rank(description: str, found: list[dict], model: str, n: int = 5) -> tuple[list[dict], str | None]:
    """Claude's pick of the candidates (each gets a "why"), best first. On failure, the keyword
    ranking with the error."""
    if not found:
        return [], None
    keyed = {str(i + 1): c for i, c in enumerate(found)}
    prompt = RANK_PROMPT.format(description=description, n=n,
                                candidates="\n\n".join(_describe(k, c) for k, c in keyed.items()))
    picks, error = await _ask(prompt, model)
    if not isinstance(picks, list):
        return found[:n], error or "unexpected reply"
    out = []
    for p in picks:
        if isinstance(p, dict) and (c := keyed.get(str(p.get("key")))) and c not in out:
            out.append({**c, "why": str(p.get("why") or "")})
    return out[:n], None
