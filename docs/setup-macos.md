# Setup — macOS

> **Python command:** This guide uses `python3`. If your system only has `python` (no `python3`), replace every `python3` in the commands below with `python`. Run `check-requirements.sh` to see which command is detected on your machine.

## Requirements

- **Python 3.8+** — `python3 --version` to check
- **Claude Code CLI** with statusline support
- **Truecolor terminal** — Terminal.app (macOS 26+), iTerm2, Kitty, or Alacritty
- **Git** — included with Xcode Command Line Tools

## Step 1 — Verify Python

```bash
python3 --version
```

If missing:

```bash
# Homebrew
brew install python

# or download from python.org
open https://www.python.org/downloads/
```

## Step 2 — Clone

```bash
git clone https://github.com/iM3SK/cc-aio-mon.git ~/.cc-aio-mon
```

## Step 3 — Configure statusLine

Add to `~/.claude/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 \"/Users/yourname/.cc-aio-mon/statusline.py\""
  }
}
```

Replace `/Users/yourname` with your actual home path (`echo $HOME`). Keep the escaped quotes (`\"`) around the path: without them a space in it breaks the command.

**If `settings.json` already has other settings**, add only the `statusLine` key — do not overwrite the file. The file must remain valid JSON.

## Step 4 — Launch the dashboard

```bash
python3 ~/.cc-aio-mon/monitor.py
```

Optional alias — add to your shell config (`~/.zshrc` for zsh, `~/.bash_profile` for bash):

```bash
alias mon='python3 ~/.cc-aio-mon/monitor.py'
```

## Requirements check (optional)

[check-requirements.sh](../check-requirements.sh) is an optional read-only script that verifies your system has Python, Git, and Claude Code CLI installed. It makes no changes to your system.

Run from the repo directory:

```bash
cd ~/.cc-aio-mon
bash check-requirements.sh
```

If all checks pass, continue with the manual setup above. If something is missing, install it and re-run the script.

## Updating

To update to the latest version:

```bash
cd ~/.cc-aio-mon
python3 update.py             # check only
python3 update.py --apply     # check + apply (quit the monitor first)
```

Quit the monitor before `--apply` (the update refuses to run next to it) and start it again afterwards. Claude Code does not need a restart. See [README — Updating](../README.md#updating) for full details.

## Troubleshooting

**Statusline not appearing**
- Use an absolute path in escaped quotes: `"command": "python3 \"/Users/you/.cc-aio-mon/statusline.py\""`.
- The statusline does not run in the Claude desktop app; its sessions appear in the monitor's DESKTOP APP section instead.
- After changing the command, restart Claude Code to pick up the new settings.

**Monitor shows "Waiting for Claude Code session..."**
- Check `statusLine.command` in `~/.claude/settings.json`.
- Verify temp files appear after a Claude Code event: `$TMPDIR/claude-aio-monitor/`

  > Note: on macOS `$TMPDIR` resolves to a per-user path like `/var/folders/.../T/`, not `/tmp`.
- Test: `echo '{"context_window": {"used_percentage": 42}}' | python3 ~/.cc-aio-mon/statusline.py`

**Raw escape codes or wrong colors**
- Terminal.app supports truecolor since macOS 26. On an older macOS use iTerm2, Kitty or Alacritty.
- Test: `python3 -c "print('\033[38;2;163;190;140mGREEN\033[0m')"` prints a soft green word.
- On a light background set `CC_AIO_MON_THEME=light`.

**`python3` not found after brew install**
- Run `brew link python` or use the full path: `/opt/homebrew/bin/python3`.

## Outbound network

The Anthropic Pulse worker (`p` in the dashboard) performs unauthenticated HTTPS requests every 30 s to:

- `status.claude.com` — public status JSON
- `api.anthropic.com` — liveness probe (expects 401/405; a 5xx answer counts as a failure)

No credentials, no user data, no request body is sent. If you are behind a restrictive firewall, disable the worker with `CC_AIO_MON_NO_PULSE=1`. Two more things use the network, each with its own switch: the hourly release check (`git fetch` from GitHub) and the usage refresher, which starts your own `claude` command (it contacts Anthropic with your login) for the FBL row and the limits of desktop app sessions. For zero outbound traffic, disable all three:

```bash
CC_AIO_MON_NO_PULSE=1 CC_AIO_MON_NO_UPDATE_CHECK=1 CC_AIO_MON_FABLE_REFRESH_SEC=0 python3 monitor.py
```

The statusline starts the refresher too: add `"CC_AIO_MON_FABLE_REFRESH_SEC": "0"` to the `env` block of Claude Code's `settings.json`.

## CI status

CC AIO MON is CI-tested on macOS with **Python 3.12** only. Ubuntu covers 3.8, 3.10, 3.11, 3.12, 3.13, and 3.14. Python 3.8/3.10/3.11 on macOS are not CI-tested — the project targets Python 3.8+ but relies on the Ubuntu matrix to catch older-version regressions.
