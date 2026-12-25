# CC AIO MON — Architecture Overview

> v1.22.0 · Target reader: new contributor who just cloned the repo.
> Goal: understand "where is what and how do things relate" in ~10 minutes.
> For the full feature reference see [README.md](../README.md).
> For the IPC field schema see [FILE-IPC-CONTRACT.md](FILE-IPC-CONTRACT.md).

---

## 1. Project Shape

**CC AIO MON is a real-time terminal monitor for Claude Code CLI.** It surfaces
context-window usage, API rate limits, session cost, burn rate, and cache
performance in a compact TUI dashboard. It is an independent community project —
not affiliated with Anthropic — and reads the documented `statusLine` stdin
hook and the user's own local files. The optional Fable refresher uses an
internal, version-dependent usage control request through Claude Code CLI.

CC AIO MON reads session metrics from the **official Claude Code statusline
JSON**. The separate Fable weekly limit comes from Claude Code's usage cache;
its age controls whether it is displayed normally, marked stale, or hidden.
Sessions in the Claude desktop app never run the statusline (the app runs
Claude Code headless); the monitor reads them from their transcripts in
`~/.claude/projects/` and labels their metrics as estimates. Their account
limits come from Claude Code's usage cache.

Design center: six runtime Python files, stdlib only, no build step, no pip
install. Python 3.8+ on Windows, macOS, and Linux.

---

## 2. Two Processes

The architecture is split into two independent OS processes with deliberately
separate lifecycles.

**statusline.py — short-lived, N instances**

