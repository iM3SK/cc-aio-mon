# Configuration — environment variables

Authoritative catalog of every environment variable `cc-aio-mon` reads.
Every entry names the module and symbol that reads it.
If you add a new env var, add it here in the same commit.

---

## Naming convention

- **`CC_AIO_MON_*`** — prefix for project-wide toggles (feature switches,
  background workers, update source).
- **`CC_MON_*`** — dashboard display overrides: bar ceilings and the
  desktop-session context window.
- **`CLAUDE_STATUS_*` / `CLAUDE_WARN_*`** — legacy prefixes inherited from
  the v1.x line. Kept for backward compatibility; **do not introduce new
  vars under these prefixes**. If you need to add a threshold or feature
  flag, use `CC_AIO_MON_*`.
- Generic Unix/Windows / Python variables (`TMPDIR`, `HOME`, `TERM`,
  `COLUMNS`, `PYTHONUTF8`, …) keep their standard names — never re-prefix.

---

## Project-specific variables

### `CC_AIO_MON_NO_UPDATE_CHECK`

- **Type:** flag (`"1"` disables, anything else enables)
- **Default:** unset → release-check worker enabled
- **Read by:** `monitor.py` (`_rls_maybe_check`)
- **Effect:** disables the hourly background `git fetch` + remote-version
  poll that powers the `RLS` (Release Status) line and the update modal's
  "new version available" notification.
- **When to set:** offline use, slow / metered network, CI containers
  without git push access, integration tests that assert deterministic
  render output.

### `CC_AIO_MON_NO_PULSE`

- **Type:** flag (`"1"` disables, anything else enables)
- **Default:** unset → Pulse worker enabled
- **Read by:** `monitor.py` (`main`)
- **Effect:** suppresses the `pulse.py` background thread that probes
  `status.claude.com` + the Anthropic API ping endpoint. The Anthropic Pulse
  modal (key `p`; displays the `STB` stability metric and related indicators)
  still opens but receives no data and stays at `AWAITING DATA`.
- **When to set:** offline use, restricted egress, CI environments,
  privacy-sensitive setups that should not contact Anthropic. It does not
  stop the hourly release check or the usage refresher; for zero outbound
  traffic also set `CC_AIO_MON_NO_UPDATE_CHECK=1` and
  `CC_AIO_MON_FABLE_REFRESH_SEC=0`.

### `CC_AIO_MON_THEME`

- **Type:** string (`light`, any case; anything else means dark)
- **Default:** unset → dark palette
- **Read by:** `shared.py` (`THEME`)
- **Effect:** `light` keeps the Nord palette and the meaning of every color. Text
  is dark (nord0, nord1, nord3), a status lies on its color (nord11 to nord14),
  the other hues show in bars and dots. The terminal's own background is not
  detected.
- **When to set:** a terminal with a light background. Set it where both
  programs see it: in the shell for `monitor.py`, and in the `env` block of
  Claude Code's `settings.json` for the statusline.

### `CC_AIO_MON_REMOTE`

- **Type:** string (git remote URL, exact match)
- **Default:** unset → `origin` must point at the canonical
  `iM3SK/cc-aio-mon` GitHub repo (https / ssh forms accepted)
- **Read by:** `shared.py` (`verify_origin_remote`), enforced by the
  `update.py` CLI and the monitor's update modal before any update
- **Effect:** overrides the pinned-origin check for self-update. Set it to
  your fork's remote URL (must match `git remote get-url origin` exactly)
  to keep self-update working on a fork.
- **When to set:** forks only. Leave unset otherwise — the pin is a
  supply-chain guard (a rewritten `origin` cannot feed the updater foreign
  code).

### `CC_AIO_MON_FABLE_REFRESH_SEC`

- **Type:** integer seconds (`0` = read-only)
- **Default:** `300`; values between 1 and 59 are raised to `60` (Claude Code
  itself throttles usage-cache writes to one per minute); invalid or negative
  values fall back to the default
- **Read by:** `shared.py` (`FABLE_REFRESH_SEC`), used by `statusline.py`
  (`_maybe_refresh_fable`, `run_fable_refresh`), by `monitor.py` for desktop
  app sessions (`_refresh_desktop_limits`) and by the FBL stale rule
  (`shared.fable_display_state`)
- **Effect:** how old Claude Code's cached usage data (`cachedUsageUtilization`
  in `.claude.json`) may get before the statusline, or the monitor while a
  desktop app session is on screen, starts one detached
  `statusline.py --refresh-fable` helper. This is an internal,
  version-dependent best-effort fallback: it sends a `get_usage` control
  request without a prompt to headless `claude -p`, with hooks disabled by the
  data-dir `--settings` file and `--no-session-persistence`. Its child
  environment removes the `CLAUDECODE` nesting marker. A nonzero exit,
  communication error, or lack of a fresh valid cache after the request is a
  failed refresh; communication errors clean up the child process. A lock in
  the data dir allows one refresh at a time across all sessions. The helper
  starts only when an existing valid Fable bucket is stale, so accounts without
  the pool never trigger it. Run `/usage` once if the cache is missing or after
  switching accounts. FBL turns dim with `~` once the cache is older than 30
  minutes, or than twice this value when that is longer (twice the default
  when `0`).
