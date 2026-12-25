#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Shared helpers and rate calculation for monitor.py and statusline.py."""

import codecs
import errno
import json
import math
import os
import pathlib
import re
import signal
import stat as _stat_mod
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from typing import IO, Callable, Iterable, List, Optional, Tuple

# Platform-conditional lock primitives used by acquire_singleton_lock().
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

MIN_EPOCH = 1_577_836_800  # 2020-01-01 — reject implausible timestamps

# Session IDs / file stems reserved for internal use. Never valid session names.
# "fable-refresh-settings" is the --settings file statusline's Fable refresher
# keeps in DATA_DIR (without the reservation monitor would purge it as a dead snapshot).
FABLE_SETTINGS_STEM = "fable-refresh-settings"
RESERVED_SIDS = frozenset({"rls", "stats", "pulse", FABLE_SETTINGS_STEM})

# Shared constants — single source of truth for statusline.py + monitor.py
# Session ID: alphanumeric + underscore/hyphen, 1-128 chars.
# Negative lookahead rejects Windows reserved device names (CON, PRN, AUX, NUL,
# COM0-9, LPT0-9) case-insensitively. Opening CON.json on Windows opens the
# console device, not a file — reject cross-platform for consistency.
_SID_RE = re.compile(
    r"^(?!(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\Z)[a-zA-Z0-9_\-]{1,128}\Z"
)
_ANSI_RE = re.compile(r"\033(?:\[[0-9;?]*[a-zA-Z~]|\][^\x07]*\x07)")
MAX_FILE_SIZE = 1_048_576  # 1 MB
HISTORY_READ_MAX = MAX_FILE_SIZE * 2   # 2 MB — per-session JSONL read cap (headroom over 1 MB trim target)
HISTORY_AGGREGATE_MAX = MAX_FILE_SIZE * 10  # 10 MB — cross-session cost aggregation cap
TRANSCRIPT_MAX_BYTES = 1024 * 1024 * 1024  # 1 GiB — cap on per-transcript reads (streamed, never held whole)

# Named time constants — eliminate magic-number duplication across monitor/pulse/statusline.
# All values are seconds (wall-clock or monotonic context depends on call site).
SECONDS_1H = 3600
SECONDS_1D = 24 * SECONDS_1H       # 86400
SECONDS_7D = 7 * SECONDS_1D        # 604800 — Claude rate-limit "7-day" window

DATA_DIR_NAME = "claude-aio-monitor"
DATA_DIR = pathlib.Path(tempfile.gettempdir()) / DATA_DIR_NAME
VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)

# Single source of truth for app version — imported by monitor.py, pulse.py, update.py
VERSION = "1.22.0"

# File-IPC contract version. Statusline writes this field on every snapshot
# and history entry; bumped when the JSON shape changes incompatibly. Monitor's
# load_state() gates on it: a snapshot tagged NEWER than this constant is
# treated as unreadable (degrades to None) rather than risk misreading an
# incompatible shape. Missing/older tags default to 0 and stay readable, so
# pre-versioning snapshots left on disk after an update are tolerated.
SCHEMA_VERSION = 1

# Default sample window for load_history(). At ~1 statusline event/min this
# yields a ~2-hour rolling window — enough for BRN/CTR rate smoothing without
# rereading the entire per-session JSONL.
HISTORY_RATE_SAMPLES = 120
# A fall of used_percentage by this many points between two samples is a context
# reset (/compact, auto-compact, /clear), not normal fluctuation.
CTX_RESET_DROP = 5.0


def ensure_utf8_stdout():
    """Force sys.stdout to UTF-8 when the current encoding can't render app glyphs.

    Windows default console encodings (cp1250/cp1252) can't handle em-dashes,
    box-drawing, or CJK. Each entry point (statusline/monitor/update) calls
    this at the top of main() before any write.
    """
    try:
        is_utf8 = sys.stdout.encoding and codecs.lookup(sys.stdout.encoding).name == "utf-8"
    except LookupError:
        is_utf8 = False
    if is_utf8:
        return
    sys.stdout.flush()
    sys.stdout = open(
        sys.stdout.fileno(), mode="w", encoding="utf-8",
        errors="replace", closefd=False,
    )


def _env_pct(name, default):
    """Parse a percentage env var as a finite float in 0-100; fall back on
    empty, invalid, non-finite (nan, inf) or out-of-range input."""
    try:
        v = os.environ.get(name, "")
        if v:
            x = float(v)
            if math.isfinite(x) and 0 <= x <= 100:
                return x
    except (ValueError, TypeError, OverflowError):
        pass
    return default


def _env_float(name, default):
    v = os.environ.get(name, "").strip()
    try:
        return float(v) if v else default
    except ValueError:
        return default


# Percentage thresholds shared by statusline + monitor (SSoT, previously parsed twice).
WARN_PCT = _env_pct("CLAUDE_STATUS_WARN", 50.0)
CRIT_PCT = _env_pct("CLAUDE_STATUS_CRIT", 80.0)
# Burn rate ($/min) above which BRN turns from green to yellow (statusline + dashboard).
WARN_BRN = _env_float("CLAUDE_WARN_BRN", 3.0)
if not (math.isfinite(WARN_BRN) and WARN_BRN >= 0):
    WARN_BRN = 3.0

# Statusline 5HL/FBL: a value older than this renders dim with `~` instead of its
# threshold color, so an old number never passes for a live one (one rule for both).
STALE_DIM_SEC = 30 * 60

# Python files that ship with the app — used by syntax-check paths in update flow
# (monitor.py:_apply_update_worker + update.py:apply_update). Must stay in sync.
PY_FILES = ("monitor.py", "statusline.py", "shared.py", "pulse.py", "update.py", "transcripts.py")

# ANSI — Nord truecolor (shared palette for statusline.py + monitor.py).
# Every color carries one meaning:
#   Frost        metric codes, hotkeys, model, links; blue marks informational bars
#   Snow Storm   values (brightest) and body text
#   Polar Night  separators, brackets, empty bar track; brightened nord3 for
#                secondary labels, units and hints
#   Aurora       status only — green ok, yellow warning, orange elevated,
#                red critical — plus purple for money
# CC_AIO_MON_THEME=light keeps every meaning on a light terminal with the same
# Nord colors; any other value is the dark theme.
E = "\033["
R = E + "0m"
B = E + "1m"
THEME = "light" if os.environ.get("CC_AIO_MON_THEME", "").strip().lower() == "light" else "dark"
C_RED = E + "38;2;191;97;106m"   # nord11 — critical, error, removed lines
C_ORN = E + "38;2;208;135;112m"  # nord12 — elevated (partial outage, affected model)
C_YEL = E + "38;2;235;203;139m"  # nord13 — warning
C_GRN = E + "38;2;163;190;140m"  # nord14 — ok, active, added lines
C_PUR = E + "38;2;180;142;173m"  # nord15 — money
C_TEAL = E + "38;2;143;188;187m"  # nord7
C_CYN = E + "38;2;136;192;208m"  # nord8 — labels, hotkeys, model, links
C_BLU = E + "38;2;129;161;193m"  # nord9 — informational bars and states
C_NAV = E + "38;2;94;129;172m"   # nord10
C_WHT = E + "38;2;236;239;244m"  # nord6 — values
C_TXT = E + "38;2;216;222;233m"  # nord4 — body text
C_MUT = E + "38;2;97;110;136m"   # nord3 brightened (Nord comment color) — secondary text
C_DIM = E + "38;2;76;86;106m"    # nord3 — chrome, inactive data
BG_BAR = E + "48;2;59;66;82m"    # nord1 — title bar background
BREATH_LO, BREATH_HI = (72, 86, 66), (163, 190, 140)  # session dot: small, large (C_GRN)


class _Ink(str):
    """A text color that knows the color of the bar or dot it stands for."""
    fill = ""


