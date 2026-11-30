"""Time-remaining estimates: ask a throwaway fork of a Claude session how long it has left.

Runs `claude -p --resume <id> --fork-session --no-session-persistence`, which reads the session's
transcript, answers once, and saves nothing; the live session is never touched.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

PROJECTS_DIR = Path.home() / ".claude" / "projects"
TIMEOUT_S = 120

PROMPT = (
    "[Automated side question from a session-monitoring tool. Do not do any work and do not use "
    "any tools; just answer.] It is now {now}. You have been working on the current request for "
    "about {elapsed}. Roughly how many more minutes until you are completely finished, including "
    "any background jobs you are waiting on? Reply with exactly one line in this form:\n"
    "ETA: ~N min (reason, under 12 words)"
)

_ETA_RE = re.compile(
    r"ETA:\s*~?\s*(\d+(?:\.\d+)?)\s*(?:-\s*\d+(?:\.\d+)?\s*)?(h|hr|hrs|hours?|m|min|mins|minutes?|s|sec|secs|seconds?)\b",
    re.IGNORECASE,
)


def parse(text: str) -> tuple[float | None, str]:
    """('ETA: ~12 min (tests running)') -> (12.0, 'tests running')."""
    m = _ETA_RE.search(text)
    if not m:
        return None, text.strip()[:120]
    n, unit = float(m.group(1)), m.group(2).lower()
    minutes = n * 60 if unit.startswith("h") else n / 60 if unit.startswith("s") else n
    rest = text[m.end():].strip()
    reason = rest[1:-1] if rest.startswith("(") and rest.endswith(")") else rest
    return minutes, reason.strip()[:120]


def _session_model(session_id: str) -> str | None:
    """Model of the session's latest reply (asking with the same model keeps the prompt cache warm)."""
    for path in PROJECTS_DIR.glob(f"*/{session_id}.jsonl"):
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 256 * 1024))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"assistant"' not in line:
                continue
            try:
                model = json.loads(line).get("message", {}).get("model")
            except ValueError:
                continue
            if model and not model.startswith("<"):
                return model
    return None


def _fmt_elapsed(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m} minutes" if m < 120 else f"{m // 60} hours {m % 60} minutes"


async def ask(session_id: str, cwd: str, working_since: float | None) -> dict:
    """Returns state fields to store: eta_minutes/eta_reason on success, eta_error on failure."""
    prompt = PROMPT.format(
        now=time.strftime("%H:%M"),
        elapsed=_fmt_elapsed(time.time() - working_since) if working_since else "an unknown time",
    )
    cmd = [
        "claude", "-p", "--resume", session_id, "--fork-session", "--no-session-persistence",
        "--setting-sources", "",  # no hooks (don't trigger cm-hook) or user settings
        "--output-format", "json",
    ]
    if model := _session_model(session_id):
        cmd += ["--model", model]
    cmd.append(prompt)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            return {"eta_error": "timed out"}
    except OSError as e:
        return {"eta_error": f"couldn't run claude: {e}"}
    try:
        result = json.loads(out).get("result", "")
    except ValueError:
        return {"eta_error": (err.decode(errors="replace").strip() or "no output")[:120]}
    if proc.returncode != 0 or not result:
        return {"eta_error": (result or err.decode(errors="replace").strip() or "failed")[:120]}
    minutes, reason = parse(result)
    if minutes is None:
        return {"eta_error": f"unparsed reply: {reason}"}
    return {"eta_minutes": minutes, "eta_reason": reason, "eta_error": None}
