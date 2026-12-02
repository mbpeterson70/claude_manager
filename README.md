# claude-manager

A small TUI for keeping an eye on Claude Code sessions running in tmux.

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

Or press **n** in the manager. Press **prefix + C** from any tmux session to open the manager (it starts in a session
named `cm` if it isn't already running).

| Key            | Action                                                        |
|----------------|---------------------------------------------------------------|
| ↑ / ↓ (j / k)  | move                                                          |
| enter          | switch to the session                                         |
| → / l          | action menu for the highlighted session (all the keys below)  |
| p              | pin / unpin (pinned sessions are listed first, under "Pinned") |
| d              | close the session (kills its tmux session; asks first)        |
| ← / → on Sort  | sort every section by name or last used (prompt or attach)    |
| u              | mark a finished session unseen (back to yellow) to revisit later |
| t              | ask the highlighted session for a time estimate now           |
| m (or ↑ to ☰ Menu) | settings menu (e.g. turn time estimates on/off)           |
| n              | new session: pick a folder (fuzzy search, tab = tree), name it |
| r              | resume: pick a folder, then one of its past Claude sessions   |
| f              | fork the highlighted session into a new named session         |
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
recent_limit = 15             # how many not-running sessions the Recent section lists
```

## How it works

`cm-hook` runs on Claude Code hook events (`UserPromptSubmit`, `Stop`, `Notification`,
`PreToolUse`/`PostToolUse`, …) and writes one JSON file per tmux session to
`~/.claude/manager/state/`. Sessions Claude Code has moved into its background daemon
(which run outside tmux) are matched by Claude session name: `<name>` → `claude-<name>`. tmux hooks call `cm-hook --checked <session>` when you look at a
session. The TUI polls tmux and those files once a second.

### Recent sessions

Below the running sessions, **▸ Recent sessions** (enter to expand) lists Claude sessions that
aren't running, from every project under `~/.claude/projects`. Enter on one resumes it in a new
`claude-<name>` tmux session; `f` forks it. It shows the `recent_limit` most recently used, ordered by the sort bar. Prompt
and attach times are recorded in `~/.claude/manager/history.json`, which outlives the per-session
state files; sessions from before that existed fall back to their transcript's timestamps (and
have no attach time).

### Time estimates

For sessions that are working (or waiting on background shells), the manager periodically runs
`claude -p --resume <id> --fork-session --no-session-persistence` and asks how long is left. The
fork reads the transcript, answers once and saves nothing, so the live session is never touched.
Each ask costs roughly $0.02–0.10 depending on conversation length (mostly cached reads). The row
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