def _ink(sgr, fill):
    ink = _Ink(E + sgr + "m")
    ink.fill = E + "38;2;" + fill + "m"
    return ink


def fill(color):
    """Color of a bar or dot. On the dark theme it is the text color itself."""
    return getattr(color, "fill", color)


if THEME == "light":
    # nord7-nord15 are too pale for text on white, so text is Polar Night there:
    # a status lies on its Aurora color, the other hues show in bars and dots.
    _N0 = "38;2;46;52;64"
    C_RED = _ink("38;2;236;239;244;48;2;191;97;106", "191;97;106")  # nord6 on nord11
    C_ORN = _ink(_N0 + ";48;2;208;135;112", "208;135;112")          # nord0 on nord12
    C_YEL = _ink(_N0 + ";48;2;235;203;139", "235;203;139")          # nord0 on nord13
    C_GRN = _ink(_N0 + ";48;2;163;190;140", "163;190;140")          # nord0 on nord14
    C_PUR = _ink(_N0, "180;142;173")   # nord15
    C_TEAL = _ink(_N0, "143;188;187")  # nord7
    C_CYN = _ink(_N0, "136;192;208")   # nord8
    C_BLU = _ink(_N0, "129;161;193")   # nord9
    C_NAV = _ink(_N0, "94;129;172")    # nord10
    C_WHT = E + _N0 + "m"              # nord0 — values
    C_TXT = E + "38;2;59;66;82m"       # nord1 — body text
    C_MUT = E + "38;2;76;86;106m"      # nord3 — secondary text
    C_DIM = _ink("38;2;76;86;106", "216;222;233")  # nord3, bars nord4 — chrome, inactive data
    BG_BAR = E + "48;2;136;192;208m"   # nord8 — title bar background
    BREATH_LO, BREATH_HI = (216, 222, 233), (163, 190, 140)  # nord4, nord14

# Semantic aliases — call sites name the role, the palette above names the hue.
C_LABEL = C_CYN
C_MONEY = C_PUR
C_INFO = C_BLU


def level_color(pct, warn=None, crit=None):
    """Status color of a 0–100 value where more is worse: green, yellow, red."""
    warn = WARN_PCT if warn is None else warn
    crit = CRIT_PCT if crit is None else crit
    if pct >= crit:
        return C_RED
    if pct >= warn:
        return C_YEL
    return C_GRN


def brn_color(brn):
    """Status color of a burn rate in $/min: yellow above WARN_BRN (the same
    rule as the dashboard BRN warning), else green."""
    return C_YEL if brn is not None and brn > WARN_BRN else C_GRN


_CONTEXT_SUFFIX_RE = re.compile(r"\s*\((\d+\w?)\s*context\)")


def strip_context_suffix(name: str) -> str:
    """Remove '(Nk context)' / '(NM context)' entirely. 'Opus 4.7 (1M context)' -> 'Opus 4.7'."""
    return _CONTEXT_SUFFIX_RE.sub("", name).strip()


def compact_context_suffix(name: str) -> str:
    """Compact to trailing unit. 'Opus 4.7 (1M context)' -> 'Opus 4.7 1M'."""
    return _CONTEXT_SUFFIX_RE.sub(r" \1", name).strip()


def badge_context_suffix(name: str) -> str:
    """Compact the verbose context suffix to a parenthesised badge for the
    dashboard header: 'Opus 4.7 (1M context)' -> 'Opus 4.7 (1M CTX)'.
    Generalises the previously hardcoded '(1M context)' literal to any unit
    (e.g. a future '(200k context)' becomes '(200k CTX)')."""
    return _CONTEXT_SUFFIX_RE.sub(r" (\1 CTX)", name).strip()


def _num(v, default=0):
    """Float of a JSON value, or `default` when it is missing, not numeric,
    too large for a float (OverflowError) or not finite (inf, nan)."""
    if v is None:
        return default
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    return x if math.isfinite(x) else default


def schema_readable(d) -> bool:
    """IPC schema gate shared by every reader: a record tagged with a
    `_schema_version` newer than this build (possible briefly mid self-update)
    may have an incompatible shape and is skipped. A missing or older tag stays
    readable."""
    sv = d.get("_schema_version") if isinstance(d, dict) else None
    return not (isinstance(sv, int) and not isinstance(sv, bool) and sv > SCHEMA_VERSION)


def as_dict(value) -> dict:
    """Treat an optional JSON object of the wrong type as a missing field."""
    return value if isinstance(value, dict) else {}


def json_object(raw) -> Optional[dict]:
    """Parse a JSON object; reject malformed, too-deep and non-object input."""
    try:
        value = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def load_history(sid: str, n: int = HISTORY_RATE_SAMPLES, data_dir: Optional[pathlib.Path] = None) -> List[dict]:
    """Read last n JSONL history entries for session `sid`.

    Single source of truth for both monitor.py (BRN/CTR dashboard rates) and
    statusline.py (pre-write rate computation). Returns list of parsed dicts
    (best-effort — malformed lines skipped, not raised).
    Returns [] on invalid SID, unsafe data dir, or read failure.

    `data_dir` defaults to the shared DATA_DIR constant; callers can pass their
    own (monitor.py / statusline.py do, so test monkey-patching of their module
    DATA_DIR continues to work).
    """
    dd = data_dir if data_dir is not None else DATA_DIR
    sid_s = str(sid)
    if not _SID_RE.match(sid_s) or sid_s in RESERVED_SIDS:
        return []
    if not is_own_dir(dd):
        return []
    # Advisory lock: serialize read vs. statusline append/trim that holds the
    # same sidecar .lock file.  lock_file_handle() only offers exclusive locking
    # — no shared-lock variant exists.  Statusline holds the lock only during
    # short append/trim windows, so the reader (the monitor's render loop, the
    # status line itself) waits LOCK_READ_WAIT at most and then reads without
    # it: a line caught half-written is skipped, valid data is never dropped.
    # No deadlock risk: neither side nests a second common lock.
    _lf = None
    _locked = False
    try:
        _lf = open(dd / f"{sid_s}.jsonl.lock", "a", encoding="utf-8")
        _locked = lock_file_handle(_lf, LOCK_READ_WAIT)
    except OSError:
        pass
    try:
        raw = read_tail(dd / f"{sid_s}.jsonl", HISTORY_READ_MAX)
    finally:
        if _lf is not None:
            if _locked:
                unlock_file_handle(_lf)
            try:
                _lf.close()
            except OSError:
                pass
    if raw is None:
        return []
    lines = raw.splitlines()
    out = []
    for ln in lines[-n:]:
        entry = json_object(ln)
        # "_daily" lines are cost baselines the trim keeps for TDY/WEK, not samples.
        if entry is not None and schema_readable(entry) and not entry.get("_daily"):
            out.append(entry)
    return out


def safe_read(path, max_bytes: int) -> Optional[bytes]:
    """Bounded read — returns bytes or None. Never reads more than max_bytes + 1.

    Closes the size TOCTOU gap: caller doesn't have to stat first, and even if
    they do, an attacker growing the file between stat and read cannot exceed
    max_bytes. Does NOT validate containment — symlinks and junctions are
    followed as Python's default open() does. Callers must pre-validate paths
    (e.g. via is_safe_dir / _safe_transcript_path) when that matters.
    Returns None on OSError, on >max_bytes overflow, or on missing file.
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes:
        return None
    return raw


def read_tail(path, max_bytes: int) -> Optional[bytes]:
    """Bounded read of the END of a line-oriented file: at most max_bytes.

    A file larger than max_bytes yields its last max_bytes with the first,
    possibly partial line dropped, so a history file that outgrew the cap
    still returns its newest lines instead of nothing. Returns None on OSError
    or missing file. Same containment caveat as safe_read.
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= max_bytes:
                fh.seek(0)
                return fh.read(max_bytes)
            fh.seek(size - max_bytes)
            raw = fh.read(max_bytes)
    except OSError:
        return None
    nl = raw.find(b"\n")
    return raw[nl + 1:] if nl >= 0 else b""


