# Setup — Windows

## Requirements

- **Python 3.8+** with Python Launcher (`py`) — [python.org](https://www.python.org/downloads/) or `winget install Python.Python.3.12`
- **Windows Terminal** — recommended (truecolor ANSI support); [install from Microsoft Store](https://aka.ms/terminal) or `winget install Microsoft.WindowsTerminal`
- **Claude Code CLI** with statusline support
- **Git** — `winget install Git.Git` if missing

> The built-in `python` command on a fresh Windows 11 install opens Microsoft Store, not Python. This guide uses the `py` launcher which is bundled with the official Python installer and always works. Run `py --version` to verify.

## Step 1 — Verify Python

```powershell
py --version
```

If this fails, install Python via winget:

```powershell
winget install Python.Python.3.12
```

Then reopen the terminal and re-run `py --version`.

## Step 2 — Clone

```powershell
git clone https://github.com/iM3SK/cc-aio-mon.git "$env:USERPROFILE\.cc-aio-mon"
```

## Step 3 — Configure statusLine

Open `%USERPROFILE%\.claude\settings.json` (create the file if it doesn't exist). Add the following block — replace `<your-username>` with your actual Windows username:

```json
{
  "statusLine": {
    "type": "command",
    "command": "py \"C:/Users/<your-username>/.cc-aio-mon/statusline.py\""
  }
}
```

**If `settings.json` already has other settings**, add only the `statusLine` key — do not overwrite the file. The file must remain valid JSON.

Use forward slashes in the path and keep the escaped quotes (`\"`) around it: without them a space in the user name breaks the command. On Windows, Claude Code runs the command through Git Bash when it is installed and through PowerShell otherwise; `py` works in both. Do not wrap the command in `bash -c '...'`: without Git Bash, `bash` from PowerShell is WSL, where `py` does not exist.

**Tip:** to print the exact `command` line for your machine, run:

```powershell
$p = "$env:USERPROFILE\.cc-aio-mon\statusline.py" -replace '\\', '/'
Write-Host ('"command": "py \"' + $p + '\""')
```

The statusline runs only in Claude Code in a terminal. Sessions in the Claude desktop app have no statusline; the monitor reads them from their transcripts (see [README — Desktop app sessions](../README.md#desktop-app-sessions)).

## Step 4 — Launch the dashboard

Open a **new Windows Terminal window**:

```powershell
py "$env:USERPROFILE\.cc-aio-mon\monitor.py"
```

Optional alias — add to `$PROFILE` (PowerShell profile):

```powershell
function mon { py "$env:USERPROFILE\.cc-aio-mon\monitor.py" @args }
```

## Requirements check (optional)

[check-requirements.ps1](../check-requirements.ps1) is an optional read-only script that verifies Python 3.8+ (`py` launcher) and Git, and reports whether the Claude Code CLI is on `PATH` (needed only for the statusline). It makes no changes to your system and exits with code 1 when a requirement is missing.

Run from the repo directory:

```powershell
cd "$env:USERPROFILE\.cc-aio-mon"
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\check-requirements.ps1
```

If all checks pass, continue with the manual setup above. If something is missing, install it and re-run the script.

## Updating

To update to the latest version:

```powershell
cd "$env:USERPROFILE\.cc-aio-mon"
py update.py                  # check only
py update.py --apply          # check + apply (quit the monitor first)
```

Quit the monitor before `--apply` (the update refuses to run next to it) and start it again afterwards. Claude Code does not need a restart. See [README — Updating](../README.md#updating) for full details.

## Troubleshooting

**Statusline not appearing**
- Use `"command": "py \"C:/Users/you/.cc-aio-mon/statusline.py\""` with forward slashes and the escaped quotes around the path.
- A `bash -c '...'` wrapper fails when Git Bash is not installed: Claude Code then runs the command in PowerShell, where `bash` is WSL and has no `py`.
- The statusline does not run in the Claude desktop app; its sessions appear in the monitor's DESKTOP APP section instead.

**`py` not found**
- Reinstall Python from [python.org](https://www.python.org/downloads/). Check "Install Python Launcher" during setup.
- After install, reopen the terminal.

**Monitor shows "Waiting for Claude Code session..."**
- Verify `statusLine.command` path in `%USERPROFILE%\.claude\settings.json`.
- Check that temp files appear after a Claude Code event: `%TEMP%\claude-aio-monitor\`
- Test statusline directly (run from any directory): `'{"context_window": {"used_percentage": 42}}' | py "$env:USERPROFILE\.cc-aio-mon\statusline.py"`

**Garbled output or missing colors**
- Windows Terminal is recommended. The classic console window (cmd.exe, PowerShell) shows truecolor too since Windows 10 version 1703; older builds do not.
- Test color support: `py -c "print('\033[38;2;163;190;140mGREEN\033[0m')"` prints a soft green word.
- On a light background set `CC_AIO_MON_THEME=light`.

**Diacritics show as `Ĺĺ` / `ĂĄ` / `Ăľ` mojibake**
- `monitor.py` already switches the console output code page to UTF-8 (CP 65001) on startup and restores it on exit. If you still see mojibake, you are likely either (a) on a Windows version that does not honour `SetConsoleOutputCP` from Python (rare), or (b) viewing the screen of a `monitor.py` instance started **before** v1.12.1 — quit (`q`) and relaunch.
- Diacritics in **session names / titles** are handled on the input side too: `statusline.py` reads Claude Code's stdin JSON as UTF-8 bytes rather than the locale code page, so accented `session_name` / auto-titles survive even when Claude Code's subprocess environment lacks `PYTHONUTF8=1` (fixed in v1.12.1). If an older session still shows a garbled title, switch session (`s`) to re-read a fresh snapshot.
- Manual fallback: `chcp 65001` before launching, or enable the system-wide UTF-8 locale (Settings → Time & Language → Language & region → Administrative language settings → "Beta: Use Unicode UTF-8 for worldwide language support").

**Raw escape codes visible**
- Same fix — use Windows Terminal. The monitor checks `isatty()` and `TERM=dumb` on startup.

**Keyboard not responding**
- The terminal window must have focus (`msvcrt.getch()` requirement).
- Fallback: `Ctrl+C` to exit.

**`settings.json` path not found**

Creates the file only when it is missing; existing settings stay unchanged:

```powershell
$s = "$env:USERPROFILE\.claude\settings.json"
New-Item -Path (Split-Path $s) -ItemType Directory -Force | Out-Null
if (-not (Test-Path -LiteralPath $s)) { New-Item -Path $s -ItemType File -Value '{}' }
```

## Outbound network

The Anthropic Pulse worker (`p` in the dashboard) performs unauthenticated HTTPS requests every 30 s to:

- `status.claude.com` — public status JSON
- `api.anthropic.com` — liveness probe (expects 401/405; a 5xx answer counts as a failure)

No credentials, no user data, no request body is sent. If you are behind a restrictive firewall, disable the worker with `CC_AIO_MON_NO_PULSE=1`. Two more things use the network, each with its own switch: the hourly release check (`git fetch` from GitHub) and the usage refresher, which starts your own `claude` command (it contacts Anthropic with your login) for the FBL row and the limits of desktop app sessions. For zero outbound traffic, disable all three:

```powershell
$env:CC_AIO_MON_NO_PULSE = "1"
$env:CC_AIO_MON_NO_UPDATE_CHECK = "1"
$env:CC_AIO_MON_FABLE_REFRESH_SEC = "0"
py monitor.py
```

The statusline starts the refresher too: add `"CC_AIO_MON_FABLE_REFRESH_SEC": "0"` to the `env` block of Claude Code's `settings.json`.

## CI status

CC AIO MON is CI-tested on Windows with **Python 3.12** only. Ubuntu covers 3.8, 3.10, 3.11, 3.12, 3.13, and 3.14. Python 3.8/3.10/3.11 on Windows are not CI-tested — the project targets Python 3.8+ but relies on the Ubuntu matrix to catch older-version regressions.
