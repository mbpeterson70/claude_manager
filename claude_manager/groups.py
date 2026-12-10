"""Session groups: Pinned, your own named groups and Other sessions.

Which group a session is in belongs to its host, like pins: each machine's
~/.claude/manager/groups.json maps its own tmux session names to group names, remotes report
theirs in `cm serve`, and moving a remote session writes to that host (`cm rpc` op "group"). So
every manager showing a host sees the same groups for it. Like pins, entries aren't dropped when
a session closes, so re-creating a session with the same name puts it back in its group. A
pinned session is in Pinned whatever groups.json says.

How groups are ordered and which are hidden belongs to each manager: prefs["groups"] is the
order sections are shown in (built-ins included; groups first seen on a host are added just
above Other), prefs["groups_collapsed"] the ones whose sessions are hidden.
"""

from __future__ import annotations

import json
from typing import Iterable

from . import state

PINNED, OTHER = "@pinned", "@other"
TITLES = {PINNED: "Pinned", OTHER: "Other sessions"}
MAX_NAME = 30


# ------------------------------------------------------------------ membership (this host)

def _path():
    return state.STATE_DIR.parent / "groups.json"


def load_members() -> dict[str, str]:
    """This machine's {tmux session name: group name}."""
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if valid(v)} if isinstance(data, dict) else {}


def set_member(session: str, group: str | None) -> None:
    """Put a session in a named group, or (None) take it out of its group."""
    members = load_members()
    if group:
        members[session] = group
    else:
        members.pop(session, None)
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".groups.json.tmp")
    tmp.write_text(json.dumps(members, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def rename_member(session: str, new: str) -> None:
    """Carry a session's group over to its new name."""
    if group := load_members().get(session):
        set_member(session, None)
        set_member(new, group)


def valid(name: object) -> bool:
    return isinstance(name, str) and bool(name) and not name.startswith("@") and len(name) <= MAX_NAME


# ------------------------------------------------------------------ order (this manager's prefs)

def order(p: dict) -> list[str]:
    out: list[str] = []
    for g in p.get("groups") or []:
        if isinstance(g, str) and g not in out:
            out.append(g)
    if PINNED not in out:
        out.insert(0, PINNED)
    if OTHER not in out:
        out.append(OTHER)
    return out


def custom(p: dict) -> list[str]:
    return [g for g in order(p) if g not in TITLES]


def title(group: str) -> str:
    return TITLES.get(group, group)


def of(p: dict, member: str | None, pinned: bool) -> str:
    """Which section a session goes in, given its host's group for it."""
    if pinned:
        return PINNED
    return member if member in custom(p) else OTHER


def name_error(p: dict, name: str) -> str | None:
    """Why `name` can't be a new group's name, or None if it can."""
    if not name:
        return "Type a name."
    if name.startswith("@"):
        return "Names can't start with @."
    if len(name) > MAX_NAME:
        return f"At most {MAX_NAME} characters."
    taken = {title(g).lower() for g in order(p)} | {"pinned", "other"}
    if name.lower() in taken:
        return f"There's already a group called {name}."
    return None


def add(p: dict, group: str) -> bool:
    """Add a group to the order, just above Other sessions. True if it wasn't there."""
    groups = order(p)
    if group in groups:
        return False
    groups.insert(groups.index(OTHER), group)
    p["groups"] = groups
    return True


def learn(p: dict, names: Iterable[str]) -> bool:
    """Add groups seen on hosts to the order. True if any were new."""
    return any([add(p, g) for g in sorted(set(names)) if valid(g)])


def remove(p: dict, group: str) -> None:
    """Drop a group from the order (its sessions are moved out separately, on their hosts)."""
    p["groups"] = [g for g in order(p) if g != group]
    set_collapsed(p, group, False)


def move(p: dict, group: str, step: int) -> None:
    groups = order(p)
    i = groups.index(group)
    groups.insert(max(0, min(len(groups) - 1, i + step)), groups.pop(i))
    p["groups"] = groups


def collapsed(p: dict) -> set[str]:
    return set(p.get("groups_collapsed") or [])


def set_collapsed(p: dict, group: str, folded: bool) -> None:
    folds = collapsed(p)
    (folds.add if folded else folds.discard)(group)
    p["groups_collapsed"] = sorted(folds)