def _sanitize(s):
    """Strip control characters and bidi overrides to prevent terminal escape
    injection. Half of an emoji (a lone surrogate, e.g. a title cut in the
    middle of one) cannot be encoded as UTF-8 and becomes U+FFFD."""
    s = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", str(s))
    s = re.sub(r"[\ud800-\udfff]", "\ufffd", s)
    return re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", s)


def f_dur(ms):
    ms = _num(ms, 0)
    if ms <= 0:
        return "--"
    s = int(ms / 1000)
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def f_tok(n):
    n = _num(n, 0)
    if n <= 0:
        return "--"
    if n < 1000:
        return f"{int(n):,}"
    if n < 100_000:
        return f"{n / 1000:.1f}k"
    if n < 999_500:
        return f"{n / 1000:.0f}k"
    if n < 9_950_000:
        return f"{n / 1_000_000:.1f}".replace(".0", "") + "M"
    return f"{n / 1_000_000:.0f}M"


def f_cost(usd):
    usd = _num(usd, 0)
    if usd <= 0:
        return "--"
    if usd < 0.01:
        return f"{usd:.4f} $"
    return f"{usd:.2f} $"


def nonnegative_number(value):
    """A supplied finite nonnegative number, or None for unavailable data."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number < float("inf") else None


_CONTEXT_USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def context_tokens(cw) -> int:
    """Tokens in the session's context window, from a statusline
    `context_window` object. Claude Code v2.1.336+ sends `used_percentage` as
    a share of the auto-compact window (about 400k on a 1M model), so
    `used_percentage × context_window_size` overstates the context. The count
    comes from the last request's input side (`current_usage`), then
    `total_input_tokens`; only when both are missing or zero does it fall back
    to the percentage of `context_window_size` (older Claude Code)."""
    cw = as_dict(cw)
    usage = as_dict(cw.get("current_usage"))
    used = sum(nonnegative_number(usage.get(k)) or 0 for k in _CONTEXT_USAGE_KEYS)
    if used > 0:
        return int(used)
    total_in = nonnegative_number(cw.get("total_input_tokens"))
    if total_in:
        return int(total_in)
    size = nonnegative_number(cw.get("context_window_size")) or 0
    pct = max(0.0, min(100.0, _num(cw.get("used_percentage"))))
    return int(size * pct / 100)


def f_cost_value(value):
    """Format an observed amount without conflating zero and missing data."""
    amount = nonnegative_number(value)
    if amount is None:
        return "n/a"
    return "0.00 $" if amount == 0 else f_cost(amount)


def f_cd(epoch, now=None):
    """Countdown from `now` (default: wall clock) to `epoch`. Returns compact
    form (e.g. '2h 15m', '6d 12h')."""
    if epoch is None:
        return "--"
    epoch = _num(epoch, 0)
    diff = int(epoch - (time.time() if now is None else now))
    if diff <= 0:
        return "now"
    d, rem = divmod(diff, SECONDS_1D)
    h, rem = divmod(rem, SECONDS_1H)
    m = rem // 60
    if d > 0:
        return f"{d}d {h:02d}h"
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def char_width(ch):
    """Display width: 2 for CJK fullwidth/wide, 1 for everything else."""
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def is_safe_dir(p):
    """Verify path is a real directory (not symlink/junction). TOCTOU-resistant via lstat."""
    try:
        st = p.lstat()
    except OSError:
        return False
    if not _stat_mod.S_ISDIR(st.st_mode):
        return False
    # Windows: junctions are reparse points but is_symlink() misses them
    if sys.platform == "win32":
        try:
            if getattr(st, "st_file_attributes", 0) & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return False
        except AttributeError:
            pass
    return True


def is_own_dir(p):
    """is_safe_dir() that, on Unix, also belongs to the current user. The data
    folder sits in a temp folder every account can write to, so one created by
    somebody else must not be read either: its numbers could be made up."""
    if not is_safe_dir(p):
        return False
    if sys.platform != "win32" and hasattr(os, "geteuid"):
        try:
            return p.stat().st_uid == os.geteuid()
        except OSError:
            return False
    return True


FUTURE_SLACK = 60  # seconds a file time may lead the clock before it counts as wrong


def snapshot_time(mtime, now=None) -> float:
    """`mtime` of a snapshot for ranking by age, 0.0 when it lies in the future.
    After a clock that ran ahead is set back, such a file would otherwise beat
    every newer one until the clock reaches it."""
    now = time.time() if now is None else now
    return mtime if mtime <= now + FUTURE_SLACK else 0.0


def stamp_limits(rate_limits, previous, now) -> dict:
    """When each rate-limit window got its current numbers: {window: {"at",
    "used_percentage", "resets_at"}}. `previous` is the last result for the same
    session. Claude Code also redraws an idle session, with the limits that
    session saw last; numbers that did not change keep their first time, so a
    fresh file cannot pass them off as new."""
    seen = {k: v for k, v in as_dict(previous).items() if as_dict(v)}
    for key, window in as_dict(rate_limits).items():
        window = as_dict(window)
        if not window:
            continue
        values = {"used_percentage": _num(window.get("used_percentage")),
                  "resets_at": _num(window.get("resets_at"))}
        last = as_dict(seen.get(key))
        if {k: last.get(k) for k in values} != values or not 0 < _num(last.get("at")) <= now:
            seen[key] = dict(values, at=now)
    return seen


LIMITS_SEEN_KEY = "_limits_seen"  # snapshot field with the stamp_limits() result
_limits_memo: dict = {}  # path -> (mtime_ns, size, rate_limits, seen)


def account_rate_limits(data_dir, now=None, own=None, skip_sid=None):
    """(rate_limits, times) for the account, (None, None) when nobody knows them.

    The limits are per account, every session's snapshot holds what that session
    saw last. Each window comes from the session whose numbers changed last;
    `times` holds per window the last write that still showed them, None when
    it is unknown (read it with window_time()). A window the newest source no
    longer has is dropped once it is STALE_DIM_SEC older: another plan or
    account. `own` = (rate_limits, stamp_limits()) of the event being drawn,
    `skip_sid` the session whose snapshot it replaces."""
    now = time.time() if now is None else now
    found, memo = [], {}
    if own and as_dict(own[0]):
        found.append((now, own[0], own[1]))
    try:
        files = list(data_dir.glob("*.json")) if is_own_dir(data_dir) else []
    except OSError:
        files = []
    for f in files:
        if f.stem in RESERVED_SIDS or f.stem == skip_sid or not _SID_RE.match(f.stem):
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        hit = _limits_memo.get(str(f))
        if hit is None or hit[:2] != (st.st_mtime_ns, st.st_size):
            snap = json_object(safe_read(f, MAX_FILE_SIZE))
            if snap is None or not schema_readable(snap):
                snap = {}
            hit = (st.st_mtime_ns, st.st_size, as_dict(snap.get("rate_limits")),
                   as_dict(snap.get(LIMITS_SEEN_KEY)))
        memo[str(f)] = hit
        if hit[2]:
            found.append((snapshot_time(st.st_mtime, now), hit[2], hit[3]))
    _limits_memo.clear()
    _limits_memo.update(memo)
    best: dict = {}
    for written, rl, seen in found:
        for key, window in rl.items():
            if not as_dict(window):
                continue
            at = snapshot_time(_num(as_dict(as_dict(seen).get(key)).get("at")), now) or written
            if key in best and window == best[key][2]:
                best[key] = (max(at, best[key][0]), max(written, best[key][1]), window)
            elif key not in best or (at, written) > best[key][:2]:
                best[key] = (at, written, window)
    if not best:
        return None, None
    latest, latest_rl, _ = max(found, key=lambda source: source[0])
    kept = {k: v for k, v in best.items()
            if as_dict(latest_rl.get(k)) or latest - v[1] <= STALE_DIM_SEC}
    if not kept:
        return None, None
    return {k: v[2] for k, v in kept.items()}, {k: v[1] or None for k, v in kept.items()}


def window_time(times, key):
    """The time of one window: `times` is a dict per window or one number for
    all of them. None when it is unknown."""
    return (_num(times.get(key) if isinstance(times, dict) else times, 0) or None)


DEAD_SESSION_TTL = 2 * SECONDS_1D                # a dead session's snapshot
HISTORY_RETENTION_SEC = SECONDS_7D + SECONDS_1D  # its history: until it cannot change WEK
_PURGE_STAMP = "purge.stamp"


def purge_data_dir(data_dir, now=None, every: float = 0) -> None:
    """Delete what no screen can use any more: orphaned temp files, snapshots
    after DEAD_SESSION_TTL, histories after HISTORY_RETENTION_SEC (7 days of WEK
    plus one for a DST change) and the lock files they leave behind. `every` > 0
    limits the work to once per that many seconds across all processes."""
    now = time.time() if now is None else now
    if not is_own_dir(data_dir):
        return
    if every > 0:
        stamp = data_dir / _PURGE_STAMP
        try:
            if 0 <= now - stamp.stat().st_mtime < every:
                return
        except OSError:
            pass
        if not atomic_write_text(stamp, ""):
            return
    for pattern, ttl in (("*.tmp", 60), ("*.json", DEAD_SESSION_TTL),
                         ("*.jsonl", HISTORY_RETENTION_SEC), ("*.jsonl.lock", SECONDS_1H)):
        for f in data_dir.glob(pattern):
            if pattern != "*.tmp":
                sid = f.name.split(".", 1)[0]
                if sid in RESERVED_SIDS or not _SID_RE.match(sid):
                    continue
            try:
                if pattern == "*.jsonl.lock" and f.with_suffix("").exists():
                    continue
                if now - f.stat().st_mtime > ttl:
                    f.unlink()
            except OSError:
                pass


def ensure_data_dir(d):
    """Create data dir with 0o700 and verify safety. Returns True if usable.

    Unix only: verifies the directory is owned by the current effective UID
    (S-P2-1, CWE-377/732). On a multi-user host, an attacker who can predict
    `$TMPDIR/claude-aio-monitor/` could pre-create the directory under their
    own UID; subsequent writes by the legitimate user would then create
    files inside an attacker-owned dir, exposing IPC snapshots and JSONL
    history. We refuse to use the dir if ownership doesn't match.
    """
    try:
        d.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        try:
            d.mkdir(exist_ok=True)
        except OSError:
            return False
    if not is_safe_dir(d):
        return False
    # Fix permissions on Unix (mkdir mode is masked by umask)
    if sys.platform != "win32":
        try:
            st = d.stat()
            if _stat_mod.S_IMODE(st.st_mode) & 0o077:
                os.chmod(d, 0o700)
        except OSError:
            pass
    # UID ownership guard (S-P2-1): refuse a directory created by another user.
    return is_own_dir(d)


_CHANGELOG_ENTRY_RE_TEMPLATE = r"## v{}\b.*?(?=\n## v|\Z)"


def extract_changelog_entry(text: str, version: str, max_lines: Optional[int] = None) -> str:
    """Extract single '## v{version}' section from CHANGELOG text."""
    pattern = _CHANGELOG_ENTRY_RE_TEMPLATE.format(re.escape(version))
    m = re.search(pattern, text, re.DOTALL)
    if not m:
        return ""
    entry = m.group(0).strip()
    if max_lines is not None:
        lines = entry.splitlines()
        if len(lines) > max_lines:
            entry = "\n".join(lines[:max_lines])
    return entry


# Minimal env for git subprocess — drops any injected GIT_SSH_COMMAND, LD_PRELOAD,
# HTTP(S)_PROXY, GIT_EXEC_PATH etc. Keeps only what git genuinely needs.
_GIT_ENV_WHITELIST = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "SystemRoot",
    "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE",
    "APPDATA", "LOCALAPPDATA",  # git-for-windows config lookup
    "SSH_AUTH_SOCK", "SSH_AGENT_PID",  # an ssh origin whose key only the agent holds
)


def _git_env():
    src = os.environ
    env = {k: src[k] for k in _GIT_ENV_WHITELIST if k in src}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def which_abs(name: str) -> Optional[str]:
    """Find an executable on PATH, looking only in absolute PATH entries.

    shutil.which() on Windows searches the current directory before PATH, so a
    git.exe in the directory the monitor was started from would win. Empty and
    relative PATH entries (".", "") are skipped for the same reason."""
    exts = [""]
    if sys.platform == "win32":
        pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        exts = [e for e in pathext.split(os.pathsep) if e]
        if os.path.splitext(name)[1].upper() in (e.upper() for e in exts):
            exts = [""]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip().strip('"')
        if not d or not os.path.isabs(d):
            continue
        for ext in exts:
            cand = os.path.join(d, name + ext)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


# SEC (PATH injection): resolve git to an absolute path once at import, from
# absolute PATH entries only (which_abs). A bare "git" argv is re-resolved at
# every call, and on Windows both CreateProcess and shutil.which consult the
# current directory first, so a planted git.exe there would win.
_GIT_BIN = which_abs("git")


def run_git(args: Iterable[str], cwd, timeout: float = 15) -> "subprocess.CompletedProcess[str]":
    """Safe git invocation with minimal env whitelist.
    Returns subprocess.CompletedProcess. Raises FileNotFoundError if git missing
    and subprocess.TimeoutExpired after `timeout` seconds. On Windows the
    timeout ends git's children too: a git-remote-https stuck on the network
    keeps the output pipe open, and subprocess.run() would wait for it.
    The clean-up adds a few seconds at most."""
    if _GIT_BIN is None:
        raise FileNotFoundError("git executable not found on PATH")
    argv = [_GIT_BIN] + list(args)
    proc = subprocess.Popen(
        argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", env=_git_env(),
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:  # timeout, Ctrl+C
        if sys.platform == "win32":
            kill_process_tree(proc)
        else:  # git ends its own children on SIGTERM; its session keeps the terminal
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
        try:
            proc.communicate(timeout=2)
        except (subprocess.SubprocessError, OSError, ValueError):
            pass
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def kill_process_tree(proc) -> None:
    """Kill `proc` and everything it started. On Unix `proc` must lead its own
    session (start_new_session=True)."""
    try:
        if sys.platform == "win32":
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


# Canonical upstream for self-update. verify_origin_remote() pins the update
# to this repo so a rewritten origin can't feed the self-updater foreign code.
# Forks: set CC_AIO_MON_REMOTE to your remote URL to keep self-update working.
_CANONICAL_REMOTE_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"iM3SK/cc-aio-mon(?:\.git)?/?\Z",
    re.IGNORECASE,
)


def redact_urls(text) -> str:
    """Hide credentials in the URLs of a message: everything before the host
    ("https://<token>@host") except the plain `git@` user, and a query string."""
    text = re.sub(r"(?<=://)(?!git@)[^/\s]*@", "***@", str(text))
    return re.sub(r"(://[^\s?]*)\?\S*", r"\1?***", text)


def verify_origin_remote(repo_root) -> Optional[str]:
    """Return None when `origin` points at the canonical repo (or matches the
    CC_AIO_MON_REMOTE override exactly), else a short problem description with
    credentials left out."""
    try:
        r = run_git(["remote", "get-url", "origin"], cwd=repo_root)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return "git unavailable (missing or timed out)"
    if r.returncode != 0:
        return "origin remote not configured"
    url = r.stdout.strip()
    override = os.environ.get("CC_AIO_MON_REMOTE", "").strip()
    if override:
        if not re.match(r"^(?:https://|ssh://git@|git@)", override):
            return f"CC_AIO_MON_REMOTE must be an https or ssh git URL, got: {redact_urls(override)}"
        return (None if url == override
                else f"origin is {redact_urls(url)}, expected {redact_urls(override)}")
    if _CANONICAL_REMOTE_RE.match(url):
        return None
    return f"unexpected origin URL: {redact_urls(url)}"


# ---------------------------------------------------------------------------
# Update / lifecycle helpers — extracted from monitor.py + update.py to remove
# parallel implementations. CLI (update.py) and TUI (monitor.py) consume these
# differently (CLI: sys.exit on error; TUI: warn-and-continue), but the
# underlying parsing / IO is identical.
# ---------------------------------------------------------------------------


def check_syntax_after_pull(repo_root: pathlib.Path, py_files: Optional[Iterable[str]] = None) -> List[str]:
    """Compile each .py file under ``repo_root`` to catch syntax errors after
    a self-update. Returns a list of relative filenames that failed to compile
    (empty when all files pass). Missing, unreadable, oversized or invalid
    UTF-8 files count as failures.

    Shared by update.py:apply_update() (CLI) and monitor.py:_apply_update_worker()
    (TUI background thread) — they used to carry byte-for-byte duplicate loops.
    """
    if py_files is None:
        py_files = PY_FILES
    bad = []
    for f in py_files:
        fp = repo_root / f
        raw = safe_read(fp, MAX_FILE_SIZE)
        if raw is None:
            bad.append(f)
            continue
        try:
            compile(raw.decode("utf-8"), str(fp), "exec")
        except (SyntaxError, UnicodeDecodeError, ValueError, RecursionError):
            bad.append(f)
    return bad


def parse_ahead_behind(rev_list_output: str) -> Tuple[int, int]:
    """Parse the output of ``git rev-list --left-right --count HEAD...origin/main``
    and return ``(ahead, behind)``. Raises ValueError if the output cannot be
    parsed into two integers.

    Left side = HEAD = ahead. Right side = origin/main = behind.
    Callers that need ``(behind, ahead)`` (e.g. update.py:get_ahead_behind)
    can swap on the return — keeping the parser canonical here.
    """
    parts = rev_list_output.strip().split()
    if len(parts) != 2 or any(not re.fullmatch(r"[0-9]+", p) for p in parts):
        raise ValueError("Invalid git rev-list counts")
    return int(parts[0]), int(parts[1])


def parse_commit_id(output: str) -> str:
    """Accept only a complete SHA-1/SHA-256 object ID for recovery hints."""
    value = output.strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) or not value.strip("0"):
        raise ValueError("Invalid recovery commit from git")
    return value


# Git queries behind the self-update, shared by update.py (CLI) and monitor.py
# (update modal, release check, apply worker). ``git`` runs one git command in
# the repo root and returns a CompletedProcess; the caller binds the root and
# the timeout (update.run_git, monitor._git_cmd). Each query raises
# RuntimeError when git reports a failure — the CLI prints it and exits, the
# TUI turns it into a warning or an empty result. A git that cannot run at all
# raises whatever ``git`` raises.
GitRunner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]


def git_current_branch(git: GitRunner) -> str:
    """Name of the checked-out branch ("HEAD" when detached)."""
    r = git(["rev-parse", "--abbrev-ref", "HEAD"])
    if r.returncode != 0:
        raise RuntimeError("Could not verify current branch")
    return r.stdout.strip()


def git_tracked_changes(git: GitRunner) -> str:
    """``git status --porcelain -uno`` output; blank when tracked files are
    clean. Untracked files are ignored — they do not affect a fast-forward."""
    r = git(["status", "--porcelain", "-uno"])
    if r.returncode != 0:
        raise RuntimeError("Could not verify working tree")
    return r.stdout


def git_ahead_behind(git: GitRunner, ref: str = "origin/main") -> Tuple[int, int]:
    """``(ahead, behind)`` of HEAD relative to ``ref``. Output that is not
    two counts raises ValueError (parse_ahead_behind)."""
    r = git(["rev-list", "--left-right", "--count", f"HEAD...{ref}"])
    if r.returncode != 0:
        raise RuntimeError("Failed to compare commits")
    return parse_ahead_behind(r.stdout)


def git_remote_commit(git: GitRunner) -> str:
    """Object ID origin/main points at. An update reads the version, the commit
    list and the changelog from this one commit and installs exactly it, even
    when another fetch moves origin/main in the meantime."""
    r = git(["rev-parse", "--verify", "origin/main^{commit}"])
    if r.returncode != 0:
        raise RuntimeError("Could not read origin/main")
    return parse_commit_id(r.stdout)


def git_remote_version(git: GitRunner, ref: str = "origin/main") -> str:
    """VERSION of shared.py at ``ref``, read with the same VERSION_RE as
    the local file. Comes from the remote: sanitize it before display."""
    r = git(["show", f"{ref}:shared.py"])
    if r.returncode != 0:
        raise RuntimeError("Failed to read remote shared.py")
    m = VERSION_RE.search(r.stdout)
    if not m:
        raise RuntimeError("VERSION constant not found in remote shared.py")
    return m.group(1)


def git_new_commits(git: GitRunner, max_count: Optional[int] = None,
                    ref: str = "origin/main") -> List[str]:
    """One-line subjects of the commits up to ``ref`` that HEAD lacks, newest
    first. Come from the remote: sanitize them before display."""
    args = ["log", "--oneline"]
    if max_count is not None:
        args.append(f"--max-count={max_count}")
    r = git(args + [f"HEAD..{ref}"])
    if r.returncode != 0:
        raise RuntimeError("Failed to read new commits")
    return [line for line in r.stdout.strip().split("\n") if line]


def git_remote_changelog_entry(git: GitRunner, version: str, max_lines: Optional[int] = None,
                               ref: str = "origin/main") -> str:
    """The ``## v{version}`` section of CHANGELOG.md at ``ref``, "" when
    the file has none. Comes from the remote: sanitize it before display."""
    r = git(["show", f"{ref}:CHANGELOG.md"])
    if r.returncode != 0:
        raise RuntimeError("Failed to read remote changelog")
    return extract_changelog_entry(r.stdout, version, max_lines=max_lines)


def git_head_commit(git: GitRunner) -> str:
    """Full object ID of HEAD, the recovery point recorded before a pull.
    Output that is not an object ID raises ValueError (parse_commit_id)."""
    r = git(["rev-parse", "--verify", "HEAD"])
    if r.returncode != 0:
        raise RuntimeError("Could not read recovery commit")
    return parse_commit_id(r.stdout)


def git_fast_forward(git: GitRunner, commit: str) -> None:
    """``git merge --ff-only <commit>``: move to exactly this fetched commit or
    fail, never create a merge."""
    r = git(["merge", "--ff-only", parse_commit_id(commit)])
    if r.returncode != 0:
        raise RuntimeError("git fast-forward failed")


def parse_version(ver_str) -> Tuple[int, ...]:
    """Parse version string to comparable tuple, ignoring non-numeric suffixes."""
    parts = []
    for p in str(ver_str).split("."):
        m = re.match(r"(\d+)", p)
        parts.append(int(m.group(1)) if m else 0)
    return tuple(parts)


def is_downgrade(current, offered) -> bool:
    """True when version ``offered`` is lower than ``current`` (1.2 == 1.2.0)."""
    a, b = parse_version(current), parse_version(offered)
    n = max(len(a), len(b))
    return b + (0,) * (n - len(b)) < a + (0,) * (n - len(a))


REPLACE_WAIT = 0.25  # seconds _replace_file keeps trying on Windows


def rotate_crash_log(path: pathlib.Path, max_bytes: int = MAX_FILE_SIZE, always: bool = False) -> None:
    """Rotate ``path`` to ``path.1`` when size exceeds ``max_bytes``, or
    unconditionally when ``always=True``.

    ``always=True`` preserves the prior crash even when the current log is
    well under ``max_bytes`` — otherwise two crashes in quick succession (both
    small) would silently overwrite the first via ``open("w")``. Callers that
    only care about disk-growth bounds keep the default.

    Best-effort: any OSError is silently swallowed so the calling crash-log
    writer never crashes the process it is trying to record. Drops any
    pre-existing ``path.1`` before rotating. Idempotent on missing files.
    """
    try:
        if not path.exists():
            return
        if not always and path.stat().st_size <= max_bytes:
            return
        backup = path.with_suffix(path.suffix + ".1")
        if backup.exists():
            try:
                backup.unlink()
            except OSError:
                pass
        path.replace(backup)
    except OSError:
        pass


def _replace_file(src: pathlib.Path, target: pathlib.Path) -> None:
    """``src.replace(target)``. Windows refuses it while another process has the
    target open (the monitor reading a snapshot), which lasts a few
    milliseconds, so it is tried again for up to REPLACE_WAIT seconds."""
    deadline = time.monotonic() + REPLACE_WAIT
    while True:
        try:
            src.replace(target)
            return
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def atomic_write_text(target, data, *, writelines: bool = False) -> bool:
    """Atomically write UTF-8 text to ``target`` via an unpredictable temp file
    in the same directory, then ``os.replace()`` onto the target (a same-
    filesystem rename — atomic on POSIX and Windows). Returns ``True`` on
    success, ``False`` on any OSError.

    ``data`` is a single string by default; pass ``writelines=True`` to write an
    iterable of strings (each must already carry its own newline). On failure
    the temp file is closed and unlinked so a botched write never leaks a
    ``.tmp`` file. Best-effort by design — callers that must keep two files
    aligned (e.g. snapshot vs history) branch on the bool return.

    ``target.parent`` must already exist and be writable; callers run
    ``ensure_data_dir`` first. Consolidates the previously-duplicated temp-file
    scaffold in statusline.write_shared_state / _trim_history and
    pulse._atomic_replace_log (M-2).
    """
    target = pathlib.Path(target)
    fd = None
    try:
        fd = tempfile.NamedTemporaryFile(
            dir=str(target.parent), suffix=".tmp", delete=False,
            mode="w", encoding="utf-8",
        )
        if writelines:
            fd.writelines(data)
        else:
            fd.write(data)
        fd.close()
        _replace_file(pathlib.Path(fd.name), target)
        return True
    except OSError:
        if fd is not None:
            try:
                fd.close()
            except OSError:
                pass
            try:
                os.unlink(fd.name)
            except OSError:
                pass
        return False


def acquire_singleton_lock(lock_path) -> Optional[IO]:
    """Try to acquire an exclusive non-blocking file lock at ``lock_path``.

    Returns the open file handle on success — the caller MUST keep a strong
    reference (typically a module-level variable) so the lock is held for the
    process lifetime. The OS releases the lock when the process exits.

    Returns None if another process already holds the lock, or if the lock
    file cannot be opened. Cross-platform: msvcrt on Windows, fcntl elsewhere.
    Best-effort PID write into the file for human inspection — failure to
    write the PID does not invalidate the held lock.
    """
    try:
        fh = open(lock_path, "a+")
    except OSError:
        return None
    try:
        if sys.platform == "win32":
            # msvcrt.locking requires the byte range to actually exist in the
            # file. On a fresh / empty lock file LK_NBLCK on byte 0 is OS-
            # dependent; write a placeholder byte first so the lock has a
            # region to grab regardless of prior file size.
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
        pass
    return fh


LOCK_WAIT = 2.0        # seconds a history writer waits for the lock
LOCK_READ_WAIT = 0.05  # and a reader, which can do without it


def lock_file_handle(fh, timeout: float = LOCK_WAIT) -> bool:
    """Advisory exclusive lock on an open file handle, waiting `timeout` seconds
    at most.

    Used to serialize short critical sections across processes (e.g. the
    statusline history append vs. its read→rewrite trim). Returns True when
    the lock is held; False when another process kept it for the whole wait or
    the platform refused it — callers proceed unlocked as best effort. Polled
    every few milliseconds: the blocking calls retry only once a second on
    Windows and wait without a limit on Unix. Pair with unlock_file_handle().
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            if sys.platform == "win32":
                # Lock byte 0 — locking a range past EOF is allowed on Windows,
                # so an empty sidecar lock file works without a placeholder byte.
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                return False
        time.sleep(0.005)


