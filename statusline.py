#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Claude AIO Monitor — statusline for Claude Code.

Stdlib-only status line script (uses shared.py for helpers).
Reads JSON from stdin (Claude Code status line protocol), outputs single ANSI-colored line.
Segments drop from the right when terminal is narrow.
CC notifications share the status line row — no full-width padding.

Config env vars:
    CLAUDE_STATUS_WARN  — yellow threshold % (default 50)
    CLAUDE_STATUS_CRIT  — red threshold % (default 80)
    CC_AIO_MON_FABLE_REFRESH_SEC — Fable pool refresh TTL in s (default 300, 0 = read-only)

Config file:
    $CLAUDE_CONFIG_DIR or ~/.claude/cc-aio-mon-projects.json — switches on the PRJ
    project segment (docs/PROJECT-SEGMENT.md); absent = off

Entry points:
    statusline.py                  — status line (JSON on stdin)
    statusline.py --refresh-fable  — detached Fable usage refresher (spawned by the above)
"""

import json
import os
import pathlib
import signal
import struct
import subprocess
import sys
import time
from datetime import datetime

from shared import (as_dict, json_object, calc_rates as _calc_rates, _num, _sanitize, safe_read, read_tail, is_safe_dir, atomic_write_text,
                    f_tok, f_cost_value, f_cd, nonnegative_number,
                    ensure_data_dir, ensure_utf8_stdout, load_history as _shared_load_history,
                    lock_file_handle, unlock_file_handle, acquire_singleton_lock, which_abs,
                    _SID_RE, _ANSI_RE, MAX_FILE_SIZE, HISTORY_AGGREGATE_MAX, HISTORY_RATE_SAMPLES,
                    DATA_DIR, RESERVED_SIDS, SCHEMA_VERSION, schema_readable, MIN_EPOCH,
                    strip_context_suffix, level_color, brn_color,
                    char_width,
                    read_fable_weekly, fable_display_state, FABLE_REFRESH_SEC, FABLE_SETTINGS_STEM,
                    STALE_DIM_SEC,
                    projects_config_path, load_projects_config, resolve_project,
                    effort_level, context_tokens,
                    R, B, C_RED, C_GRN, C_YEL, C_DIM, C_MUT, C_WHT, C_LABEL, C_MONEY)



_IS_WIN = sys.platform == "win32"

if _IS_WIN:
    import ctypes
else:
    import fcntl
    import termios


def _get_terminal_width(fallback: int = 80) -> int:
    """Reliable terminal width even when stdout/stdin/stderr are piped.

    Claude Code runs statusline.py as a subprocess with all fds piped, so
    shutil.get_terminal_size() always returns the fallback. We bypass this by
    opening the controlling terminal device directly:
      Windows: \\\\.\\CON  (always available, not affected by pipe)
      Unix:    /dev/tty   (controlling terminal of the process)
    """
    # 1. Caller-set env var (most reliable in pipe scenarios)
    try:
        val = int(os.environ.get("COLUMNS", ""))
        if val > 0:
            return val
    except (ValueError, TypeError):
        pass

    # 2. Standard fds — works when not piped
    for fd in (2, 0, 1):
        try:
            return os.get_terminal_size(fd).columns
        except OSError:
            continue

    # 3. Open controlling terminal directly — bypasses pipe redirection
    if _IS_WIN:
        try:
            kernel32 = ctypes.windll.kernel32
            # ctypes defaults foreign-function restype to c_int (32-bit). A
            # HANDLE is pointer-sized, so on 64-bit Windows the value returned
            # by CreateFileW would be truncated/sign-extended and the handle
            # corrupted — GetConsoleScreenBufferInfo then fails and this whole
            # branch becomes a no-op. Declare the real types so the handle
            # survives intact.
            kernel32.CreateFileW.restype = ctypes.c_void_p
            kernel32.CreateFileW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ]
            kernel32.GetConsoleScreenBufferInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            _INVALID_HANDLE = ctypes.c_void_p(-1).value
            # CONOUT$ is the Windows console output device — works even when
            # stdout/stderr are piped (Claude Code subprocess context)
            h = kernel32.CreateFileW(
                "CONOUT$",
                0x80000000,  # GENERIC_READ
                0x3,         # FILE_SHARE_READ | FILE_SHARE_WRITE
                None,
                3,           # OPEN_EXISTING
                0,
                None,
            )
            if h not in (None, 0, _INVALID_HANDLE):
                try:
                    csbi = ctypes.create_string_buffer(22)
                    if kernel32.GetConsoleScreenBufferInfo(h, csbi):
                        _, _, _, _, _, left, _, right, _, _, _ = struct.unpack("hhhhHhhhhhh", csbi.raw)
                        w = right - left + 1
                        if w > 0:
                            return w
                finally:
                    kernel32.CloseHandle(h)
        except Exception:
            pass
    else:
        try:
            with open("/dev/tty") as tty:
                packed = fcntl.ioctl(tty, termios.TIOCGWINSZ, b"\x00" * 8)
                _, cols, _, _ = struct.unpack("HHHH", packed)
                if cols > 0:
                    return cols
        except Exception:
            pass

    return fallback


# ---------------------------------------------------------------------------
# Formatting — single-line, no background (CC notifications share the row)
# ---------------------------------------------------------------------------
_SEP = f" {C_DIM}\u2502{R} "  # │
_SEP_VLEN = 3  # " │ "


# ---------------------------------------------------------------------------
# Segment builders — each returns (text, visible_length) or None
# ---------------------------------------------------------------------------
def seg_model(data):
    name = _sanitize(as_dict(data.get("model")).get("display_name", ""))
    name = strip_context_suffix(name).replace(" (200k)", "")
    text = f"{B}{C_LABEL}{name}{R}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_effort(data):
    """Effort level (EFF) from the stdin `effort.level`, the value the
    dashboard shows in its settings line. Hidden when Claude Code sends none
    (older versions, a model without effort levels)."""
    level = effort_level(data)
    if not level:
        return None
    text = f"{C_LABEL}{B}EFF{R} {C_WHT}{level}{R}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_ctx(data):
    cw = as_dict(data.get("context_window"))
    pct = round(max(0.0, min(100.0, _num(cw.get("used_percentage")))))
    total = _num(cw.get("context_window_size"), 0)
    used = context_tokens(cw) if total else 0
    c = level_color(pct)
    tok = f" {C_MUT}{f_tok(used)}/{f_tok(int(total))}{R}" if total else ""
    text = f"{C_LABEL}{B}CTX{R} {c}{pct}%{R}{tok}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_5hl(data, age_s=None):
    """`age_s` = age of a last-known value shown in place of a missing one
    (None = live or unknown). Older than STALE_DIM_SEC renders dim with `~`,
    the same rule as FBL."""
    rl = as_dict(data.get("rate_limits"))
    if not rl:
        return None
    fh = as_dict(rl.get("five_hour"))
    if not fh:
        return None
    pct = round(_num(fh.get("used_percentage")))
    resets = _num(fh.get("resets_at"), 0)
    now = time.time()
    if resets > 0 and resets < now:
        pct = 0
    if age_s is not None and age_s > STALE_DIM_SEC:
        lbl, c, rc, approx = C_DIM, C_DIM, C_DIM, "~"
    else:
        lbl, c, rc, approx = C_LABEL, level_color(pct), C_MUT, ""
    reset_str = f" {rc}\u2192 {f_cd(resets)}{R}" if resets > now else ""
    text = f"{lbl}{B}5HL{R} {c}{approx}{pct}%{R}{reset_str}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_7dl(data):
    rl = as_dict(data.get("rate_limits"))
    if not rl:
        return None
    sd = as_dict(rl.get("seven_day"))
    if not sd:
        return None
    pct = round(_num(sd.get("used_percentage")))
    resets = _num(sd.get("resets_at"), 0)
    now = time.time()
    if resets > 0 and resets < now:
        pct = 0
    c = level_color(pct)
    reset_str = f" {C_MUT}\u2192 {f_cd(resets)}{R}" if resets > now else ""
    text = f"{C_LABEL}{B}7DL{R} {c}{pct}%{R}{reset_str}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_fable(entry, now=None, ttl=None):
    """Fable weekly pool (FBL). `entry` comes from shared.read_fable_weekly().
    Absent bucket / too old / past reset → no segment. A stale cache renders
    dim with a `~` so an old number never passes for a live one."""
    state = fable_display_state(entry, now=now, ttl=ttl)
    if state == "hidden":
        return None
    t = time.time() if now is None else now
    pct = round(_num(entry.get("used_percentage")))
    resets = _num(entry.get("resets_at"), 0)
    if state == "stale":
        lbl, c, rc, approx = C_DIM, C_DIM, C_DIM, "~"
    else:
        lbl, c, rc, approx = C_LABEL, level_color(pct), C_MUT, ""
    reset_str = f" {rc}→ {f_cd(resets)}{R}" if resets > t else ""
    text = f"{lbl}{B}FBL{R} {c}{approx}{pct}%{R}{reset_str}"
    return text, sum(char_width(ch) for ch in _ANSI_RE.sub("", text))


_CACHE_SHOW_S = 50 * 60     # CCH stays hidden while more than this remains
_CACHE_WARN_FRAC = 0.2      # yellow below this fraction of the TTL
_CACHE_TTL_SECONDS = {"5m": 5 * 60, "1h": 60 * 60}


def _cache_ttl_seconds(ttl):
    """'5m' -> 300, '1h' -> 3600; anything else -> None (no yellow threshold)."""
    return _CACHE_TTL_SECONDS.get(ttl) if isinstance(ttl, str) else None


def seg_cache(data, now=None):
    """Prompt-cache countdown (CCH) from the documented `prompt_cache` object
    (Claude Code v2.1.251+). Hidden until the object exists and caching was
    observed, and while more than 50 min remain. Green countdown, yellow below
    20 % of the TTL, red `cold` plus the tokens the next request re-caches once
    the prefix has left its TTL. A warm cache without a usable expiry renders
    nothing — no guessing."""
    pc = as_dict(data.get("prompt_cache"))
    if pc.get("caching_observed") is not True:
        return None
    t = time.time() if now is None else now
    exp = nonnegative_number(pc.get("expires_at"))
    warm = pc.get("warm")
    if warm is True and exp and exp > t:
        left = exp - t
        if left > _CACHE_SHOW_S:
            return None
        ttl_s = _cache_ttl_seconds(pc.get("ttl"))
        c = C_YEL if ttl_s and left < ttl_s * _CACHE_WARN_FRAC else C_GRN
        cd = f_cd(exp, now=t) if left >= 60 else "<1m"
        text = f"{C_LABEL}{B}CCH{R} {c}{cd}{R}"
    elif warm is False or (warm is True and exp):
        tok = nonnegative_number(pc.get("recache_tokens_if_cold"))
        tok_str = f" {f_tok(tok)}" if tok else ""
        text = f"{C_LABEL}{B}CCH{R} {C_RED}cold{tok_str}{R}"
    else:
        return None
    return text, sum(char_width(ch) for ch in _ANSI_RE.sub("", text))


def seg_cost(data):
    usd = as_dict(data.get("cost")).get("total_cost_usd")
    text = f"{C_LABEL}{B}CST{R} {C_MONEY}{B}{f_cost_value(usd)}{R}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def seg_brn(brn):
    if brn is None or brn <= 0.0001:
        return None
    text = f"{C_LABEL}{B}BRN{R} {brn_color(brn)}{B}{brn:.4f} $/min{R}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


# Shown instead of a label when the PRJ config exists but cannot be used, so a
# typo in the file is visible rather than a silently missing segment.
PROJECT_CONFIG_ERROR_LABEL = "config?"


def project_for(data):
    """PRJ input for this event: None when the config file is absent (feature
    off) or no project resolves, else {"label", "color"}. Never raises."""
    try:
        path = projects_config_path()
    except Exception:   # no resolvable home directory: the user cannot have the file
        return None
    try:
        state, cfg = load_projects_config(path)
        if state == "off":
            return None
        if state == "error":
            return {"label": PROJECT_CONFIG_ERROR_LABEL, "color": C_RED}
        return resolve_project(data, cfg)
    except Exception:  # the status line must never die on our own config
        return {"label": PROJECT_CONFIG_ERROR_LABEL, "color": C_RED}


def seg_project(project):
    """`project` = project_for() output; label is already sanitized and cut."""
    if not project:
        return None
    text = f"{C_LABEL}{B}PRJ{R} {project['color']}{B}{project['label']}{R}"
    return text, sum(char_width(c) for c in _ANSI_RE.sub("", text))


def _last_known_rate_limits_at(hist):
    """(rate_limits, observed_at): the most recent rate_limits for this account
    when the current CC event omitted them. Claude Code emits rate_limits only
    intermittently, so reading solely from the live event makes the 5HL/7DL
    segments blink out. Mirrors the dashboard fallback
    (monitor.cached_freshest_rate_limits). Sources, in order:
    (1) this session's own history (already in memory — no extra IO);
    (2) the freshest *.json snapshot across all sessions (account-wide, since
    5H/7D limits are per-account). rate_limits is None when nothing usable is
    found.
    observed_at is the history row's `t` or the snapshot's mtime; None when the
    row carries no usable time (unknown age never dims). A history row older
    than STALE_DIM_SEC yields to a fresher snapshot of another session — the
    limits are per account, so an idle session must not dim a value that a
    busy one has already refreshed."""
    best_mt, best_rl = -1.0, None
    for entry in reversed(hist or []):
        if isinstance(entry, dict) and as_dict(entry.get("rate_limits")):
            sv = entry.get("_schema_version")
            if isinstance(sv, int) and sv > SCHEMA_VERSION:
                continue  # written by a newer build — skip, same gate as snapshot branch
            t = _num(entry.get("t"), 0)
            if t <= 0:
                return entry["rate_limits"], None
            if time.time() - t <= STALE_DIM_SEC:
                return entry["rate_limits"], t
            best_mt, best_rl = t, entry["rate_limits"]  # stale: a snapshot must beat it
            break
    try:
        if is_safe_dir(DATA_DIR):
            for f in DATA_DIR.glob("*.json"):
                if f.stem in RESERVED_SIDS or not _SID_RE.match(f.stem):
                    continue
                try:
                    mt = f.stat().st_mtime
                    if mt <= best_mt:
                        continue  # cannot beat current best — skip the read
                    raw = safe_read(f, MAX_FILE_SIZE)
                    if raw is None:
                        continue
                    d = json_object(raw)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                    continue
                if not isinstance(d, dict):
                    continue
                sv = d.get("_schema_version")
                if isinstance(sv, int) and sv > SCHEMA_VERSION:
                    continue  # newer-build snapshot — same gate as monitor.load_state
                rl = as_dict(d.get("rate_limits"))
                if rl:
                    best_mt, best_rl = mt, rl
    except OSError:
        pass
    return best_rl, (best_mt if best_rl is not None else None)


# ---------------------------------------------------------------------------
# Layout assembly — single line (CC notifications share the row on the right)
# ---------------------------------------------------------------------------
def build_line(data, cols, brn=None, fable=None, rl_age=None, project=None):
    """Build single status line. Drops the lowest-priority segment when too wide.

    Position and drop priority are separate: FBL sits between 5HL and 7DL, but
    is dropped before 7DL (the account-wide weekly limit matters more than one
    model's pool). CCH sits right after CTX; on narrowing it goes after BRN and
    CST but before FBL — it only appears when the cache is about to expire or
    is already cold. PRJ (opt-in, `project_for`) leads the line and goes after
    BRN and CST but before CCH: the project names the session, the limits come
    after it in importance. EFF sits right after the model and goes after BRN
    and CST but before PRJ: a setting of the session matters less than the
    project the user switched on. Every other segment keeps the historic
    drop-from-the-right order.
    """
    sv = _SEP_VLEN

    # (drop rank — higher drops first, segment) in display order
    all_segs = [(rank, s) for rank, s in [
        (5.5, seg_project(project)),
        (0, seg_model(data)),
        (5.75, seg_effort(data)),
        (1, seg_ctx(data)),
        (5, seg_cache(data)),
        (2, seg_5hl(data, rl_age)),
        (4, seg_fable(fable)),
        (3, seg_7dl(data)),
        (6, seg_cost(data)),
        (7, seg_brn(brn)),
    ] if s is not None]

    while all_segs:
        vlen = sum(s[1] for _, s in all_segs) + sv * (len(all_segs) - 1)
        if vlen <= cols:
            break
        all_segs.remove(max(all_segs, key=lambda rs: rs[0]))

    if not all_segs:
        return ""
    return _SEP.join(s[0] for _, s in all_segs)


# ---------------------------------------------------------------------------
# Fable usage refresher — Claude Code rewrites `.claude.json`'s usage cache
# only when something asks for usage (/usage). When our copy is older than the
# TTL, the statusline spawns ONE detached `statusline.py --refresh-fable`, which
# sends a `get_usage` control request (no prompt) to a headless `claude -p`.
# This internal protocol is version-dependent: success requires a fresh cache,
# not just a successful process exit. Claude Code persists the fresh numbers;
# our files are only a backoff stamp, a lock and hook-disabling settings.
# ---------------------------------------------------------------------------
FABLE_REFRESH_TIMEOUT = 20
_FABLE_STAMP = "fable-refresh.stamp"
_FABLE_LOCK = "fable-refresh.lock"
_FABLE_SETTINGS = FABLE_SETTINGS_STEM + ".json"  # reserved stem, see shared.RESERVED_SIDS
_DETACH_FLAGS = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                 | getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if _IS_WIN else 0


def _maybe_refresh_fable(entry, ttl=None, now=None):
    """Spawn the detached refresher when the cached Fable bucket is older than
    the TTL. Returns True when a child was spawned. Cheap when nothing is due:
    one comparison, plus one stat when the cache is old. The backoff stamp
    keeps concurrent statuslines from spawning in a burst; the child's
    singleton lock guarantees at most one `claude` process at a time.
    Accepted residual: the stamp check is not atomic, so statuslines of
    several sessions firing in the same few milliseconds can each start a
    helper — every extra helper exits on the lock (~50 ms) without running
    `claude`, and the next chance is one TTL later."""
    ttl = FABLE_REFRESH_SEC if ttl is None else ttl
    if ttl <= 0 or not entry or _num(entry.get("age_s"), 0) <= ttl:
        return False
    t = time.time() if now is None else now
    if not ensure_data_dir(DATA_DIR):
        return False
    stamp = DATA_DIR / _FABLE_STAMP
    try:
        last = float(stamp.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    if 0 < t - last < ttl:
        return False
    if not atomic_write_text(stamp, repr(t)):
        return False
    try:
        subprocess.Popen(
            [sys.executable, str(pathlib.Path(__file__).resolve()), "--refresh-fable"],
            cwd=str(DATA_DIR), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=_DETACH_FLAGS, start_new_session=not _IS_WIN,
        )
    except (OSError, ValueError):
        return False
    return True


def _kill_tree(proc):
    """Kill the refresher's `claude` child and everything it started."""
    try:
        if _IS_WIN:
            # Full path: a bare "taskkill" is also looked up in the current directory.
            taskkill = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows",
                                    "System32", "taskkill.exe")
            subprocess.run([taskkill, "/PID", str(proc.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_fable_refresh(ttl=None):
    """Body of `statusline.py --refresh-fable`. Returns a short status string
    (disabled / locked / fresh / no-claude / timeout / error / refreshed)."""
    ttl = FABLE_REFRESH_SEC if ttl is None else ttl
    if ttl <= 0:
        return "disabled"
    if not ensure_data_dir(DATA_DIR):
        return "error"
    lock = acquire_singleton_lock(DATA_DIR / _FABLE_LOCK)
    if lock is None:
        return "locked"
    try:
        cur = read_fable_weekly()
        if cur is not None and _num(cur.get("age_s"), 0) <= ttl:
            return "fresh"  # another refresher (or /usage) got there first
        # Absolute PATH entries only: the child runs with cwd=DATA_DIR, and
        # shutil.which on Windows would also look in the current directory.
        exe = which_abs("claude")
        if not exe:
            return "no-claude"
        settings = DATA_DIR / _FABLE_SETTINGS
        # No user hooks fire inside our helper process; the helper sends one
        # control request and exits, it never starts a model turn.
        if not atomic_write_text(settings, json.dumps({"disableAllHooks": True})):
            return "error"
        argv = [exe, "-p", "--setting-sources", "user", "--settings", str(settings),
                "--strict-mcp-config", "--no-session-persistence",
                "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        req = json.dumps({"type": "control_request", "request_id": "cc-aio-mon-fable",
                          "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n"
        # Claude Code marks descendants as nested sessions. This isolated usage
        # worker sends no model prompt; omit the nesting marker only in its env.
        child_env = os.environ.copy()
        child_env.pop("CLAUDECODE", None)
        try:
            proc = subprocess.Popen(
                argv, cwd=str(DATA_DIR), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if _IS_WIN else 0,
                start_new_session=not _IS_WIN,
                env=child_env,
            )
        except (OSError, ValueError):
            return "error"
        try:
            proc.communicate(input=req, timeout=FABLE_REFRESH_TIMEOUT)
        except (subprocess.SubprocessError, OSError) as exc:
            _kill_tree(proc)
            try:
                proc.communicate(timeout=5)
            except (subprocess.SubprocessError, OSError):
                pass
            return "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "error"
        if proc.returncode != 0:
            return "error"
        updated = read_fable_weekly()
        if updated is None or _num(updated.get("age_s"), ttl + 1) > ttl:
            return "error"
        return "refreshed"
    finally:
        try:
            lock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--refresh-fable":
        run_fable_refresh()
        return
    # SIGPIPE: silent exit when piped to head/less on Unix (no BrokenPipeError traceback)
    if hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        except (AttributeError, ValueError):
            pass
    ensure_utf8_stdout()

    try:
        # Read stdin at byte level and decode UTF-8 explicitly. Claude Code
        # emits JSON as UTF-8 bytes; sys.stdin.read() would use the locale
        # encoding (e.g. cp1250 on SK Windows) when PYTHONUTF8=1 is not set
        # in Claude Code's subprocess env, mangling diacritics in
        # `session_name` / `aiTitle` fields before they ever reach
        # write_shared_state (NEW-002 fix, complements NEW-001 which only
        # covered monitor.py console output).
        raw_bytes = sys.stdin.buffer.read(MAX_FILE_SIZE)
        if not raw_bytes.strip():
            return
        raw = raw_bytes.decode("utf-8", errors="replace")
        data = json_object(raw)
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError, RecursionError):
        return

    if data is None:
        return

    sid = data.get("session_id") or "default"
    if not _SID_RE.match(str(sid)):
        sid = "default"

    # Read history BEFORE writing — needed for BRN rate computation
    hist = _load_history_for_rates(sid)
    brn, _ = _calc_rates(hist)

    # CC emits rate_limits only intermittently; when this event lacks them, show
    # the last known value (the dashboard does the same) so the 5HL/7DL segments
    # don't blink out between updates. Display-only — the snapshot/history written
    # below keep just what CC actually sent (no synthetic rate_limits leak into IPC).
    display, rl_age = data, None
    if not as_dict(data.get("rate_limits")):
        rl, seen_at = _last_known_rate_limits_at(hist)
        if rl:
            display = {**data, "rate_limits": rl}
            rl_age = max(0.0, time.time() - seen_at) if seen_at is not None else None

    fable = read_fable_weekly()
    cols = _get_terminal_width(fallback=120)
    line = build_line(display, cols, brn=brn, fable=fable, rl_age=rl_age,
                      project=project_for(data))
    if line:
        # Claude Code reads this line from the statusline subprocess's stdout.
        # If it closed the pipe early (e.g. the event was superseded), print()
        # raises BrokenPipeError — swallow it so the statusline never dies with
        # an uncaught traceback in CC's logs. The monitor is still fed below.
        try:
            print(line)
        except (BrokenPipeError, OSError):
            pass

    # Feed data to TUI monitor
    write_shared_state(data)

    # After the line is out: refresh the Fable usage cache when it is old
    _maybe_refresh_fable(fable)


# ---------------------------------------------------------------------------
# IPC — shared state for monitor.py
# ---------------------------------------------------------------------------
HISTORY_TRIM_TO = 1000
HISTORY_DAILY_KEEP = 8  # active days whose cost baselines survive a trim (WEK spans 7)
_DAILY_ROOM = 4096  # bytes set aside for those baselines (2 short lines per day)
# MAX_FILE_SIZE, DATA_DIR imported from shared.py


def _load_history_for_rates(sid, n=HISTORY_RATE_SAMPLES):
    """Read last n history entries for BRN/CTR rate computation. Call BEFORE write_shared_state.

    Thin wrapper around shared.load_history — both modules share the same reader
    (single source of truth since v1.10.5). DATA_DIR is forwarded explicitly so
    test monkey-patching of statusline.DATA_DIR continues to work.
    """
    return _shared_load_history(sid, n, data_dir=DATA_DIR)


def write_shared_state(data: dict):
    if not isinstance(data, dict):
        return
    sid = str(data.get("session_id") or "default")
    if not _SID_RE.match(sid):
        sid = "default"
    if sid in RESERVED_SIDS:
        return
    if not ensure_data_dir(DATA_DIR):
        return
    base = DATA_DIR

    # Serialize once — same rules for snapshot and history (avoid TypeError mid-write).
    # _schema_version tags the file-IPC contract: monitor.load_state() gates on
    # it (newer-than-known snapshots degrade to None); older/untagged snapshots
    # already on disk after a `git pull` are tolerated (treated as v0 = pre-tag).
    try:
        snapshot = json.dumps({**data, "_schema_version": SCHEMA_VERSION})
        entry = json.dumps({**data, "_schema_version": SCHEMA_VERSION, "t": time.time()})
    except (TypeError, ValueError, RecursionError):
        return

    # Atomic write of current state via unpredictable temp file (shared helper)
    target = base / f"{sid}.json"
    snapshot_ok = atomic_write_text(target, snapshot)

    # History must stay aligned with the latest snapshot (avoid BRN/CTR vs stale JSON)
    if not snapshot_ok:
        return

    # Append to history JSONL + trim if needed. Append and the read→rewrite
    # trim are serialized via a sidecar lock file — without it, a concurrent
    # statusline append landing between the trim's read and its atomic
    # replace would be silently lost. Lock failure degrades to the old
    # unlocked best-effort behaviour.
    # NOTE: the sidecar lock serializes only statusline<->statusline writers
    # (append vs trim). It does NOT cover the monitor read-path; that is
    # handled separately by shared.load_history (atomic line-oriented reads).
    hist = base / f"{sid}.jsonl"
    try:
        with open(hist.with_name(hist.name + ".lock"), "a", encoding="utf-8") as lf:
            locked = lock_file_handle(lf)
            try:
                with open(hist, "a", encoding="utf-8") as f:
                    f.write(entry + "\n")
                # Trim based on actual file size
                if hist.stat().st_size > MAX_FILE_SIZE:
                    _trim_history(hist)
            finally:
                if locked:
                    unlock_file_handle(lf)
    except OSError:
        pass


def _daily_baselines(lines, tail_start):
    """Compact cost records for what the trim is about to drop: the first and
    last entry of each of the newest HISTORY_DAILY_KEEP local days that have
    entries. monitor._baseline_delta reads only those, so TDY and WEK stay the
    same after a trim. Entries kept in the tail (index >= tail_start) need none."""
    days = {}
    for i, ln in enumerate(lines):
        entry = json_object(ln)
        if entry is None or not schema_readable(entry):
            continue
        t = _num(entry.get("t"), 0)
        cost = nonnegative_number(as_dict(entry.get("cost")).get("total_cost_usd"))
        if t < MIN_EPOCH or cost is None:
            continue
        try:
            day = datetime.fromtimestamp(t).date()
        except (OverflowError, OSError, ValueError):
            continue
        rec = (t, i, cost)
        first, last = days.get(day, (rec, rec))
        days[day] = (min(first, rec), max(last, rec))
    out = []
    for day in sorted(days)[-HISTORY_DAILY_KEEP:]:
        for t, i, cost in sorted(set(days[day])):
            if i < tail_start:
                out.append(json.dumps({"_schema_version": SCHEMA_VERSION, "_daily": 1, "t": t,
                                       "cost": {"total_cost_usd": cost}}))
    return out


def _trim_history(path: pathlib.Path):
    # read_tail: a file that outgrew HISTORY_AGGREGATE_MAX still yields its
    # newest lines, so the trim always runs instead of letting it grow. The cap
    # is the one TDY/WEK are read with, so the daily baselines see the same lines.
    raw = read_tail(path, HISTORY_AGGREGATE_MAX)
    if raw is None:
        return
    lines = raw.decode("utf-8", errors="replace").splitlines()
    # Keep at most HISTORY_TRIM_TO lines and at most half of MAX_FILE_SIZE, so
    # long lines cannot leave the file above the trigger and re-trim every write.
    kept = lines[-HISTORY_TRIM_TO:]
    budget = MAX_FILE_SIZE // 2 - _DAILY_ROOM
    size = 0
    start = len(kept)
    while start > 0:
        size += len(kept[start - 1].encode("utf-8")) + 1
        if size > budget:
            break
        start -= 1
    kept = kept[start:]
    if len(kept) < len(lines) or path.stat().st_size > len(raw):
        # FILE-IPC "Trim Policy": malformed JSON lines are dropped during the
        # trim so a torn/corrupted line cannot survive rewrites forever.
        valid = []
        for ln in kept:
            try:
                json.loads(ln)
            except (json.JSONDecodeError, ValueError, RecursionError):
                continue
            valid.append(ln)
        valid = _daily_baselines(lines, len(lines) - len(kept)) + valid
        trimmed = "\n".join(valid) + "\n" if valid else ""
        atomic_write_text(path, trimmed)


if __name__ == "__main__":
    main()
