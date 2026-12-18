# claude-manager

A small TUI for keeping an eye on Claude Code sessions running in tmux.

> An independent community tool for Claude Code. Not affiliated with or endorsed by Anthropic.

Each `claude-<name>` tmux session gets a row; the panel underneath shows the start of
the highlighted session's most recent reply.

| Color  | Meaning                                              |
|--------|------------------------------------------------------|
| blue   | working                                              |
| red    | needs input (permission prompt or a question)        |
| yellow | done, you haven't looked yet                         |
| green  | done, you've looked (attached / switched / focused)  |
| grey   | no data yet (session started before install)        |

## Install

Requires tmux ≥ 3.2, Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+https://github.com/mbpeterson70/claude_manager.git   # or: uv tool install -e .   from a checkout
cm install
```

`cm install` is idempotent and:

- adds hooks to `~/.claude/settings.json` that run `cm-hook` (backup saved once as
  `settings.json.bak-claude-manager`)
- renders `claude_manager/tmux.conf.in` to `~/.config/claude-manager/tmux.conf` and adds a
  marked `source-file` block to your tmux config, then loads it into the running server.

`cm uninstall` reverses both.

## Usage

Run each Claude session in its own tmux session named `claude-<name>`, with Claude in the first
pane:

```bash
tmux new -s claude-myproject claude
```

Or press **n** in the manager. The manager always runs in a tmux session named `cm`: running `cm`
attaches to it (or switches to it, from inside tmux), starting it first if needed, and **prefix + C**
does the same from any tmux session. Quitting the manager (q) closes that session.

| Key            | Action                                                        |
|----------------|---------------------------------------------------------------|
| ↑ / ↓ (j / k)  | move                                                          |
| shift+↑/↓ (or K/J) | jump to the previous / next shown session that is blue, red or yellow (skips green and grey) |
| enter          | switch to the session                                         |
| → / l          | action menu for the highlighted session (all the keys below, plus Rename…: its pin and group move with it, and if Claude is idle at an empty prompt cm types `/rename <name>` into it so Claude's own session name matches) |
| ← / → on Hosts | pick a host; enter shows/hides its sessions, o shows only it |
| p              | pin / unpin (pinned sessions are listed first, under "Pinned"; a pin belongs to that session's host) |
| g              | move to group: Pinned, one of your groups, Other sessions, or a new group |
| enter on a group title | show / hide that group's sessions (hidden, it shows one status dot per session) |
| d              | close the session (kills its tmux session; asks first)        |
| ← / → on Sort  | sort every section by name or last used (prompt or attach)    |
| u              | mark a finished session unseen (back to yellow) to revisit later |
| t              | ask the highlighted session for a time estimate now           |
| m (or ↑ to ☰ Menu) | menu: settings (e.g. time estimates on/off), Search sessions by description, Reorder groups and Close all sessions |
| s (or /)       | find a session by name (fuzzy, running and Recent); enter selects its line, unfolding its group |
| n              | new session: pick a folder (fuzzy search, tab = tree), name it; ↑ from the top folder picks another host |
| r              | resume: pick a folder, then one of its past Claude sessions (on any host, as for n) |
| f              | fork the highlighted session into a new named session (it keeps the parent's pin and group) |
| q              | quit                                                          |
| prefix + L     | (tmux) back to the last session                               |

New sessions start a shell in the chosen folder and type the `claude …` command into it, so
quitting Claude leaves the tmux session open at a shell.

## Config

Optional, `~/.config/claude-manager/config.toml`:

```toml
preview_lines = 10      # lines from the start of the latest reply shown in the bottom panel
search_roots = ["~"]    # folders the n/r picker scans
search_depth = 4        # how deep below each root
eta_interval_minutes = 5      # re-ask working sessions for a time estimate this often
eta_first_after_seconds = 60  # first ask once a request has been running this long
eta_idle_minutes = 30         # stop asking once the session's transcript has been idle this long
recent_limit = 15             # how many not-running sessions the Recent section lists
search_model = "sonnet"       # model that picks the best matches in Search sessions by description
search_candidates = 15        # how many keyword hits (across hosts) it gets to look at
```

## How it works

`cm-hook` runs on Claude Code hook events (`UserPromptSubmit`, `Stop`, `Notification`,
`PreToolUse`/`PostToolUse`, …) and writes one JSON file per tmux session to
`~/.claude/manager/state/`. Sessions Claude Code has moved into its background daemon
(which run outside tmux) are matched by Claude session name: `<name>` → `claude-<name>`. tmux hooks call `cm-hook --checked <session>` when you look at a
session. The TUI polls tmux and those files once a second.

### Other machines (Hosts)

The **Hosts** row under the menu lists `local` plus any ssh hosts you add, then `all` (show every
host) and `manage…`. In manage you can tick hosts from `~/.ssh/config` (including `Include`d
files) or add a new `Host` block to it (backed up once to `config.bak-claude-manager`). The chosen
hosts and which are hidden are saved in `~/.config/claude-manager/prefs.json`. Pins belong to
the session's host: each machine's `~/.claude/manager/pins.json` lists its own pinned sessions,
pinning a remote session writes to that host, and same-named sessions on different hosts are
pinned separately (every manager showing a host sees the same pins for it). With more than one
host, each row shows its host next to the name; ● / ◌ / ✗ in the Hosts row means connected /
connecting / failed (the detail panel says why).

Each remote host needs:

- ssh login without a password prompt (keys or an agent; the manager uses `BatchMode`)
- tmux, Claude Code, and this tool installed there with `cm install` run (its hooks record status)

For each shown host the manager keeps one `ssh <host> cm serve` running, which streams that
machine's sessions as JSON when they change, plus a shared ssh control connection (sockets in
`~/.cache/claude-manager/ssh/`) so actions are quick. Attach, rename, pin, move to group, close, mark unseen, time
estimates, fork and Recent → resume all work on remote sessions; actions run through
`ssh <host> cm rpc …`. **n** and **r** start on this machine; press ↑ from the top folder to
reach the Host row and ←/→ to pick another host, whose folders and past sessions are then
listed (tab's tree browsing is for this machine only).

**Fork to another host** (→ on a session, with more than one host) copies the session's
conversation to another host and forks it there, so Claude keeps the whole conversation. It needs
the same folder path to exist on that host, and cm synced on both. Before forking it shows the git
branch, commit and changed-file count of the folder on each host. The new session keeps the
parent's pin and group, and starts with a note telling Claude that it moved and that files,
git state and running processes may differ there. Undo checkpoints, running processes and local
data stay behind. If that host has never opened the folder, Claude asks whether to trust it the
first time you attach.

**Keeping hosts up to date.** Each machine records where its cm checkout lives in
`~/.config/claude-manager/install.json` (written by `cm`, `cm serve` and `cm install`). Manage
shows each host's cm commit next to this machine's, and **⟳ Sync cm versions** runs, on every
ticked host: find its checkout (that file, or uv's install receipt for older installs),
`git pull --ff-only`, reinstall if `pyproject.toml` changed, and `cm install`. It deploys what's
committed and pushed, so manage warns when this machine has unpushed commits or uncommitted
changes. The host needs non-interactive git access to the repo (e.g. a GitHub ssh key there).

Enter on a remote session opens a local tmux session (`<host>_claude-<name>`, its status bar
hidden) running `ssh -t <host> tmux attach`. That's tmux inside tmux: your prefix goes to the
outer tmux, so **prefix + C** still brings you back to the manager. To send a key to the remote
tmux, press the prefix twice (e.g. prefix prefix d detaches the remote one, which also closes the
local wrapper). Entering a remote session again reconnects its wrapper, so it always shows the
session you picked even if the remote tmux client in it was switched elsewhere in the meantime.

The manager only ever switches the terminal that's showing it (`switch-client -c`); left to
itself, tmux would switch whichever client it judges most recent, which can be another terminal
or another manager's ssh view.

### Groups

Running sessions are listed in groups: **Pinned**, any groups you make, and **Other sessions**.
Press **g** on a session (or pick *Move to group…* from →) to move it to another group or to a new
one. Enter on a group's title hides or shows its sessions. Menu → **Reorder groups…** changes the
order (enter picks a group up, ↑/↓ moves it; or shift+↑/↓) and **d** deletes a group (its sessions
go back to Other sessions). With every session in Other, no titles are shown.

Groups belong to the session's host, like pins: each machine's `~/.claude/manager/groups.json`
records which of its sessions are in which group, moving a remote session writes to that host, and
every manager showing a host sees the same groups for it (a group first seen on a host is added
just above Other). Like pins, a re-created session with the same name goes back to its group.
Moving a session to Pinned pins it, moving it out unpins it, and a pinned session shows in Pinned
whatever its group. The order of groups and which are hidden belong to each manager, saved in
its `~/.config/claude-manager/prefs.json`. Deleting a group takes the sessions out of it on every
connected host; a host that isn't connected keeps it, so the group comes back when it connects.

### Recent sessions

Below the running sessions, **▸ Recent sessions** (enter to expand) lists Claude sessions that
aren't running, from every project under `~/.claude/projects`. Enter on one resumes it in a new
`claude-<name>` tmux session; `f` forks it. It shows the `recent_limit` most recently used, ordered by the sort bar. Prompt
and attach times are recorded in `~/.claude/manager/history.json`, which outlives the per-session
state files; sessions from before that existed fall back to their transcript's timestamps (and
have no attach time).

### Search sessions by description

Menu → **Search sessions by description…**: describe a past session in a few words, untick any
hosts you don't want searched (↓ to the Hosts line; all are ticked), and press enter. It's built
to be cheap:

1. One small Haiku call turns the description into short search stems (fragments, abbreviations,
   spellings with `_` / `-`).
2. Each host (`cm rpc` op `search` on remotes; no Claude involved) skips every transcript that
   doesn't contain a stem at all, then scores the rest on **your own messages** only (plus the
   title and folder) and sends back its best few with short excerpts around the matches.
3. One `search_model` call, with no tools, MCP servers, settings or default system prompt, reads
   just those excerpts (the `search_candidates` best across hosts) and picks up to five, each with a
   one-line reason.

So a search costs a few thousand tokens however long the sessions were. Enter on a match switches
to it if it's running, or resumes it in a new tmux session on its host. Remote hosts need an
up-to-date cm (sync them from Hosts → manage).

### Closing everything (e.g. before a reboot)

Menu → **Close all sessions…** lists every Claude session on this machine (only local ones, not
other hosts'). Tick the ones you want back (**All** at the top ticks everything), then choose the
last line: every `claude-*` tmux session is closed (with Claude and any shells it started) and cm
quits. The ticked sessions are saved to `~/.config/claude-manager/restore.json`, and the next
time cm starts it reopens each one under the same name and folder with
`claude --resume <id>`, then deletes the file. A session with no known conversation comes back
as a plain shell in its folder.

### Time estimates

For sessions that are working, the manager periodically runs
`claude -p --resume <id> --fork-session --no-session-persistence` and asks how long is left. The
fork reads the transcript, answers once and saves nothing, so the live session is never touched.
Each ask replays the whole conversation, so it can cost as much as a turn of that session; to keep
that bounded, it only re-asks when the session's transcript has changed since the last estimate,
and stops once nothing has happened for `eta_idle_minutes` (30). Sessions that are only waiting
on background shells (servers, watchers) aren't asked automatically; press `t` to ask one. The row
shows a countdown from the latest answer. Toggle it in the menu (saved to
`~/.config/claude-manager/prefs.json`). Estimates are Claude's guesses: decent for long jobs with
visible progress, loose for open-ended work.

A finished session that Claude is still waiting on background tasks for shows blue `bg ×N`.
Only *tracked* tasks count: at each `Stop` the hook reads (incrementally) which background tasks
were launched and never got a `<task-notification>`, and on Linux each live shell is matched to
its task through its output file (`/proc/<pid>/fd/1` → `tasks/<id>.output`). Leftover processes
Claude isn't tracking (e.g. `cmd &` / `nohup` children) are mentioned in the detail panel but
don't keep the session blue.

Known gap: pressing Esc to interrupt Claude doesn't fire a hook, so the session stays blue until
the next prompt.

## License

MIT, see [LICENSE](LICENSE).