def unlock_file_handle(fh) -> None:
    """Release a lock taken by lock_file_handle(). Best effort."""
    try:
        if sys.platform == "win32":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Fable weekly pool (FBL) — read from Claude Code's own usage cache
# ---------------------------------------------------------------------------
# The statusline stdin JSON carries only rate_limits.five_hour / seven_day.
# The Fable pool is a separate weekly window that Claude Code learns from
# /api/oauth/usage and persists in `.claude.json` → `cachedUsageUtilization`
# (the data `/usage` shows). We read that copy — never the OAuth credentials —
# and match the bucket by kind + model name, never by list index.
CLAUDE_JSON_MAX = 8 * MAX_FILE_SIZE  # .claude.json grows with per-project history
FABLE_MAX_AGE = SECONDS_1D           # older cache → hide the row entirely
FABLE_REFRESH_DEFAULT = 300
FABLE_REFRESH_MIN = 60               # never refresh more often than CC throttles its own writes
USAGE_REFRESH_STAMP = "fable-refresh.stamp"  # last refresh attempt (backoff)
_DETACH_FLAGS = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                 | getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if sys.platform == "win32" else 0
_FABLE_NAME_RE = re.compile(r"^fable\b", re.IGNORECASE)
_ISO_FRAC_RE = re.compile(r"\.(\d+)(?=[+-]\d\d:\d\d$|$)")


