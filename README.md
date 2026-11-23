# claude-manager

A small TUI for keeping an eye on Claude Code sessions running in tmux.

Each `claude-<name>` tmux session gets a row; the highlighted row expands to show
the last few lines of Claude's most recent response.

| Color  | Meaning                                              |
|--------|------------------------------------------------------|
| blue   | working                                              |
| red    | needs input (permission prompt or a question)        |
| yellow | done, you haven't looked yet                         |
| green  | done, you've looked (attached / switched / focused)  |
| grey   | no data yet (session started before install)        |

## Install

Requires tmux ≥ 3.2, Python ≥ 3.10 and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+<repo-url>     # or: uv tool install -e .   from a checkout
claude-manager install
```

`claude-manager install` is idempotent and:

- adds hooks to `~/.claude/settings.json` that run `cm-hook` (backup saved once as
  `settings.json.bak-claude-manager`)
- renders `claude_manager/tmux.conf.in` to `~/.config/claude-manager/tmux.conf` and adds a
  marked `source-file` block to your tmux config, then loads it into the running server.

`claude-manager uninstall` reverses both.

## Usage

Run each Claude session in its own tmux session named `claude-<name>`, with Claude in the first
pane:

```bash
tmux new -s claude-myproject claude
```

Then press **prefix + C** from any tmux session to open the manager (it starts in a session
named `cm` if it isn't already running).

| Key            | Action                          |
|----------------|---------------------------------|
| ↑ / ↓ (j / k)  | move                            |
| enter / → / l  | switch to the session           |
| q              | quit                            |
| prefix + L     | (tmux) back to the last session |

## How it works

`cm-hook` runs on Claude Code hook events (`UserPromptSubmit`, `Stop`, `Notification`,
`PreToolUse`/`PostToolUse`, …) and writes one JSON file per tmux session to
`~/.claude/manager/state/`. tmux hooks call `cm-hook --checked <session>` when you look at a
session. The TUI polls tmux and those files once a second.

Known gap: pressing Esc to interrupt Claude doesn't fire a hook, so the session stays blue until
the next prompt.