- **When to set:** `0` when no background `claude` process should ever be
  started by the statusline (FBL then updates only when you run `/usage`);
  a larger value to refresh less often.

### `CC_MON_BRN_MAX`

- **Type:** float ($/min)
- **Default:** `10.0`
- **Read by:** `monitor.py` (`_env_float` → `BRN_MAX`)
- **Effect:** ceiling of the `BRN` progress bar and the `BRN OVER TIME`
  axis. Raise if the bar pins (e.g. 24/7 Opus API workloads).

### `CC_MON_CTR_MAX`

- **Type:** float (%/min)
- **Default:** `10.0`
- **Read by:** `monitor.py` (`_env_float` → `CTR_MAX`)
- **Effect:** ceiling of the `CTR` (context consumption rate) bar.

### `CC_MON_CST_MAX`

- **Type:** float ($)
- **Default:** `1000.0`
- **Read by:** `monitor.py` (`_env_float` → `CST_MAX`)
- **Effect:** ceiling of the `CST` (session cost) bar. Raise for
  long-running API sessions.

### `CC_MON_DESKTOP_CTX`

- **Type:** integer (tokens)
- **Default:** `0` — the window Claude Code compacts at by default
  (`transcripts._desktop_ctx_size`): 400 000 for models with a native 1M
  window, 1 000 000 for them once a request is larger than 400 000; 200 000
  for Opus 4.6, Sonnet 4.6 (1 000 000 when the requested model carries
  `[1m]`), Haiku 4.5 and older
- **Read by:** `transcripts.py` (`_env_float` → `_desktop_ctx_env`)
- **Effect:** window used for `CTX` of desktop app sessions, which are read
  from the transcript and carry no window size. Set it to your size after
  `/autocompact <size>` (for example `1000000`), or when Claude Code is older
  than v2.1.334 and compacts at the full window.

---

## Threshold variables (legacy `CLAUDE_*` prefix)

These tune color thresholds in the statusline and dashboard. Kept on the
legacy prefix because flipping the name now would break existing user
shells; new thresholds go under `CC_AIO_MON_*`.

### `CLAUDE_STATUS_WARN`

- **Type:** float (percent, 0–100)
- **Default:** `50.0`
- **Read by:** `shared.py` → exported as `shared.WARN_PCT`
- **Effect:** percentage threshold at which `CTX` / `5HL` / `FBL` / `7DL` /
  `SPL` / `CTR` flip from green to yellow. `CHR` uses its miss rate (100 − hit rate)
  against the same threshold.
- **Parser:** `shared._env_pct` — invalid, empty, non-finite (`nan`, `inf`)
  and out-of-range (outside 0–100) values silently fall back to the default
  (see `tests/test_shared.py::TestEnvPct`).

### `CLAUDE_STATUS_CRIT`

- **Type:** float (percent, 0–100)
- **Default:** `80.0`
- **Read by:** `shared.py` → exported as `shared.CRIT_PCT`
- **Effect:** percentage threshold at which the same bars flip from yellow
  to red. Also drives the `!CTX>X%` warning glyph on the dashboard
  (`monitor.py`).

### `CLAUDE_WARN_BRN`

- **Type:** float ($/min)
- **Default:** `3.0`
- **Read by:** `shared.py` → exported as `shared.WARN_BRN`
- **Effect:** burn-rate threshold above which `BRN` turns from green to
  yellow in the statusline and the dashboard (also the burn-rate bars and
  `CPM` in the cost breakdown) and the dashboard shows its `BRN` warning.
  The dashboard `BRN OVER TIME` axis defaults to
  `0–10 $/min` regardless of this value (axis is set by `BRN_MAX`,
  overridable via `CC_MON_BRN_MAX`, not the warn threshold).

---

## Inherited / standard variables

`cc-aio-mon` reads several environment variables defined by Python, the
shell, or the OS. They are listed here so platform-specific surprises
have a documented diagnostic anchor.

### `TERM`

- **Type:** string
- **Default:** set by the terminal emulator
- **Read by:** `monitor.py`
- **Effect:** if `TERM=dumb`, `monitor.py` aborts with an explanatory
  message instead of trying to drive an interactive TUI on a non-capable
  terminal (CI logs, redirected output, etc.).

### `COLUMNS` / `LINES`

- **Type:** int
- **Default:** Claude Code sets both before it runs the statusline command;
  in a plain terminal they are usually unset → `os.get_terminal_size()`
- **Read by:** `statusline.py` (`_get_terminal_width`, `COLUMNS` only) and
  `monitor.py` (`shutil.get_terminal_size`, both)
- **Effect:** terminal-size override. The statusline stays 4 columns below the
  width and drops trailing segments that do not fit; the dashboard uses width and height for its layout.