def _env_refresh_sec() -> int:
    """CC_AIO_MON_FABLE_REFRESH_SEC: 0 = read-only (never spawn a refresh);
    invalid/negative → default; positive values are floored at FABLE_REFRESH_MIN."""
    raw = os.environ.get("CC_AIO_MON_FABLE_REFRESH_SEC", "").strip()
    try:
        v = int(raw)
    except ValueError:
        return FABLE_REFRESH_DEFAULT
    if v < 0:
        return FABLE_REFRESH_DEFAULT
    if v == 0:
        return 0
    return max(FABLE_REFRESH_MIN, v)


FABLE_REFRESH_SEC = _env_refresh_sec()


def iso_to_epoch(s) -> float:
    """ISO-8601 → epoch seconds; 0.0 on anything unparseable. Python 3.8's
    fromisoformat rejects 'Z' and fraction lengths other than 3/6 — normalized."""
    if not isinstance(s, str) or not s:
        return 0.0
    t = s.strip()
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    t = _ISO_FRAC_RE.sub(lambda m: "." + (m.group(1) + "000000")[:6], t)
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return 0.0


def claude_json_path() -> pathlib.Path:
    """Claude Code's global config file: $CLAUDE_CONFIG_DIR/.claude.json, else ~/.claude.json."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = pathlib.Path(cfg).expanduser() if cfg else pathlib.Path.home()
    return base / ".claude.json"


def claude_projects_dir() -> pathlib.Path:
    """Session transcripts root: $CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = pathlib.Path(cfg).expanduser() if cfg else pathlib.Path.home() / ".claude"
    return base / "projects"


