# Security Policy

## Supported Versions

Only the latest release receives security fixes.

## Reporting a Vulnerability

Do **not** open a public GitHub issue for security vulnerabilities.

Report privately via GitHub's [Security Advisories](https://github.com/iM3SK/cc-aio-mon/security/advisories/new) feature. Include:

- Description of the vulnerability
- Steps to reproduce
- Potential impact

You will receive a response within 72 hours. If confirmed, a fix will be released as soon as possible.

## Scope

**In scope:**
- `monitor.py`, `transcripts.py`, `statusline.py`, `shared.py`, `update.py`, `pulse.py`
- `check-requirements.ps1`, `check-requirements.sh`
- Setup documentation under `docs/`
- CI workflows under `.github/workflows/`

**Out of scope:**
- Claude Code CLI itself — report to [anthropics/claude-code](https://github.com/anthropics/claude-code)
- Python standard library — report to the [Python Security Response Team](https://www.python.org/dev/security/)
- GitHub Actions runners and the GitHub platform — report to [GitHub](https://github.com/security)
- Third-party packages pinned in `.github/workflows/requirements-bandit.txt` — report upstream to the respective maintainers

## Security Model

CC AIO MON reads session data from Claude Code via stdin and writes snapshots to a local temp directory. The `update.py --apply` command fast-forwards the checkout with `git merge --ff-only <commit>` as a subprocess only when explicitly requested. The `pulse.py` module performs outbound HTTPS requests to Anthropic's public status endpoints (see below) — **no credentials, no API keys, no user data** are transmitted.

**Outbound network (pulse.py):**

- `GET https://status.claude.com/api/v2/summary.json` — public status page JSON (every 30 s)
- `GET https://api.anthropic.com/v1/messages` — unauthenticated liveness probe; expects 401/405, a 5xx answer counts as a failure (every 30 s)
- Request body: none. The only header set by the project is `User-Agent: cc-aio-mon-pulse/<version> (+https://github.com/iM3SK/cc-aio-mon)`; Python adds the technical ones (`Host`, `Accept-Encoding: identity`, `Connection: close`).
- Response size capped at 512 KB; socket timeouts 4–5 s.
- Opt-out: set `CC_AIO_MON_NO_PULSE=1` to disable the background worker entirely.

### Monitored Surfaces

- **statusLine JSON input** (stdin) — size-capped (1 MB), parse-error bounded.
- **Session IDs** — regex-validated (`^[a-zA-Z0-9_\-]{1,128}$`), reserved names (`rls`, `stats`, `pulse`, `fable-refresh-settings`) blocked.
- **transcript_path** (statusline JSON) — containment-checked: `~/.claude/projects/` itself must be a real directory, and the transcript must be a regular file inside it; symlinks/junctions are rejected. (added 2026-04; root validation tightened 2026-05)
- **Transcript content** (read-only, `~/.claude/projects/`) — per-file 1 GiB cap, read line by line; larger files are skipped and counted on screen; model IDs sanitized before terminal render. (added 2026-04)
- **Session registry** (read-only, `~/.claude/sessions/<pid>.json`) — at most 64 records of 64 KB, regular files only; tells which sessions Claude Code still has open.
- **File I/O** — confined to `$TMPDIR/claude-aio-monitor/` (writes) and `~/.claude/projects/`, `~/.claude/sessions/`, `~/.claude.json` and `~/.claude/cc-aio-mon-projects.json` (reads; `$CLAUDE_CONFIG_DIR` when set). `~/.claude.json` is read size-capped for the usage cache only (FBL, limits of desktop app sessions); `cc-aio-mon-projects.json` is the user's own opt-in PRJ config, read by the statusline only when it exists and is a regular file, capped at 64 KB; `.credentials.json` and OAuth tokens are never read. Transcripts behind the session cost (desktop app, cost breakdown, their subagents) are read incrementally, up to 1 GiB per file and 16 MiB per poll; the background TDY / WEK scan reads the last 7 days of sessions without a statusline history the same way. Atomic writes via `NamedTemporaryFile` + `Path.replace`.
- **Subprocess** — `git` (`shell=False`, list args, `GIT_TERMINAL_PROMPT=0`, bounded timeouts that also end git's child processes, minimal env whitelist incl. the SSH agent variables, credentials in remote URLs hidden in messages, added 2026-04; never `--no-verify` / `--force`), plus the optional usage refresher: `statusline.py --refresh-fable` (same interpreter, detached; started by the statusline for FBL and by the monitor for desktop app sessions) which runs the user's `claude -p` with hooks and session persistence disabled, so Claude Code itself contacts Anthropic with the user's login. Disable with `CC_AIO_MON_FABLE_REFRESH_SEC=0`.
- **Network** — Pulse: `status.claude.com` + `api.anthropic.com` HTTPS GET, no auth, bounded size (512 KB) + timeout (5 s). Update: git fetch origin main (HTTPS or SSH, configurable by user's git remote).

Opt-out env vars: `CC_AIO_MON_NO_PULSE=1`, `CC_AIO_MON_NO_UPDATE_CHECK=1`, `CC_AIO_MON_FABLE_REFRESH_SEC=0`. All three together stop every outbound request.

Key protections:

- Session ID validated against `[a-zA-Z0-9_-]{1,128}` — prevents path traversal
- All JSON fields sanitized before terminal output — prevents escape injection
- Atomic writes via `NamedTemporaryFile` + `Path.replace()` — prevents partial reads
- File size limits on all reads (1 MB JSON/source files, the last 2 MB of a JSONL history, 10 MB cross-session, 1 GiB transcripts, streamed, 512 KB pulse response, 1 MB `pulse.jsonl`, 64 KB `cc-aio-mon-projects.json`) — prevents memory exhaustion
- Symlink and NTFS junction rejection on temp data directory — `lstat()` + `S_ISDIR` verification with `FILE_ATTRIBUTE_REPARSE_POINT` check on Windows. Defends against TOCTOU races between mkdir and validation.
- Temp directory created with `0o700` permissions where supported; on Unix a directory owned by another user is neither read nor written
- Update guards (`update.py` and the monitor's update manager): pinned origin, dirty tree, wrong branch, detached HEAD, divergence, downgrade; `update.py` also checks the Python version. Both install exactly the commit whose version and changes they have shown
- `pulse.py` sends its requests through a module-local `urllib` opener (`build_opener(ProxyHandler({}))`), so proxy environment variables are ignored, and keeps default CA verification (no `ssl._create_unverified_context`); errors are caught by specific type, never broadly suppressed in probe logic
- **(v1.12.0)** Both `monitor.py` (interactive TUI) AND `update.py --apply` (CLI updater) acquire the same singleton OS-level lock (`shared.acquire_singleton_lock` — `fcntl.flock` on Unix, `msvcrt.locking` on Windows) on `$TMPDIR/claude-aio-monitor/monitor.lock`. Prevents two concurrent dashboards from racing on shared snapshot reads and crash-log writes, AND prevents `update.py --apply` from rewriting `.py` files while monitor's threads still hold open references. `monitor.py --list` mode is exempt (one-shot, non-interactive read)
- **(v1.12.0; extended v1.12.2)** `monitor-crash.log` rotated to `.log.1` via `shared.rotate_crash_log` — bounds disk growth across repeated crash cycles. Since v1.12.2 `_install_crash_logger` calls it with `always=True` so the previous traceback is preserved even when both crashes are under 1 MB (two crashes in quick succession can no longer overwrite each other)
- **(v1.12.0)** File-IPC schema tagged with `shared.SCHEMA_VERSION` (currently `1`) — statusline writes the field on every snapshot + history entry; monitor reads via `dict.get()` and `monitor.load_state()` refuses a snapshot tagged with a newer version than it understands
- **(v1.12.0)** Post-update syntax check unified in `shared.check_syntax_after_pull` — single canonical loop iterated by both `update.py --apply` (CLI) and `monitor.py:_apply_update_worker` (TUI background thread). A regression-guard test fails if either consumer reintroduces the parallel implementation

## See also

- [README.md](../README.md) — feature overview and architecture
- [NOTICE](../NOTICE.md) — legal notice and affiliation disclaimer
- [CHANGELOG.md](../CHANGELOG.md) — release history
