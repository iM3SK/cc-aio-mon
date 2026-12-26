# FILE-IPC CONTRACT: cc-aio-mon v1.22.0

**Status**: Active\
**Schema**: `SCHEMA_VERSION` = 1\
**Source Truth**: `shared.py`, `statusline.py`, `monitor.py`, `transcripts.py`, `pulse.py`

See also: [ARCHITECTURE.md](ARCHITECTURE.md) for module overview, [RELEASE.md](RELEASE.md) for release process.

## Overview

Two long-running processes communicate solely via the filesystem—no sockets, pipes, or shared memory:

- **`statusline.py`** (Writer): Short-lived invocations per Claude Code event. Reads JSON from stdin, outputs 1-line ANSI status, writes IPC files, exits.
- **`monitor.py`** (Reader & pulse writer): 1 interactive process (singleton lock enforced). Polls IPC files every 500 ms. Runs in-process pulse worker (fetches `status.claude.com` every 30s, writes to `pulse.jsonl`).

**Contract Invariants**:
- No fsync; relies on OS atomic rename (`Path.replace()`)
- All files in single directory: `$TMPDIR/claude-aio-monitor/`
- Session ID validation at entry (regex + reserved list)
- History trimmed at 1 MB (JSONL append-only)
- All I/O is best-effort; OSError silently swallowed (not raised to caller)

---

## Base Directory

### Path Computation

| OS | Formula |
|---|---|
| Unix / macOS | `tempfile.gettempdir() / "claude-aio-monitor"` |
| Windows | `C:\Users\<user>\AppData\Local\Temp\claude-aio-monitor` |
| WSL / MSYS | System `tempfile.gettempdir()` (usually `/tmp`) |