def ellipsize(text, maxw):
    """Cut plain text to maxw visible columns, ending in '…' when shortened.
    Used for the variable-length part of a line (a session name, a project
    label) so the fixed parts after it stay visible in a narrow terminal."""
    if maxw <= 0:
        return ""
    if sum(char_width(c) for c in _ANSI_RE.sub("", text)) <= maxw:
        return text
    out, w = [], 0
    for ch in text:
        cw = char_width(ch)
        if w + cw > maxw - 1:
            break
        out.append(ch)
        w += cw
    return "".join(out) + "…"


# ---------------------------------------------------------------------------
# PRJ — which project a session works in (statusline segment, opt-in).
# The config FILE is the on-switch: no file, no segment, no behavior change.
# A file instead of an env var: the statusline command cannot carry an env
# prefix on Windows, and settings.json `env` is not documented to reach it.
# Spec: docs/CONFIGURATION.md "Project segment (PRJ)".
# ---------------------------------------------------------------------------
PROJECTS_FILE_NAME = "cc-aio-mon-projects.json"
PROJECTS_FILE_MAX = 65_536          # the whole config; a map of paths stays far below
PROJECT_LABEL_MAX = 24              # display columns, ellipsis included
PROJECT_DEFAULT_COLOR = "white"
# Names a user writes in the config -> palette entries (never raw escapes).
PROJECT_COLORS = {
    "red": C_RED, "orange": C_ORN, "yellow": C_YEL, "green": C_GRN,
    "teal": C_TEAL, "cyan": C_CYN, "blue": C_BLU, "navy": C_NAV,
    "purple": C_PUR, "white": C_WHT,
}