Claude Code launches `statusline.py` as a subprocess on every statusline event
(session start or resume, each assistant message, a completed `/compact`, a
permission mode change or vim mode toggle, a rate-limit reset or prompt-cache
expiry, and every `refreshInterval` seconds if set, with a 300 ms debounce on
Claude Code's side). The script reads one JSON payload from
stdin, renders one ANSI status line to stdout, writes the IPC files, and exits.
Multiple Claude Code sessions run simultaneously, each spawning their own
`statusline.py` instance writing to a different `{session_id}.json` file.
Claude Code owns this lifecycle entirely.

**monitor.py — long-lived, 1 instance**

The user launches `monitor.py` once in a separate terminal. It runs until the
user presses `q` or kills the process. It polls the IPC files at a 500 ms
data-refresh interval (50 ms tick for keyboard responsiveness) and renders a
fullscreen TUI dashboard. It also reads desktop app sessions incrementally
from their transcripts (`load_desktop_state`) and, on demand, the transcripts
behind the token stats, cost breakdown and agents modals. A singleton lock (`monitor.lock`, acquired via
`fcntl.flock` on Unix / `msvcrt.locking` on Windows, see `shared.acquire_singleton_lock`)
prevents two concurrent dashboard instances from racing the same files.

**Why split?** Claude Code can only hook into statusline.py (short-lived, per
event). A persistent TUI cannot live inside that subprocess. The temp-file IPC
lets both processes operate independently without sockets or shared memory.

---

## 3. Six Modules

**statusline.py** — Entry point 1. Reads Claude Code's statusline JSON from
stdin, renders the single-line ANSI status bar (PRJ when enabled, Model, EFF, CTX, CCH, 5HL, FBL, 7DL, SPL, CST,
BRN segments), and writes the IPC snapshot + history via `write_shared_state()`.
Segment builders (`seg_project`, `seg_model`, `seg_effort`, `seg_ctx`, `seg_cache`, `seg_5hl`, `seg_fable`,
`seg_7dl`, `seg_spend`, `seg_cost`, `seg_brn`) each return `(text, visible_length)`;
`build_line()` drops them by a drop rank when the terminal is too narrow (right
to left, except that FBL goes before 7DL, SPL goes after 7DL, CCH goes after BRN and CST, before FBL, EFF goes after CST, before PRJ, and PRJ goes after EFF, before CCH). A second entry point,
`statusline.py --refresh-fable` (`run_fable_refresh`), is the detached helper
that refreshes Claude Code's usage cache; the statusline starts it for FBL
(`_maybe_refresh_fable`), the monitor for desktop app sessions
(`_refresh_desktop_limits`), both through `shared.spawn_usage_refresh`. On Windows, terminal width
is queried via `CONOUT$` because Claude Code runs this script with all file
descriptors piped (`_get_terminal_width`).

**monitor.py** — Entry point 2 (interactive TUI). ~3 600 LOC. Owns the event
loop, all `render_*` functions, the two-section session picker (CLI /
desktop app) and the daemon worker threads (see Section 5). The crash logger (`_install_crash_logger`) writes
uncaught exceptions to `monitor-crash.log` because the alt-screen buffer would
otherwise swallow any traceback silently. A section index keeps the module navigable. The `test_debt016` maintainability trigger sits at 3700 LOC.

**transcripts.py** — Transcript-derived data, no rendering (~1 700 LOC). The token-stats
usage scanner (`scan_transcript_stats`), desktop app sessions (`list_desktop_sessions`,
`load_desktop_state`), the session cost breakdown incl. subagents (`_aggregate_session_cost`), the
TDY / WEK part of sessions without a statusline history (`transcript_costs`), the
subagent scan (`scan_subagents`), title / effort / permission mode from the transcript
head and tail, the model metadata and pricing table (`_MODELS`, `_get_pricing`) and
Claude Code's session registry (`live_session_ids`). `monitor.py` reaches it as
`transcripts.<name>`; it imports only `shared.py` and the stdlib.

**pulse.py** — Daemon thread module. Fetches `status.claude.com/api/v2/summary.json`
and probes `api.anthropic.com/v1/messages` (any HTTP response counts as liveness).
Computes a weighted 0–100 stability score (`compute_score`), smoothed via
rolling median, and exposes the result via `get_pulse_snapshot()` (thread-safe
read). Started idempotently from `monitor.main()` via `start_pulse_worker()`.
Proxy env vars are scrubbed at import time: `pulse.py` builds a no-proxy opener
via `urllib.request.build_opener(urllib.request.ProxyHandler({}))` and stores it
in module-local `_OPENER`; all fetch calls use that opener so Pulse fetches
cannot be silently routed through an injected proxy.

**update.py** — Entry point 3 (CLI self-updater). Without `--apply` it leaves
the working tree and `main` alone but runs `git fetch origin main` (updates
`origin/main` and `FETCH_HEAD`). The fetched commit is resolved once: its version, commits and CHANGELOG
are shown and `--apply` runs `git merge --ff-only <commit>` with exactly that commit. Guards: pinned origin, clean working
tree, on `main` branch, no divergence, no lower version. Creates a `pre-update-YYYYMMDD-HHMMSS` rollback tag
before each update. Runs `shared.check_syntax_after_pull()` on all six modules
afterwards; missing, unreadable or invalid files fail verification. Both
paths record the original commit for manual recovery and reject failed Git
safety checks. In-app update
(`monitor.py` key `u` / `a`) uses the same shared logic (`_apply_update_worker`
daemon thread).

**shared.py** — The shared kernel. Single source of truth for: `VERSION`,
`SCHEMA_VERSION`, `PY_FILES`, `DATA_DIR`, the Nord ANSI palette with its role
aliases, light variant (`CC_AIO_MON_THEME`) and status colors (`level_color()`, `brn_color()`), `WARN_PCT` /
`CRIT_PCT` / `WARN_BRN` thresholds, `calc_rates()` (BRN/CTR computation from JSONL history),
`load_history()`, `account_rate_limits()`, `purge_data_dir()`, `safe_read()`, `is_safe_dir()`, `is_own_dir()`,
`ensure_data_dir()`, `run_git()` (minimal env whitelist, bounded time), `acquire_singleton_lock()`,
`rotate_crash_log()`, `check_syntax_after_pull()`, `parse_ahead_behind()`, and
the self-update git queries (`git_*`: branch, tracked changes, ahead/behind,
remote commit and version, new commits, CHANGELOG entry, HEAD, fast-forward).
Imported by all five other modules; never run directly.

---

## 4. Data Flow

```
Claude Code
    │
    │  stdin JSON (one payload per event)
    ▼
statusline.py
    │
    ├─── stdout ──► single-line ANSI status bar (rendered in Claude Code's terminal)
    │
    └─── write_shared_state() ──► $TMPDIR/claude-aio-monitor/
                                        ├── {session_id}.json    (atomic snapshot)
                                        └── {session_id}.jsonl   (append-only history)
                                                │
                                                │  polled every 500 ms
                                                ▼
                                          monitor.py
                                                │
                                                └─── render_frame() ──► fullscreen TUI

Claude desktop app (Claude Code headless, no statusline)
    │
    └─── ~/.claude/projects/<project>/<sid>.jsonl  (transcript)
                                                │
                                                │  read incrementally every 500 ms
                                                ▼
                                          monitor.py  (load_desktop_state)
```

```mermaid
flowchart LR
    CC["Claude Code\n(per-event subprocess)"]
    SL["statusline.py\n(short-lived)"]
    TMP[("$TMPDIR/claude-aio-monitor/\n{sid}.json  {sid}.jsonl")]
    MON["monitor.py\n(long-running TUI)"]
    TERM1["Claude Code terminal\n(single-line ANSI bar)"]
    TERM2["Monitor terminal\n(fullscreen TUI)"]

    CC -- "stdin JSON" --> SL
    SL -- "stdout" --> TERM1
    SL -- "atomic write\n(NamedTemporaryFile\n+ Path.replace)" --> TMP
    TMP -- "poll 500 ms" --> MON
    MON -- "render_frame()" --> TERM2
```

The IPC contract: `statusline.write_shared_state()` serializes the full
Claude Code payload plus `_schema_version` (= `shared.SCHEMA_VERSION`, currently
`1`) into both the snapshot JSON and each JSONL history line; only the history
line also gets a Unix timestamp `t`. Fields are read via `dict.get()`, and `monitor.load_state()` refuses a
snapshot whose `_schema_version` is newer than its own `SCHEMA_VERSION`.
The canonical field list is in [FILE-IPC-CONTRACT.md](FILE-IPC-CONTRACT.md#json-schema).

`$TMPDIR` resolves to `/tmp` on Linux, `/var/folders/…/T` on macOS and `%TEMP%` on Windows
(`pathlib.Path(tempfile.gettempdir()) / "claude-aio-monitor"`, defined as
`shared.DATA_DIR`).

---

## 5. Threading Model in monitor.py

`monitor.main()` runs a single-threaded event loop (the `while True:` loop in
`main()`). Render-thread work is kept off the 50 ms loop by daemon workers —
three run on a recurring cadence while the dashboard renders (`pulse-worker`,
`rls-check`, `cost-scan`), the rest are spawned on demand:

| Thread | Spawned by | Purpose |
|---|---|---|
| `pulse-worker` | `pulse.start_pulse_worker()` | Fetch Anthropic status + ping API every 30 s |
| `rls-check` (anonymous) | `_rls_maybe_check()` | Check GitHub for new release once per hour, and when the update manager opens with a result older than a minute |
| `update-apply` | `_apply_update_action()` | Fast-forward to the commit shown when user presses `a` |
| `update-checks` | `_cached_update_checks()` | Run the update modal's git checks (branch, clean tree, ahead/behind) off the render thread |
| `stats-scan` | `_stats_refresh_async()` | Scan `~/.claude/projects` transcripts off-thread, including the first open and period changes; show loading/errors and retain prior results on refresh failure |
| `subagents-scan` | `_subagents_refresh_async()` | Scan the watched session's `subagents/` dir for the agents fan-out modal |
| `cost-scan` | `_cost_refresh_async()` | Aggregate cross-session TDY/WEK cost (glob + per-line JSONL re-parse of every session's history, plus the transcripts of sessions without one, read incrementally) off the render thread; refreshes every 30 s |

All are `daemon=True`: they are killed automatically when the main thread exits,
so they can never block the terminal restore or hang the process on `q`. The
scan workers write a shared cache (`_usage_cache` / `_subagents_cache` /
`_cost_cache`) that the dashboard / modal reads without ever blocking the render
thread.

**Lock inventory:**

- `_rls_lock` (`threading.Lock`) — worker-spawn coordination; ensures only one
  release-check thread runs at a time (acquired non-blocking in
  `_rls_maybe_check`, released in `_rls_check_worker`).
- `_rls_data_lock` (`threading.Lock`) — coherence for the
  `_rls_cache` dict (`t`, `status`, `remote_ver`, `commit`) accessed by both the
  daemon writer and the main render thread.
- `_update_lock` (`threading.Lock`) — protects `_update_result` (the shared
  state between `_apply_update_worker` and `render_update_modal`).
- `_cost_scan_lock` / `_stats_scan_lock` / `_subagents_scan_lock`
  (`threading.Lock`) — worker-spawn single-flight guards for the `cost-scan`,
  `stats-scan` and `subagents-scan` daemons; each ensures only one of its scans
  is in flight while the dashboard / modal reads the corresponding cache.
- `_checks_lock` (`threading.Lock`) — single-flight guard for the
  `update-checks` worker.
- `_cost_cache_lock` (`threading.Lock`) — coherence of the TDY/WEK
  `_cost_cache` between the `cost-scan` writer and the render thread.
- Desktop app sessions are read on the main thread: `load_desktop_state`
  parses only appended bytes and caps each catch-up read at 16 MiB per poll.
  The `cost-scan` worker keeps its own ledgers (`transcripts._window_files`).
- `_SINGLETON_LOCK_HANDLE` (module-level file handle) — not a `threading.Lock`;
  it is an OS-level file lock held via `msvcrt.locking` / `fcntl.flock` for
  the process lifetime. Python must not GC it, hence the module-level reference.

**Lock inventory (`pulse.py`):**

- `_snapshot_lock` (`threading.Lock`) — guards the `_snapshot` dict (the public
  IPC snapshot) shared between the pulse worker and the main render thread.
- `_worker_lock` (`threading.Lock`) — guards the `_worker_started` flag so
  `start_pulse_worker()` launches exactly one daemon (idempotent start).
- `_history_lock` (`threading.Lock`) — guards the rolling score / latency
  deques used for median smoothing and p50/p95 percentiles.
- `_log_lock` (`threading.Lock`) — serializes the atomic rewrites of
  `pulse.jsonl` during startup cleanup and runtime rotation.

The main loop never blocks on network I/O. Every outbound call (status page,
API ping, git fetch) is confined to a daemon thread, so the 50 ms
keyboard tick is never delayed by a slow network.

---

## 6. External Dependencies

All dependencies are runtime probes, not install-time requirements. Nothing
in `requirements.txt` (there is none).

| Dependency | Used by | Protocol | Required? |
|---|---|---|---|
| `git` CLI | `update.py`, `monitor.py` (`_rls_check_worker`, `_apply_update_worker`) | subprocess | Optional — update features degrade gracefully |
| `status.claude.com` | `pulse.py:_fetch_summary()` | HTTPS (urllib) | Optional — disable with `CC_AIO_MON_NO_PULSE=1` |
| `api.anthropic.com/v1/messages` | `pulse.py:_ping_api()` | HTTPS (urllib) | Optional — same opt-out |
| GitHub (`origin/main`) | `_rls_check_worker`, `update.py` | HTTPS via `git fetch` | Optional — disable with `CC_AIO_MON_NO_UPDATE_CHECK=1` |
| `~/.claude/projects/` (or `$CLAUDE_CONFIG_DIR/projects/`) | `transcripts.py:scan_transcript_stats()`, `_aggregate_session_cost()`, `list_desktop_sessions()`, `load_desktop_state()`, `transcript_costs()` | local file | Optional — token stats, cost breakdown, desktop app sessions and their TDY / WEK share |
| `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) | `shared.read_fable_weekly()`, `read_account_limits()` | local file | Optional — FBL weekly pool; 5HL / 7DL of desktop app sessions; hidden when absent |
| `claude` CLI | `statusline.py` (`run_fable_refresh`, detached) | subprocess (`claude -p`, experimental `get_usage` control request) | Optional — disable with `CC_AIO_MON_FABLE_REFRESH_SEC=0` |
| `~/.claude/projects/<proj>/<session>/subagents/` | `transcripts.py:scan_subagents()` | local file | Optional — agents fan-out modal; derived from the session `transcript_path`, containment-checked |

`shared.run_git()` uses a minimal env whitelist (`_GIT_ENV_WHITELIST`) to strip
injected `GIT_SSH_COMMAND`, `LD_PRELOAD`, and proxy vars before any subprocess
invocation; the SSH agent variables stay. A call ends within its timeout even
when a child of git hangs on the network. `pulse.py` stores a no-proxy opener in module-local `_OPENER`
(built via `urllib.request.build_opener(urllib.request.ProxyHandler({}))`);
all outbound fetch calls go through `_OPENER` for the same reason.

---

## 7. Stdlib-Only Constraint

The project ships zero third-party dependencies by design. This has two
practical consequences:

**No install friction.** Any Python 3.8+ installation can run the project
immediately after `git clone`. No `pip install`, no venv activation, no version
conflicts with other projects on the system.

**Minimal security audit surface.** Supply-chain attacks via dependency confusion
or compromised packages are not possible when there are no packages. The
`Bandit` and `Scorecard` CI badges in the README cover the source itself.

Trade-offs: no `pytest` (tests use `unittest`), no `httpx` / `aiohttp` (urllib
is verbose but sufficient), no `rich` (ANSI rendering is hand-coded — see the
`render_*` functions in `monitor.py` and the segment builders in `statusline.py`).
The stdlib-only rule is enforced by convention and code review; there is no
automated import check in CI.

---

## 8. Cross-Platform Notes

The codebase runs on Windows, macOS, and Linux from a single source tree.
Platform-specific code is isolated to a small number of call sites:

**Terminal width** (`statusline._get_terminal_width`): on Windows, opens
`CONOUT$` via `ctypes.windll.kernel32.CreateFileW` + `GetConsoleScreenBufferInfo`
because Claude Code's subprocess context pipes all standard fds. On Unix, opens
`/dev/tty` and calls `fcntl.ioctl(TIOCGWINSZ)`.

**VT100 / ANSI enable** (`update._enable_vt_on_windows`, `monitor._setup_term`):
on Windows, calls `SetConsoleMode` with the `ENABLE_VIRTUAL_TERMINAL_PROCESSING`
flag. On Unix, no action needed.

**Suspend** (`monitor._suspend`): on Unix, `Ctrl+Z` leaves the alternate screen and
restores the terminal before the process stops; `fg` sets both up again. The signal
handler only leaves a note for the main loop, because the signal can arrive inside a
write to the terminal.

**Keyboard input** (`monitor.poll_key`): on Windows, uses `msvcrt.kbhit` +
`msvcrt.getch`. On Unix, puts the terminal in cbreak mode via `termios` +
`tty.setcbreak`, reads the waiting bytes with `os.read` into the module's own
buffer and returns one key per call; `sys.stdin` is not used for reading because
its buffer would hide the rest of an escape sequence from `select`.

**Singleton lock** (`shared.acquire_singleton_lock`): on Windows, uses
`msvcrt.locking(fd, LK_NBLCK, 1)`. On Unix, uses `fcntl.flock(fd, LOCK_EX | LOCK_NB)`.

**Reparse-point / junction rejection** (`shared.is_safe_dir`): on Windows,
checks `st.st_file_attributes & 0x400` (`FILE_ATTRIBUTE_REPARSE_POINT`).
On Unix, `lstat` + `S_ISDIR` is sufficient because symlinks are not directories.
`shared.is_own_dir` adds the owner: on Unix the data directory must belong to the
current user, for reading too.

CI tests run on Ubuntu (Python 3.8, 3.10, 3.11, 3.12, 3.13, 3.14), Windows (Python 3.12),
and macOS (Python 3.12), as shown by the `Tests` badge in the README.

---

## 9. v1.12.0 Lifecycle Additions

Three reliability features landed together in v1.12.0 (2026-05-22):

**Singleton lock.** `monitor.main()` calls `shared.acquire_singleton_lock(DATA_DIR / "monitor.lock")`
after the `--list` early-return. A second interactive instance exits immediately
with a human-readable error pointing to the lock file. The lock file contains
the holder's PID for diagnosis. `--list` mode is intentionally exempt because
it is a one-shot non-interactive run; it still applies the retention purge
`shared.purge_data_dir()` (expired snapshots, histories, orphan lock and temp files).

**Lock-dir failure:** both entry points stop if the data directory cannot be
verified or the singleton lock cannot be acquired. The CLI updater closes its
lock handle in `finally`, including when the update or its verification fails.

**Crash-log rotation.** `_install_crash_logger()` calls
`shared.rotate_crash_log(log_path, always=True)` before each crash write.
The previous traceback is always preserved as `monitor-crash.log.1` even
when both crashes are well under 1 MB (since v1.12.2) — two crashes in
quick succession no longer overwrite each other. The default
`always=False` branch keeps the original size-gated rotation behavior for
any caller that only cares about disk-growth bounds.

**File-IPC schema version.** `shared.SCHEMA_VERSION = 1` is stamped into every
snapshot and JSONL entry by `statusline.write_shared_state()`. `monitor.load_state()`
gates on it: a snapshot tagged with a version *newer* than the running build is
treated as unreadable (degrades to `None`) instead of risking a misread of an
incompatible shape. Missing or older tags default to `0` and stay readable, so
pre-versioning snapshots left on disk after an update are tolerated. Bump the
constant when the JSON shape changes incompatibly.

Two duplicate code paths were also consolidated: `shared.check_syntax_after_pull()`
replaces byte-for-byte copies in `monitor._apply_update_worker` and
`update.apply_update`; `shared.parse_ahead_behind()` replaces duplicate parsers
for `git rev-list --left-right --count` output in both files.

The self-update git queries live once in `shared.py` (`git_*`). The `update.py`
CLI and the monitor's update modal, release check and apply worker run the same
commands and parsing and keep only their own presentation: the CLI prints and
exits, the monitor turns a failure into a warning or an empty result.
`TestUpdateGuardParity` pins that both refuse the same repository states.

---

## 10. Where to Look for X

| Goal | Start here |
|---|---|
| Change how burn rate or context rate is computed | `shared.calc_rates()` — reads last `HISTORY_RATE_SAMPLES` JSONL history entries |
| Change hardcoded model pricing | `transcripts._MODELS` dict (single source of truth, keyed by model ID) read via `_get_pricing()`; `_model_base()` normalizes the ID (strips `[...]` + `-YYYYMMDD`), `_DEFAULT_PRICING` is the Sonnet-tier fallback, `speed="fast"` selects the `pricing_fast` rates |
| Add a field to the IPC snapshot | `statusline.write_shared_state()` → add field to `snapshot`/`entry` dict → bump `shared.SCHEMA_VERSION` (and extend `pulse.PulseSnapshot` if it is a pulse field) |
| Add a new TUI modal | `monitor.render_frame()` dispatches to `render_*` functions; add a new `render_xyz()`, end it with `_window_buf(buf, rows)` so it scrolls (pinned header + scroll-position hint), and wire a key in the event loop |
| Add a statusline segment | Add a `seg_xyz()` function in `statusline.py` (see `seg_model`, `seg_ctx`, etc.) and insert it into the `all_segs` list in `build_line()` with a drop rank (display order and drop order are separate) |
| Change the Anthropic Pulse scoring weights | `pulse.py` constants `_W_INDICATOR`, `_W_INCIDENTS`, `_W_LATENCY` and `_INDICATOR_SCORE` / `_IMPACT_DEDUCT` dicts |
| Add a new Python file to the project | Append the filename to `shared.PY_FILES` — this propagates to the post-update syntax check and the compile-check in the test suite |
| Understand the session file format | `statusline.py:write_shared_state()` writes it; `monitor.py:load_state()` reads it; field names mirror the Claude Code statusline JSON protocol keys |
| Change the Fable weekly pool (FBL) | Reader + display rule: `shared.read_fable_weekly()` / `fable_display_state()`; statusline segment `seg_fable()` and refresher `_maybe_refresh_fable()` / `run_fable_refresh()`; dashboard row + legend come from `monitor._RL_ROWS`. See FILE-IPC-CONTRACT "Fable weekly pool" |
| Change the project segment (PRJ) | Config + resolution: `shared.projects_config_path()` / `load_projects_config()` / `resolve_project()`; render: `statusline.project_for()` + `seg_project()`. Statusline only; user guide [PROJECT-SEGMENT.md](PROJECT-SEGMENT.md) |
| Change the effort segment (EFF) | Reader: `shared.effort_level()` (stdin `effort.level`, sanitized, cut to `EFFORT_LEVEL_MAX`), shared with the dashboard settings line (`monitor._session_settings()`); render: `statusline.seg_effort()` |
| Change the prompt-cache countdown (CCH) | `statusline.seg_cache()` — reads the stdin `prompt_cache` object; thresholds `_CACHE_SHOW_S` (hide above 50 min) and `_CACHE_WARN_FRAC` (yellow below 20 % of the TTL). The countdown is statusline only; the dashboard reads `ttl` (price of the last request's cache writes) and `misses` / `last_miss_cause` (`MISS:`) |
| Change how 5HL/7DL rate limits are sourced | `monitor.cached_freshest_rate_limits()` — caches `shared.account_rate_limits()`, the newest numbers of all sessions, window by window; injected via `render_frame(..., rate_limits=...)`. See FILE-IPC-CONTRACT "Rate Limits — account-wide read semantics" |