> **Note**: `$TMPDIR` in file path examples throughout this document resolves per-platform via Python's `tempfile.gettempdir()`:
> - Linux: typically `/tmp`
> - macOS: per-user `/var/folders/<hash>/T/`
> - Windows: `%TEMP%` (e.g. `C:\Users\<user>\AppData\Local\Temp\`)

**Constants** (source: `shared.py`):
- `DATA_DIR_NAME` = `"claude-aio-monitor"`
- `DATA_DIR` = `pathlib.Path(tempfile.gettempdir()) / DATA_DIR_NAME`

### Creator

**Function**: `ensure_data_dir(d)` (`shared.py`)

| Attribute | Value |
|---|---|
| Creates dir | Yes, via `mkdir(mode=0o700, exist_ok=True)` |
| Unix permissions | 0o700 (rwx------); chmod'd even if umask restricts |
| Windows permissions | Inherited from parent (default NTFS ACL) |
| Return value | `True` if created/verified; `False` if symlink/junction/unsafe or owned by another user |
| Idempotent | Yes (mkdir exists_ok=True) |

**Safety Check**: `is_safe_dir(p)` (`shared.py`)

Rejects symlinks and reparse points (Windows junctions). Uses `lstat()` (TOCTOU-resistant):
- Unix: `not S_ISDIR(st_mode) → False`
- Windows: `st_file_attributes & 0x400 (FILE_ATTRIBUTE_REPARSE_POINT) → False`

**Owner check**: `is_own_dir(p)` (`shared.py`) — `is_safe_dir()`, and on Unix the directory must belong to the current user. The temp folder is writable by every account, so a directory created by somebody else is neither written nor read.

Writers call `ensure_data_dir()`; every reader validates the dir via `is_own_dir()`.

---

## Session ID Constraints

### Regex Pattern

**Source**: `shared.py`

```python
_SID_RE = re.compile(
    r"^(?!(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])$)[a-zA-Z0-9_\-]{1,128}$"
)
```

| Constraint | Details |
|---|---|
| Character set | `[a-zA-Z0-9_-]` (alphanumeric, underscore, hyphen) |
| Length | 1–128 chars (inclusive) |
| Windows reserved devices | Case-insensitive negative lookahead: `CON`, `PRN`, `AUX`, `NUL`, `COM0–9`, `LPT0–9` |
| Rationale | On Windows, opening `CON.json` opens the console device, not a file |

### Reserved Session IDs

**Source**: `shared.py`

```python
FABLE_SETTINGS_STEM = "fable-refresh-settings"
RESERVED_SIDS = frozenset({"rls", "stats", "pulse", FABLE_SETTINGS_STEM})
```

These are reserved for internal use:
- `rls`, `stats`: names of monitor-internal state (release check, token stats). Both live in memory only; the stems stay reserved so no session can claim them.
- `pulse`: Anthropic status monitor snapshots (pulse.py only)
- `fable-refresh-settings`: the `--settings` file of the FBL refresher (statusline only). Reserved so `monitor.list_sessions()` never purges it as a model-less dead snapshot.

**Validation**: `statusline.write_shared_state()` and `monitor.load_state()` return early if `sid in RESERVED_SIDS`.

### Invalid SID Handling

| Function | Invalid SID Behavior |
|---|---|
| `statusline.write_shared_state()` | Replaces the SID with `"default"` and writes `default.json` / `default.jsonl`; a reserved SID writes nothing |
| `monitor.load_state()` | Returns `None` |
| `monitor.list_sessions()` | Skips entry entirely (not included in returned list) |
| `shared.load_history()` | Returns `[]` (empty history) |

---

## File 1: Session Snapshot — `<sid>.json`

### Purpose

Frozen point-in-time view of Claude Code status: model, context window %, cost, rate limits. Monitor polls this every 500 ms in the main event loop to refresh the TUI.

### Full Path

`<DATA_DIR>/<sid>.json` where `<sid>` matches `_SID_RE`.

Example: `$TMPDIR/claude-aio-monitor/default.json`

### Writing (statusline.py)

**Function**: `write_shared_state(data: dict)` (`statusline.py`)

1. Validate session ID via `_SID_RE`
2. Ensure data directory (exit early if `not ensure_data_dir()`)
3. Serialize `data` dict + metadata as single JSON object
4. Write atomically (`shared.atomic_write_text()`): `NamedTemporaryFile` in same dir → `Path.replace(target)` (atomic rename, no fsync)
5. On disk-full or permission error: silently return (no exception raised)
6. If snapshot write succeeds: append same entry + `"t": time.time()` to history JSONL

**Atomic Write Pattern**:

```python
fd = tempfile.NamedTemporaryFile(
    dir=base, suffix=".tmp", delete=False, mode="w", encoding="utf-8"
)
fd.write(snapshot)
fd.close()
_replace_file(pathlib.Path(fd.name), target)  # Path.replace(), tried again on Windows
```

**Cross-platform atomicity**:
- Unix: `rename()` is atomic
- Windows: `Path.replace()` calls `MoveFileExW` with `MOVEFILE_REPLACE_EXISTING`: a reader sees the old or the new file. Windows refuses it while another process has the target open; `_replace_file()` then tries again for up to `REPLACE_WAIT` (0.25 s). After that the write fails and the old file stays

### Reading (monitor.py)

**Function**: `load_state(sid)` (`monitor.py`)

```python
def load_state(sid):
    if sid in RESERVED_SIDS or not _SID_RE.match(str(sid)):
        return None
    if not is_own_dir(DATA_DIR):
        return None
    raw = safe_read(DATA_DIR / f"{sid}.json", MAX_FILE_SIZE)
    if raw is None:
        return None
    d = json_object(raw)
    if d is None:
        return None
    # Refuse a snapshot tagged newer than this build understands (schema gate).
    if (isinstance(d, dict) and isinstance(d.get("_schema_version"), int)
            and d["_schema_version"] > SCHEMA_VERSION):
        return None
    return d
```

- Validates `sid` and directory safety
- Bounded read: `safe_read()` caps at `MAX_FILE_SIZE` (1 MB)
- Returns parsed dict or `None` on error
- Malformed, excessively nested and non-object JSON returns `None`.
- Optional objects of the wrong type are treated as missing by consumers.
- Readers do not rewrite corrupted input files.
- **Schema gate**: a `_schema_version` newer than `shared.SCHEMA_VERSION` degrades to `None`

**Poll Cadence**: The main loop polls `load_state()` for each active session on every data-load interval.

### JSON Schema

**Snapshot Field Map** (merged from Claude Code status protocol + metadata):

| Field | Type | Source | Description |
|---|---|---|---|
| `_schema_version` | int | statusline.write_shared_state() | Contract version (current: 1); added at write time |
| `session_id` | str | Claude Code (stdin) | Session name / UUID passed by CC; validated & defaulted to "default" if invalid |
| `model` | dict | CC | Model metadata: `{display_name, id, ...}` |
| `model.display_name` | str | CC | Human-readable model name, e.g. "Opus 4.7 (1M context)" |
| `model.id` | str | CC | Internal model ID, e.g. "claude-opus-4-1-20250805"; drives cost-estimate pricing |
| `context_window` | dict | CC | `{context_window_size: int, used_percentage: 0–100, ...}` |
| `context_window.context_window_size` | int | CC | Total context tokens available (e.g., 200000) |
| `context_window.used_percentage` | float | CC | 0–100; monitor displays as "CTX NN%". Since Claude Code v2.1.336 a share of the auto-compact window (of `context_window_size` when auto-compact is off), so the CTX token count comes from `shared.context_tokens()`, not from this value |
| `context_window.total_input_tokens` | int | CC | Input tokens of the current context; `render_cost_breakdown` shows it as `CIN:` |
| `context_window.total_output_tokens` | int | CC | Output tokens of the current context; shown as `COUT:` |
| `context_window.current_usage` | dict | CC | Last request: `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens` (dashboard INP/OUT/CRD/CWR, cost modal LAST REQUEST); its input side is the CTX token count (`shared.context_tokens()`) |
| `cost` | dict | CC | `{total_cost_usd: float, ...}` |
| `cost.total_cost_usd` | float | CC | USD spent in this session (cumulative) |
| `cost.total_duration_ms` / `cost.total_api_duration_ms` | float | CC | Wall-clock and API time; dashboard DUR and APR |
| `cost.total_lines_added` / `cost.total_lines_removed` | int | CC | Dashboard LNS |
| `effort` | dict | CC | `{level}`; statusline EFF segment and dashboard settings line under the title (`model │ effort │ permission mode`), both via `shared.effort_level()` |
| `session_name` | str | CC | Explicit session name; picker and header label |
| `transcript_path` | str | CC | Session transcript; read for the title, permission mode, cost breakdown and agents |
| `cwd` | str | CC | Working directory; `--list` output |
| `prompt_cache` | dict | CC | `warm`, `caching_observed`, `ttl`, `expires_at`, `recache_tokens_if_cold` (statusline CCH segment); `ttl` also sets the price of the last request's cache writes in the cost modal; `misses`, `last_miss_cause.causes` (dashboard `MISS:` after CRD/CWR) |
| `fast_mode` | bool | CC | Settings line `fast`; selects fast rates for the cost modal's last-request estimate |
| `thinking.enabled` | bool | CC | Settings line `thinking off` when `false` |
| `rate_limits` | dict | CC | Rate limit buckets: `{five_hour: {...}, seven_day: {...}}` |
| `rate_limits.five_hour` | dict | CC | 5-hour rolling rate limit: `{used_percentage: 0–100, resets_at: epoch}` |
| `rate_limits.five_hour.used_percentage` | float | CC | 0–100 |
| `rate_limits.five_hour.resets_at` | float | CC | Unix epoch (seconds) when limit resets |
| `rate_limits.seven_day` | dict | CC | 7-day rolling rate limit (same schema as five_hour) |
| `rate_limits.seven_day.used_percentage` | float | CC | 0–100 |
| `rate_limits.seven_day.resets_at` | float | CC | Unix epoch (seconds) when limit resets |
| `rate_limits.spend_limit` | dict | CC | Spend limit of a company gateway: `used_percentage`, `resets_at`, optional `used_usd`, `limit_usd`, `period`; SPL segment and dashboard row |
| `_limits_seen` | dict | statusline.main() | Per window `{used_percentage, resets_at, at}`: `at` is the epoch when this session first saw these numbers (`shared.stamp_limits()`). Snapshot only; absent when the session has no limits. See [Rate Limits](#rate-limits--account-wide-read-semantics) |
| `t` | **not present in snapshot** | — | History only; added when appending to JSONL |

**Forward Compatibility**: Monitor uses `dict.get()` (never KeyError) so unknown fields in future snapshots are silently ignored.

Every other statusline field is stored verbatim and not read.

### Transcript fields read by the monitor

Not part of the snapshot: these come from the session transcript (`~/.claude/projects/<project>/<sid>.jsonl`, assistant records' `message.usage`), read by the cost breakdown, token stats, agents and desktop sessions. Claude Code writes one assistant record per content block and repeats the request's usage on each, so usage is counted once per `message.id` / `requestId`.

| Field | Disposition | Notes |
|---|---|---|
| `message.id`, `requestId` | **consumed** — dedup key | One request = one key (`transcripts._usage_key`) |
| `message.model` | **consumed** — pricing | `<synthetic>` placeholders are skipped |
| `usage.input_tokens` / `output_tokens` / `cache_read_input_tokens` / `cache_creation_input_tokens` | **consumed** — tokens and cost | |
| `usage.cache_creation.ephemeral_1h_input_tokens` / `ephemeral_5m_input_tokens` | **consumed** — cost | 1-hour writes are priced at 2× input, 5-minute writes at the model's cache-write rate |
| `usage.speed` | **consumed** — `_get_pricing()` | `"fast"` selects the fast-mode rates |
| `usage.server_tool_use` | **consumed** — counts | Server-side web search / fetch requests (WSR / WFR); not priced |
| `tool_use` blocks named `WebSearch` / `WebFetch` | **consumed** — counts | Claude Code runs these tools itself; added to WSR / WFR |
| `usage.inference_geo` | **consumed** — cost | `"us"` multiplies every token category by 1.1 |
| `message.stop_reason` | **consumed** — agents | A final answer marks an agent as finished |
| `custom-title.customTitle`, `ai-title.aiTitle` | **consumed** — labels | A rename (`custom-title`) wins over the generated title |
| `entrypoint`, `cwd`, `requestedModel`, `timestamp` | **consumed** — desktop sessions | Origin tag, label, `[1m]` window hint, duration |
| `api-request` records (`id`, `timestamp`) with `requestRef` (assistant records) | **consumed** — desktop sessions | API time of a request: from its `api-request` record to the last assistant record that refers to it |
| `cost-state` records: `totalCostUSD`, `startTime` | **consumed** — desktop sessions, TDY / WEK | Claude Code's own session total, cumulative from `startTime`, written when a session closes. What it holds beyond the listed requests is added to the cost at the time of the record |
| `toolUseResult.agentId` / `runId` | **consumed** — desktop sessions | Started agents and workflow runs; those without a transcript and not covered by a later `cost-state` are reported as missing |
| `permissionMode` (user records), `effort` (assistant records) | **consumed** — settings line | Latest non-sidechain value; the statusline JSON has no permission mode, so CLI sessions read it here too (transcript head and tail only) |
| `usage.iterations`, `usage.service_tier`, `usage.output_tokens_details` | **ignored** | |

### Desktop app sessions (in memory only)

`transcripts.load_desktop_state()` builds a snapshot-shaped dict from the transcript of a session that has no statusline snapshot. It is never written to `DATA_DIR`. It uses the snapshot fields above (estimated values) plus:

| Field | Type | Description |
|---|---|---|
| `_source` | str | `"desktop"` |
| `_origin` | str | Entrypoint tag (`desk` for `claude-desktop`) |
| `_mtime` | float | Transcript mtime; drives staleness and UPD |
| `_session_cost` | dict | Cost breakdown, same shape as `transcripts._aggregate_session_cost()`; `cost_unlisted` is the part known only from a `cost-state` total, `agents_missing` the number of agent runs not counted |
| `effort` | dict | `{level}` from the latest assistant record; empty when the transcript has none |
| `permission_mode` | str | Raw mode of the latest prompt, e.g. `default` or `bypassPermissions`; an unknown mode is shown as written |

### Rate Limits — account-wide read semantics

`rate_limits` are **per-account** — shared across every session — yet each
session's statusline writes only what that session saw last. The file time does not
tell how old the numbers are: Claude Code also redraws an idle session, with its old
limits. The statusline therefore stores in `_limits_seen` when the numbers of each
window last changed, and `shared.account_rate_limits()` takes **each window from the
session whose numbers changed last** (the file time without a stamp). A time in the
future counts as unknown (`shared.snapshot_time()`). Both programs use it: the
statusline for its own line, the monitor through
`monitor.cached_freshest_rate_limits()` (main-thread, 0.5 s TTL, same
schema gate as `load_state`). `render_frame(..., rate_limits=<override>)` applies it;
with no override the function falls back to the passed session's own field.

**Age**: `monitor.cached_rate_limits_mtime()` returns per window the last write
that still showed its numbers (`render_frame(..., rate_limits_mtime=...)`). Past
`shared.STALE_DIM_SEC` (30 min) that window's row (5HL, 7DL, SPL) renders dim with
`(~13h old)`; FBL keeps its own age rule. A window that the newest snapshot does not
have is dropped once it is more than 30 minutes older than that snapshot.

**Caveat**: snapshots carry **no account identifier**, so with multiple accounts
running concurrently this may surface another account's limits. Single-account
(the common case) is exact.

### Claude Code session registry (read-only)

`<CLAUDE_CONFIG_DIR or ~/.claude>/sessions/<pid>.json` holds one record per
running interactive Claude Code session (`pid`, `sessionId`, `status`,
`updatedAt`, …) and is removed when the session exits. The format is not
documented by Anthropic (observed with Claude Code 2.1.325).
`transcripts.live_session_ids()` reads at most 64 records (64 KiB each, regular files
in a non-symlinked directory, 2 s TTL) and keeps the `sessionId`s whose process
is still running (Windows: `OpenProcess` + `GetExitCodeProcess`, never a signal).
A session listed there is not marked stale, whatever its mtime; any read problem
leaves the mtime rule alone.

### Fable weekly pool — external read of `.claude.json` (v1.16.0)

FBL is **not** part of the IPC snapshot and adds nothing to it — `SCHEMA_VERSION`
stays 1. Both statusline and monitor read it directly from Claude Code's own
config file via `shared.read_fable_weekly()`:

- **Path:** `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`
  (`shared.claude_json_path()`). Bounded read (`CLAUDE_JSON_MAX`, 8 MB); parsed
  only when `(mtime_ns, size)` changes (`shared._fable_cache`).
- **Field:** `cachedUsageUtilization` → `{fetchedAtMs, accountUuid, utilization{…, limits[]}}`.
  The bucket is the `limits[]` entry with `kind == "weekly_scoped"` whose
  `scope.model.display_name` starts with `Fable` — selected by content, never
  by index. `resets_at` is ISO-8601 (`shared.iso_to_epoch`).
- **Account check:** the cache is ignored when its `accountUuid` differs from
  `oauthAccount.accountUuid` in the same file (written under another login).
- **Display rule** (`shared.fable_display_state`): hidden when absent, older
  than 24 h or past `resets_at`; stale (dim, `~`) when older than
  30 minutes or 2 × `CC_AIO_MON_FABLE_REFRESH_SEC`, whichever is longer.
- **Validation:** malformed or non-finite percentages and fetch times (`NaN`
  or infinity) invalidate the cache entry. An unparseable reset timestamp
  suppresses the countdown; it does not crash the reader.
- **Never read:** `.credentials.json` or any OAuth token.

Refresher files in the data dir (see File Manifest):
`fable-refresh.stamp` (last attempt, backoff), `fable-refresh.lock` (singleton
lock held by the helper for its lifetime), `fable-refresh-settings.json`
(`{"disableAllHooks": true}`, passed to `claude -p --settings`).

The refresher is an internal, version-dependent best-effort fallback. The
statusline starts it only when a valid cached Fable bucket already exists and is
stale, the monitor while a desktop app session is on screen and the cache is
stale or missing (`shared.spawn_usage_refresh`). It sends one
`get_usage` control request without a prompt to `claude -p`. The child uses
hooks-disabled settings, `--no-session-persistence`, and an environment without
the `CLAUDECODE` nesting marker. A nonzero return code, communication error, or
absence of a fresh valid cache after the request is a failed refresh; a
communication error also cleans up the child process. `CC_AIO_MON_FABLE_REFRESH_SEC=0`
disables spawning. Without a desktop app session on screen, users must run
`/usage` once to create a missing cache and again after switching accounts.

### Account limits of desktop app sessions — the same cache

`shared.read_account_limits()` reads `utilization.five_hour` and
`utilization.seven_day` (`{utilization, resets_at}`) from the same cache, with the
same account check and validation, into the shape of the `rate_limits` field. A
window that is `null` has no row. For a desktop app session the monitor shows the
newer of this copy and the freshest statusline snapshot
(`monitor._desktop_limits`); a copy older than 24 h is ignored, one older than
30 minutes is dimmed with its age.

### Schema Version

**Current Value**: 1 (`shared.SCHEMA_VERSION`)

**Semantics**:
- Added to snapshot at write time by statusline: `{..., "_schema_version": 1}`
- `monitor.load_state()` **gates** on it: a snapshot tagged NEWER than the running
  build degrades to `None` (treated as unreadable) rather than risk a misread of
  an incompatible shape
- Missing or older tags default to `0` (pre-v1.10 snapshots) and stay readable
- Bumped when the JSON shape changes incompatibly (e.g., rename field, change nesting)

### File Size & Disk Full

| Scenario | Behavior |
|---|---|
| Snapshot + history write succeeds | Both files updated atomically (snapshot first, history after) |
| Disk full during temp write | `OSError` caught; temp file cleaned up; no main file touched |
| Disk full after replace (post-rename) | Snapshot persists; history append fails silently; snapshot_ok flag still True so history write is attempted |
| File > MAX_FILE_SIZE (1 MB) | Snapshot itself is just one JSON object (rarely > 1 KB); history file is trimmed separately |

---

## File 2: Session History — `<sid>.jsonl`

### Purpose

Append-only sequence of all snapshots. Used by both statusline (for BRN/CTR rate computation) and monitor (BRN/CTR, cost thirds and TDY/WEK).

### Full Path

`<DATA_DIR>/<sid>.jsonl` where `<sid>` matches `_SID_RE`.

Example: `$TMPDIR/claude-aio-monitor/default.jsonl`

### Writing (statusline.py)

**Function**: `write_shared_state()` (`statusline.py`; the surrounding alignment guard at `statusline.py` aborts the append if the snapshot write failed)

After successful snapshot write:

1. Append one JSON object per line (JSONL format)
2. Each line: `{**snapshot_dict, "_schema_version": SCHEMA_VERSION, "t": time.time()}`
3. No fsync (relies on OS buffering + rename for atomicity)
4. Check file size after write; if `> MAX_FILE_SIZE`, call `_trim_history()`

**Concurrency**: the append and the read→rewrite trim are serialized via a
sidecar lock file `<sid>.jsonl.lock` (`shared.lock_file_handle()` — fcntl on
Unix, msvcrt on Windows). Without it, a concurrent statusline append landing
between the trim's read and its atomic replace would be silently lost. The writer
waits at most `LOCK_WAIT` (2 s) for the lock, `load_history()` at most
`LOCK_READ_WAIT` (0.05 s); after that both go on without it. The sidecar is empty,
is not a session file (no `.json`/`.jsonl` glob matches it) and is deleted an hour
after its last use once its history is gone.

**Trim Policy** (`statusline.py`):

- **Trigger**: File size > 1 MB (`MAX_FILE_SIZE`)
- **Read**: the last 10 MB (`HISTORY_AGGREGATE_MAX`, `shared.read_tail`); a larger file still yields its newest whole lines
- **Trim target**: Last 1000 lines (`HISTORY_TRIM_TO`), at most `MAX_FILE_SIZE // 2` bytes including the daily baselines
- **Daily baselines**: for the dropped part, the first and last cost of each of the newest 8 local days with entries (`HISTORY_DAILY_KEEP`) stay as compact lines `{"_schema_version", "_daily": 1, "t", "cost": {"total_cost_usd"}}` before the kept lines. `monitor.calc_cross_session_costs()` reads them like any entry, so TDY and WEK match an untrimmed history; `load_history()` skips them
- **Atomic rewrite**: Temp file → replace (same pattern as snapshot)
- **Malformed line handling**: Kept lines that fail `json.loads()` are silently dropped during trim
- **Best-effort**: OSError during trim is caught; original file left alone

### Reading (shared.py + monitor.py)

**Function**: `load_history(sid, n=HISTORY_RATE_SAMPLES, data_dir=None)` (`shared.py`)

Single source of truth for both statusline and monitor. `HISTORY_RATE_SAMPLES`
defaults to 120 — at ~1 statusline event/min this is a ~2-hour rolling window.

```python
def load_history(sid, n=HISTORY_RATE_SAMPLES, data_dir=None):
    """Read last n JSONL history entries for session `sid`.
    
    Returns list of parsed dicts (best-effort — malformed lines skipped).
    Returns [] on invalid SID, unsafe data dir, or read failure.
    """
    dd = data_dir if data_dir is not None else DATA_DIR
    sid_s = str(sid)
    if not _SID_RE.match(sid_s) or sid_s in RESERVED_SIDS:
        return []
    if not is_own_dir(dd):
        return []
    # under the sidecar lock, waiting LOCK_READ_WAIT at most
    raw = read_tail(dd / f"{sid_s}.jsonl", HISTORY_READ_MAX)
    if raw is None:
        return []
    lines = raw.splitlines()
    out = []
    for ln in lines[-n:]:
        entry = json_object(ln)
        if entry is not None and schema_readable(entry) and not entry.get("_daily"):
            out.append(entry)
    return out
```

**Bounded Read**: `HISTORY_READ_MAX = MAX_FILE_SIZE * 2 = 2 MB`

- Protects against unbounded file growth (e.g., TOCTOU race where file is resized between stat and read)
- `shared.read_tail` reads at most the last 2 MB; for a larger file the first, possibly partial line is dropped, so the newest records stay readable

**Encoding**: UTF-8 strict per record. An undecodable line is skipped; later valid records remain readable.

**Malformed Line Handling**: `shared.json_object()` rejects malformed JSON, non-object values and decoder recursion failures. Each bad record is skipped without changing the file.

### JSONL Schema (Per-Line)

Each line is a JSON object with these fields:

| Field | Type | Set by | Description |
|---|---|---|---|
| All snapshot fields... | ... | statusline | See Snapshot schema above |
| `_schema_version` | int | statusline | Contract version (current: 1) |
| `t` | float | statusline | Unix timestamp (seconds); `time.time()` at write |

**Example Line**:
```json
{"session_id":"default","model":{"display_name":"Opus 4.8","id":"claude-opus-4-8"},"context_window":{"context_window_size":200000,"used_percentage":45.5},"cost":{"total_cost_usd":0.15},"rate_limits":{"five_hour":{"used_percentage":10,"resets_at":1716379200},"seven_day":{"used_percentage":5,"resets_at":1716639600}},"_schema_version":1,"t":1716292800.123}
```

### File Size Management

| Constant | Value | Purpose |
|---|---|---|
| `MAX_FILE_SIZE` | 1 MB (1048576) | Trim trigger threshold |
| `HISTORY_READ_MAX` | 2 MB (2097152) | Bounded read cap (1 MB + 1 MB headroom) |
| `HISTORY_AGGREGATE_MAX` | 10 MB | Bounded read cap of the trim and of the TDY / WEK scan |
| `HISTORY_TRIM_TO` | 1000 lines | Target line count after trim |
| `HISTORY_DAILY_KEEP` | 8 days | Active days whose cost baselines survive a trim |

**Trim Workflow**:
1. Write appends new JSONL line
2. Check `path.stat().st_size > MAX_FILE_SIZE`
3. If yes: read the end of the file (max 10 MB, `HISTORY_AGGREGATE_MAX`), split to lines, keep the daily baselines and the newest lines within the trim target, rewrite atomically
4. On read/write error: silently return (file left alone)

---

## File 3: Pulse History — `pulse.jsonl`

### Purpose

Persistent log of Anthropic API stability samples (fetched every 30 sec). **Not a reader IPC channel**: the monitor renders the pulse modal from the in-process `pulse.get_pulse_snapshot()` (thread-safe in-memory read), never from this file. `pulse.jsonl` is a log for external tooling. At start the monitor only removes old records from it; the smoothed score and P50/P95 begin empty and build up from new samples.

### Full Path

`<DATA_DIR>/pulse.jsonl`

Example: `$TMPDIR/claude-aio-monitor/pulse.jsonl`

### Writing (pulse.py)

**Function**: `_append_log(snap)` (`pulse.py`)

Called by `_refresh_once()` after each fetch + ping cycle.

Records a condensed entry (raw score, not smoothed):

```python
rec = {
    "ts": snap.get("wall_t") or time.time(),      # wall-clock timestamp
    "score": snap.get("raw_score") if ... else snap.get("score"),  # 0–100 or None
    "level": snap.get("level"),      # "ok" | "degraded" | "bad" | "error"
    "indicator": snap.get("indicator"),  # "none" | "maintenance" | "minor" | "major" | "critical"
    "incidents": len(snap.get("incidents") or []),  # incident count
    "latency_ms": snap.get("latency_ms"),  # float | None (failed or HTTP 5xx)
    "error": snap.get("error"),      # error tag if fetch failed ("HTTP 503", "timeout", etc.)
}
line = json.dumps(rec) + "\n"
```

**Append Pattern** (`pulse.py`):
```python
with open(LOG_PATH, "a", encoding="utf-8") as f:
    f.write(line)
```

No temp file; appends directly. Rotation guard called after every `ROTATE_CHECK_EVERY` writes.

### Retention Policy

**Startup Cleanup** (`pulse.py`):
- Drops entries older than `LOG_AGE_CUTOFF = 24 hours`
- Hard cap: max `LOG_STARTUP_CAP = 2000` records kept
- Called once in `start_pulse_worker()` before launching worker thread

**Runtime Rotation** (`pulse.py`):
- Every `ROTATE_CHECK_EVERY = 100` appends, check file size
- If `file.stat().st_size > LOG_MAX_BYTES (1 MB)`: trim to last `LOG_TRIM_TARGET = 500` lines
- Bounded read (2 MB cap) protects against TOCTOU growth

### JSONL Schema (Per-Line)

| Field | Type | Description |
|---|---|---|
| `ts` | float | Wall-clock Unix timestamp (seconds); `time.time()` |
| `score` | int \| None | 0–100 stability score (raw, not smoothed); None on error |
| `level` | str | "ok" \| "degraded" \| "bad" \| "error" |
| `indicator` | str | "none" \| "maintenance" \| "minor" \| "major" \| "critical" |
| `incidents` | int | Count of active incidents on status page |
| `latency_ms` | float \| None | API ping latency (TLS + HTTP round-trip); None if timeout, error or an HTTP 5xx answer |
| `error` | str \| None | Error tag if fetch failed; None if success |

**Sampling Interval**: ~30 sec (`FETCH_INTERVAL`)

**Example Line**:
```json
{"ts":1716292800.123,"score":95,"level":"ok","indicator":"none","incidents":0,"latency_ms":125.4,"error":null}
```

---

## File 4: Monitor Crash Log — `monitor-crash.log`

### Purpose

Post-mortem diagnosis of unhandled exceptions in the monitor process. Survives outside the alt-screen buffer so users can inspect after a crash.

### Full Path

`<DATA_DIR>/monitor-crash.log`

Example: `$TMPDIR/claude-aio-monitor/monitor-crash.log`

### Writing (monitor.py)

**Function**: `_install_crash_logger()` (`monitor.py`)

Installed once at startup via `sys.excepthook = excepthook`. Captures any uncaught exception. The hook leaves the alternate screen first, so the traceback and the path of the log stay readable in the terminal.

```python
def excepthook(exc_type, exc_value, tb):
    try:
        if ensure_data_dir(DATA_DIR):
            log_path = DATA_DIR / "monitor-crash.log"
            rotate_crash_log(log_path, always=True)  # always preserve prior traceback
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(f"monitor v{VERSION} crashed at {time.ctime()}\n")
                f.write(f"platform: {sys.platform}, python: {sys.version}\n")
                f.write(f"encoding: stdout={sys.stdout.encoding}, fs={sys.getfilesystemencoding()}\n")
                f.write("\n---\n")
                traceback.print_exception(exc_type, exc_value, tb, file=f)
    except Exception:
        pass  # never break exit on diag failure
    sys.__excepthook__(exc_type, exc_value, tb)
```

### Rotation Policy

**Function**: `rotate_crash_log(path, max_bytes=MAX_FILE_SIZE, always=False)` (`shared.py`)

Two rotation modes, selected by the caller:

- `always=False` (default): size-gated — rotate only when `path.stat().st_size > max_bytes`. Suitable for callers that only care about bounding disk growth.
- `always=True` (used by `_install_crash_logger` since v1.12.2): rotate on every call regardless of size. Used by the crash logger so that two crashes in quick succession do not silently overwrite each other.

Both modes:
1. `path.replace(path.with_suffix(path.suffix + ".1"))` (atomic rename)
2. Drop any pre-existing `.log.1` to keep only 2 entries on disk
3. Best-effort: any OSError silently swallowed

| Scenario (v1.12.2+, monitor crash logger) | Result |
|---|---|
| 1st crash | `monitor-crash.log` created |
| 2nd crash (any size) | Previous traceback preserved as `monitor-crash.log.1`; new crash written to fresh `monitor-crash.log` |
| 3rd crash | Drop old `.log.1`, rename current → `.log.1`, create fresh `monitor-crash.log` |

The crash log retains **the two most recent crashes** (current + `.log.1`). Rotation is now both a disk-growth guard (default behavior) and a diagnostic preservation guarantee (when called with `always=True`).

### Content Format

```
monitor v1.22.0 crashed at Sat Dec 26 14:30:45 2026
platform: win32, python: 3.14.0 (…)
encoding: stdout=utf-8, fs=utf-8

---
Traceback (most recent call last):
  File "monitor.py", line 2500, in main
    ... (full traceback)
...
```

### Reading

Monitor does not read this file; it is for manual post-mortem inspection by the user. Check lock file path in error message points to crash log location.

---

## File 5: Monitor Singleton Lock — `monitor.lock`

### Purpose

Enforce mutual exclusion across two writers: at most one interactive `monitor.py` process at a time, AND `update.py --apply` cannot run while monitor.py is live (it acquires the same lock). `monitor.py --list` mode is exempt (one-shot, no lock required; it still runs the retention purge of `list_sessions()`).

### Full Path

`<DATA_DIR>/monitor.lock`

Example: `$TMPDIR/claude-aio-monitor/monitor.lock`

### New in v1.12.0

Lock file mechanism introduced to prevent multiple monitors from corrupting the TUI or polling state simultaneously.

### Acquisition

**Function**: `acquire_singleton_lock(lock_path)` (`shared.py`)

```python
def acquire_singleton_lock(lock_path):
    """Try to acquire an exclusive non-blocking file lock.
    
    Returns open file handle on success (caller MUST keep reference).
    Returns None if another process already holds the lock.
    Cross-platform: msvcrt on Windows, fcntl elsewhere.
    Best-effort PID write for human inspection.
    """
    try:
        fh = open(lock_path, "a+")
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            import msvcrt
            # Ensure byte 0 exists for msvcrt.locking() to grab
            try:
                fh.seek(0, 2)  # end of file
                if fh.tell() == 0:
                    fh.write("\0")
                    fh.flush()
                fh.seek(0)
            except OSError:
                pass
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        try:
            fh.close()
        except OSError:
            pass
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except OSError:
        pass  # lock held; PID write is best-effort
    return fh
```

### Platform-Specific Behavior

| OS | Mechanism | Semantics |
|---|---|---|
| Unix (Linux, macOS) | `fcntl.flock(fh.fileno(), LOCK_EX \| LOCK_NB)` | Exclusive non-blocking lock; OS releases on process exit (including SIGKILL) |
| Windows | `msvcrt.locking(fh.fileno(), LK_NBLCK, 1)` | Locks byte 0 (placeholder written first if file empty); released on handle close or process exit |

**Idempotent Release**: OS automatically releases lock when process exits, even on forceful termination (kill -9). No explicit unlock needed.

### Usage in monitor.py

**Source**: `monitor.py`

```python
if ensure_data_dir(DATA_DIR):
    _SINGLETON_LOCK_HANDLE = acquire_singleton_lock(DATA_DIR / "monitor.lock")
    if _SINGLETON_LOCK_HANDLE is None:
        sys.exit(
            "Error: another monitor.py instance is already running.\n"
            f"Lock file: {DATA_DIR / 'monitor.lock'} (inspect for PID)\n"
            "Close the other instance, or delete the lock file if it is stale."
        )
```

- Called once at startup (before main loop)
- Stored in module-level variable to keep handle alive for process lifetime
- If lock acquisition fails: print error + exit(1)

### PID Write for Human Inspection

After acquiring lock, `acquire_singleton_lock()` writes the current PID to the file:

```python
fh.seek(0)
fh.truncate()
fh.write(str(os.getpid()))
fh.flush()
```

User can inspect: `cat $TMPDIR/claude-aio-monitor/monitor.lock` to see which process ID holds the lock.

### Lock Semantics for `--list` Mode

`--list` prints sessions and exits. It does not change any live session data,
but `list_sessions()` applies the same retention purge as the interactive
monitor (see [Retention](#retention)); it also deletes snapshots without a model
name older than 1 h. Bypasses lock acquisition:

```python
if ensure_data_dir(DATA_DIR):
    sessions = list_sessions()  # retention purge, then listing; no lock
```

Multiple `--list` invocations can run concurrently with monitor or each other.

---

## Atomicity Guarantees

### Snapshot (`<sid>.json`)

| Aspect | Guarantee | Cross-Platform Notes |
|---|---|---|
| Write | Atomic via temp file + `Path.replace()` | Windows: `MoveFileExW`, tried again for 0.25 s while a reader has the file open; Unix: atomic `rename()` |
| Concurrent reads | Safe during replace (OS handles) | Reader sees old or new, never torn file |
| fsync | **Not used** | Relies on OS buffering + FS guarantees |
| Disk full | Temp file cleaned up; original file untouched | Exception caught; no partial file |

### History JSONL (`<sid>.jsonl`)

| Aspect | Guarantee | Notes |
|---|---|---|
| Append | Non-atomic write under `<sid>.jsonl.lock` | Without the lock (2 s wait over, or refused) appends may interleave; reader sees any subset of complete lines |
| Trim | Atomic via temp file + replace, under the same lock | Same pattern as snapshot |
| Concurrent reads | Safe; `load_history()` takes the lock for up to 0.05 s; reader may skip partially-written line (ends mid-JSON) | `splitlines()` stops at `\n`; incomplete line dropped by `json.loads()` |
| Line boundaries | Caller ensures each `write(entry + "\n")` | `\n` delimiter is critical for splitter |

### Pulse Log (`pulse.jsonl`)

| Aspect | Guarantee | Notes |
|---|---|---|
| Append | Non-atomic append; direct write | Same as history; any subset of lines visible |
| Rotation | Atomic trim via temp file + replace | Runtime guard every 100 appends |
| Startup cleanup | Atomic rewrite | Called once before worker thread starts |

### Monitor Crash Log (`monitor-crash.log`)

| Aspect | Guarantee | Notes |
|---|---|---|
| Rotate | Atomic rename to `.log.1` | Pre-write check; best-effort on OSError |
| Write | Non-atomic (direct write) | `open(mode="w")` truncates; exception hook never crashes |

### Singleton Lock (`monitor.lock`)

| Aspect | Guarantee | Notes |
|---|---|---|
| Acquire | Atomic on both platforms | fcntl/msvcrt guarantee exclusive hold |
| Release | Automatic on process exit | Includes SIGKILL; no explicit unlock needed |
| PID write | Best-effort | Failure to write PID does not invalidate lock |

---

## Schema Version Evolution

### Current State

- **`SCHEMA_VERSION`** = 1 (`shared.py`)
- **Version in file**: `_schema_version: 1` added to every snapshot & history entry by statusline.py

### Backward Compatibility

Monitor reads via `dict.get("_schema_version")` → defaults to `None` if absent:
- Pre-v1.10 snapshots (no `_schema_version` field) are tolerated
- Unknown fields in snapshots are silently ignored (defensive dict.get)
- Unknown future `_schema_version` values **are gated** in every reader through `shared.schema_readable()` (or the same inline check): `monitor.load_state()` returns `None` for such a snapshot (UI shows "no data" until the monitor restarts post-update); `list_sessions()` does not offer it in the picker; `shared.load_history()` and `calc_cross_session_costs()` skip such history lines; the rate-limit readers skip such records

### Breaking Shape Changes

When a breaking JSON shape change is needed, bump `SCHEMA_VERSION` in `shared.py` (the version gate above then applies) and document the migration path in CHANGELOG.

### Deprecation Timeline

No deprecated fields yet. When a field is retired:
1. Keep field in snapshot for 1–2 releases (backward compat)
2. Monitor ignores the field (already using dict.get)
3. Statusline stops writing it (or writes `null`)
4. Remove from schema doc

---

## Cross-Platform Notes

### Windows Considerations

| Issue | Mitigation |
|---|---|
| Reserved device names (CON, PRN, NUL, etc.) | Rejected by `_SID_RE` negative lookahead |
| Path separator (`\` vs `/`) | `pathlib.Path` normalizes automatically |
| Junctions / reparse points | Rejected by `is_safe_dir()` (checks `FILE_ATTRIBUTE_REPARSE_POINT`) |
| Temp dir location | `%LOCALAPPDATA%\Temp\` (typically `C:\Users\<user>\AppData\Local\Temp`) |
| File locking | `msvcrt.locking()` with LK_NBLCK (non-blocking, polled up to the wait limit) |
| fsync absence | Relies on NTFS buffering + `MoveFileExW` |

### Unix / Linux / macOS

| Issue | Mitigation |
|---|---|
| Permissions | 0o700 (rwx------) enforced on dir; chmod'd even if umask restricts |
| Symlinks | Rejected by `is_safe_dir()` via `lstat()` (TOCTOU-resistant) |
| Temp dir | Linux usually `/tmp`, macOS `/var/folders/<hash>/T/`; via `tempfile.gettempdir()` |
| File locking | `fcntl.flock()` with LOCK_EX \| LOCK_NB (exclusive non-blocking, polled up to the wait limit) |
| Atomicity | `rename()` system call is atomic (OS guarantee) |

### WSL / MSYS

- `tempfile.gettempdir()` returns system temp (usually `/tmp`)
- Symlink + permission handling follows Unix path
- File locking via fcntl (same as Linux)

---

## Summary: File Manifest

| File | Purpose | Writer(s) | Reader(s) | Atomicity | Lifetime |
|---|---|---|---|---|---|
| `<sid>.json` | Session snapshot | statusline | monitor, statusline (account limits) | Atomic replace | Marked inactive after 30 min idle; purged after 48 h |
| `<sid>.jsonl` | Session history | statusline | statusline (rates), monitor (trends) | Atomic trim; non-atomic append | Trimmed to 1000 lines @ 1 MB; purged 8 days after its last write (7-day WEK window + 1 day), so it outlives its snapshot |
| `<sid>.jsonl.lock` | Serializes append, trim and read of the history | statusline, monitor | — | fcntl/msvcrt lock | Deleted 1 h after its last use once the history is gone |
| `purge.stamp` | Time of the last daily purge (its mtime; empty) | statusline | statusline | Atomic replace | Persistent, rewritten once a day |
| `pulse.jsonl` | API stability log (persistence only — monitor displays from in-memory `get_pulse_snapshot()`) | pulse.py (worker) | pulse.py (startup cleanup, rotation), external tools | Atomic trim; non-atomic append | Trimmed to 500 lines @ 1 MB; startup cleanup drops >24h entries |
| `monitor-crash.log` | Crash traceback | monitor (excepthook) | User (post-mortem) | None (diagnostic only) | Rotated to `.log.1` on every crash (v1.12.2+); size guard still applies for non-crash callers |
| `monitor.lock` | Singleton lock | monitor, `update.py --apply` | the same two (check at startup) | Atomic fcntl/msvcrt | Process lifetime; auto-released on exit |
| `fable-refresh.stamp` | Usage refresh backoff (epoch of last attempt) | statusline, monitor | statusline, monitor | Atomic replace | Persistent, rewritten at most once per TTL |
| `fable-refresh.lock` | Usage refresher singleton lock | statusline `--refresh-fable` | statusline `--refresh-fable` | Atomic fcntl/msvcrt | Helper lifetime |
| `fable-refresh-settings.json` | `claude -p --settings` file (hooks disabled); reserved stem | statusline `--refresh-fable` | Claude Code CLI | Atomic replace | Persistent, rewritten per refresh |

### Retention

`shared.purge_data_dir()` deletes orphan `*.tmp` older than 60 s, snapshots older than
`DEAD_SESSION_TTL` (48 h), histories older than `HISTORY_RETENTION_SEC` (8 days) and
`*.jsonl.lock` files without a history older than 1 h. The statusline runs it at most
once a day (`purge.stamp`), the monitor at start and whenever it lists sessions. Files
with a reserved or invalid name stay.

---

## Error Cases & Silent Failures

All IPC is best-effort. No exceptions are raised to the user—errors are logged or silently swallowed:

| Operation | Error Behavior |
|---|---|
| `write_shared_state()` on disk full | Snapshot temp cleanup; history append skipped; function returns silently |
| `load_state()` on malformed JSON | Returns `None` (no exception) |
| `load_history()` on partial line | Line skipped; rest of history returned |
| Trim on OSError | Original file left alone; function returns silently |
| Lock acquisition on occupied lock | Print error msg; `sys.exit(1)` |
| Crash log write on OSError | Exception hook swallows error; still prints to stderr |

---

## Glossary

| Term | Definition |
|---|---|
| **Atomic write** | All-or-nothing: file replace via NamedTemporaryFile + Path.replace(); no partial state visible |
| **Best-effort** | Operation may silently fail (OSError caught); no exception raised |
| **JSONL** | JSON Lines format: one JSON object per line, newline-delimited |
| **TOCTOU** | Time-of-check to time-of-use race condition; mitigated by bounded reads + lstat |
| **Reparse point** | Windows junction or symlink (detected via `FILE_ATTRIBUTE_REPARSE_POINT` flag) |
| **Sentinel** | Placeholder byte (written to lock file to give msvcrt.locking() something to grab) |

---

## Index

**Files**
- [Snapshot (`<sid>.json`)](#file-1-session-snapshot--sidjson)
- [History (`<sid>.jsonl`)](#file-2-session-history--sidjsonl)
- [Pulse Log (`pulse.jsonl`)](#file-3-pulse-history--pulsejsonl)
- [Crash Log (`monitor-crash.log`)](#file-4-monitor-crash-log--monitor-crashlog)
- [Lock (`monitor.lock`)](#file-5-monitor-singleton-lock--monitorlock)

**Concepts**
- [Base Directory](#base-directory)
- [Session ID Constraints](#session-id-constraints)
- [Atomicity Guarantees](#atomicity-guarantees)
- [Cross-Platform Notes](#cross-platform-notes)
- [Schema Version Evolution](#schema-version-evolution)
- [Error Handling](#error-cases--silent-failures)

**Functions** (with source)
- `ensure_data_dir()` – `shared.py`
- `is_safe_dir()`, `is_own_dir()` – `shared.py`
- `account_rate_limits()`, `window_time()`, `stamp_limits()` – `shared.py`
- `purge_data_dir()` – `shared.py`
- `safe_read()` – `shared.py`
- `load_history()` – `shared.py`
- `load_state()` – `monitor.py`
- `write_shared_state()` – `statusline.py`
- `acquire_singleton_lock()` – `shared.py`
- `rotate_crash_log()` – `shared.py`

---

**Document Version**: 1.22.0\
**Last Verified**: 2026-12-26