def projects_config_path() -> pathlib.Path:
    """PRJ config: $CLAUDE_CONFIG_DIR/cc-aio-mon-projects.json, else ~/.claude/…"""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = pathlib.Path(cfg).expanduser() if cfg else pathlib.Path.home() / ".claude"
    return base / PROJECTS_FILE_NAME


def _read_user_json(path, max_bytes) -> Optional[dict]:
    """Bounded read of a hand-written JSON object file. A UTF-8 BOM is accepted:
    Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes one. Anything
    but a regular file (a directory, a FIFO that would block open()) is None."""
    try:
        if not _stat_mod.S_ISREG(os.stat(path).st_mode):
            return None
    except (OSError, ValueError):
        return None
    raw = safe_read(path, max_bytes)
    if raw is None:
        return None
    return json_object(raw[3:] if raw.startswith(codecs.BOM_UTF8) else raw)


def load_projects_config(path=None) -> Tuple[str, Optional[dict]]:
    """("off", None) when the file is absent, ("error", None) when it exists but
    is unreadable, too big or not a JSON object, else ("on", config)."""
    p = pathlib.Path(path) if path is not None else projects_config_path()
    if not p.exists():
        return "off", None
    cfg = _read_user_json(p, PROJECTS_FILE_MAX)
    return ("on", cfg) if cfg is not None else ("error", None)


_PROJECT_LABEL_DROP_RE = re.compile("[\\ud800-\\udfff\\u200b-\\u200d\\u2060\\ufeff]")


def _project_label(value) -> Optional[str]:
    """Sanitized, trimmed label cut to PROJECT_LABEL_MAX columns; None if empty.
    Lone surrogates (an emoji cut by UTF-16 units) are removed: printing one
    raises UnicodeEncodeError and would kill the whole line. Zero-width
    characters are removed so an invisible label cannot win over the folder."""
    if not isinstance(value, str):
        return None
    s = _PROJECT_LABEL_DROP_RE.sub("", _sanitize(value)).strip()
    return ellipsize(s, PROJECT_LABEL_MAX) if s else None


EFFORT_LEVEL_MAX = 12  # characters; Claude Code's levels are short words (low … max)


def effort_level(data) -> str:
    """The session's effort level from the statusline JSON (`effort.level`),
    '' when it is missing or not a string. Sanitized like a PRJ label (lone
    surrogates and zero-width characters too, so printing it cannot kill the
    line) and cut to EFFORT_LEVEL_MAX characters. Shared by the statusline EFF
    segment and the dashboard settings line."""
    level = as_dict(as_dict(data).get("effort")).get("level")
    if not isinstance(level, str):
        return ""
    return _PROJECT_LABEL_DROP_RE.sub("", _sanitize(level)).strip()[:EFFORT_LEVEL_MAX]


def _project_color(name, default) -> str:
    def key(v):
        return v.strip().lower() if isinstance(v, str) else ""
    return (PROJECT_COLORS.get(key(name)) or PROJECT_COLORS.get(key(default))
            or PROJECT_COLORS[PROJECT_DEFAULT_COLOR])


def _norm_dir(value) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    return os.path.normcase(os.path.normpath(os.path.expanduser(value.strip())))


def resolve_project(data: dict, cfg: dict) -> Optional[dict]:
    """{"label", "color" (palette escape)} for this statusline event, or None.

    Order: (1) the longest `projects[].path` containing the session's
    current_dir — else its project_dir, else cwd (the first of them with a
    match decides, so `cd` into another mapped folder switches the label),
    (2) the name of project_dir (the folder Claude Code was started in),
    unless `"folder_name": false`. `"folder_name": "current"` names the
    session's current_dir instead, for one launch folder holding many projects."""
    data, cfg = as_dict(data), as_dict(cfg)
    default_color = cfg.get("color")
    ws = as_dict(data.get("workspace"))

    entries = cfg.get("projects")
    mapped = []
    for item in entries if isinstance(entries, list) else []:
        item = as_dict(item)
        base, label = _norm_dir(item.get("path")), _project_label(item.get("label"))
        if base is not None and label is not None:
            mapped.append((base, label, item.get("color")))
    for d in (_norm_dir(ws.get("current_dir")), _norm_dir(ws.get("project_dir")),
              _norm_dir(data.get("cwd"))):
        if d is None:
            continue
        best = None
        for base, label, color in mapped:
            prefix = base if base.endswith(os.sep) else base + os.sep
            if (d == base or d.startswith(prefix)) and (best is None or len(base) > len(best[0])):
                best = (base, label, color)
        if best:
            return {"label": best[1], "color": _project_color(best[2], default_color)}

    folder_name = cfg.get("folder_name", True)
    if folder_name is False:
        return None
    dirs = [ws.get("project_dir"), ws.get("current_dir"), data.get("cwd")]
    if isinstance(folder_name, str) and folder_name.strip().lower() == "current":
        dirs = [ws.get("current_dir"), data.get("cwd"), ws.get("project_dir")]
    for d in dirs:
        if isinstance(d, str) and d.strip():
            label = _project_label(os.path.basename(os.path.normpath(d.strip())))
            if label:
                return {"label": label, "color": _project_color(None, default_color)}
    return None