### `TMPDIR` / `TMP` / `TEMP`

- **Type:** path
- **Default:** OS default (`/tmp` on Linux, `/var/folders/…/T` on macOS,
  `%LOCALAPPDATA%\Temp` on Windows)
- **Read by:** `tempfile.gettempdir()` indirectly via `shared.DATA_DIR`
- **Effect:** root for `$TMPDIR/claude-aio-monitor/` — the IPC directory
  that holds session snapshots, JSONL history, the singleton lock, the
  crash log, and the rotated crash log. Whitelisted in `shared.run_git`'s
  env scrub (`shared.py`).

### `CLAUDE_CONFIG_DIR`

- **Type:** path
- **Default:** unset → `~/.claude.json` and `~/.claude/projects/`
- **Read by:** `shared.claude_json_path()`, `shared.claude_projects_dir()`,
  `shared.projects_config_path()`
- **Effect:** set by Claude Code users running a second account; when set,
  the FBL reader uses `$CLAUDE_CONFIG_DIR/.claude.json` and the monitor reads
  transcripts (desktop sessions, token stats, cost breakdown, agents) from
  `$CLAUDE_CONFIG_DIR/projects/` — the files Claude Code writes for that
  account. Inherited by the statusline from Claude Code; start `monitor.py`
  with the same value. The PRJ segment's config file
  (`cc-aio-mon-projects.json`) is looked up in the same directory, else in
  `~/.claude/` — PRJ is switched on by that file, not by a variable; see
  [PROJECT-SEGMENT.md](PROJECT-SEGMENT.md).

### `HOME` / `USERPROFILE`

- **Type:** path
- **Default:** OS default
- **Read by:** `pathlib.Path.home()` indirectly when reading
  `~/.claude/projects/<project>/<session>.jsonl`
- **Effect:** root for Claude Code's transcript directory, which
  `monitor.py` scans read-only for AI-generated session titles
  (`_scan_ai_title`) and cross-session token/cost aggregates
  (`scan_transcript_stats`).

### `PATH` / `PATHEXT`

- **Type:** OS search path / executable extensions (Windows)
- **Default:** OS default
- **Read by:** `shared.py` (`which_abs`)
- **Effect:** resolves external executables (`git`, `claude`) to absolute
  paths before they are run; on Windows `PATHEXT` supplies the extensions
  tried.

### `SystemRoot`

- **Type:** path (Windows)
- **Default:** OS default (`C:\Windows`)
- **Read by:** `statusline.py`
- **Effect:** locates `taskkill.exe`, which stops the FBL refresher's
  process tree; falls back to `C:\Windows`.

### `PYTHONUTF8`

- **Type:** flag (`"1"` enables UTF-8 mode)
- **Default:** unset (Python uses the locale codec for stdin/stdout)
- **Recommended:** `1` on non-UTF-8 Windows locales (SK, CZ, PL, …) when
  invoking `statusline.py` or `monitor.py` directly. Set it in the shell
  or launcher that runs the script (e.g. prefix the Claude Code statusline
  command, or `set PYTHONUTF8=1` in your own wrapper).
- **Why:** Claude Code emits its statusline JSON as UTF-8 bytes. Without
  `PYTHONUTF8=1` (or the byte-level `sys.stdin.buffer.read()` path added
  in NEW-002), Python on CP1250 / CP1252 Windows locales would
  mis-decode diacritics in `session_name` / `aiTitle` before
  `json.loads` ever ran. The fix is already in `statusline.py`; this
  env var is belt-and-braces for any future stdin handling that adds
  text-mode reads.

### `PYTHONIOENCODING`

- **Type:** string (e.g. `utf-8`)
- **Default:** unset
- **Recommended:** `utf-8` on non-UTF-8 Windows locales — covers the
  cases `PYTHONUTF8=1` does not (notably some embedded Python launchers
  and older 3.8 setups). Set it alongside `PYTHONUTF8` in the same shell
  or launcher.
- **Effect:** forces `sys.stdout.encoding` to a known value;
  `shared.ensure_utf8_stdout()` is the runtime safety net if neither env
  var is set.

---

## Test / development variables

These are used by the test suite to make assertions deterministic. They
are not part of the user-facing contract and may change without notice.

### `_TEST_ENV_FLOAT` / `_TEST_ENV_FLOAT_BAD`

- **Read by:** `tests/test_monitor.py` — `_env_float` parser
  smoke tests.
- **Lifecycle:** set + unset within a single `setUp`/`tearDown` pair.
  Never leaks across test boundaries.

---

## See also

- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — what to keep in sync between
  modules, including env-var single-source-of-truth pattern in
  `shared.py`.
- [`FILE-IPC-CONTRACT.md`](FILE-IPC-CONTRACT.md) — companion document
  for the file-based IPC contract that `TMPDIR` roots.
- [`ARCHITECTURE.md`](ARCHITECTURE.md) — where these vars are consumed
  in the runtime data flow.