def _fable_finite_number(value) -> Optional[float]:
    """Return a finite JSON number, without overflowing on a huge integer."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _usage_cache_of(doc) -> Optional[dict]:
    """cachedUsageUtilization of a parsed .claude.json, or None when it is
    absent, malformed or written for another account."""
    if not isinstance(doc, dict):
        return None
    cache = doc.get("cachedUsageUtilization")
    if not isinstance(cache, dict):
        return None
    acct = doc.get("oauthAccount")
    if isinstance(acct, dict):
        cur, cached = acct.get("accountUuid"), cache.get("accountUuid")
        if cur and cached and cur != cached:
            return None  # cache written while another account was logged in
    return cache


def extract_account_limits(doc) -> Optional[dict]:
    """Pure: the account's 5-hour and 7-day windows out of a parsed .claude.json.

    Returns {"fetched_at", "rate_limits"}; rate_limits has the statusline
    field's shape and holds only the windows the account reports. None when the
    cache is unusable (see _usage_cache_of) or carries no fetch time."""
    cache = _usage_cache_of(doc)
    if cache is None:
        return None
    fetched_ms = _fable_finite_number(cache.get("fetchedAtMs"))
    if fetched_ms is None or fetched_ms <= 0:
        return None
    util = as_dict(cache.get("utilization"))
    limits = {}
    for key in ("five_hour", "seven_day"):
        window = as_dict(util.get(key))
        pct = _fable_finite_number(window.get("utilization"))
        if pct is not None:
            limits[key] = {"used_percentage": max(0, min(100, pct)),
                           "resets_at": iso_to_epoch(window.get("resets_at"))}
    return {"fetched_at": fetched_ms / 1000.0, "rate_limits": limits}


def extract_fable_weekly(doc) -> Optional[dict]:
    """Pure: pick the Fable weekly bucket out of a parsed .claude.json.

    Returns {"used_percentage", "resets_at", "fetched_at"} or None when the
    cache is absent, malformed, belongs to another account, or carries no
    Fable bucket (plans without the pool)."""
    cache = _usage_cache_of(doc)
    if cache is None:
        return None
    util = cache.get("utilization")
    limits = util.get("limits") if isinstance(util, dict) else None
    if not isinstance(limits, list):
        return None
    for lim in limits:
        if not isinstance(lim, dict) or lim.get("kind") != "weekly_scoped":
            continue
        scope = lim.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        name = model.get("display_name") if isinstance(model, dict) else None
        if not isinstance(name, str) or not _FABLE_NAME_RE.match(name.strip()):
            continue
        pct = _fable_finite_number(lim.get("percent"))
        fetched_ms = _fable_finite_number(cache.get("fetchedAtMs"))
        if pct is None or fetched_ms is None:
            return None
        return {
            "used_percentage": max(0, min(100, pct)),
            "resets_at": iso_to_epoch(lim.get("resets_at")),
            "fetched_at": fetched_ms / 1000.0,
        }
    return None


# mtime/size-gated parse cache: the monitor polls every frame, and the file is
# ~100 KB — reparse only when Claude Code actually rewrote it.
_fable_cache: dict = {}


def _read_usage_cache(path=None) -> dict:
    """{"entry": Fable bucket, "account": account limits} from Claude Code's
    usage cache, parsed once per file version. Empty when unreadable."""
    try:
        p = pathlib.Path(path) if path is not None else claude_json_path()
        st = p.stat()
    except (OSError, TypeError, ValueError, OverflowError):
        return {}
    key = (str(p), st.st_mtime_ns, st.st_size)
    if _fable_cache.get("key") != key:
        raw = safe_read(p, CLAUDE_JSON_MAX)
        doc = json_object(raw) if raw is not None else None
        _fable_cache.clear()
        _fable_cache.update({"key": key, "entry": extract_fable_weekly(doc),
                             "account": extract_account_limits(doc)})
    return _fable_cache


def read_account_limits(path=None, now=None) -> Optional[dict]:
    """The account's limits from Claude Code's usage cache as {"rate_limits",
    "fetched_at", "age_s"}, or None. Never raises."""
    acct = _read_usage_cache(path).get("account")
    if acct is None:
        return None
    t = time.time() if now is None else now
    return dict(acct, age_s=max(0.0, t - acct["fetched_at"]))


def spawn_usage_refresh(data_dir, age_s, ttl=None, now=None) -> bool:
    """Start the detached `statusline.py --refresh-fable` helper when Claude
    Code's usage cache is older than the TTL (`age_s` None = no cache yet).
    Returns True when a child was spawned. Cheap when nothing is due: one
    comparison, plus one small read when the cache is old. The backoff stamp
    keeps concurrent statuslines and monitors from spawning in a burst; the
    child's singleton lock guarantees at most one `claude` process at a time.
    Accepted residual: the stamp check is not atomic, so processes firing in
    the same few milliseconds can each start a helper — every extra helper
    exits on the lock (~50 ms) without running `claude`, and the next chance is
    one TTL later."""
    ttl = FABLE_REFRESH_SEC if ttl is None else ttl
    if ttl <= 0 or (age_s is not None and age_s <= ttl):
        return False
    t = time.time() if now is None else now
    if not ensure_data_dir(data_dir):
        return False
    stamp = data_dir / USAGE_REFRESH_STAMP
    try:
        last = float(stamp.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    if 0 < t - last < ttl:
        return False
    if not atomic_write_text(stamp, repr(t)):
        return False
    helper = pathlib.Path(__file__).resolve().parent / "statusline.py"
    try:
        subprocess.Popen(
            [sys.executable, str(helper), "--refresh-fable"],
            cwd=str(data_dir), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=_DETACH_FLAGS, start_new_session=sys.platform != "win32",
        )
    except (OSError, ValueError):
        return False
    return True


def read_fable_weekly(path=None, now=None) -> Optional[dict]:
    """Current Fable bucket as {"used_percentage", "resets_at", "age_s"} or None.
    `age_s` is how old Claude Code's cached copy is; display rules live in
    fable_display_state(). Never raises."""
    entry = _read_usage_cache(path).get("entry")
    if entry is None:
        return None
    t = time.time() if now is None else now
    fetched = entry["fetched_at"]
    return {
        "used_percentage": entry["used_percentage"],
        "resets_at": entry["resets_at"],
        "age_s": max(0.0, t - fetched) if fetched > 0 else float(FABLE_MAX_AGE + 1),
    }


def fable_display_state(entry, now=None, ttl=None) -> str:
    """'hidden' | 'fresh' | 'stale' — one rule for statusline and dashboard.
    Hidden when absent, older than FABLE_MAX_AGE, or past its reset (the cached
    percentage belongs to a window that no longer exists). Stale past
    STALE_DIM_SEC, or past 2×TTL when that is longer (a refresh not due yet
    never dims; read-only mode judges against the default TTL)."""
    if not isinstance(entry, dict) or not entry:
        return "hidden"
    t = time.time() if now is None else now
    age = _num(entry.get("age_s"), FABLE_MAX_AGE + 1)
    resets = _num(entry.get("resets_at"), 0)
    if age > FABLE_MAX_AGE or (resets > 0 and resets <= t):
        return "hidden"
    ttl = FABLE_REFRESH_SEC if ttl is None else ttl
    limit = max(STALE_DIM_SEC, 2 * (ttl if ttl > 0 else FABLE_REFRESH_DEFAULT))
    return "stale" if age > limit else "fresh"


def calc_rates(hist: List[dict]) -> Tuple[Optional[float], Optional[float]]:
    """Return (brn $/min, ctr %/min) from history, or (None, None) if insufficient data."""
    # Drop non-dict rows up front so one corrupt entry can't void the whole
    # computation, then order by time: the first/last entries drive the rate, and
    # callers' append-ordered JSONL can be scrambled by a wall-clock step backwards
    # (NTP adjustment between two snapshots), which would otherwise compute the
    # rate over the wrong interval.
    hist = sorted((e for e in hist if isinstance(e, dict)), key=lambda e: _num(e.get("t"), 0))
    if len(hist) < 2:
        return None, None
    # _num: a non-numeric, huge (float(10**400) -> OverflowError) or non-finite
    # `t` from a corrupt history line counts as missing instead of raising.
    t0 = _num(hist[0].get("t"), 0)
    t1 = _num(hist[-1].get("t"), 0)
    if t0 < MIN_EPOCH or t1 < MIN_EPOCH:
        return None, None
    dt = t1 - t0
    if dt < 10:
        return None, None
    # Optional object fields of the wrong type have missing-field semantics.
    c0 = _num(as_dict(hist[0].get("cost")).get("total_cost_usd"))
    c1 = _num(as_dict(hist[-1].get("cost")).get("total_cost_usd"))
    brn = (c1 - c0) / dt * 60 if c1 >= c0 else None
    return brn, _context_rate(hist)


def _context_rate(hist: List[dict]) -> Optional[float]:
    """Context growth in %/min since the last context reset in time-ordered
    `hist`. None when it cannot be told (too short a stretch, or net shrinking)."""
    pts = []
    for e in hist:
        pct = nonnegative_number(as_dict(e.get("context_window")).get("used_percentage"))
        if pct is None:
            continue  # no reading (e.g. right after /compact) is not a drop to 0
        if pts and pts[-1][1] - pct >= CTX_RESET_DROP:
            pts = []
        pts.append((_num(e.get("t"), 0), pct))
    if not pts:
        return 0.0
    dt = pts[-1][0] - pts[0][0]
    grown = pts[-1][1] - pts[0][1]
    return grown / dt * 60 if dt >= 10 and grown >= 0 else None
