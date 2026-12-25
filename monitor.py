#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Claude AIO Monitor — fullscreen TUI dashboard for Claude Code.

Terminal dashboard (monitor.py + shared.py). Stdlib only.
Reads shared state from statusline.py via temp files.

Usage:
    python monitor.py                     # auto-detect session
    python monitor.py --session ID        # specific session
    python monitor.py --list              # list active sessions
    python monitor.py --refresh 1000      # custom refresh interval (ms)

Section map (ordered; jump via your editor outline or grep the `# ----` rules).
Transcript reading (usage scanner, desktop app sessions, session cost,
subagents, pricing, Claude Code's session registry) lives in transcripts.py and
is reached as `transcripts.<name>`. The section index keeps this module
navigable:

    1.  Platform                   — keyboard input (poll_key, esc parser, term)
    2.  ANSI / characters / format — colours, char_width, formatting helpers
    3.  Bars & warnings            — mkbar, collect_warnings
    4.  Cost aggregation & RLS     — cross-session cost, release check worker
    5.  Layout & data loading      — sep, list_sessions, load_state/_history,
                                     account-wide rate limits
    6.  Indicators                 — breathing session dot / RLS spinner
    7.  Render — main dashboard    — render_frame (+ _window_buf scroll engine)
    8.  Legend overlay             — render_legend
    9.  Session settings line      — model │ effort │ flags │ permission mode
    10. Cost breakdown modal       — render_cost_breakdown
    11. Anthropic Pulse modal      — render_pulse_modal
    12. Menu modal                 — render_menu
    13. Update modal               — render_update_modal + apply worker
    14. Token stats modal          — render_stats
    15. Agents modal               — render_agents
    16. Session picker             — render_picker (+ _picker_rows SSoT)
    17. Screen flush               — flush (synchronized-output frame writer)
    18. Main                       — event loop, key handling, lifecycle
"""

import argparse
import atexit
import bisect
import json
import math
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta

from shared import (as_dict, json_object, calc_rates, _num, _sanitize, safe_read, schema_readable, f_tok, f_cost, f_dur, f_cd,
                    nonnegative_number, f_cost_value,
                    char_width, ellipsize as _ellipsize, is_own_dir, ensure_data_dir, ensure_utf8_stdout, run_git,
                    load_history as _shared_load_history,
                    _SID_RE, _ANSI_RE, MAX_FILE_SIZE, HISTORY_AGGREGATE_MAX, TRANSCRIPT_MAX_BYTES,
                    SECONDS_1H, SECONDS_1D,
                    HISTORY_RATE_SAMPLES,
                    WARN_PCT, CRIT_PCT,
                    DATA_DIR, VERSION, SCHEMA_VERSION,
                    RESERVED_SIDS, strip_context_suffix, compact_context_suffix,
                    badge_context_suffix, effort_level, context_tokens,
                    check_syntax_after_pull, verify_origin_remote,
                    git_current_branch, git_tracked_changes, git_ahead_behind, git_remote_version,
                    git_new_commits, git_remote_changelog_entry, git_head_commit, git_remote_commit,
                    git_fast_forward, is_downgrade,
                    rotate_crash_log, acquire_singleton_lock, purge_data_dir, account_rate_limits, window_time,
                    read_fable_weekly, fable_display_state, STALE_DIM_SEC,
                    FABLE_MAX_AGE, read_account_limits, spawn_usage_refresh,
                    E, R, B, C_RED, C_GRN, C_YEL, C_ORN, C_TEAL, C_CYN, C_BLU, C_NAV,
                    C_WHT, C_TXT, C_MUT, C_DIM, C_LABEL, C_MONEY, C_INFO,
                    level_color, brn_color, WARN_BRN, _env_float)
import pulse
import transcripts


def _calc_streaks(active_days):
    """Calculate current and longest streak from a set of date strings."""
    if not active_days:
        return 0, 0
    days = sorted(datetime.strptime(d, "%Y-%m-%d").date() for d in active_days)
    today = datetime.now().date()

    longest = 1
    current_run = 1
    for i in range(1, len(days)):
        if (days[i] - days[i - 1]).days == 1:
            current_run += 1
            longest = max(longest, current_run)
        else:
            current_run = 1

    # Current streak: count backwards from today
    current = 0
    check = today
    for d in reversed(days):
        if d == check:
            current += 1
            check -= timedelta(days=1)
        elif d < check:
            break
    return current, longest

# ---------------------------------------------------------------------------
# Platform — keyboard input abstraction
# ---------------------------------------------------------------------------
IS_WIN = sys.platform == "win32"
_term_state = None
_orig_console_output_cp = None  # Windows: saved by _setup_term, restored by _restore_term

# Navigation keys returned by poll_key as symbolic tokens so the key handler
# can scroll modals on arrows / Page keys instead of treating each escape byte
# as a separate (modal-closing) key press.
_NAV_SEQ = {  # Unix: bytes after the ESC introducer
    "[A": "<UP>", "[B": "<DOWN>", "[5~": "<PGUP>", "[6~": "<PGDN>",
    "[H": "<HOME>", "[F": "<END>", "OH": "<HOME>", "OF": "<END>",
    # SS3 / application-cursor variants (DECCKM, and what ?1007h wheel emits on
    # many terminals): ESC O A/B instead of ESC [ A/B.
    "OA": "<UP>", "OB": "<DOWN>",
}
_WIN_NAV = {  # Windows: scancode after the \x00 / \xe0 prefix
    b"H": "<UP>", b"P": "<DOWN>", b"I": "<PGUP>", b"Q": "<PGDN>",
    b"G": "<HOME>", b"O": "<END>",
}
_SCROLL_KEYS = {"<UP>", "<DOWN>", "<PGUP>", "<PGDN>", "<HOME>", "<END>", "j", "k"}
# A non-scroll key read during the scroll-burst drain is stashed here so the
# next poll_key() returns it instead of dropping it.
_key_pushback = [None]

if IS_WIN:
    import ctypes
    import msvcrt

    def poll_key():
        if _key_pushback[0] is not None:
            k = _key_pushback[0]
            _key_pushback[0] = None
            return k
        if msvcrt.kbhit():
            ch = msvcrt.getch()
            if ch in (b"\x00", b"\xe0"):
                return _WIN_NAV.get(msvcrt.getch())  # nav key or None
            return ch.decode("utf-8", errors="ignore")
        return None

    def _set_console_utf8():
        """NEW-003: switch Windows console output CP to 65001 (UTF-8) without
        touching VT mode or alt-screen state. Used by `--list` and any other
        non-interactive mode that emits diacritics but does not call the
        full `_setup_term`. Safe to call standalone — Python's
        `sys.stdout.encoding=utf-8` (set by `ensure_utf8_stdout`) is
        necessary but not sufficient on Windows: the byte stream is
        UTF-8 but the console reinterprets it through the locale CP
        (CP1250 on SK, CP1252 on US) and renders mojibake unless we
        switch CP here. Original CP is saved into the same global so
        `_restore_term` (registered by interactive setup) puts it back."""
        global _orig_console_output_cp
        try:
            kernel32 = ctypes.windll.kernel32
        except Exception:
            return
        # Save the *real* original CP only once. _set_console_utf8 runs
        # unconditionally before the --list branch, and interactive setup later
        # calls _setup_term which saves again — by then the CP is already 65001,
        # so an unguarded re-save would persist 65001 as the "original" and
        # _restore_term would never put the user's locale CP back.
        if _orig_console_output_cp is None:
            try:
                _orig_console_output_cp = int(kernel32.GetConsoleOutputCP())
            except Exception:
                _orig_console_output_cp = None
        try:
            kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass

    _WIN10_ANSI_REQUIRED_MSG = (
        "Error: this console does not support ANSI / VT escape sequences.\n"
        "Windows 10 build 10586 (Threshold 2, Nov 2015) or later is required —\n"
        "older Windows (7/8/8.1, early Win10) and the legacy `conhost.exe` host\n"
        "without ConPTY render the TUI as raw escape text and it is unusable.\n"
        "Workarounds: run monitor.py inside Windows Terminal, ConEmu, Cmder,\n"
        "Git Bash (mintty), or upgrade to a current Windows build."
    )

    def _setup_term():
        """Enable VT/ANSI processing AND switch console output to UTF-8.

        Without code-page 65001 (CP_UTF8), Slovak/Czech/etc. characters in
        session names, AI titles, model labels — which `statusline.py` writes
        as UTF-8 bytes — render as mojibake on Windows locales whose default
        console code page isn't UTF-8 (e.g. CP1250 on SK Windows: `ť` displays
        as `Ĺĺ`). Saves the original CP for _restore_term.

        If the console handle is invalid or the kernel rejects
        SetConsoleMode (pre-Win10 conhost / unsupported terminal), exit
        with a clear diagnostic instead of falling through to a broken
        TUI rendering as raw escape sequences (A-P2-4).
        """
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        ENABLE_PROCESSED_OUTPUT = 0x0001
        CP_UTF8 = 65001
        global _orig_console_output_cp
        try:
            kernel32 = ctypes.windll.kernel32
        except Exception:
            sys.exit(_WIN10_ANSI_REQUIRED_MSG)
        # Save current output CP first so _restore_term can put it back.
        # Guard against overwriting a CP already saved by an earlier
        # _set_console_utf8 (which by now switched the console to 65001).
        if _orig_console_output_cp is None:
            try:
                _orig_console_output_cp = int(kernel32.GetConsoleOutputCP())
            except Exception:
                _orig_console_output_cp = None
        # Switch console output to UTF-8 — `ensure_utf8_stdout()` makes
        # Python write UTF-8 bytes, this makes the Windows console
        # interpret them as UTF-8 instead of the locale default.
        try:
            kernel32.SetConsoleOutputCP(CP_UTF8)
        except Exception:
            pass
        try:
            # HANDLE is pointer-sized — the default ctypes restype (c_int)
            # truncates/sign-extends it on 64-bit Windows and the console-mode
            # calls then operate on a corrupted handle (same fix as
            # statusline's CONOUT$ branch and update.py's VT enable).
            kernel32.GetStdHandle.restype = ctypes.c_void_p
            kernel32.GetConsoleMode.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        except Exception:
            sys.exit(_WIN10_ANSI_REQUIRED_MSG)
        if handle is None or handle == 0 or handle == ctypes.c_void_p(-1).value:
            sys.exit(_WIN10_ANSI_REQUIRED_MSG)
        mode = ctypes.c_ulong(0)
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            sys.exit(_WIN10_ANSI_REQUIRED_MSG)
        new_mode = mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING | ENABLE_PROCESSED_OUTPUT
        if not kernel32.SetConsoleMode(handle, new_mode):
            sys.exit(_WIN10_ANSI_REQUIRED_MSG)

    def _restore_term():
        """Restore the original console output code page on exit so we don't
        leave the user's console in UTF-8 mode after monitor quits."""
        global _orig_console_output_cp
        if _orig_console_output_cp is None:
            return
        try:
            ctypes.windll.kernel32.SetConsoleOutputCP(_orig_console_output_cp)
        except Exception:
            pass
        _orig_console_output_cp = None

else:
    import codecs
    import select
    import termios
    import tty

    # Decoded characters read from the terminal but not handled yet. Reading
    # through sys.stdin would hide them in Python's own buffer, where select()
    # cannot see them, so an arrow key would act only after the next key press.
    _key_buf = [""]
    _key_decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def _next_char():
        """Next typed character, or "" when none is waiting."""
        if not _key_buf[0]:
            fd = sys.stdin.fileno()
            if select.select([fd], [], [], 0)[0]:
                _key_buf[0] = _key_decoder.decode(os.read(fd, 1024))
        ch, _key_buf[0] = _key_buf[0][:1], _key_buf[0][1:]
        return ch

    # In-progress escape sequence carried across poll_key calls. A sequence
    # split over multiple reads (slow SSH/tmux, bursty wheel) is buffered here
    # so its bytes are NEVER surfaced as standalone keys — which would close the
    # open modal and snap back to the dashboard ("main screen" symptom).
    _esc_buf = [""]
    # A lone ESC is the Esc key once nothing has followed it for this long.
    _ESC_WAIT = 0.3
    _esc_since = [0.0]

    def _resolve_esc():
        """Interpret the buffered escape sequence. Returns a nav token when it
        is a complete known sequence (and clears the buffer), None + clears for
        a complete unknown / mouse / Alt sequence, or None + keeps buffering
        while it is still incomplete."""
        b = _esc_buf[0]
        if not b:
            return None
        if len(b) > 32:  # runaway — drop
            _esc_buf[0] = ""
            return None
        if b == "\x1b":
            return None  # bare ESC so far — keep buffering
        intro = b[1]
        if len(b) == 2:
            if intro in ("[", "O"):
                return None  # CSI / SS3 introducer — keep buffering
            # ESC + other: a bare ESC followed by a real key (or Alt-<key>).
            # Surface that key instead of swallowing it.
            _esc_buf[0] = ""
            return intro
        last = b[-1]
        if intro == "O":  # SS3: ESC O <char> — complete at 3 bytes
            _esc_buf[0] = ""
            return _NAV_SEQ.get(b[1:])
        if intro == "[":  # CSI: ends on a final byte 0x40-0x7e
            second = b[2:3]
            if second == "M":
                # X10 mouse report: ESC [ M + exactly 3 raw coordinate bytes
                # (each >= 0x20, so they never contain ESC). The 'M' is itself a
                # CSI final byte, so without this we'd resolve at ESC[M and leak
                # the 3 coordinate bytes as keystrokes. Buffer until all arrive,
                # then drop the whole report.
                if len(b) < 6:
                    return None
                _esc_buf[0] = ""
                return None
            if "\x40" <= last <= "\x7e":
                seq = b[1:]
                _esc_buf[0] = ""
                if second == "<":
                    return None  # SGR mouse report (ESC [ < … M/m) — ignore cleanly
                return _NAV_SEQ.get(seq)
            return None  # still accumulating CSI parameters
        _esc_buf[0] = ""
        return None

    def poll_key():
        if _key_pushback[0] is not None:
            k = _key_pushback[0]
            _key_pushback[0] = None
            return k
        ch = _next_char()
        if not ch:
            if _esc_buf[0] == "\x1b" and time.monotonic() - _esc_since[0] >= _ESC_WAIT:
                _esc_buf[0] = ""
                return "\x1b"
            return None
        if _esc_buf[0]:  # mid-sequence from a previous (split) read
            _esc_buf[0] += ch
            return _resolve_esc()
        if ch == "\x1b":
            _esc_buf[0] = "\x1b"
            _esc_since[0] = time.monotonic()
            # Fast path: pull immediately-available bytes so atomic sequences
            # resolve in this one call; anything not yet arrived stays buffered.
            for _ in range(32):
                ch = _next_char()
                if not ch:
                    break
                _esc_buf[0] += ch
                tok = _resolve_esc()
                if not _esc_buf[0]:  # resolved (token or dropped)
                    return tok
            return _resolve_esc()  # leave any partial for the next poll
        return ch

    def _set_console_utf8():
        """Unix counterpart — no-op. Unix terminals get encoding from
        LANG/LC_ALL locale and the user's terminal emulator; there is no
        Windows-style console CP API to flip. `ensure_utf8_stdout`
        already handles the Python side."""
        return

    def _setup_term():
        global _term_state
        try:
            _term_state = termios.tcgetattr(sys.stdin)
            tty.setcbreak(sys.stdin.fileno())
        except (termios.error, OSError):
            pass

    def _restore_term():
        if _term_state is not None:
            try:
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, _term_state)
            except (termios.error, OSError):
                pass


# ---------------------------------------------------------------------------
# ANSI — E, R, B, C_RED..C_DIM imported from shared.py
BG_BAR = E + "48;2;59;66;82m"  # nord1 — header/bar background
# ---------------------------------------------------------------------------
HIDE_CUR = E + "?25l"
SHOW_CUR = E + "?25h"
ALT_ON = E + "?1049h"
ALT_OFF = E + "?1049l"
# Alternate-scroll mode: in the alt-screen buffer, makes the terminal translate
# mouse-wheel scroll into arrow-key sequences (ESC[A / ESC[B) instead of
# swallowing it — without this the wheel does nothing in a fullscreen TUI.
ALT_SCROLL_ON = E + "?1007h"
ALT_SCROLL_OFF = E + "?1007l"
CLR = E + "2J"
HOME = E + "H"
EL = E + "K"
SYNC_ON = E + "?2026h"
SYNC_OFF = E + "?2026l"


# WARN_PCT/CRIT_PCT imported from shared.py (SSoT; previously parsed per module)


def truncate(s, maxw):
    """Truncate string to maxw visible columns, preserving ANSI codes. CJK-aware."""
    # Fast path: a plain ASCII string with no ANSI escapes and no wide/zero-
    # width chars has visible width == len(s), so when it already fits there is
    # nothing to do. Skips the per-char scan for the common short-line case in
    # the 20Hz render hot path. isprintable() is False for ESC and every other
    # C0 control, so any ANSI-coloured or control-bearing line falls through to
    # the accurate scan below.
    if len(s) <= maxw and s.isascii() and s.isprintable():
        return s
    vis = 0
    i = 0
    truncated = False
    while i < len(s) and vis < maxw:
        m = _ANSI_RE.match(s, i)
        if m:
            i = m.end()
        else:
            w = char_width(s[i])
            if vis + w > maxw:
                break
            vis += w
            i += 1
    if i < len(s):
        truncated = True
    # Include any trailing ANSI reset sequences
    while i < len(s):
        m = _ANSI_RE.match(s, i)
        if m:
            i = m.end()
        else:
            break
    result = s[:i]
    # Append reset if truncated mid-color to prevent bleed
    if truncated and R not in result[max(0, len(result) - 10):]:
        result += R
    return result


def _vis_width(s):
    """Visible width of s in terminal columns (ANSI codes ignored, CJK-aware)."""
    return sum(char_width(c) for c in _ANSI_RE.sub("", s))


def _pack_items(items, width, gap="  ", indent=""):
    """Join key-hint items on one line; when they do not fit in `width`,
    move whole items to further lines (prefixed by `indent`) instead of
    cutting the line at the terminal edge."""
    lines, cur, cur_w = [], "", 0
    for it in items:
        w = _vis_width(it)
        if cur and cur_w + len(gap) + w > width:
            lines.append(cur)
            cur, cur_w = indent + it, _vis_width(indent) + w
        elif cur:
            cur, cur_w = cur + gap + it, cur_w + len(gap) + w
        else:
            cur, cur_w = it, w
    if cur:
        lines.append(cur)
    return lines


def _wrap_ansi(line, width):
    """Word-wrap one coloured line to `width` columns. Continuation lines are
    indented two columns past the line's own indent and resume the colour that
    was active at the break, so a long legend entry stays readable in a narrow
    terminal instead of being cut at the edge."""
    if _vis_width(line) <= width:
        return [line]
    plain = _ANSI_RE.sub("", line)
    indent = " " * min(width // 2, len(plain) - len(plain.lstrip(" ")) + 2)
    lines, cur, cur_w, style = [], "", 0, ""
    for word in line.split(" "):
        w = _vis_width(word)
        if cur_w and cur_w + 1 + w > width:
            lines.append(cur + R)
            cur, cur_w = indent + style + word, len(indent) + w
        elif cur or cur_w:
            cur, cur_w = cur + " " + word, cur_w + 1 + w
        else:
            cur, cur_w = word, w
        for code in _ANSI_RE.findall(word):
            style = "" if code == R else style + code
    lines.append(cur)
    return [truncate(ln, width) for ln in lines]


# ---------------------------------------------------------------------------
# Characters
# ---------------------------------------------------------------------------
BF = "\u2588"  # █
SH = "\u2591"  # ░

BAR_W = 25     # fixed bar width for ALL metrics


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Progress bar — enclosed [████░░░░], fixed width, color by threshold
# ---------------------------------------------------------------------------
def mkbar(pct, color=None, show_pct=True):
    """Returns colored [████░░░░░]  XX.X%"""
    pct = max(0.0, min(100.0, pct))
    if color is None:
        color = level_color(pct)
    filled = round(pct * BAR_W / 100)
    empty = BAR_W - filled
    bar = (
        f"{C_DIM}[{R}"
        f"{color}{BF * filled}{R}"
        f"{C_DIM}{SH * empty}{R}"
        f"{C_DIM}]{R}"
    )
    if show_pct:
        bar += f" {color}{pct:.1f}%{R}"
    return bar


# Rate-limit rows in display order — one table feeds render_frame and the legend.
# (source key, label, legend text). "fable" is not part of CC's rate_limits
# payload: it comes from shared.read_fable_weekly() (Claude Code's cached
# /usage data) and is merged into the row source by render_frame.
_RL_ROWS = (
    ("five_hour", "5HL", "5-Hour Rate Limit"),
    ("fable", "FBL", "Fable Weekly Pool"),
    ("seven_day", "7DL", "7-Day Rate Limit"),
    ("spend_limit", "SPL", "Spend Limit (company gateway)"),
)


# ---------------------------------------------------------------------------
# Fixed-range bar for rate/cost metrics
# ---------------------------------------------------------------------------
BRN_MAX = max(0.001, _env_float("CC_MON_BRN_MAX", 10.0))   # $/min ceiling
CTR_MAX = max(0.001, _env_float("CC_MON_CTR_MAX", 10.0))   # %/min ceiling
CST_MAX = max(0.001, _env_float("CC_MON_CST_MAX", 1000.0)) # $ ceiling


# ---------------------------------------------------------------------------
# Smart warnings
# ---------------------------------------------------------------------------
RATE_IDLE_SEC = 120  # without a newer reading, a rate describes the past


def _rate_is_current(hist, group, field, now=None):
    """True while the last `group.field` reading in `hist` is recent. BRN and CTR
    keep the rate of the last activity; a warning must not outlive it."""
    now = time.time() if now is None else now
    return any(now - _num(e.get("t"), 0) <= RATE_IDLE_SEC
               and nonnegative_number(as_dict(e.get(group)).get(field)) is not None
               for e in reversed(hist) if isinstance(e, dict))


def collect_warnings(data, cpm, xpm):
    """Returns list of warning label strings for active conditions."""
    warnings = []
    # CTF — context filling fast
    ctx_pct = nonnegative_number(as_dict(data.get("context_window")).get("used_percentage"))
    if xpm and xpm > 0 and ctx_pct is not None:  # no reading, e.g. right after /compact
        if ctx_pct < 100:
            eta_mins = (100 - ctx_pct) / xpm
            if eta_mins < 30:
                warnings.append(f"CTF <{max(1, math.ceil(eta_mins))}m")
    # BRN
    if cpm and cpm > WARN_BRN:
        warnings.append(f"BRN {cpm:.4f}$/min")
    return warnings


# ---------------------------------------------------------------------------
# Cross-session cost aggregation
# ---------------------------------------------------------------------------
# Guarded by _cost_cache_lock: read by the render thread, written by cost-scan
# daemon thread (_cost_scan_worker). Mirrors the _rls_data_lock pattern.
# est: part is a transcript estimate; None instead of a sum: the last scan failed.
_cost_cache = {"t": 0.0, "today": 0.0, "week": 0.0, "est": False}
_cost_cache_lock = threading.Lock()


# ---------------------------------------------------------------------------
# RLS — background release check
# ---------------------------------------------------------------------------
_REPO_ROOT = pathlib.Path(__file__).parent.resolve()
_RLS_TTL = SECONDS_1H  # check once per hour
_RLS_ERR_TTL = 300      # retry sooner (5 min) after error/timeout
_RLS_BLINK_INTERVAL = 0.5
_RLS_OPEN_TTL = 60      # and when the update manager is opened
_rls_cache = {"t": -_RLS_TTL, "status": None, "remote_ver": None, "commit": None}
_rls_lock = threading.Lock()       # worker-spawn coordination (one check at a time)
_rls_data_lock = threading.Lock()  # cache field coherence across read/write threads
_rls_blink_last = 0.0
_rls_blink_on = True


def _rls_snapshot():
    """Thread-safe atomic snapshot of _rls_cache. Returns a shallow dict copy."""
    with _rls_data_lock:
        return dict(_rls_cache)


def _rls_write(status, remote_ver=None, commit=None):
    """Thread-safe write of all _rls_cache fields in one critical section.
    `commit` is the one `remote_ver` was read from: the update manager shows and
    installs exactly it."""
    with _rls_data_lock:
        _rls_cache["t"] = time.monotonic()
        _rls_cache["status"] = status
        _rls_cache["remote_ver"] = remote_ver
        _rls_cache["commit"] = commit


def _rls_check_worker():
    """Background worker: git fetch + compare VERSION. Writes result atomically.
    Uses shared.run_git for consistent env whitelist (blocks GIT_SSH_COMMAND / LD_PRELOAD).
    Writes via _rls_write() to keep the fields coherent under _rls_data_lock."""
    def git(args):
        return run_git(args, cwd=_REPO_ROOT, timeout=15)
    try:
        r = run_git(["fetch", "origin", "main"], cwd=_REPO_ROOT, timeout=15)
        if r.returncode != 0:
            _rls_write("error")
            return
        # A git failure raises RuntimeError -> "error"; a missing git or a
        # timeout keeps its own status (run_git raises, no _git_cmd mapping).
        # SEC: origin/main content is shown in the RLS line and update modal.
        commit = git_remote_commit(git)
        remote_ver = _sanitize(git_remote_version(git, commit))
        status = "update" if is_downgrade(remote_ver, VERSION) else "ok"
        _rls_write(status, remote_ver=remote_ver, commit=commit)
    except FileNotFoundError:
        _rls_write("no_git")
    except subprocess.TimeoutExpired:
        _rls_write("timeout")
    except Exception:
        _rls_write("error")
    finally:
        _rls_lock.release()


def _rls_check_off():
    return os.environ.get("CC_AIO_MON_NO_UPDATE_CHECK") == "1"


def _rls_maybe_check(max_age=_RLS_TTL):
    """Trigger background check if the last one is older than `max_age` (or an
    error is older than _RLS_ERR_TTL). Non-blocking.

    Lock ownership: acquired here, released by _rls_check_worker's `finally`
    OR here if the Thread spawn itself fails. Worker must not return
    without releasing. Keep in sync with `_rls_check_worker` finally block.
    """
    if _rls_check_off():
        return
    snap = _rls_snapshot()
    ttl = min(max_age, _RLS_ERR_TTL if snap["status"] in ("error", "timeout") else _RLS_TTL)
    if time.monotonic() - snap["t"] < ttl:
        return
    if not _rls_lock.acquire(blocking=False):
        return
    try:
        t = threading.Thread(target=_rls_check_worker, daemon=True)
        t.start()
    except Exception:  # noqa: BLE001 — RLS check is best-effort; must not crash main loop
        _rls_lock.release()


def _rls_blink():
    """Toggle blink state for update-available indicator."""
    global _rls_blink_last, _rls_blink_on
    now = time.monotonic()
    if now - _rls_blink_last >= _RLS_BLINK_INTERVAL:
        _rls_blink_on = not _rls_blink_on
        _rls_blink_last = now
    return _rls_blink_on


def _baseline_delta(entries, cutoff_ts):
    """Compute cost delta within a time window via baseline subtraction.

    Walks ``entries`` (sorted ascending by ``t``) and partitions on ``cutoff_ts``:
    baseline = last entry strictly before cutoff (or first entry at/after
    cutoff if none precedes), final = last entry at/after cutoff. Returns
    ``max(0.0, final - baseline)`` so negative deltas (CC bug or reset) clip
    to zero. Returns 0.0 for an empty window.
    """
    baseline = None
    final = 0.0
    first_in_window = None
    for e in entries:
        t = _num(e.get("t"), 0)
        if t <= 0:
            continue  # unplaceable (missing/invalid t) — can't partition it
        cost = nonnegative_number(as_dict(e.get("cost")).get("total_cost_usd"))
        if cost is None:
            continue  # no reading is not a cost of 0
        if t < cutoff_ts:
            baseline = cost
        else:
            if first_in_window is None:
                first_in_window = cost
            final = cost
    if baseline is None:
        baseline = first_in_window or 0.0
    return max(0.0, final - baseline)


def _cost_window_starts():
    """Epoch starts of TDY and WEK: local midnight, also in a week with a clock
    change."""
    today = datetime.today().date()
    return tuple(datetime.combine(d, datetime.min.time()).timestamp()
                 for d in (today, today - timedelta(days=6)))


def calc_cross_session_costs(counted=None):
    """Aggregate cost for today and this week across all sessions with a
    statusline history. Their IDs are added to the set `counted`."""
    if not is_own_dir(DATA_DIR):
        return 0.0, 0.0
    today_start, week_start = _cost_window_starts()
    today_total = 0.0
    week_total = 0.0
    for jl in DATA_DIR.glob("*.jsonl"):
        sid = jl.stem
        if not _SID_RE.match(sid):
            continue
        if sid in RESERVED_SIDS:
            continue
        # Bounded read — stat check + safe_read cap closes TOCTOU window
        try:
            st = jl.stat()
            if st.st_size > HISTORY_AGGREGATE_MAX:
                continue
        except OSError:
            continue
        raw_bytes = safe_read(jl, HISTORY_AGGREGATE_MAX)
        if raw_bytes is None:
            continue
        entries = []
        for ln in raw_bytes.splitlines():
            entry = json_object(ln)
            if entry is not None and schema_readable(entry):
                entries.append(entry)
        if not entries:
            continue
        if counted is not None:
            counted.add(sid)
        entries.sort(key=lambda e: _num(e.get("t"), 0))
        today_total += _baseline_delta(entries, today_start)
        week_total += _baseline_delta(entries, week_start)
    return today_total, week_total


_cost_scan_thread = None
_cost_scan_lock = threading.Lock()


def _cost_scan_worker():
    """Off-thread cross-session cost aggregation: statusline histories, plus
    an estimate for sessions that have none (desktop app). Writes _cost_cache.
    After an error the sums are None, which the dashboard shows as n/a."""
    try:
        counted = set()
        today, week = calc_cross_session_costs(counted)
        est_today, est_week = transcripts.transcript_costs(_cost_window_starts(), counted)
        with _cost_cache_lock:
            _cost_cache.update({"t": time.monotonic(), "today": today + est_today,
                                "week": week + est_week, "est": est_week > 0})
    except Exception:  # noqa: BLE001 — best-effort background worker
        with _cost_cache_lock:
            _cost_cache.update({"t": time.monotonic(), "today": None, "week": None})


def _cost_refresh_async(ttl=30.0):
    """Kick a background calc_cross_session_costs when the cache is stale and
    none is in flight. The glob + per-line JSONL re-parse of every session's
    history (up to HISTORY_AGGREGATE_MAX each) used to run inline in render_frame
    every TTL — a ~tens-of-ms render-thread stall that was most visible right
    after waking from stale (largest transcripts, active interaction). That was
    the deferred P1-4, re-opened on user feedback. Mirrors _stats_refresh_async
    / _subagents_refresh_async; render reads the last _cost_cache and never
    blocks."""
    global _cost_scan_thread
    with _cost_cache_lock:
        t_cached = _cost_cache["t"]
    if time.monotonic() - t_cached < ttl:
        return  # fresh enough — no scan needed
    with _cost_scan_lock:
        if _cost_scan_thread is not None and _cost_scan_thread.is_alive():
            return
        t = threading.Thread(target=_cost_scan_worker, name="cost-scan", daemon=True)
        _cost_scan_thread = t
        t.start()


def cached_cross_session_costs(ttl=30.0):
    """Non-blocking: kick an off-thread refresh when the TTL has expired, then
    return the last cached (today, week). The aggregation runs in the cost-scan
    daemon so the render thread never re-parses transcripts inline."""
    _cost_refresh_async(ttl)
    with _cost_cache_lock:
        return _cost_cache["today"], _cost_cache["week"]


# Session picker cache — main-thread only, mirrors _cost_cache contract.
# Picker mode renders 20x/sec; list_sessions() does full DATA_DIR scan + per-session
# JSON parse + AI-title extraction. 1 s TTL drops repeated scans to ~1 Hz while
# remaining visually fresh (sessions don't appear or disappear faster than ~1 Hz
# in practice). Audit P1-3 (24.05.2026).
_sessions_cache = {"t": 0.0, "sessions": None}


def cached_list_sessions(ttl=1.0):
    """Cached version of list_sessions for the picker hot loop.

    Returns the cached list (same reference) if within ttl; otherwise rescans.
    Use this from the picker render loop; direct list_sessions() callers
    (one-shot CLI --list, etc.) can stay direct to avoid stale-cache reads.
    """
    now = time.monotonic()
    cached = _sessions_cache["sessions"]
    if cached is not None and now - _sessions_cache["t"] < ttl:
        return cached
    sessions = list_sessions()
    _sessions_cache.update({"t": now, "sessions": sessions})
    return sessions


# ---------------------------------------------------------------------------
# Layout helpers — no borders, just lines
# ---------------------------------------------------------------------------
def sep(w):
    return C_DIM + "-" * w + R


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


def _cli_session_stale(sid, snap_mtime, now):
    """CLI session staleness follows the snapshot's mtime, so picking a session
    that ended long ago does not show it as live; a snapshot that disappeared
    (purged) is stale as well. A session Claude Code still lists is never stale."""
    idle = not snap_mtime or (now - snap_mtime) > transcripts.STALE_THRESHOLD
    return idle and sid not in transcripts.live_session_ids()


def list_sessions():
    if not is_own_dir(DATA_DIR):
        return []
    now = time.time()
    purge_data_dir(DATA_DIR, now)
    sessions = []
    for f in DATA_DIR.glob("*.json"):
        sid = f.stem
        if not _SID_RE.match(sid):
            continue
        if sid in RESERVED_SIDS:
            continue
        try:
            st = f.stat()
            mt = st.st_mtime
            age = now - mt
            raw = safe_read(f, MAX_FILE_SIZE)
            if raw is None:
                continue
            d = json_object(raw)
            if d is None or ("model" in d and not isinstance(d["model"], dict)):
                continue
            if not schema_readable(d):
                continue  # newer-build snapshot: load_state would refuse it too
            # Skip snapshots without usable model info (test artifacts / incomplete writes)
            display_name = _sanitize(as_dict(d.get("model")).get("display_name", "")).strip()
            if not display_name:
                # Cleanup: dead artifact older than 1 hour
                if (now - mt) > SECONDS_1H:
                    try:
                        f.unlink()
                        f.with_suffix(".jsonl").unlink(missing_ok=True)
                    except OSError:
                        pass
                continue
            sessions.append({
                "id": sid, "mtime": mt, "age": age,
                "stale": age > transcripts.STALE_THRESHOLD and sid not in transcripts.live_session_ids(),
                "model": display_name,
                "session_name": _sanitize(d.get("session_name", "")),
                "ai_title": transcripts._scan_ai_title(d.get("transcript_path")) or "",
                "cwd": _sanitize(d.get("cwd", "")),
            })
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            pass
    sessions.sort(key=lambda s: s["mtime"], reverse=True)
    return sessions


def load_state(sid):
    # FILE-IPC "Invalid SID Handling": reserved stems (rls/stats/pulse) are
    # internal files, never session snapshots — early-return like
    # list_sessions / load_history already do.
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
    # IPC schema gate (M-cross-2): statusline tags every snapshot with
    # _schema_version. A snapshot written by a NEWER build than this one —
    # possible briefly mid self-update before the monitor restarts — may have
    # an incompatible shape, so treat it as unreadable (degrade to None) rather
    # than risk misreading fields. A missing/older tag (pre-versioning snapshots
    # left on disk after an update) defaults to 0 and stays readable.
    if (isinstance(d, dict) and isinstance(d.get("_schema_version"), int)
            and d["_schema_version"] > SCHEMA_VERSION):
        return None
    return d


# Account-wide rate limits — 5H/7D are PER-ACCOUNT (shared across all sessions),
# but each session's statusline writes only what that session saw last. Reading
# rate_limits from the currently viewed session therefore shows stale/pre-reset
# values whenever a *different* session was more recently active;
# shared.account_rate_limits() picks the newest numbers. CAVEAT: snapshots
# carry no account identifier, so with multiple accounts running concurrently this
# may surface another account's limits; single-account (the common case) is exact.
_rl_fresh_cache = {"t": -1.0, "rl": None, "mt": None}  # main-thread only; mirrors cached_list_sessions
# Last scan that found a non-None rate_limits value.  Prevents the dashboard
# from blinking back to None when CC temporarily emits a snapshot without
# rate_limits (e.g. idle session, partial write).  Limits are account-wide so
# any session's last-known value is the right one to show.  (F-03 / RL-002)
_rl_last_good = {"rl": None, "mt": None}  # mt: wall-clock time of its numbers


def cached_freshest_rate_limits(fallback, ttl=0.5):
    """Return the account's newest rate_limits (shared.account_rate_limits).

    Non-blocking main-thread scan with a TTL (the render loop runs at ~20Hz; a
    per-frame DATA_DIR scan would be wasteful). Falls back to the caller's own
    rate_limits when no snapshot carries usable limits (empty dir / tests).
    TTL lowered to 0.5 s (F-21 / CACHE-03): stat-scan is cheap and 0.5 s
    reduces cross-session staleness without meaningful overhead."""
    fallback = fallback if isinstance(fallback, dict) else None
    now = time.monotonic()
    if now - _rl_fresh_cache["t"] < ttl:
        rl = _rl_fresh_cache["rl"]
        # Return cached value; fall through to last-good or fallback if None.
        return rl if rl is not None else (_rl_last_good["rl"] or fallback)
    best_rl, best_mt = account_rate_limits(DATA_DIR)
    # Persist any newly-found value so future scans that return None (e.g. a
    # snapshot written without rate_limits) can still serve a non-stale value.
    if best_rl is not None:
        _rl_last_good.update({"rl": best_rl, "mt": best_mt})
    if best_rl is not None:
        result, mt = best_rl, best_mt
    elif _rl_last_good["rl"]:
        result, mt = _rl_last_good["rl"], _rl_last_good.get("mt")
    else:
        result, mt = fallback, None  # the caller's own value — age unknown here
    _rl_fresh_cache.update({"t": now, "rl": result, "mt": mt})
    return result


def cached_rate_limits_mtime():
    """Wall-clock times (one per window) of the numbers behind the last
    cached_freshest_rate_limits() value, or None when unknown."""
    return _rl_fresh_cache.get("mt")


def _desktop_limits(limits, times, now=None):
    """(limits, their times) for a desktop app session: per window the newer of
    the statusline snapshots and the account limits in Claude Code's usage
    cache. A window the cache lacks stays while it is not much older."""
    acct = read_account_limits(now=now)
    if acct is None or not acct["rate_limits"] or acct["age_s"] > FABLE_MAX_AGE:
        return limits, times
    fetched, cached = acct["fetched_at"], acct["rate_limits"]
    merged, merged_times = {}, {}
    for key in {**as_dict(limits), **cached}:
        at = window_time(times, key) or 0
        if key in cached and (not as_dict(limits).get(key) or at < fetched):
            merged[key], merged_times[key] = cached[key], fetched
        elif key in cached or fetched - at <= STALE_DIM_SEC:
            merged[key], merged_times[key] = limits[key], at or None
    return merged, merged_times


def _refresh_desktop_limits():
    """Keep Claude Code's usage cache fresh while a desktop app session is on
    screen: no statusline runs there to do it."""
    acct = read_account_limits()
    return spawn_usage_refresh(DATA_DIR, acct["age_s"] if acct else None)


def _f_age(seconds):
    """Compact age: 45m, 13h, 3d."""
    seconds = max(0, int(seconds))
    if seconds < SECONDS_1H:
        return f"{seconds // 60}m"
    if seconds < 2 * SECONDS_1D:
        return f"{seconds // SECONDS_1H}h"
    return f"{seconds // SECONDS_1D}d"


# Thin wrapper — shared.load_history is the single source of truth (v1.10.5+).
# Passes monitor.DATA_DIR explicitly so tests that monkey-patch it still hit the fixture.
def load_history(sid, n=HISTORY_RATE_SAMPLES):
    return _shared_load_history(sid, n, data_dir=DATA_DIR)


def _snapshot_mtime(data):
    """Last-update time of the session behind `data`: the transcript mtime for
    desktop sessions, the statusline snapshot mtime otherwise. None if unknown."""
    if data.get("_source") == "desktop":
        mt = data.get("_mtime")
        return float(mt) if isinstance(mt, (int, float)) and not isinstance(mt, bool) else None
    sid = str(data.get("session_id") or "default")
    if not _SID_RE.match(sid):
        return None
    try:
        return (DATA_DIR / f"{sid}.json").stat().st_mtime
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Session indicator / RLS spinner
# ---------------------------------------------------------------------------
# Session indicator — a dot that breathes: it grows and brightens, then shrinks
# and dims. The cosine curve holds briefly at the smallest and largest size.
SESSION_DOT = "●"  # static marker of an inactive session
_BREATH_DOTS = ("·", "∙", "•", "●")  # small → large, all one cell wide
_BREATH_PERIOD = 2.0  # seconds per full small → large → small cycle
_BREATH_HI = (163, 190, 140)  # C_GRN
_BREATH_LO = (72, 86, 66)  # dark green, still readable on a dark terminal

# RLS spinner — pulse dot, 4 frames, 500ms
_SPIN_RLS = ["∙", "○", "●", "○"]
_spin_rls_idx = 0
_spin_rls_last = 0.0
_SPIN_RLS_INTERVAL = 0.5


def breath_dot(now=None):
    """Return (truecolor SGR, glyph) of the breathing session dot at monotonic time `now`."""
    t = time.monotonic() if now is None else now
    v = 0.5 - 0.5 * math.cos(2 * math.pi * (t % _BREATH_PERIOD) / _BREATH_PERIOD)
    r, g, b = (round(lo + (hi - lo) * v) for lo, hi in zip(_BREATH_LO, _BREATH_HI))
    glyph = _BREATH_DOTS[min(len(_BREATH_DOTS) - 1, int(v * len(_BREATH_DOTS)))]
    return f"{E}38;2;{r};{g};{b}m", glyph


def spin_rls():
    """Return 1-char pulse spinner frame for RLS status."""
    global _spin_rls_idx, _spin_rls_last
    now = time.monotonic()
    if now - _spin_rls_last >= _SPIN_RLS_INTERVAL:
        _spin_rls_idx += 1
        _spin_rls_last = now
    return _SPIN_RLS[_spin_rls_idx % len(_SPIN_RLS)]


def _fit_buf_height(buf, rows, ranks=None):
    """Fit the dashboard to the terminal height; the last 2 lines (footer
    separator + keys) always stay. When it is too tall, whole lines go: those
    with the lowest rank first, lower ones on the screen before upper ones.
    `ranks` maps a line index to its rank; blank lines have 0, others 50.
    Returns how many lines went that say something (rank above 1)."""
    try:
        rows = max(1, int(rows))
    except (TypeError, ValueError):
        rows = 24
    n_tail = min(2, rows - 1, len(buf))
    body = buf[:len(buf) - n_tail]
    tail = buf[len(buf) - n_tail:]
    rank = [(ranks or {}).get(i, 50 if line else 0) for i, line in enumerate(body)]
    room = rows - n_tail
    order = sorted(range(len(body)), key=lambda i: (rank[i], -i))
    gone = set(order[:max(0, len(body) - room)])
    body = [line for i, line in enumerate(body) if i not in gone]
    buf[:] = body + [""] * (room - len(body)) + tail
    return sum(1 for i in gone if rank[i] > 1)


_modal_scroll = 0  # vertical scroll offset for the active modal (clamped in _window_buf)
_MODAL_HEADER_LINES = 3  # sep + title bar + sep — every modal opens with these


def _hk(key):
    """Hotkey chip: dim brackets around a Frost key."""
    return f"{C_DIM}[{R}{C_LABEL}{key}{R}{C_DIM}]{R}"


def _close_hint(gap="   "):
    """Footer of a modal: `q` is the one key that quits instead of closing it."""
    return f"{C_MUT}press any key to close{gap}{R}{_hk('q')}{C_MUT} quit{R}"


def _heading(title, w):
    """Title bar between two separators: the head of a modal or a section."""
    return [sep(w), _bar(title, w), sep(w)]


def _bar(title, w):
    """Title bar over the whole width."""
    return f"{BG_BAR}{C_WHT}{B}{title}{R}{BG_BAR}{' ' * max(0, w - _vis_width(title))}{R}"


def _scroll_indicator(off, vis, total):
    """One-line scroll hint at the bottom of a windowed modal: a direction arrow
    (more above ↑ / below ↓), the visible range, and how to scroll. No
    proportional bar — the plain hint reads cleaner."""
    max_off = max(0, total - vis)
    up = "↑" if off > 0 else " "
    dn = "↓" if off < max_off else " "
    return (f"{C_MUT}{up}{dn} {off + 1}-{off + vis}/{total}"
            f"   ↑↓/jk · PgUp/Dn · Home/End{R}")


def _window_buf(buf, rows, header_n=_MODAL_HEADER_LINES, cols=None):
    """Fit a modal buffer to terminal height WITH vertical scrolling.

    Replaces clip-from-bottom on modals: keeps the first ``header_n`` lines
    (sep / title bar / sep) PINNED at the top so the title never scrolls away,
    scrolls only the body at the module-level ``_modal_scroll`` offset (clamped
    here so the key handler can blindly inc/dec it), and appends a proportional
    scroll-bar indicator. Buffers that already fit are returned unchanged.
    With ``cols``, a line wider than the terminal is wrapped first.
    Modifies ``buf`` in place and returns it.
    """
    global _modal_scroll
    if cols:
        buf[:] = [part for line in buf for part in _wrap_ansi(line, cols)]
    try:
        rows = int(rows)
    except (TypeError, ValueError):
        rows = 24
    rows = max(1, rows)
    if len(buf) <= rows:
        _modal_scroll = 0
        return buf
    if rows == 1:
        # rows=1: no room for header or indicator — emit exactly one body
        # line at the scroll offset (the general math below always reserves
        # an indicator line, which would emit 2 lines into a 1-row terminal).
        body = buf[header_n:] or buf
        off = min(max(0, _modal_scroll), len(body) - 1)
        _modal_scroll = off
        buf[:] = body[off:off + 1]
        return buf
    # Cap pinned-header lines at rows-2 (reserve >=1 body + 1 indicator line) so
    # the emitted head+window+indicator never exceeds the terminal height on a
    # very short terminal — without this, a 3-line pinned header on rows<=4
    # overflowed past the bottom.
    hn = max(0, min(header_n, len(buf) - 2, rows - 2))
    head = buf[:hn]
    body = buf[hn:]
    visible = max(1, rows - hn - 1)  # reserve one line for the indicator
    max_off = max(0, len(body) - visible)
    off = min(max(0, _modal_scroll), max_off)
    _modal_scroll = off  # persist the clamped value
    win = body[off:off + visible]
    indicator = _scroll_indicator(off, len(win), len(body))
    buf[:] = head + win + [indicator]
    return buf


def _apply_scroll(off, k, rows):
    """Map a navigation key to a new scroll offset. The upper bound is clamped
    in _window_buf at render time, so DOWN/PGDN/END may overshoot here."""
    try:
        page = max(1, int(rows) - 3)
    except (TypeError, ValueError):
        page = 10
    if k in ("<UP>", "k"):
        return max(0, off - 1)
    if k in ("<DOWN>", "j"):
        return off + 1
    if k == "<PGUP>":
        return max(0, off - page)
    if k == "<PGDN>":
        return off + page
    if k == "<HOME>":
        return 0
    if k == "<END>":
        return 10 ** 9  # clamped to the bottom by _window_buf
    return off


# ---------------------------------------------------------------------------
# Render — main dashboard
# ---------------------------------------------------------------------------
def render_frame(data, hist, cols, rows, show_legend=False, show_menu=False, show_cost=False, stale=False, show_agents=False, agents_active_only=False, rate_limits=None, fable=None, rate_limits_mtime=None):
    if show_menu:
        return render_menu(cols, rows)
    if show_cost:
        return render_cost_breakdown(data, hist, cols, rows)
    if show_legend:
        return render_legend(cols, rows)
    if show_agents:
        return render_agents(data, cols, rows, active_only=agents_active_only)

    SW = cols
    buf = []
    ranks = {}  # line index -> rank for _fit_buf_height

    def rank(value, lines=1):
        """Set the rank of the last `lines` lines."""
        ranks.update((len(buf) - 1 - i, value) for i in range(lines))

    # -- Extract data (sanitize to prevent terminal escape injection) --
    # Wrong optional object types behave like missing fields.
    m = as_dict(data.get("model"))
    model_str = badge_context_suffix(_sanitize(m.get("display_name", "?")))
    sname = _sanitize(data.get("session_name", ""))

    cw = as_dict(data.get("context_window"))
    ctx_pct = round(max(0.0, min(100.0, _num(cw.get("used_percentage")))), 1)  # F-25 / CORRECTNESS-005: clamp [0,100]
    usage = as_dict(cw.get("current_usage"))

    # rate_limits override: the event loop passes the account-wide freshest value
    # (see cached_freshest_rate_limits). None → fall back to this session's own
    # snapshot field, preserving behaviour for direct/test callers.
    rl = as_dict(rate_limits if rate_limits is not None else data.get("rate_limits"))
    cost_d = as_dict(data.get("cost"))
    usd = _num(cost_d.get("total_cost_usd"))
    dur = _num(cost_d.get("total_duration_ms"))
    api_dur = _num(cost_d.get("total_api_duration_ms"))
    added = int(_num(cost_d.get("total_lines_added")))
    removed = int(_num(cost_d.get("total_lines_removed")))
    cpm, xpm = calc_rates(hist)

    # -- Stale session: dim color palette, keep last known values --
    _C = C_DIM if stale else None  # override color when stale

    def c(normal):
        """Return dim color when stale, normal color otherwise."""
        return _C if _C else normal

    # ── Header ──
    sid_str = str(data.get("session_id") or "default")
    ai_title = transcripts._scan_ai_title(data.get("transcript_path")) or ""
    # Cap dashboard label so the header line doesn't force a wider terminal floor.
    # Picker (s) renders the full title.
    if ai_title and len(ai_title) > 24:
        ai_title = ai_title[:23] + "…"
    session_label = sname or ai_title or (sid_str[:16] if _SID_RE.match(sid_str) else "default")

    buf.append(sep(SW))
    title = f"CC AIO MON {VERSION}"
    buf.append(_bar(title, SW))
    effort, perm = _session_settings(data)
    rank(90)
    buf.append(_settings_line(model_str, effort, perm, SW, c, _settings_flags(data)))
    rank(80)

    # ── Session status line (always visible) ────────────────
    # Desktop app sessions are read from the transcript: tag them so every
    # number below is understood as an estimate.
    is_desktop = data.get("_source") == "desktop"
    upd_mt = _snapshot_mtime(data)
    if stale:
        _stale_age = ""
        if upd_mt is not None:
            _idle = int(time.time() - upd_mt)
            _stale_age = f" ({_idle // 60}m)" if _idle >= 60 else f" ({_idle}s)"
        prefix = f"{C_YEL}{B}{SESSION_DOT} Session Inactive{R}{_stale_age}  "
        label_color = c(C_TXT)
    else:
        dot_color, dot = breath_dot()
        prefix = f"{dot_color}{B}{dot}{R} "
        label_color = C_TXT
    # In a narrow terminal the tag shortens and the name is cut with '…', so
    # the line never loses its end to the terminal edge.
    room = SW - _vis_width(prefix)
    tag = ""
    if is_desktop:
        tag = "  desktop app, estimated"
        if _vis_width(session_label) + len(tag) > room:
            tag = "  est."
    label = _ellipsize(session_label, room - len(tag))
    src_tag = f"{C_MUT}{tag}{R}" if tag else ""
    buf.append(f"{prefix}{label_color}{label}{R}{src_tag}")
    rank(95)

    buf.append(sep(SW))

    # ── Smart warnings (suppressed when stale, blink 500ms) ──
    _warns = [] if stale else collect_warnings(
        data,
        cpm if _rate_is_current(hist, "cost", "total_cost_usd") else None,
        xpm if _rate_is_current(hist, "context_window", "used_percentage") else None)
    if _warns:
        wc = f"{C_YEL}{B}" if _rls_blink() else C_MUT
        warn_parts = [f"{wc}{w}{R}" for w in _warns]
        buf.append(f"{'   '.join(warn_parts)}")
        rank(85)
        buf.append(sep(SW))

    inp = _num(usage.get("input_tokens", 0))
    out = _num(usage.get("output_tokens", 0))
    cr = _num(usage.get("cache_read_input_tokens", 0))
    cwt = _num(usage.get("cache_creation_input_tokens", 0))

    # ── APR — API Ratio ──
    if is_desktop and not (api_dur > 0 and dur > 0):
        # Older transcripts record no request times, so the ratio is unknown.
        buf.append(f"{c(C_LABEL)}{B}APR{R} {mkbar(0, C_DIM)}")
        buf.append(f"    {c(C_MUT)}DUR:{R} {c(C_WHT)}{f_dur(dur) if dur > 0 else '--'}{R} {c(C_MUT)}API: n/a{R}")
    elif dur > 0:
        apr_pct = min(100.0, round(api_dur / dur * 100, 1))
        buf.append(f"{c(C_LABEL)}{B}APR{R} {mkbar(apr_pct, c(C_INFO))}")
        buf.append(f"    {c(C_MUT)}DUR:{R} {c(C_WHT)}{f_dur(dur)}{R} {c(C_MUT)}API:{R} {c(C_WHT)}{f_dur(api_dur)}{R}"
                   + (f" {c(C_MUT)}est.{R}" if is_desktop else ""))
    else:
        buf.append(f"{c(C_LABEL)}{B}APR{R} {mkbar(0, C_DIM)}")
    rank(3)
    ranks[len(buf) - 2] = 20 if dur > 0 or is_desktop else 1
    buf.append(sep(SW))

    # ── CHR — Cache Hit Rate ──
    inp = _num(usage.get("input_tokens", 0))
    if any([cr, cwt]):
        # Last request's cache reads over all its input tokens — Claude Code's
        # own hit-ratio definition (prompt_cache.hit_ratio, session-wide there).
        total_in = inp + cr + cwt
        chr_pct = round(cr / total_in * 100, 1) if total_in > 0 else 0
        # More hits is better: judge the miss rate against the shared thresholds.
        buf.append(f"{c(C_LABEL)}{B}CHR{R} {mkbar(chr_pct, c(level_color(100 - chr_pct)))}")
        buf.append(f"    {c(C_MUT)}CRD:{R} {c(C_WHT)}{f_tok(cr)}{R} {c(C_MUT)}CWR:{R} {c(C_WHT)}{f_tok(cwt)}{R}"
                   f"{_cache_miss_tag(data.get('prompt_cache'), c)}")
        rank(5)
    else:
        buf.append(f"{c(C_LABEL)}{B}CHR{R} {mkbar(0, C_DIM)}")
    buf.append(sep(SW))

    # ── CTX ──
    ctx_used = context_tokens(cw)
    buf.append(f"{c(C_LABEL)}{B}CTX{R} {mkbar(ctx_pct, c(level_color(ctx_pct)))}")
    warn = f" {c(C_RED)}{B}!CTX>{int(CRIT_PCT)}%{R}" if ctx_pct >= CRIT_PCT else ""
    if any([inp, out]):
        buf.append(
            f"    {c(C_WHT)}{f_tok(ctx_used)}{R}{warn} "
            f"{c(C_MUT)}INP:{R} {c(C_WHT)}{f_tok(inp)}{R} "
            f"{c(C_MUT)}OUT:{R} {c(C_WHT)}{f_tok(out)}{R}"
        )
    else:
        buf.append(f"    {c(C_WHT)}{f_tok(ctx_used)}{R}{warn}")
    rank(60, 2)
    buf.append(sep(SW))

    # ── 5HL / FBL / 7DL / SPL ──
    # `fable` is shared.read_fable_weekly() output (None when the account has
    # no Fable pool); fable_display_state() hides a too-old or expired cache.
    fable_state = fable_display_state(fable)
    # Limits come from the newest numbers of any CLI session; past
    # STALE_DIM_SEC a window renders dim with its age (as in the statusline),
    # so an old number never passes for a live one.
    def old_tag(key):
        at = window_time(rate_limits_mtime, key)
        age = time.time() - at if at else 0
        return f"  {C_MUT}(~{_f_age(age)} old){R}" if age > STALE_DIM_SEC else ""

    def _render_rate_limit(data_obj, label, tag="", dim=False):
        """SIZE-002: shared renderer for every rate-limit block in
        _RL_ROWS. Rows differ only in the data source and label;
        rendering logic (pct, expired tag, color, countdown) is
        identical. Closure over `buf`, `c`, `mkbar`
        keeps the helper colocated with its only caller."""
        if not data_obj:
            return False
        pct = round(_num(data_obj.get("used_percentage")), 1)
        resets = _num(data_obj.get("resets_at"), 0)
        expired = resets > 0 and resets < time.time()
        if expired:
            pct = 0.0
        lc = C_DIM if dim else c(level_color(pct))
        # The tag rides on the short RST line: after the full-width bar it
        # was cut off on a narrow terminal ("(~14h ol").
        expired_tag = f"  {C_MUT}(expired){R}" if expired else tag
        buf.append(f"{c(C_LABEL)}{B}{label}{R} {mkbar(pct, lc)}")
        rank(70)
        rc = c(C_WHT) if resets > 0 else C_DIM
        buf.append(f"    {c(C_MUT)}RST:{R} {rc}{f_cd(resets if resets > 0 else None)}{R}"
                   f"{_spend_tag(data_obj, c)}{expired_tag}")
        rank(30)
        return True

    src = dict(rl)
    fable_tag = ""
    if fable_state == "hidden":
        src.pop("fable", None)
    else:
        src["fable"] = fable
        if fable_state == "stale":
            fable_tag = f"  {C_MUT}(stale {int(_num(fable.get('age_s'))) // 60}m){R}"
    shown = [
        _render_rate_limit(as_dict(src.get(key)), label,
                           fable_tag if key == "fable" else old_tag(key),
                           dim=key != "fable" and bool(old_tag(key)))
        for key, label, _legend in _RL_ROWS
    ]
    if not any(shown):
        # Desktop: neither a CLI session (cached_freshest_rate_limits) nor
        # Claude Code's usage cache (_desktop_limits) has them.
        buf.append(f"{C_MUT}Rate limits: {'n/a (desktop app)' if is_desktop else 'no data'}{R}")

    buf.append(sep(SW))

    # ── Stats (BRN/CTR/CST/TDY/WEK/NOW/UPD/LNS) ─────────────
    # None = not enough readings yet; 0 is a rate.
    brn_val = "collecting..." if cpm is None else f"{cpm:.4f} $/min"
    ctr_val = "--" if xpm is None else f"{max(0.0, xpm):.2f} %/min"
    now = datetime.now().strftime("%H:%M:%S")
    if upd_mt is not None:
        age = int(time.time() - upd_mt)
        age_s = f"{age}s" if age < 120 else f"{age // 60}m"
    else:
        age_s = "?"
    # ── BRN — burn rate bar (scales to BRN_MAX $/min) ──────
    brn_pct = min(100, cpm / BRN_MAX * 100) if cpm and cpm > 0 else 0
    brn_c = c(brn_color(cpm) if cpm and cpm > 0.0001 else C_MUT)
    buf.append(f"{c(C_LABEL)}{B}BRN{R} {mkbar(brn_pct, brn_c)}")
    buf.append(f"    {c(C_MUT)}RTE:{R} {brn_c}{brn_val}{R}")
    rank(55, 2)
    # ── CTR — context rate bar (scales to CTR_MAX %/min) ───
    ctr_pct = min(100, xpm / CTR_MAX * 100) if xpm and xpm > 0 else 0
    ctr_c = c(level_color(ctr_pct) if xpm and xpm > 0.001 else C_MUT)
    buf.append(f"{c(C_LABEL)}{B}CTR{R} {mkbar(ctr_pct, ctr_c)}")
    buf.append(f"    {c(C_MUT)}RTE:{R} {ctr_c}{ctr_val}{R}")
    rank(4)
    ranks[len(buf) - 2] = 22
    # ── CST — session cost bar (scales to CST_MAX $) ───────
    cst_pct = min(100, usd / CST_MAX * 100) if usd > 0 else 0
    buf.append(f"{c(C_LABEL)}{B}CST{R} {mkbar(cst_pct, c(C_MONEY))}")
    reported_cost = f_cost_value(as_dict(data.get("cost")).get("total_cost_usd"))
    est_tag = f" {c(C_MUT)}est.{R}" if is_desktop else ""
    sess_cost = as_dict(data.get("_session_cost"))
    if sess_cost.get("agents_missing"):
        est_tag = f" {c(C_YEL)}est., {_agent_runs(sess_cost['agents_missing'])} missing{R}"
    if sess_cost.get("unpriced"):
        est_tag = f" {c(C_YEL)}est., model price unknown{R}"
    rank(35)
    buf.append(f"    {c(C_MUT)}CST:{R} {c(C_MONEY)}{reported_cost}{R}{est_tag}")
    rank(100)
    # ── Cross-session cost (TDY / WEK) ─────────────────────
    tdy, wek = cached_cross_session_costs()
    tdy_s, wek_s = ("n/a" if v is None else f_cost(v) if v > 0 else "--" for v in (tdy, wek))
    buf.append(f"    {c(C_MUT)}TDY:{R} {c(C_MONEY)}{tdy_s}{R} {c(C_MUT)}WEK:{R} {c(C_MONEY)}{wek_s}{R}"
               + (f" {c(C_MUT)}est.{R}" if wek and _cost_cache["est"] else ""))
    rank(65)
    buf.append(sep(SW))
    buf.append(f"{c(C_MUT)}NOW:{R} {c(C_WHT)}{now}{R} {c(C_MUT)}UPD:{R} {c(C_WHT)}{age_s}{R}")
    rank(25)
    if added or removed:
        buf.append(f"{c(C_MUT)}LNS:{R} {c(C_GRN)}+{added:,}{R} {c(C_RED)}-{removed:,}{R}")
        rank(2)

    # ── RLS (release check) ──
    # NOTE: _rls_maybe_check() is invoked from the main event loop, NOT here.
    # Keeping the trigger out of the render path (A-P2-1) avoids spawning a
    # background git fetch on every frame and lets test render assertions
    # stay deterministic without setting CC_AIO_MON_NO_UPDATE_CHECK env-flag
    # in each setUp.
    rls = _rls_snapshot()  # atomic read: status + remote_ver coherent
    rls_s = rls["status"]
    if rls_s == "update" and rls["remote_ver"]:
        rv = rls["remote_ver"]
        if _rls_blink():
            buf.append(f"{c(C_LABEL)}{B}RLS{R} {c(C_YEL)}{B}{spin_rls()} v{rv} available{R}")
        else:
            buf.append(f"{c(C_LABEL)}{B}RLS{R} {C_MUT}{spin_rls()} v{rv} available{R}")
        rank(40)
    elif rls_s == "ok":
        buf.append(f"{c(C_LABEL)}{B}RLS{R} {c(C_GRN)}{spin_rls()} Up to date{R}")
        rank(2)
    elif rls_s is None and _rls_check_off():
        buf.append(f"{c(C_LABEL)}{B}RLS{R} {C_MUT}check off{R}")
        rank(2)
    elif rls_s is None:
        buf.append(f"{c(C_LABEL)}{B}RLS{R} {C_MUT}{spin_rls()} Checking...{R}")
        rank(2)
    # error/no_git/timeout — silent, render nothing

    # ── Footer ──
    buf.append(sep(SW))
    buf.append(f"{C_DIM}[{R}{C_LABEL}m{R}{C_DIM}]{C_MUT} menu   [{R}{C_WHT}l{R}{C_DIM}]{C_MUT} legend   [{R}{C_WHT}q{R}{C_DIM}]{C_MUT} quit{R}")

    ranks.update((i, 1) for i, line in enumerate(buf) if line == sep(SW))
    hidden = _fit_buf_height(buf, rows, ranks)
    if hidden:
        full = f"   {hidden} rows hidden, enlarge the window"
        buf[-1] += f"{C_YEL}{full if 33 + len(full) <= SW else f'  +{hidden}'}{R}"
    return buf


def _spend_tag(limit, c):
    """`  12.40 $ of 50.00 $ daily` of a spend limit; '' for the other limits."""
    used, cap = (nonnegative_number(limit.get(k)) for k in ("used_usd", "limit_usd"))
    if used is None and cap is None:
        return ""
    period = limit.get("period")
    period = f" {_sanitize(period)[:8]}" if isinstance(period, str) else ""
    return f"  {c(C_MONEY)}{f_cost_value(used)}{R} {c(C_MUT)}of{R} {c(C_MONEY)}{f_cost_value(cap)}{R}{c(C_MUT)}{period}{R}"


# ---------------------------------------------------------------------------
# Legend overlay
# ---------------------------------------------------------------------------
def render_legend(cols, rows):
    SW = cols
    buf = []

    def section(title):
        buf.extend(_heading(title, SW))

    def key(k, desc, gap="   "):
        buf.append(f"{_hk(k)}{gap}{C_TXT}{desc}{R}")

    def code(*pairs):
        buf.append(" ".join(f"{C_LABEL}{c_}{R} {C_TXT}{d}{R}" for c_, d in pairs))

    def sub(text):
        buf.append(f"{C_MUT} {text}{R}")

    section("LEGEND")
    # ── Hotkeys (most-used — kept at the top) ──
    buf.append(_bar("HOTKEYS", SW))
    buf.append(sep(SW))
    key("q", "Quit")
    key("m", "Menu")
    key("r", "Refresh")
    key("s", "Session Picker")
    key("t", "Token Stats")
    key("a", "Agents (fan-out)")
    key("c", "Cost Breakdown")
    key("p", "Anthropic Pulse")
    buf.append(f"{_hk('u')}   {C_TXT}Update Manager{R} {C_MUT}a=apply{R}")
    key("l", "Legend")
    key("1-3", "Token Stats Period", gap=" ")
    buf.append(f"{_hk('f')}   {C_TXT}Agents filter: {R}{C_GRN}●{R}{C_TXT} working {R}{C_DIM}○{R}{C_TXT} finished{R}")
    buf.extend(_pack_items(
        [f"{_hk('↑↓ jk')} {C_TXT}Scroll modal / move picker{R}",
         f"{C_MUT}PgUp/Dn Home/End{R}"],
        SW, gap=" ", indent=" " * 8))
    key("enter", "Open Session (picker)", gap=" ")
    # ── Colors: one meaning per color, shared by every screen ──
    section("COLORS")
    buf.extend(_pack_items(
        [f"{C_GRN}●{R} {C_TXT}ok{R}", f"{C_YEL}●{R} {C_TXT}warning{R}",
         f"{C_ORN}●{R} {C_TXT}elevated{R}", f"{C_RED}●{R} {C_TXT}critical{R}",
         f"{C_MONEY}●{R} {C_TXT}money{R}", f"{C_INFO}●{R} {C_TXT}no threshold{R}"],
        SW, gap="   "))
    sub(f"CTX 5HL FBL 7DL SPL CTR: yellow from {WARN_PCT:g} %, red from {CRIT_PCT:g} %")
    sub(f"CHR: yellow at {100 - WARN_PCT:g} % or less, red at {100 - CRIT_PCT:g} % or less")
    sub(f"BRN: yellow above {WARN_BRN:g} $/min")
    # ── Dashboard metrics ──
    section("DASHBOARD")
    buf.append(f"{C_MUT} model │ effort │ fast │ thinking off │ permission mode  under the title; {R}"
               f"{C_ORN}bypass{R}{C_MUT} = permission prompts skipped{R}")
    sub("Warnings blink under the session line:")
    buf.append(f"{C_YEL}CTF <Nm{R} {C_TXT}Context full in N min at the current CTR{R} "
               f"{C_MUT}(below 30 min){R}")
    buf.append(f"{C_YEL}BRN{R} {C_TXT}Burn rate above {WARN_BRN:g} $/min{R}")
    code(("APR", "API Ratio"))
    sub("DUR  Duration - API  API Time")
    code(("CHR", "Cache Hit Rate"))
    sub("CRD  Cache Read - CWR  Cache Write - MISS  Cache misses + last cause (CLI)")
    code(("CTX", "Context Window"))
    sub("INP  Input Tokens - OUT  Output Tokens")
    for _key, label, legend in _RL_ROWS:
        code((label, legend))
    sub("RST  Reset Countdown - dim with (~age old): no newer numbers for 30 min")
    buf.append(f"{C_LABEL}BRN{R} {C_TXT}Burn Rate{R} {C_MUT}0-{BRN_MAX} $/min{R}")
    buf.append(f"{C_LABEL}CTR{R} {C_TXT}Context Rate{R} {C_MUT}0-{CTR_MAX} %/min{R}")
    sub("RTE  Rate Value")
    buf.append(f"{C_LABEL}CST{R} {C_TXT}Session Cost{R} {C_MUT}0-{CST_MAX:.0f} ${R}")
    sub("TDY  Today Cost - WEK  7-Day Cost (all sessions, desktop app estimated)")
    sub("NOW  Current Time - UPD  Last Update")
    buf.append(f"{C_MUT} LNS  Lines Changed{R} {C_GRN}+{R}{C_TXT}added{R} {C_RED}-{R}{C_TXT}removed{R}")
    code(("RLS", "Release Status"))
    # ── Desktop app sessions ──
    section("DESKTOP APP")
    buf.append(f"{C_TXT}Read from the session transcript; marked {R}{C_MUT}desktop app, estimated{R}"
               f"{C_TXT} (narrow: {R}{C_MUT}est.{R}{C_TXT}){R}")
    code(("CST", "Estimated from token prices"), ("CTX", "From the last request"))
    sub("APR and LNS: n/a, not in the transcript")
    sub("5HL / 7DL: the newer of a CLI session and Claude Code's usage cache")
    sub("desk  Desktop app; other tags name the Claude Code entrypoint")
    # ── Token Stats ──
    section("TOKEN STATS")
    code(("SES", "Sessions"), ("DAY", "Active Days"))
    code(("STK", "Streak"), ("LSS", "Longest Session"))
    code(("PEAK", "Most Active Day (peak tokens)"))
    sub("INP  Input - OUT  Output - CLS  Calls")
    # ── Cost Breakdown ──
    section("COST BREAKDOWN")
    sub("LAST REQUEST — current message tokens")
    code(("INP", "Input Cost"), ("OUT", "Output Cost"))
    code(("CRD", "Cache Read Cost"), ("CWR", "Cache Write Cost"))
    code(("SAV", "Cache Savings"))
    sub("SESSION BREAKDOWN — whole session incl. subagents, from transcripts")
    sub("SUM  Sum of estimates (delta warn if >15% off CST)")
    sub("CIN  Total Input - COUT  Total Output - CPM  Cost/Min")
    sub("WSR  Web Searches - WFR  Web Fetches (search fees are not in SUM)")
    sub("TIE  Cache 1h-TTL - T5M  Cache 5m-TTL")
    code(("ERL", "Early 1/3"), ("MID", "Mid 1/3"), ("LAT", "Late 1/3"))
    # ── Update ──
    section("UPDATE")
    code(("CUR", "Local Version"), ("REM", "Remote Version and commit"))
    buf.append(sep(SW))
    buf.append(_close_hint())

    buf[:] = [part for ln in buf for part in _wrap_ansi(ln, SW)]
    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Session settings line — model │ effort │ flags │ permission mode
# ---------------------------------------------------------------------------
# Permission modes as Claude Code records them → header label.
_PERMISSION_LABELS = {
    "default": "default",
    "acceptEdits": "accept edits",
    "plan": "plan",
    "auto": "auto",
    "dontAsk": "don't ask",
    "bypassPermissions": "bypass",
}


def _session_settings(data):
    """(effort, permission mode) for the header, '' when unknown. Snapshot
    fields win (statusline `effort.level`, desktop `permission_mode`); the
    transcript's latest records fill the gaps — the statusline JSON carries
    no permission mode."""
    effort = effort_level(data)
    perm = data.get("permission_mode")
    perm = perm if isinstance(perm, str) and perm else ""
    if not (effort and perm):
        meta = transcripts._scan_transcript_meta(data.get("transcript_path")) or {}
        effort = effort or meta.get("effort", "")
        perm = perm or meta.get("permission_mode", "")
    return _sanitize(effort)[:12], _sanitize(perm)


def _settings_flags(data):
    """Session switches worth a word in the settings line: fast mode on,
    extended thinking off (on is the default)."""
    flags = []
    if data.get("fast_mode") is True:
        flags.append("fast")
    if as_dict(data.get("thinking")).get("enabled") is False:
        flags.append("thinking off")
    return flags


def _settings_line(model, effort, perm, width, c, flags=()):
    """`model │ effort │ flags │ permission mode` under the title, separated
    like the statusline. On a narrow terminal flags drop first, then the
    permission mode, then the effort; bypass mode is orange (elevated)."""
    parts = [(model, C_WHT, 0)]  # (text, color, drop rank — higher drops first)
    if effort:
        parts.append((effort, C_WHT, 1))
    parts.extend((f, C_WHT, 3) for f in flags)
    if perm:
        label = _PERMISSION_LABELS.get(perm, perm[:16])
        parts.append((label, C_ORN if perm == "bypassPermissions" else C_WHT, 2))
    while len(parts) > 1 and sum(_vis_width(v) for v, _, _ in parts) + 3 * (len(parts) - 1) > width:
        parts.remove(max(reversed(parts), key=lambda p: p[2]))  # rightmost of the highest rank
    if len(parts) == 1:
        parts[0] = (_ellipsize(model, max(1, width)), C_WHT, 0)
    return f" {c(C_DIM)}│{R} ".join(f"{c(col)}{v}{R}" for v, col, _ in parts)


def _cache_miss_tag(prompt_cache, c):
    """`  MISS: 2 ttl_expired_5m` from the statusline's prompt_cache stats
    (Claude Code v2.1.251+); '' when there were no misses or no data."""
    pc = as_dict(prompt_cache)
    misses = pc.get("misses")
    if not isinstance(misses, (int, float)) or isinstance(misses, bool) or misses <= 0:
        return ""
    causes = as_dict(pc.get("last_miss_cause")).get("causes")
    cause = causes[0] if isinstance(causes, list) and causes and isinstance(causes[0], str) else ""
    cause_s = f" {c(C_MUT)}{_sanitize(cause)[:24]}{R}" if cause else ""
    return f" {c(C_MUT)}MISS:{R} {c(C_WHT)}{int(misses)}{R}{cause_s}"


# ---------------------------------------------------------------------------
# Cost breakdown modal
# ---------------------------------------------------------------------------
def _cost_thirds(hist):
    """Split session into 3 equal time slices. Returns list of (label, cost, rate_per_min) or []."""
    costs = []
    for entry in hist:
        t = _num(entry.get("t", 0))
        c = _num(as_dict(entry.get("cost")).get("total_cost_usd", 0))
        if t > 0:
            costs.append((t, c))
    if len(costs) < 2:
        return []
    costs.sort(key=lambda x: x[0])
    t_start, t_end = costs[0][0], costs[-1][0]
    span = t_end - t_start
    if span < 30:  # need at least 30s of data
        return []
    times = [x[0] for x in costs]
    vals = [x[1] for x in costs]
    third = span / 3
    boundaries = [t_start, t_start + third, t_start + 2 * third, t_end]
    labels = ["early", "mid", "late"]
    result = []
    for i in range(3):
        idx_s = max(0, bisect.bisect_right(times, boundaries[i]) - 1)
        idx_e = max(0, bisect.bisect_right(times, boundaries[i + 1]) - 1)
        delta = max(0.0, vals[idx_e] - vals[idx_s])
        rate = delta / (third / 60) if third > 0 else 0.0  # $/min
        result.append((labels[i], delta, rate))
    return result


_cost_points_cache = {"key": None, "points": []}


def _cost_points(data, hist):
    """All cost readings of the session, not just the rate window `hist`: the
    desktop parser keeps them in the snapshot, a CLI session has them in its
    history file, read again only after it changes."""
    if data.get("_source") == "desktop":
        return data.get("_cost_points") or hist
    sid = str(data.get("session_id") or "default")
    if not _SID_RE.match(sid):
        return hist
    try:
        st = (DATA_DIR / f"{sid}.jsonl").stat()
    except OSError:
        return hist
    key = (sid, st.st_mtime_ns, st.st_size)
    if _cost_points_cache["key"] != key:
        points = [{"t": e.get("t"), "cost": e.get("cost")} for e in load_history(sid, HISTORY_AGGREGATE_MAX)]
        _cost_points_cache.update(key=key, points=points)
    return _cost_points_cache["points"] or hist


def _agent_runs(n):
    return f"{n} agent run{'' if n == 1 else 's'}"


def render_cost_breakdown(data, hist, cols, rows):
    """Render session cost breakdown modal."""
    SW = cols
    buf = []
    buf.extend(_heading("COST BREAKDOWN", SW))

    cost_d = as_dict(data.get("cost"))
    reported_usd = nonnegative_number(cost_d.get("total_cost_usd"))
    usd = reported_usd if reported_usd is not None else 0
    dur = _num(cost_d.get("total_duration_ms"))
    cw = as_dict(data.get("context_window"))
    usage = as_dict(cw.get("current_usage"))
    model_id = as_dict(data.get("model")).get("id", "")
    # Rates for the last request: `fast_mode` is the session setting from the
    # statusline (a desktop snapshot derives it from the last request's
    # usage.speed); the prompt size selects a model's long-prompt tier.
    fast = data.get("fast_mode")
    prompt = sum(nonnegative_number(usage.get(k)) or 0
                 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    pricing = transcripts._get_pricing(model_id, "fast" if fast is True else None, prompt_tokens=prompt)

    # A missing cache count cannot establish a savings estimate.
    cr = nonnegative_number(usage.get("cache_read_input_tokens")) or 0
    total_in = _num(cw.get("total_input_tokens", 0))
    total_out = _num(cw.get("total_output_tokens", 0))

    model_name = _sanitize(as_dict(data.get("model")).get("display_name", "?"))
    # Strip verbose context suffix: "Opus 4.6 (1M context)" → "Opus 4.6 1M"
    model_short = compact_context_suffix(model_name)
    buf.append(f"{C_LABEL}{B}CST{R} {C_MONEY}{B}{f_cost_value(reported_usd)}{R} {C_MUT}{f_dur(dur)} - {model_short}{R}")
    if reported_usd is None:
        buf.append(f"{C_MUT}Claude Code has not supplied a valid session cost.{R}")

    # Cost estimates per token type. The statusline names the cache TTL of the
    # last request (prompt_cache.ttl), a desktop snapshot its 1-hour tokens.
    written = nonnegative_number(usage.get("cache_creation_input_tokens")) or 0
    written_1h = _num(as_dict(usage.get("cache_creation")).get("ephemeral_1h_input_tokens"))
    if as_dict(data.get("prompt_cache")).get("ttl") == "1h":
        written_1h = written
    est = transcripts._usage_cost(
        model_id, "fast" if fast is True else None,
        nonnegative_number(usage.get("input_tokens")) or 0,
        nonnegative_number(usage.get("output_tokens")) or 0,
        cr, written, written_1h, usage.get("inference_geo") == "us")
    cr_cost = cr * pricing["cache_read"] / 1_000_000

    # What would cache reads cost at full input price?
    cr_full_price = cr * pricing["input"] / 1_000_000
    cache_savings = cr_full_price - cr_cost

    buf.append(sep(SW))
    _entry = transcripts._MODELS.get(transcripts._model_base(model_id))
    _has_fast = bool(_entry and _entry.get("pricing_fast"))
    if _has_fast and fast is True:
        tc_title = "LAST REQUEST (est., fast rates)"
    elif _has_fast and fast is not False:
        tc_title = "LAST REQUEST (est., std rates)"  # fast mode unknown
    else:
        tc_title = "LAST REQUEST (est.)"
    if model_id and _entry is None:
        tc_title = "LAST REQUEST (est., model price unknown)"
    buf.append(_bar(tc_title, SW))
    buf.append(sep(SW))
    for label, key, part in (
        ("INP", "input_tokens", "input"),
        ("OUT", "output_tokens", "output"),
        ("CRD", "cache_read_input_tokens", "cache_read"),
        ("CWR", "cache_creation_input_tokens", "cache_write"),
    ):
        count = nonnegative_number(usage.get(key))
        tokens = "n/a" if count is None else (f_tok(count) if count else "0")
        amount = est[part] if count is not None else None
        buf.append(f"{C_LABEL}{label}{R} {C_WHT}{tokens}{R} {C_MONEY}~{f_cost_value(amount)}{R}")
    if not usage:
        buf.append(f"{C_MUT}Last-request usage is unavailable from Claude Code.{R}")

    if cache_savings > 0.001:
        sav_pct = round(cache_savings / (cache_savings + cr_cost) * 100) if (cache_savings + cr_cost) > 0 else 0
        buf.append(f"{C_LABEL}SAV{R} {C_GRN}~{f_cost(cache_savings)}{R} {C_MUT}({sav_pct}% vs uncached){R}")

    # Session-wide breakdown (aggregates transcript)
    sess = transcripts._aggregate_session_cost(data)
    if sess:
        sb_title = "SESSION BREAKDOWN (est.)"
        buf.extend(_heading(sb_title, SW))
        for label, key in (("INP", "input"), ("OUT", "output"),
                           ("CRD", "cache_read"), ("CWR", "cache_write")):
            tokens = f_tok(sess[key]) if sess[key] else "0"
            amount = f_cost_value(sess["cost_" + key])
            buf.append(f"{C_LABEL}{label}{R} {C_WHT}{tokens}{R} {C_MONEY}~{amount}{R}")
        delta = sess["cost_total"] - usd if usd > 0 else 0
        if usd > 0:
            pct_diff = abs(delta) / usd * 100 if usd > 0 else 0
            sum_cost = f_cost_value(sess['cost_total'])
            cst_cost = f_cost(usd)
            if pct_diff > 15:
                buf.append(
                    f"{C_MUT}SUM ~{sum_cost} vs CST {cst_cost} — "
                    f"{C_YEL}delta {pct_diff:.0f}%{R}"
                )
            else:
                buf.append(f"{C_MUT}SUM ~{sum_cost} (~= CST {cst_cost}){R}")
        else:
            buf.append(f"{C_MUT}SUM ~{f_cost_value(sess['cost_total'])} (transcript estimate){R}")
        if sess.get("cost_subagents"):
            buf.append(f"{C_MUT}incl. subagents ~{f_cost_value(sess['cost_subagents'])}{R}")
        if sess.get("cost_unlisted"):
            buf.append(f"{C_MUT}incl. ~{f_cost_value(sess['cost_unlisted'])} not in transcripts{R}")
        if sess.get("agents_missing"):
            buf.append(f"{C_YEL}Not counted: {_agent_runs(sess['agents_missing'])}{R}")
        if sess.get("subagents_skipped"):
            buf.append(f"{C_YEL}Not counted: {sess['subagents_skipped']} subagent transcript(s){R}")
        if sess.get("unpriced"):
            buf.append(f"{C_YEL}No price for {', '.join(sess['unpriced'])}: Sonnet-tier rates used{R}")
    elif transcripts.session_cost_loading(data):
        buf.append(f"{C_MUT}Session estimate: reading the transcripts...{R}")
    else:
        buf.append(f"{C_MUT}Session estimate unavailable: no usable transcript data.{R}")
        buf.append(f"{C_MUT}Check transcript access and the {TRANSCRIPT_MAX_BYTES // (1024 * 1024)} MiB file limit.{R}")

    st_title = "CONTEXT WINDOW"
    buf.extend(_heading(st_title, SW))
    # total_input_tokens/total_output_tokens are the CURRENT context window
    # (Claude Code v2.1.132+), not cumulative session totals — label accordingly.
    buf.append(f"{C_MUT}CIN:{R} {C_WHT}{f_tok(total_in)}{R} {C_MUT}COUT:{R} {C_WHT}{f_tok(total_out)}{R}")
    if dur > 0 and reported_usd is not None:
        cpm_val = usd / (dur / 60000)
        buf.append(f"{C_MUT}CPM:{R} {brn_color(cpm_val)}{cpm_val:.4f} $/min{R}")

    # Web tool calls + cache TTL split (only if non-zero)
    if sess:
        wsr_v = int(sess.get("web_search_requests", 0))
        wfr_v = int(sess.get("web_fetch_requests", 0))
        c1h_v = int(sess.get("cache_1h", 0))
        c5m_v = int(sess.get("cache_5m", 0))
        if wsr_v or wfr_v:
            buf.append(
                f"{C_MUT}WSR:{R} {C_WHT}{wsr_v}{R}    "
                f"{C_MUT}WFR:{R} {C_WHT}{wfr_v}{R}"
            )
        if c1h_v or c5m_v:
            buf.append(
                f"{C_MUT}TIE:{R} {C_WHT}{f_tok(c1h_v)}{R}  "
                f"{C_MUT}T5M:{R} {C_WHT}{f_tok(c5m_v)}{R}"
            )

    # Burn rate over time — 3 equal time slices, bar scaled to BRN_MAX
    points = _cost_points(data, hist)
    thirds = _cost_thirds(points)
    if thirds:
        br_title = f"BURN RATE OVER TIME (0-{BRN_MAX} $/min)"
        br_pad = max(0, SW - len(br_title))
        buf.extend(_heading(br_title, SW))
        # The history file is trimmed, so say which part of the session it covers.
        times = [t for t in (_num(p.get("t")) for p in points) if t > 0]
        since, until = (datetime.fromtimestamp(f(times)).strftime("%d.%m. %H:%M") for f in (min, max))
        buf.append(f"{C_MUT}{since} - {until}{R}")
        _COT_LABELS = {"early": "ERL", "mid": "MID", "late": "LAT"}
        for label, cost, rate in thirds:
            pct = min(100.0, rate / BRN_MAX * 100) if BRN_MAX > 0 else 0
            code = _COT_LABELS.get(label, label.upper()[:3])
            buf.append(f"{C_LABEL}{B}{code}{R} {mkbar(pct, brn_color(rate))}")
            buf.append(f"    {C_MUT}RTE:{R} {brn_color(rate)}{rate:.4f} $/min{R} {C_MUT}CST:{R} {C_MONEY}{f_cost(cost)}{R}")

    buf.append(sep(SW))
    buf.append(_close_hint())

    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Anthropic Pulse modal
# ---------------------------------------------------------------------------
_PULSE_LEVEL_COLOR = {
    "ok":       C_GRN,
    "degraded": C_YEL,
    "bad":      C_RED,
    "error":    C_DIM,
}

_PULSE_COMPONENT_COLOR = {
    "operational":             C_GRN,
    "degraded_performance":    C_YEL,
    "partial_outage":          C_ORN,
    "major_outage":            C_RED,
    "under_maintenance":       C_INFO,
}


def _pulse_indicator_color(indicator):
    """Status color of a Statuspage indicator; an unknown future value stays
    neutral rather than alarming red."""
    if indicator == "none":
        return C_GRN
    if indicator in ("minor", "maintenance"):
        return C_YEL
    if indicator in ("major", "critical"):
        return C_RED
    return C_DIM


def _pulse_window(start, end):
    """Local 'DD.MM. HH:MM–HH:MM' of a maintenance window; '' when unknown."""
    try:
        start, end = float(start or 0), float(end or 0)
        if start <= 0:
            return ""
        a = datetime.fromtimestamp(start)
        if end <= start:
            return a.strftime("%d.%m. %H:%M")
        b = datetime.fromtimestamp(end)
        return a.strftime("%d.%m. %H:%M") + "–" + b.strftime("%H:%M" if b.date() == a.date() else "%d.%m. %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""


def _pulse_age(snap):
    """Return human-readable age of the snapshot."""
    wall_t = snap.get("wall_t", 0) or 0
    if wall_t <= 0:
        return "--"
    age_s = max(0, int(time.time() - wall_t))
    if age_s < 60:
        return f"{age_s}s ago"
    if age_s < SECONDS_1H:
        return f"{age_s // 60}m ago"
    return f"{age_s // SECONDS_1H}h ago"


def render_pulse_modal(cols, rows):
    """Render Anthropic backend stability modal (P key)."""
    snap = pulse.get_pulse_snapshot()
    SW = cols
    buf = []

    title = "ANTHROPIC PULSE"
    buf.extend(_heading(title, SW))

    level = snap.get("level") or "error"
    color = _PULSE_LEVEL_COLOR.get(level, C_DIM)
    score = snap.get("score")
    verdict = _sanitize(snap.get("verdict") or "AWAITING DATA")
    reason = _sanitize(snap.get("reason") or "")

    if score is None:
        buf.append(f"{C_DIM}{B}STB{R} {mkbar(0, C_DIM)}")
    else:
        buf.append(f"{color}{B}STB{R} {mkbar(float(score), color)}")

    # Verdict line
    buf.append("")
    buf.append(f"{color}{B}>> {verdict} <<{R}")
    if reason:
        buf.append(f"{C_MUT}reason: {reason}{R}")

    buf.append(sep(SW))
    # Details — CODING is what the score uses (Claude API + Claude Code);
    # INDICATOR is the whole status page.
    for label, ind in (("CODING    ", snap.get("scope_indicator")),
                       ("INDICATOR ", snap.get("indicator"))):
        if ind:
            buf.append(f"{C_MUT}{label}{R} {_pulse_indicator_color(ind)}{_sanitize(ind)}{R}"
                       f" {C_MUT}({_sanitize(pulse.indicator_label(ind))}){R}")
        else:
            buf.append(f"{C_MUT}{label}{R} {C_DIM}--{R}")

    incidents = snap.get("incidents") or []
    scored = [inc for inc in incidents if inc.get("relevant", True)]
    elsewhere = len(incidents) - len(scored)
    inc_color = C_GRN if not scored else (C_YEL if len(scored) < 3 else C_RED)
    other_s = f" {C_DIM}/{R} {C_TXT}{elsewhere}{R} {C_MUT}elsewhere{R}" if elsewhere else ""
    buf.append(f"{C_MUT}INCIDENTS {R} {inc_color}{len(scored)}{R} {C_MUT}coding{R}{other_s}")

    # Per-model rollup — any model mentioned in a scored incident = affected.
    # Silent when no scored incident exists.
    affected = set()
    for inc in scored:
        for m in (inc.get("affected_models") or []):
            affected.add(m)
    if affected or scored:
        parts = []
        for m in pulse.MODEL_FAMILIES:
            if m in affected:
                parts.append(f"{C_RED}{B}{m}{R}")
            else:
                parts.append(f"{C_GRN}{m}{R}")
        buf.append(f"{C_MUT}MODELS    {R} " + f" {C_DIM}/{R} ".join(parts))

    latency = snap.get("latency_ms")
    if latency is None:
        buf.append(f"{C_MUT}LATENCY   {R} {C_RED}failed{R}")
    else:
        if latency < 300:
            lc = C_GRN
        elif latency < 800:
            lc = C_YEL
        else:
            lc = C_RED
        buf.append(f"{C_MUT}LATENCY   {R} {lc}{int(latency)} ms{R}")

    # p50 / p95 — appears once we have >=3 samples
    p50 = snap.get("latency_p50_ms")
    p95 = snap.get("latency_p95_ms")
    if p50 is not None and p95 is not None:
        buf.append(f"{C_MUT}P50 / P95 {R} {C_WHT}{p50} ms{R} {C_DIM}/{R} {C_WHT}{p95} ms{R}")

    # Raw (instant) score — shown when it diverges from smoothed by > 5 points
    raw_score = snap.get("raw_score")
    if score is not None and raw_score is not None and abs(int(raw_score) - int(score)) > 5:
        buf.append(f"{C_MUT}INSTANT   {R} {C_TXT}{int(raw_score)}% (smoothed: {int(score)}%){R}")

    buf.append(f"{C_MUT}UPDATED   {R} {C_WHT}{_pulse_age(snap)}{R}")

    # Error detail (if any)
    err = snap.get("error")
    if err:
        buf.append(sep(SW))
        buf.append(f"{C_RED}{B}ERROR{R} {C_TXT}{_sanitize(err)}{R}")

    # Active incidents (first 3)
    if incidents:
        ih = "ACTIVE INCIDENTS"
        buf.extend(_heading(ih, SW))
        # Scored incidents first; the others are dimmed and name their service.
        ordered = scored + [inc for inc in incidents if not inc.get("relevant", True)]
        for inc in ordered[:3]:
            relevant = inc.get("relevant", True)
            name = _sanitize(inc.get("name") or "?")
            impact = _sanitize(inc.get("impact") or "minor")
            ic = (C_RED if impact in ("major", "critical") else C_YEL) if relevant else C_MUT
            models = inc.get("affected_models") or []
            tag = ""
            tag_w = 0
            if models and relevant:
                tag = f" {C_DIM}[{R}{C_ORN}{','.join(models)}{R}{C_DIM}]{R}"
                tag_w = _vis_width(_ANSI_RE.sub("", tag))
            # Shorten the title with '…' so a narrow terminal keeps the model tag.
            name = _ellipsize(name, SW - 5 - tag_w)
            buf.append(truncate(f"{ic}{impact.upper()[:4]:<4}{R} {C_WHT if relevant else C_MUT}{name}{R}{tag}", SW))
            meta = [_sanitize(x) for x in [inc.get("status") or ""] + list(inc.get("components") or []) if x]
            if meta:
                buf.append(f"     {C_MUT}{_ellipsize(', '.join(meta), SW - 5)}{R}")

    # Scheduled maintenance (shown, not scored — an active window already marks
    # its components under_maintenance)
    maintenances = snap.get("maintenances") or []
    if maintenances:
        mh = "SCHEDULED MAINTENANCE"
        buf.extend(_heading(mh, SW))
        for m in maintenances[:3]:
            relevant = m.get("relevant", True)
            when = _pulse_window(m.get("scheduled_for"), m.get("scheduled_until"))
            mstatus = _sanitize(m.get("status") or "?")
            mname = _ellipsize(_sanitize(m.get("name") or "?"), SW - _vis_width(mstatus) - 1)
            buf.append(truncate(f"{C_INFO if relevant else C_MUT}{mstatus}{R}"
                                f" {C_TXT if relevant else C_MUT}{mname}{R}", SW))
            meta = [when] + [_sanitize(x) for x in (m.get("components") or [])]
            buf.append(f"     {C_MUT}{_ellipsize(', '.join(x for x in meta if x), SW - 5)}{R}")

    # Components
    components = snap.get("components") or []
    if components:
        ch = "COMPONENTS"
        buf.extend(_heading(ch, SW))
        rows_c = []
        for c in components[:10]:
            name = _sanitize(c.get("name") or "?")
            # Strip parenthetical suffixes (e.g. "Claude API (api.anthropic.com)" → "Claude API")
            name = re.sub(r"\s*\([^)]*\)?\s*$", "", name).strip() or name
            cstatus = _sanitize(c.get("status") or "unknown")
            rows_c.append((name, cstatus, C_WHT if c.get("relevant") else C_TXT))
        # The status column starts after the longest name, or earlier when the
        # longest status ("degraded performance" = 20) would not fit; names
        # then end in '…' instead of the status being cut off.
        status_w = max(_vis_width(s.replace("_", " ")) for _, s, _ in rows_c)
        name_w = max(8, min(max(_vis_width(n) for n, _, _ in rows_c), SW - status_w - 1))
        for name, cstatus, nc in rows_c:
            cc = _PULSE_COMPONENT_COLOR.get(cstatus, C_DIM)
            shown = _ellipsize(name, name_w)
            pad = " " * max(0, name_w - _vis_width(shown))
            buf.append(f"{nc}{shown}{pad}{R} {cc}{cstatus.replace('_', ' ')}{R}")

    buf.append(sep(SW))
    footer = "source: status.claude.com + api.anthropic.com ping"
    if len(footer) > SW:
        footer = "source: status.claude.com + api ping"
    buf.append(f"{C_MUT}{footer[:SW]}{R}")
    buf.append(_close_hint())

    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Menu modal
# ---------------------------------------------------------------------------
def render_menu(cols, rows):
    SW = cols
    buf = []
    buf.extend(_heading("\u2261 MENU", SW))
    buf.append(f"{_hk('q')}   {C_TXT}Quit{R}")
    buf.append(f"{_hk('r')}   {C_TXT}Refresh{R}")
    buf.append(f"{_hk('s')}   {C_TXT}Session Picker{R}")
    buf.extend(_heading("VIEWS", SW))
    buf.append(f"{_hk('t')}   {C_TXT}Token Stats{R}")
    buf.append(f"{_hk('a')}   {C_TXT}Agents (fan-out){R}")
    buf.append(f"{_hk('c')}   {C_TXT}Cost Breakdown{R}")
    buf.append(f"{_hk('p')}   {C_TXT}Anthropic Pulse{R}")
    buf.append(f"{_hk('l')}   {C_TXT}Legend{R}")
    buf.extend(_heading("SYSTEM", SW))
    buf.append(f"{_hk('u')}   {C_TXT}Update Manager{R} {C_MUT}a=apply{R}")
    buf.extend(_heading("NAVIGATION", SW))
    buf.extend(_pack_items(
        [f"{_hk('↑↓ jk')} {C_TXT}Scroll{R}",
         f"{_hk('PgUp/Dn')} {C_TXT}Page{R}",
         f"{_hk('Home/End')} {C_TXT}Jump{R}"],
        SW))
    buf.append(sep(SW))
    buf.append(_close_hint())

    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Update modal
# ---------------------------------------------------------------------------
_update_result = None  # None=not run, str=output message
_update_lock = threading.Lock()
# F-01 / CACHE-10: non-blocking lock for the _update_checks background worker.
# Acquired here (non-blocking), released by the worker's finally block so no
# two git-subprocesses run concurrently.  Mirrors _rls_maybe_check pattern.
_checks_lock = threading.Lock()
# Handle to the in-flight self-update worker (set by _apply_update_action).
# Read by the main loop's `q` handler to refuse quitting mid git-pull, which
# would kill the daemon before its syntax check after an update runs (M-cross-1).
# Written and read only on the main thread; is_alive() is thread-safe.
_update_thread = None
# cleanup() joins an in-flight update worker for at most this long so signals
# (SIGTERM / Ctrl-C) and KeyboardInterrupt — which bypass the `q`-gate — still
# let the syntax check after an update finish, while staying bounded so a hung git
# can never wedge the exit path.
_UPDATE_JOIN_TIMEOUT = 2.0


def _join_update_worker(timeout=_UPDATE_JOIN_TIMEOUT):
    """Block up to ``timeout`` seconds for an in-flight self-update worker to
    finish its fast-forward and syntax check. The fast-forward is atomic,
    but killing the daemon mid-check would skip the integrity verification
    (M-cross-1). Bounded, so any exit path — q, SIGTERM, Ctrl-C — stays prompt
    even if git hangs."""
    t = _update_thread
    if t is not None and t.is_alive():
        t.join(timeout=timeout)

# Update modal git-helper cache — 30s TTL, invalidated on remote_ver change.
# Eliminates per-tick (50ms) synchronous git subprocess spam from render path
# while the update modal is open. See audit P0-1 (24.05.2026).
_update_modal_cache = {
    "commits_ts": 0.0, "commits_ver": None, "commits": [],
    "changelog_ts": 0.0, "changelog_ver": None, "changelog": [],
    "checks_ts": 0.0, "checks": [],
}
_UPDATE_MODAL_TTL = 30.0


def _git_cmd(args, timeout=15):
    """Run git in the repo root for the shared.git_* queries. Never raises: a
    missing git becomes returncode -1 and a timeout -2, so the update modal
    and the apply worker treat them like any failed git command. Goes through
    module-level run_git (env whitelist + mockable patch target)."""
    try:
        return run_git(args, cwd=_REPO_ROOT, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, -1, "", "git not found")
    except OSError:
        return subprocess.CompletedProcess(args, -1, "", "git unavailable")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, -2, "", "timeout")


def _update_checks(commit="origin/main"):
    """Return list of warning strings for updating to `commit`. The git queries
    are the CLI's (shared.git_*); the rules block the same states as update.py,
    which TestUpdateGuardParity pins."""
    warns = []
    try:
        branch = git_current_branch(_git_cmd)
    except RuntimeError:
        warns.append("Could not verify current branch")
    else:
        if branch != "main":
            warns.append(f"Not on main branch (current: {branch})")
    try:
        if git_tracked_changes(_git_cmd).strip():
            warns.append("Uncommitted changes in working tree")
    except RuntimeError:
        warns.append("Could not verify working tree")
    try:
        ahead, behind = git_ahead_behind(_git_cmd, commit)
    except RuntimeError:
        warns.append("Could not compare commits")
    except ValueError:
        warns.append("Invalid commit comparison")
    else:
        if ahead > 0 and behind > 0:
            warns.append(f"Diverged: {ahead} ahead, {behind} behind origin/main")
        elif ahead > 0:
            warns.append(f"Local has {ahead} commits ahead of origin/main")
    # SEC: an older version offered as an update could bring back fixed holes.
    try:
        offered = git_remote_version(_git_cmd, commit)
    except RuntimeError:
        warns.append("Could not read the remote version")
    else:
        if is_downgrade(VERSION, offered):
            warns.append(f"Remote version {offered} is lower than the installed {VERSION}")
    # SEC: pin self-update to the canonical repo (same guard as update.py CLI).
    remote_problem = verify_origin_remote(_REPO_ROOT)
    if remote_problem:
        warns.append(f"Origin check: {remote_problem}")
    return warns


def _get_new_commits(max_lines=10, commit="origin/main"):
    """Return list of oneline commit strings from HEAD to `commit`."""
    try:
        return git_new_commits(_git_cmd, max_count=max_lines, ref=commit)
    except RuntimeError:
        return []


def _get_remote_changelog_preview(version, max_lines=15, commit="origin/main"):
    """Extract changelog section for a version from `commit`."""
    try:
        entry = git_remote_changelog_entry(_git_cmd, version, max_lines=max_lines, ref=commit)
    except RuntimeError:
        return []
    return entry.split("\n") if entry else []


def _cached_get_new_commits(commit, max_lines=10):
    """30s TTL cache around _get_new_commits, invalidated when `commit` changes."""
    now = time.monotonic()
    with _update_lock:
        if (_update_modal_cache["commits_ver"] == commit
                and now - _update_modal_cache["commits_ts"] < _UPDATE_MODAL_TTL):
            return _update_modal_cache["commits"]
    # Cache miss — release lock during git call to keep other render-path callers responsive
    commits = _get_new_commits(max_lines=max_lines, commit=commit)
    with _update_lock:
        _update_modal_cache["commits_ts"] = now
        _update_modal_cache["commits_ver"] = commit
        _update_modal_cache["commits"] = commits
    return commits


def _cached_get_remote_changelog_preview(version, commit, max_lines=15):
    """30s TTL cache around _get_remote_changelog_preview, invalidated when `commit` changes."""
    now = time.monotonic()
    with _update_lock:
        if (_update_modal_cache["changelog_ver"] == commit
                and now - _update_modal_cache["changelog_ts"] < _UPDATE_MODAL_TTL):
            return _update_modal_cache["changelog"]
    cl = _get_remote_changelog_preview(version, max_lines=max_lines, commit=commit)
    with _update_lock:
        _update_modal_cache["changelog_ts"] = now
        _update_modal_cache["changelog_ver"] = commit
        _update_modal_cache["changelog"] = cl
    return cl


def _update_checks_worker(commit="origin/main"):
    """Background worker: run the git safety checks and write result.
    Mirrors _rls_check_worker: _checks_lock is acquired by the caller and
    released here in a finally block so the caller never blocks.
    F-01 / CACHE-10."""
    try:
        warns = _update_checks(commit)
        now = time.monotonic()
        with _update_lock:
            _update_modal_cache["checks_ts"] = now
            _update_modal_cache["checks"] = warns
    except Exception:  # noqa: BLE001 — best-effort; must not crash render loop
        pass
    finally:
        _checks_lock.release()


def _cached_update_checks(commit="origin/main"):
    """Non-blocking TTL cache around _update_checks (a few git subprocess calls).

    On cache miss: kick a daemon background refresh (non-blocking lock acquire)
    and immediately return the last cached value — the render frame never
    blocks on git.  Mirrors the _rls_maybe_check / _rls_check_worker pattern.
    F-01 / CACHE-10."""
    now = time.monotonic()
    with _update_lock:
        if now - _update_modal_cache["checks_ts"] < _UPDATE_MODAL_TTL:
            return _update_modal_cache["checks"]
        stale = _update_modal_cache["checks"]
    # Cache is stale — try to kick a background refresh (non-blocking).
    if _checks_lock.acquire(blocking=False):
        try:
            t = threading.Thread(target=_update_checks_worker, args=(commit,),
                                 daemon=True, name="update-checks")
            t.start()
        except Exception:  # noqa: BLE001
            _checks_lock.release()
    # Return last known value immediately; the worker will update the cache.
    return stale


def _invalidate_update_modal_cache():
    """Drop cached update-modal git results — called after a successful pull
    so the modal immediately reflects post-update state (no stale 'commits ahead')."""
    with _update_lock:
        _update_modal_cache["commits_ts"] = 0.0
        _update_modal_cache["commits_ver"] = None
        _update_modal_cache["commits"] = []
        _update_modal_cache["changelog_ts"] = 0.0
        _update_modal_cache["changelog_ver"] = None
        _update_modal_cache["changelog"] = []
        _update_modal_cache["checks_ts"] = 0.0
        _update_modal_cache["checks"] = []


_UPDATE_RUNNING = "Updating..."


def _set_update_result(value):
    global _update_result
    with _update_lock:
        _update_result = value


def _get_update_result():
    with _update_lock:
        return _update_result


def _apply_update_worker(commit):
    """Background worker: re-run safety checks, then fast-forward to `commit`
    (the one the modal showed) + syntax check. Sets _update_result. The checks
    mirror the update.py CLI guards (branch / clean tree / divergence / lower
    version / pinned origin) — the modal render is advisory only, so the worker
    must enforce them itself."""
    recovery = None
    try:
        if not commit:
            _set_update_result("Update blocked: no checked version yet")
            return
        warns = _update_checks(commit)
        if warns:
            _set_update_result("Update blocked: " + "; ".join(_sanitize(w) for w in warns))
            return
        recovery = git_head_commit(_git_cmd)
        git_fast_forward(lambda args: _git_cmd(args, timeout=30), commit)
        _invalidate_update_modal_cache()
        bad = check_syntax_after_pull(_REPO_ROOT)
        if bad:
            raise RuntimeError(f"Runtime verification failed: {', '.join(bad)}")
        _set_update_result("Update complete. Restart monitor to apply.")
    except Exception as e:
        hint = f" Recovery commit: {recovery}." if recovery else ""
        _set_update_result(f"Update failed: {_sanitize(str(e))}.{hint}")


def _apply_update_action():
    """Spawn background thread for update. Non-blocking; one at a time."""
    global _update_thread
    if _update_thread is not None and _update_thread.is_alive():
        return
    _set_update_result(_UPDATE_RUNNING)
    _update_thread = threading.Thread(
        target=_apply_update_worker, args=(_rls_snapshot()["commit"],),
        name="update-apply", daemon=True
    )
    _update_thread.start()


def _clear_update_result():
    """Forget a finished update when its modal closes; a running one stays."""
    if _update_thread is None or not _update_thread.is_alive():
        _set_update_result(None)


def render_update_modal(cols, rows):
    """Render the update manager modal."""
    SW = cols
    buf = []
    buf.extend(_heading("UPDATE", SW))

    rls = _rls_snapshot()  # atomic coherent read
    rls_s = rls["status"]
    remote_ver = rls.get("remote_ver")
    commit = rls.get("commit")

    buf.append(f"{C_LABEL}CUR{R} {C_WHT}v{VERSION}{R}")
    if remote_ver:
        buf.append(f"{C_LABEL}REM{R} {C_YEL if rls_s == 'update' else C_WHT}v{remote_ver}{R}"
                   + (f" {C_MUT}commit {commit[:12]}{R}" if commit else ""))
    else:
        buf.append(f"{C_LABEL}REM{R} {C_MUT}unknown{R}")

    # Last check freshness — show only after worker has actually run.
    # Using status gate (not "t > 0") because time.monotonic() may be small on
    # freshly-started processes where tests set t = monotonic() - 125 < 0.
    if rls_s is not None:
        age_s = max(0, int(time.monotonic() - rls.get("t", 0)))
        if age_s < 60:
            age_str = f"{age_s}s ago"
        elif age_s < SECONDS_1H:
            age_str = f"{age_s // 60}m ago"
        else:
            age_str = f"{age_s // SECONDS_1H}h ago"
        buf.append(f"{C_MUT}Checked {age_str}{R}")

    buf.append(f"{C_LABEL}github.com/iM3SK/cc-aio-mon{R}")
    footer = []

    if rls_s == "update" and remote_ver:
        # Show new commits — cached so we don't spam git subprocess every 50ms tick
        ref = commit or "origin/main"
        commits = _cached_get_new_commits(ref)
        if commits:
            buf.append("")
            buf.append(f"{C_WHT}{B}NEW COMMITS{R}")
            buf.append(sep(SW))
            for c_line in commits:
                buf.append(f"{C_TXT}{_sanitize(c_line)}{R}")

        # Changelog preview — cached
        cl = _cached_get_remote_changelog_preview(remote_ver, ref)
        if cl:
            buf.append("")
            buf.append(f"{C_WHT}{B}CHANGELOG{R}")
            buf.append(sep(SW))
            for c_line in cl:
                buf.append(f"{C_TXT}{_sanitize(c_line)}{R}")

        # Safety warnings — cached (git subprocess calls inside)
        warns = _cached_update_checks(ref)
        if warns:
            buf.append("")
            buf.append(f"{C_YEL}{B}WARNINGS{R}")
            buf.append(sep(SW))
            for w in [_sanitize(x) for x in warns]:
                buf.append(f"{C_YEL}{w}{R}")

        if not _get_update_result():
            footer = [f"{_hk('a')}{C_MUT} apply{' (blocked by warnings above)' if warns else ''}{R}"]
    elif rls_s == "ok":
        buf.append(f"{C_GRN}{spin_rls()} Up to date{R}")
    elif rls_s is None and _rls_check_off():
        buf.append(f"{C_YEL}The update check is off (CC_AIO_MON_NO_UPDATE_CHECK=1).{R}")
        buf.append(f"{C_MUT}Run update.py to check once.{R}")
    elif rls_s is None:
        buf.append(f"{C_MUT}{spin_rls()} Checking for updates...{R}")
    else:
        buf.append(f"{C_YEL}Could not check for updates.{R}")
        if rls_s == "no_git":
            buf.append(f"{C_MUT}Git is not installed or not on PATH.{R}")
        elif rls_s == "timeout":
            buf.append(f"{C_MUT}Network timeout — check your connection.{R}")
        else:
            buf.append(f"{C_MUT}Unknown error during check.{R}")

    # The result of an update shows whatever the last check says, and in full:
    # after a failure it names the commit to go back to.
    ur = _get_update_result()
    if ur:
        color = C_GRN + B if "complete" in ur else C_RED + B
        text = f"{C_MUT}{spin_rls()} {ur}{R}" if ur == _UPDATE_RUNNING else f"{color}{ur}{R}"
        buf.extend(["", *_wrap_ansi(text, SW)])
    buf.extend([sep(SW), *footer, _close_hint()])

    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Token stats modal
# ---------------------------------------------------------------------------
_PERIOD_LABELS = {"all": "All Time", "7d": "Last 7 Days", "30d": "Last 30 Days"}
_PERIOD_CYCLE = ["all", "7d", "30d"]
# Match human-readable display names (e.g. "Opus 4.6 (1M context)") — used by render_picker
_MODEL_LABEL_RE = re.compile(
    r"\b(Opus|Sonnet|Haiku|Mythos|Fable)\s+(\d+)(?:\.(\d+))?\b"
)
_LABEL_FAMILY_CODES = {
    "Opus": "OP", "Sonnet": "SO", "Haiku": "HA", "Mythos": "MY", "Fable": "FBL",
}
_MODEL_FAMILY_CODES = {key.lower(): value for key, value in _LABEL_FAMILY_CODES.items()}


def _model_code_from_label(label):
    """Parse display_name ('Opus 4.6 (1M context)') into ('OP', '4.6') tuple.

    Mirrors _model_code but operates on human-readable labels rather than
    model IDs — used by session picker, which sees display_name (not id).
    """
    mm = _MODEL_LABEL_RE.search(label or "")
    if mm:
        version = mm.group(2)
        if mm.group(3):
            version += f".{mm.group(3)}"
        return (_LABEL_FAMILY_CODES[mm.group(1)], version)
    return (strip_context_suffix(label or "").strip(), "")


def _model_code(model_id):
    """Return (short_code, version) tuple for stats display."""
    base = transcripts._model_base(model_id)
    entry = transcripts._MODELS.get(base)
    if entry:
        return entry["code"]
    m = transcripts._MODEL_ID_RE.match(base)
    if m:
        version = m.group(2)
        if m.group(3):
            version += f".{m.group(3)}"
        return (_MODEL_FAMILY_CODES[m.group(1)], version)
    if base == "fable":
        return ("FBL", "")
    # Unknown model — sanitize raw input to prevent ANSI injection via transcript
    safe = _sanitize(base[:3]).upper() if base else ""
    return (safe or "?", "")


# Bar colors per model (consistent mapping)
_MODEL_COLORS = [C_CYN, C_TEAL, C_BLU, C_NAV, C_TXT]  # Frost: identity, not status


def _total_tokens(m):
    """Total token volume for a model: input + output + cache_read + cache_write."""
    return m.get("input", 0) + m.get("output", 0) + m.get("cache_read", 0) + m.get("cache_write", 0)


_stats_scan_thread = None
_stats_scan_lock = threading.Lock()


def _stats_scan_worker(period):
    try:
        models, overview = transcripts.scan_transcript_stats(period)
        # Freshness starts at completion, including scans taking over 30s.
        transcripts._usage_cache[period] = {"t": time.monotonic(), "models": models,
                                "overview": overview}
    except Exception:
        # Keep previous results and throttle retries; never expose file contents
        # or paths from an exception in the terminal.
        cached = dict(transcripts._usage_cache.get(period, {"models": {}, "overview": {}}))
        cached.update(t=time.monotonic(), error=True)
        transcripts._usage_cache[period] = cached


def _stats_refresh_async(period):
    """Load missing/stale stats with at most one scan running off-thread."""
    global _stats_scan_thread
    cached = transcripts._usage_cache.get(period)
    if cached and time.monotonic() - cached["t"] < 30.0:
        return  # fresh enough
    with _stats_scan_lock:
        if _stats_scan_thread is not None and _stats_scan_thread.is_alive():
            return
        t = threading.Thread(target=_stats_scan_worker, args=(period,),
                             name="stats-scan", daemon=True)
        _stats_scan_thread = t
        try:
            t.start()
        except RuntimeError:
            cached = dict(transcripts._usage_cache.get(period, {"models": {}, "overview": {}}))
            cached.update(t=time.monotonic(), error=True)
            transcripts._usage_cache[period] = cached
            _stats_scan_thread = None


def _skipped_large_line(n):
    return (f"{C_YEL}Not counted: {n} transcript(s) over "
            f"{TRANSCRIPT_MAX_BYTES // (1024 * 1024)} MiB{R}")


def render_stats(cols, rows, period="all"):
    SW = cols
    buf = []
    title = f"TOKEN STATS  {_PERIOD_LABELS.get(period, period)}"
    buf.extend(_heading(title, SW))

    _stats_refresh_async(period)
    cached = transcripts._usage_cache.get(period)
    models = cached["models"] if cached else {}
    overview = cached["overview"] if cached else {}
    if cached and cached.get("error") and models:
        buf.append(f"{C_YEL}Refresh failed; showing previous results. Retrying shortly.{R}")
    if not models:
        if cached is None:
            buf.append(f"{C_MUT}Loading token stats in the background...{R}")
        elif cached.get("error"):
            buf.append(f"{C_YEL}Unable to load token stats. Retrying shortly.{R}")
        else:
            buf.append(f"{C_MUT}No transcripts in ~/.claude/projects/{R}")
            buf.append(f"{C_MUT}(stats appear after at least one CC session){R}")
        if overview.get("skipped_large"):
            buf.append(_skipped_large_line(overview["skipped_large"]))
        buf.append(sep(SW))
        buf.append(f"{C_DIM}[{R}{C_LABEL}1{R}{C_DIM}]{C_MUT}all [{R}{C_WHT}2{R}{C_DIM}]{C_MUT}7d [{R}{C_WHT}3{R}{C_DIM}]{C_MUT}30d{R}")
        buf.append(_close_hint())
        _window_buf(buf, rows, cols=SW)
        return buf

    # -- Overview section --
    n_sessions = overview["sessions"]
    n_days = len(overview["active_days"])
    longest_ms = overview["longest_dur_ms"]
    daily = overview["daily_tokens"]
    current_streak, longest_streak = _calc_streaks(overview["active_days"])

    # Most active day
    most_active = "--"
    if daily:
        top_day = max(daily, key=daily.get)
        most_active = f"{top_day} ({f_tok(daily[top_day])})"

    trunc_tag = (
        f"  {C_YEL}({transcripts.MAX_TRANSCRIPT_FILES} file limit){R}"
        if overview.get("truncated") else ""
    )
    skipped_large = overview.get("skipped_large", 0)
    buf.append(
        f"{C_LABEL}SES{R} {C_WHT}{n_sessions}{R} "
        f"{C_LABEL}DAY{R} {C_WHT}{n_days}{R} "
        f"{C_LABEL}STK{R} {C_WHT}{current_streak}d{R}"
        f"{C_MUT}/{longest_streak}d{R}{trunc_tag}"
    )
    buf.append(f"{C_LABEL}LSS{R} {C_WHT}{f_dur(longest_ms)}{R} {C_LABEL}PEAK{R} {C_WHT}{most_active}{R}")
    if skipped_large:
        buf.append(_skipped_large_line(skipped_large))

    # -- Models section --
    total_all = sum(_total_tokens(m) for m in models.values())
    sorted_models = sorted(
        models.items(), key=lambda kv: _total_tokens(kv[1]), reverse=True
    )

    buf.extend(_heading("MODELS", SW))
    # One label width, so the bars start in the same column (FBL has 3 letters).
    label_w = max((len(" ".join(filter(None, _model_code(mid)))) for mid in models), default=0)
    for i, (mid, st) in enumerate(sorted_models):
        if i > 0:
            buf.append("")
        color = _MODEL_COLORS[i % len(_MODEL_COLORS)]
        code, ver = _model_code(mid)
        total_m = _total_tokens(st)
        pct = total_m / total_all * 100 if total_all else 0
        ver_tag = f" {C_MUT}{ver}{R}" if ver else ""
        pad = " " * (label_w - len(" ".join(filter(None, (code, ver)))))
        buf.append(f"{color}{B}{code}{R}{ver_tag}{pad} {mkbar(pct, color)}")
        buf.append(
            f"    {C_MUT}INP:{R} {color}{f_tok(st['input'])}{R}"
            f" {C_MUT}OUT:{R} {color}{f_tok(st['output'])}{R}"
            f" {C_MUT}CLS:{R} {color}{st['calls']:,}{R}"
        )
        if st.get("cache_read", 0) or st.get("cache_write", 0):
            buf.append(
                f"    {C_MUT}CRD:{R} {color}{f_tok(st.get('cache_read', 0))}{R}"
                f" {C_MUT}CWR:{R} {color}{f_tok(st.get('cache_write', 0))}{R}"
            )

    buf.append(sep(SW))

    # Totals
    total_in = sum(m["input"] for m in models.values())
    total_out = sum(m["output"] for m in models.values())
    total_cr = sum(m.get("cache_read", 0) for m in models.values())
    total_cw = sum(m.get("cache_write", 0) for m in models.values())
    total_calls = sum(m["calls"] for m in models.values())
    buf.append(
        f"{C_LABEL}{B}ALL{R}"
        f" {C_MUT}INP:{R} {C_WHT}{f_tok(total_in)}{R}"
        f" {C_MUT}OUT:{R} {C_WHT}{f_tok(total_out)}{R}"
        f" {C_MUT}CLS:{R} {C_WHT}{total_calls:,}{R}"
    )
    if total_cr or total_cw:
        buf.append(
            f"    {C_MUT}CRD:{R} {C_WHT}{f_tok(total_cr)}{R}"
            f" {C_MUT}CWR:{R} {C_WHT}{f_tok(total_cw)}{R}"
        )

    buf.append(sep(SW))
    buf.append(f"{C_DIM}[{R}{C_LABEL}1{R}{C_DIM}]{C_MUT}all [{R}{C_WHT}2{R}{C_DIM}]{C_MUT}7d [{R}{C_WHT}3{R}{C_DIM}]{C_MUT}30d{R}")
    buf.append(_close_hint())

    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Agents modal — subagent fan-out (scan in transcripts.scan_subagents)
# ---------------------------------------------------------------------------
_subagents_scan_thread = None
_subagents_scan_lock = threading.Lock()


def _subagents_refresh_async(transcript_path, d=None):
    """Kick a background scan when the cache is stale and none is in flight.

    Keeps the read+parse of up to 256 agent transcripts OFF the render thread so
    the modal doesn't stutter on large fan-outs (the synchronous scan blocked
    the 20Hz loop for ~0.3s every TTL). The worker writes _subagents_cache;
    render_agents reads the last cached result without ever blocking. Mirrors
    the _rls_check_worker / pulse worker pattern.

    ``d`` is the caller's already-resolved subagents dir; pass it to skip a
    redundant per-tick lstat (render_agents resolves it for its own use).
    """
    global _subagents_scan_thread
    if d is None:
        d = transcripts._subagents_dir_for(transcript_path)
    if d is None:
        return
    cached = transcripts._subagents_cache.get(str(d))
    if cached and time.monotonic() - cached["t"] < transcripts._SUBAGENTS_TTL:
        return  # fresh enough — no scan needed
    with _subagents_scan_lock:
        if _subagents_scan_thread is not None and _subagents_scan_thread.is_alive():
            return
        t = threading.Thread(
            target=transcripts.scan_subagents, args=(transcript_path,),
            kwargs={"ttl": transcripts._SUBAGENTS_TTL}, name="subagents-scan", daemon=True)
        _subagents_scan_thread = t
        t.start()


# Compact tool labels for the agents modal — keeps each per-agent line short and
# consistent with the monitor's 3-4 letter uppercase codes (APR/CHR/CTX...).
# Built-ins map to a curated code; anything else (incl. long mcp__server__method
# names) falls back to the first 4 letters of its method, uppercased.
_TOOL_ABBR = {
    "Read": "READ", "Write": "WRIT", "Edit": "EDIT", "MultiEdit": "MEDT",
    "NotebookEdit": "NBED", "Bash": "BASH", "BashOutput": "BOUT",
    "KillShell": "KILL", "Glob": "GLOB", "Grep": "GREP", "Task": "TASK",
    "Agent": "AGNT", "WebFetch": "WFCH", "WebSearch": "WSCH",
    "TodoWrite": "TODO", "ExitPlanMode": "PLAN", "Skill": "SKIL",
    "AskUserQuestion": "ASK", "SlashCommand": "SLSH",
    "PowerShell": "PWSH", "ToolSearch": "TSRC", "TaskStop": "TSTP",
    "TaskCreate": "TCRT", "TaskUpdate": "TUPD", "SendMessage": "SMSG",
    "Workflow": "WFLW", "Monitor": "MNTR",
}


def _tool_abbr(name):
    """Short uppercase code for an agent's last tool. Known built-ins use a
    curated label; an MCP tool (mcp__server__method) uses the first 4 letters of
    its method; anything else its first 4 letters. None -> '--'."""
    if not name:
        return "--"
    if name in _TOOL_ABBR:
        return _TOOL_ABBR[name]
    base = name.split("__")[-1] if name.startswith("mcp__") else name
    return _sanitize(base[:4]).upper() or "--"


def render_agents(data, cols, rows, active_only=False):
    """Modal: live subagent / Workflow fan-out for the watched session.

    ``active_only`` hides finished (○) agents so a fresh fan-out isn't buried under
    history — a non-destructive "clear board" (nothing on disk is touched).
    """
    SW = cols
    buf = []
    title = "AGENTS  fan-out" + ("  [active]" if active_only else "")
    buf.extend(_heading(title, SW))

    tpath = (data or {}).get("transcript_path")
    d = transcripts._subagents_dir_for(tpath)
    info = None
    if d is not None:
        # Pass the dir we already resolved so the refresh helper doesn't
        # re-lstat it every render tick while the modal is open.
        _subagents_refresh_async(tpath, d=d)  # off-thread scan; render never blocks
        cached = transcripts._subagents_cache.get(str(d))
        info = cached["data"] if cached else None
        if info is None:
            # Scan in flight, nothing cached yet (first open this TTL).
            buf.append(f"{C_MUT}Scanning subagents…{R}")
            buf.append(sep(SW))
            buf.append(_close_hint())
            _window_buf(buf, rows, cols=SW)
            return buf
    if not info or not info["total"]:
        buf.append(f"{C_MUT}No subagents for this session.{R}")
        buf.append(f"{C_MUT}(filled by Task and Workflow agents){R}")
        buf.append(sep(SW))
        buf.append(_close_hint())
        _window_buf(buf, rows, cols=SW)
        return buf

    buf.append(
        f"{C_GRN}{B}{info['active']}{R}{C_MUT} active{R} "
        f"{C_DIM}/{R} {C_WHT}{B}{info['total']}{R}{C_MUT} total{R}  "
        f"{C_MUT}TOK{R} {C_WHT}{f_tok(info['total_tokens'])}{R}"
    )
    buf.append(sep(SW))

    shown = [a for a in info["agents"] if a["active"]] if active_only else info["agents"]
    if active_only and not shown:
        idle = info["total"] - info["active"]
        buf.append(f"{C_MUT}No active agents ({idle} others hidden).{R}")
    # Emit every agent; _window_buf provides the scrollable window (the old
    # rows-8 cap + "+N more" is gone — the list is now scrollable instead).
    for a in shown:
        dot = f"{C_GRN}●{R}" if a["active"] else f"{C_DIM}○{R}"
        tool = _tool_abbr(a["tool"])
        # Fixed-width columns so the token / tool columns line up regardless of
        # how wide each agent's formatted token count is (pad the plain text
        # before wrapping it in ANSI, or the escape bytes would skew alignment).
        # F-08: show sanitized attributionAgent label when present; fall back to id.
        # Both id (sanitized in scan_subagents) and label are already _sanitize()'d.
        disp = (a.get("label") or a["id"])[:14].ljust(14)
        # A too-large transcript is skipped for token-summing — show "  >cap"
        # instead of a misleading 0 so the count isn't silently undercounted.
        tok_str = f"{'>cap' if a.get('too_large') else f_tok(a['tokens']):>7}"
        line = (f"{dot} {C_TXT}{disp}{R}  "
                f"{C_WHT}{tok_str}{R} {C_MUT}tok{R}   {C_LABEL}{tool}{R}")
        buf.append(truncate(line, SW))
    if info.get("not_shown"):
        buf.append(f"{C_YEL}+{info['not_shown']} older agents, not read{R}")

    buf.append(sep(SW))
    filt = f"{C_WHT}all{R}{C_MUT}/active" if not active_only else f"{C_MUT}all/{R}{C_WHT}active{R}"
    buf.extend(_pack_items([f"{_hk('f')} {filt}{R}", _close_hint()], SW, gap="   "))
    _window_buf(buf, rows, cols=SW)
    return buf


# ---------------------------------------------------------------------------
# Session picker
# ---------------------------------------------------------------------------
_picker_scroll = 0  # first visible body line of the picker (kept around the cursor)


def _picker_order(sessions):
    """Active sessions first, then stale; stable, so newest-first input stays
    newest-first within each group. No cap — the picker scrolls."""
    return sorted(sessions, key=lambda s: s["stale"])


def _picker_rows(sessions, desktop=None):
    """Single source of truth for the picker's row order: CLI sessions, then
    desktop app sessions, each in _picker_order. render_picker draws exactly
    this list and main() moves its cursor over it, so the highlighted row is
    always the session Enter opens."""
    return _picker_order(sessions) + _picker_order(desktop or [])


def _picker_cursor(rows_list, selected):
    """Index of the session `selected` (an id) in rows_list; 0 when absent."""
    for i, s in enumerate(rows_list):
        if s.get("id") == selected:
            return i
    return 0


def _picker_move(idx, k, n, page):
    """New cursor index for a navigation key; clamped to [0, n-1]."""
    if n <= 0:
        return 0
    if k in ("<UP>", "k"):
        idx -= 1
    elif k in ("<DOWN>", "j"):
        idx += 1
    elif k == "<PGUP>":
        idx -= page
    elif k == "<PGDN>":
        idx += page
    elif k == "<HOME>":
        idx = 0
    elif k == "<END>":
        idx = n - 1
    return max(0, min(n - 1, idx))


def _picker_line(s, is_cursor, W):
    tag = f"{C_MUT}stale{R}" if s["stale"] else f"{C_GRN}live{R}"
    nm = _sanitize(s.get("session_name") or s.get("ai_title") or s["id"][:8])
    # Short model: "Opus 4.6 (1M context)" → "OP 4.6" via single source of truth
    code, ver = _model_code_from_label(s.get("model", ""))
    model_short = f"{code} {ver}".strip() if ver else code
    origin = f" {C_MUT}{s['origin']}{R}" if s.get("source") == "desktop" else ""
    # Cut the name, not the tags, when the row is wider than the terminal.
    tail = _vis_width(f" {model_short}{origin} {tag}")
    nm = _ellipsize(nm, max(1, W - 2 - tail))
    if is_cursor:
        line = f"{C_LABEL}{B}▸{R} {C_WHT}{B}{nm}{R} {C_MUT}{model_short}{R}{origin} {tag}"
    else:
        line = f"  {C_TXT}{nm}{R} {C_MUT}{model_short}{R}{origin} {tag}"
    return truncate(line, W)


def render_picker(sessions, cols, rows, desktop=None, selected=None, loading=False):
    """Session picker: CLI sessions (statusline snapshots) above desktop app
    sessions (transcripts). The cursor sits on `selected` (a session id) and
    the list scrolls to keep it visible; header and key hints stay pinned.
    loading=True shows the transcript-loading notice instead of the list."""
    global _picker_scroll
    W = cols
    desktop = desktop or []
    head = [sep(W)]
    head.append(_bar(f"CC AIO MON {VERSION}", W))
    head.append(sep(W))

    if loading or (not sessions and not desktop):
        msg = (["Loading session transcript...", "Large transcripts take a few seconds."]
               if loading else
               ["Waiting for Claude Code session...", "Start a session, then come back here."])
        buf = head + [
            f"{C_TXT}{msg[0]}{R}",
            f"{C_MUT}{msg[1]}{R}",
            sep(W),
            f"{C_DIM}[{R}{C_LABEL}q{R}{C_DIM}]{C_MUT} quit{R}",
        ]
        _picker_scroll = 0
        return buf[:max(1, rows)]

    order = _picker_rows(sessions, desktop)
    cur = _picker_cursor(order, selected)
    body = []
    cursor_line = 0
    idx = 0
    sections = (
        ("CLI SESSIONS", "", _picker_order(sessions),
         "No CLI session. Start one with claude."),
        ("DESKTOP APP SESSIONS", "estimated from transcripts", _picker_order(desktop),
         "No desktop app session within 48 h."),
    )
    for n, (title, note, group, empty) in enumerate(sections):
        if n:
            body.append(sep(W))
        # The note is optional context: drop it rather than cut it mid-word.
        note_s = f"  {C_MUT}{note}{R}" if note and len(title) + 2 + len(note) <= W else ""
        body.append(truncate(f"{C_WHT}{B}{title}{R}{note_s}", W))
        body.append(sep(W))
        if not group:
            body.append(f"  {C_MUT}{empty}{R}")
        for s in group:
            if idx == cur:
                cursor_line = len(body)
            body.append(_picker_line(s, idx == cur, W))
            idx += 1

    foot = [
        sep(W),
        *_pack_items([f"{_hk(k)}{C_MUT} {what}{R}" for k, what in (
            ("↑↓ jk", "move"), ("enter", "open"), ("q", "quit"))], W, gap="   "),
    ]
    try:
        rows = max(1, int(rows))
    except (TypeError, ValueError):
        rows = 24
    room = rows - len(head) - len(foot)
    if len(body) <= room:
        _picker_scroll = 0
        return head + body + foot
    visible = max(1, room - 1)  # one line for the position hint
    off = max(0, min(_picker_scroll, len(body) - visible))
    if cursor_line < off:
        # Scrolling up onto a section's first row also reveals its title.
        off = max(0, cursor_line - 2 if cursor_line >= 2 and body[cursor_line - 1] == sep(W) else cursor_line)
    elif cursor_line >= off + visible:
        off = cursor_line - visible + 1
    _picker_scroll = off
    win = body[off:off + visible]
    up = "↑" if off > 0 else " "
    dn = "↓" if off + visible < len(body) else " "
    hint = f"{C_MUT}{up}{dn} {cur + 1}/{len(order)}{R}"
    buf = head + win + [hint] + foot
    return buf[:rows]


# ---------------------------------------------------------------------------
# Screen flush
# ---------------------------------------------------------------------------
def flush(buf, cols):
    # Clear each line BEFORE writing it. After a line that fills the last
    # column the cursor sits in the pending-wrap state, and an EL or ED sent
    # there also erases that last character (seen in Windows Terminal: "live"
    # rendered as "liv"). The final line is kept one column short for the same
    # reason, because the leftover-lines ED below follows it directly.
    out = [SYNC_ON, HOME]
    last = len(buf) - 1
    for i, line in enumerate(buf):
        out.append(EL)
        out.append(truncate(line, cols if i < last else max(1, cols - 1)))
        if i < last:
            out.append("\n")
    # Clear any leftover lines below the buffer from previous frames
    out.append(E + "J")  # erase from cursor to end of screen
    out.append(SYNC_OFF)
    sys.stdout.write("".join(out))
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
_screen_on = False


def _enter_screen():
    """Raw keys and the alternate screen."""
    global _screen_on
    _setup_term()
    sys.stdout.write(ALT_ON + ALT_SCROLL_ON + HIDE_CUR + CLR)
    sys.stdout.flush()
    _screen_on = True


def _leave_screen():
    """Give the terminal back as it was. Safe to call again."""
    global _screen_on
    if not _screen_on:
        return
    _restore_term()
    sys.stdout.write(SHOW_CUR + ALT_SCROLL_OFF + ALT_OFF)
    sys.stdout.flush()
    _screen_on = False  # last: a failed write is tried again on exit


_suspend_asked = False


def _ask_suspend(*_args):
    """Ctrl+Z. The signal can arrive inside a write to the terminal, where a
    second one fails, so the main loop suspends between two frames."""
    global _suspend_asked
    _suspend_asked = True


def _suspend():
    """Hand the terminal to the shell, stop, take it back after `fg`."""
    global _suspend_asked
    _suspend_asked = False
    _leave_screen()
    signal.signal(signal.SIGTSTP, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTSTP)
    # Stopped here until SIGCONT.
    signal.signal(signal.SIGTSTP, _ask_suspend)
    _enter_screen()


def _install_crash_logger():
    """Write uncaught exceptions to $TMPDIR/claude-aio-monitor/monitor-crash.log.

    The alternate screen would swallow the traceback, so the hook leaves it
    first; the error and the path of the log then stay in the terminal.
    """

    def excepthook(exc_type, exc_value, tb):
        saved = None
        try:
            _leave_screen()
        except Exception:
            pass
        try:
            if ensure_data_dir(DATA_DIR):
                log_path = DATA_DIR / "monitor-crash.log"
                # Always rotate so two crashes in quick succession don't
                # silently overwrite each other (open("w") below truncates).
                # Previous crash → .log.1, current crash → .log.
                rotate_crash_log(log_path, always=True)
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write(f"monitor v{VERSION} crashed at {time.ctime()}\n")
                    f.write(f"platform: {sys.platform}, python: {sys.version}\n")
                    f.write(f"encoding: stdout={sys.stdout.encoding}, fs={sys.getfilesystemencoding()}\n")
                    f.write("\n---\n")
                    traceback.print_exception(exc_type, exc_value, tb, file=f)
                saved = log_path
        except Exception:
            pass  # never break exit on diag failure
        sys.__excepthook__(exc_type, exc_value, tb)
        if saved is not None:
            sys.stderr.write(f"The monitor crashed. Details: {saved}\n")

    sys.excepthook = excepthook


# Module-level handle for the singleton lock. MUST stay alive for the process
# lifetime — Python would otherwise GC the file object and release the lock.
_SINGLETON_LOCK_HANDLE = None


def main():
    _install_crash_logger()

    # SIGPIPE: silent exit when --list output is piped to head/less on Unix
    # (matches statusline.py + update.py for consistency).
    # NOTE: `signal` is imported at module level (line 23); do NOT add a local
    # `import signal` here — that turns `signal` into a function-scope local
    # and breaks `signal.signal(SIGTERM, ...)` later in main() on Windows.
    if sys.platform != "win32" and hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Claude AIO Monitor")
    parser.add_argument("--session", help="Session ID")
    parser.add_argument("--list", action="store_true", help="List sessions")
    parser.add_argument("--refresh", type=int, default=500, help="Refresh ms")
    args = parser.parse_args()

    args.refresh = max(100, min(60000, args.refresh))

    ensure_utf8_stdout()
    # NEW-003: --list emits diacritics from session_name / ai_title and
    # needs Windows console CP 65001 even though it skips the full TUI
    # _setup_term. The one-shot path restores the console in its own
    # finally block because it does not register the interactive atexit
    # cleanup path.
    _set_console_utf8()

    if args.list:
        try:
            cli = list_sessions()
            for s in cli:
                tag = "(stale)" if s["stale"] else "(live)"
                nm = s["session_name"] or s.get("ai_title") or "--"
                print(f"  {s['id'][:16]}  {s['model']:>8}  {nm}  {s['cwd']}  {tag}")
            for s in transcripts.list_desktop_sessions(exclude={x["id"] for x in cli}):
                tag = "(stale)" if s["stale"] else "(live)"
                nm = s["session_name"] or "--"
                print(f"  {s['id'][:16]}  {s['model']:>8}  {nm}  {s['cwd']}  {tag} [{s['origin']}]")
        finally:
            # Undo the console-wide CP65001 change so the parent shell is left
            # as found (Windows); no-op if no CP was saved / on non-Windows.
            _restore_term()
        return

    # Singleton lock — interactive monitor only. Two concurrent dashboards
    # would race on snapshot polling and corrupt the crash log; --list is
    # exempt because it is a one-shot non-interactive read.
    global _SINGLETON_LOCK_HANDLE, _modal_scroll
    if ensure_data_dir(DATA_DIR):
        _SINGLETON_LOCK_HANDLE = acquire_singleton_lock(DATA_DIR / "monitor.lock")
        if _SINGLETON_LOCK_HANDLE is None:
            sys.exit(
                "Error: another monitor (or update.py --apply) is already running.\n"
                "Quit it with q, or close its window, and start this one again.\n"
                "Do not delete the lock file: it frees itself when that program ends."
            )
        purge_data_dir(DATA_DIR)
    else:
        # FILE-IPC contract: the interactive monitor must hold the singleton
        # lock — running unlocked would race a second instance on snapshot
        # polling and corrupt the crash log. No usable data dir also means no
        # snapshots to render, so fail fast instead of degrading silently.
        sys.exit(
            f"Error: data directory unusable: {DATA_DIR}\n"
            "Check permissions/ownership — the monitor needs it for IPC "
            "snapshots and its singleton lock."
        )

    # Terminal capability checks — must run before any ANSI output
    if not sys.stdout.isatty():
        sys.exit(
            "Error: stdout is not a TTY.\n"
            "Run monitor.py directly in a terminal — do not pipe or redirect output."
        )
    if os.environ.get("TERM") == "dumb":
        sys.exit(
            "Error: dumb terminal detected (TERM=dumb).\n"
            "Use a terminal with ANSI support: Windows Terminal, iTerm2, xterm, Kitty, Alacritty."
        )

    _enter_screen()

    def cleanup(*_args):
        # Give an in-flight self-update worker a bounded moment to finish its
        # syntax check after an update before teardown (M-cross-1). The q-gate covers
        # interactive 'q'; this backstops signals and KeyboardInterrupt, which
        # bypass it.
        _join_update_worker()
        _leave_screen()

    atexit.register(cleanup)
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    if hasattr(signal, "SIGTSTP"):
        signal.signal(signal.SIGTSTP, _ask_suspend)

    sid = args.session
    sid_path = None     # transcript path when `sid` is a desktop app session
    picker_sel = None   # session id under the picker cursor
    if sid and not _SID_RE.match(sid):
        # sid failed regex — could contain ANSI escapes / control chars.
        # Sanitize + length-cap before echoing to terminal.
        print(f"Invalid session ID: {_sanitize(sid)[:64]}")
        return
    show_legend = False
    show_menu = False
    show_cost = False
    show_stats = None  # None=off, "all"/"7d"/"30d"=active period
    force_picker = False
    show_update = False
    show_pulse = False
    show_agents = False
    agents_active_only = False
    _modal_scroll = 0
    prev_modal_sig = None  # resets scroll offset when the active modal changes
    # Opt-out: CC_AIO_MON_NO_PULSE=1 disables the background Anthropic Pulse worker.
    # Mirrors CC_AIO_MON_NO_UPDATE_CHECK=1 pattern for the release checker.
    if os.environ.get("CC_AIO_MON_NO_PULSE") != "1":
        pulse.start_pulse_worker()
    _set_update_result(None)
    _render_errors = 0
    last_mt = 0
    last_snap_mt = 0  # wall-clock mtime of the session snapshot at the last data load
    last_data = None
    last_fable = None
    last_size = (0, 0)
    last_hist_mt = 0
    last_hist = []
    data_interval = args.refresh / 1000
    tick = 0.05  # 50ms tick for responsive resize
    last_data_load = float("-inf")  # monotonic timestamp of last data file read

    try:
        while True:
            if _suspend_asked:
                _suspend()
            cols, rows = shutil.get_terminal_size((80, 24))
            size_changed = (cols, rows) != last_size
            last_size = (cols, rows)
            now_mono = time.monotonic()
            since_data = now_mono - last_data_load

            # Always poll keyboard
            k = poll_key()
            if k == "q":
                if _update_thread is not None and _update_thread.is_alive():
                    # Self-update worker is mid fast-forward / syntax
                    # check: refuse to quit so we don't kill the daemon and
                    # leave the repo fast-forwarded but never integrity-checked
                    # (M-cross-1). Falls through to a normal render tick; quit
                    # works again once the worker finishes (a few seconds).
                    pass
                else:
                    break
            # ── Scroll the open modal (arrows / Page / j / k) — must precede
            #    the modal close handlers so a scroll key doesn't dismiss it ──
            elif k in _SCROLL_KEYS and (
                show_menu or show_cost or show_legend or show_agents
                or show_pulse or show_update or show_stats is not None
            ):
                _modal_scroll = _apply_scroll(_modal_scroll, k, rows)
                # Coalesce the rest of a wheel/key burst into THIS frame.
                # poll_key otherwise yields one sequence per 50ms loop, so a
                # fast wheel spin (3-15 notches queued, often arriving split on
                # SSH/tmux) scrolled one line per tick and felt stuck. Drain
                # within a short grace window, briefly waiting for in-transit
                # bytes instead of bailing on the first None.
                drain_deadline = time.monotonic() + 0.05
                drained = 0
                while drained < 512 and time.monotonic() < drain_deadline:
                    k2 = poll_key()
                    if k2 in _SCROLL_KEYS:
                        _modal_scroll = _apply_scroll(_modal_scroll, k2, rows)
                        drained += 1
                        drain_deadline = time.monotonic() + 0.02  # extend per notch
                    elif k2 is None:
                        time.sleep(0.001)  # let a split sequence finish arriving
                    else:
                        _key_pushback[0] = k2  # real non-scroll key — next poll_key returns it
                        break
            # ── Modal-specific handlers first (priority) ──
            elif (show_update and k == "a" and _get_update_result() is None
                  and _rls_snapshot()["status"] == "update"):
                _apply_update_action()
            elif show_update and k is not None:
                show_update = False
                _clear_update_result()
            elif show_stats is not None and k in ("1", "2", "3"):
                show_stats = _PERIOD_CYCLE[int(k) - 1]
            elif show_stats is not None and k is not None:
                show_stats = None
            elif show_menu and k is not None:
                # Menu modal: dispatch key or close
                if k == "r":
                    last_mt = 0
                    last_data_load = float("-inf")  # now, not at the next interval
                elif k == "s":
                    picker_sel = sid
                    sid = None
                    sid_path = None
                    force_picker = True
                    last_data = None
                    last_mt = 0
                    last_snap_mt = 0
                    last_hist_mt = 0
                    last_hist = []
                elif k == "l":
                    show_legend = True
                elif k == "t":
                    show_stats = "all"
                elif k == "u":
                    show_update = True
                elif k == "c":
                    show_cost = True
                elif k == "p":
                    show_pulse = True
                elif k == "a":
                    show_agents = True
                show_menu = False
            elif show_cost and k is not None:
                show_cost = False
            elif show_pulse and k is not None:
                show_pulse = False
            elif show_agents and k == "f":
                # In-modal filter toggle: hide finished agents ("clear board").
                agents_active_only = not agents_active_only
            elif show_agents and k is not None:
                show_agents = False
            elif show_legend and k is not None:
                show_legend = False
            # ── Global handlers ──
            elif k == "r":
                last_mt = 0
                last_data_load = float("-inf")
            elif k == "s":
                picker_sel = sid
                sid = None
                sid_path = None
                force_picker = True
                last_data = None
                last_mt = 0
                last_snap_mt = 0
                last_hist_mt = 0
                last_hist = []
            elif k == "m":
                show_menu = not show_menu
                show_legend = False
                show_stats = None
                show_update = False
                _clear_update_result()
            elif k == "l":
                show_legend = not show_legend
                show_menu = False
                show_stats = None
                show_update = False
                _clear_update_result()
            elif k == "t":
                if show_stats is not None:
                    show_stats = None
                else:
                    show_stats = "all"
                    show_legend = False
                    show_update = False
                    _clear_update_result()
            elif k == "c":
                show_cost = not show_cost
                show_menu = False
                show_legend = False
                show_stats = None
                show_update = False
                _clear_update_result()
            elif k == "u":
                show_update = not show_update
                if not show_update:
                    _clear_update_result()
                show_legend = False
                show_stats = None
                show_pulse = False
            elif k == "p":
                show_pulse = not show_pulse
                show_menu = False
                show_legend = False
                show_stats = None
                show_cost = False
                show_update = False
                _clear_update_result()
            elif k == "a":
                show_agents = not show_agents
                show_menu = False
                show_legend = False
                show_stats = None
                show_cost = False
                show_pulse = False
                show_update = False
                _clear_update_result()

            # Reset scroll whenever the active modal changes (open / switch /
            # close) so a new modal always starts at the top.
            modal_sig = (show_menu, show_cost, show_legend, show_agents,
                         show_pulse, show_update, show_stats)
            if modal_sig != prev_modal_sig:
                _modal_scroll = 0
                prev_modal_sig = modal_sig

            # Render every tick when we have data (for spinner), reload data on interval
            # An open modal must always re-render (scroll responsiveness) even
            # when there is no live session driving the gate.
            any_modal_open = (show_menu or show_cost or show_legend or show_agents
                              or show_pulse or show_update or show_stats is not None)
            need_render = (size_changed or last_data is not None or sid is None
                           or since_data >= data_interval or any_modal_open)
            if not need_render:
                time.sleep(tick)
                continue

            # Update modal
            if show_update:
                _rls_maybe_check(_RLS_OPEN_TTL)
                try:
                    flush(render_update_modal(cols, rows), cols)
                except (TypeError, ValueError, KeyError, OSError):
                    pass
                time.sleep(tick)
                continue

            # Pulse modal (no session required)
            if show_pulse:
                try:
                    flush(render_pulse_modal(cols, rows), cols)
                except (TypeError, ValueError, KeyError, OSError):
                    pass
                time.sleep(tick)
                continue

            # Stats modal can render without a session (global data)
            if show_stats is not None:
                try:
                    flush(render_stats(cols, rows, show_stats), cols)
                except (TypeError, ValueError, KeyError, OSError):
                    pass
                time.sleep(tick)
                continue

            # Auto-detect / pick session — cached so the 20Hz picker loop
            # doesn't rescan DATA_DIR every tick (audit P1-3)
            if sid is None:
                sessions = cached_list_sessions()
                desktop = transcripts.cached_desktop_sessions(exclude=[s["id"] for s in sessions])
                order = _picker_rows(sessions, desktop)
                if (len(order) == 1 and not order[0]["stale"]
                        and not force_picker):
                    sid = order[0]["id"]
                    sid_path = order[0].get("path")
                elif not order:
                    flush(render_picker([], cols, rows), cols)
                    time.sleep(tick)
                    continue
                else:
                    cur = _picker_cursor(order, picker_sel)
                    page = max(1, rows - 8)
                    if k in _SCROLL_KEYS:
                        cur = _picker_move(cur, k, len(order), page)
                        # Coalesce a wheel / key-repeat burst into this frame
                        # (same reason as the modal scroll drain above).
                        drain_deadline = time.monotonic() + 0.05
                        drained = 0
                        while drained < 512 and time.monotonic() < drain_deadline:
                            k2 = poll_key()
                            if k2 in _SCROLL_KEYS:
                                cur = _picker_move(cur, k2, len(order), page)
                                drained += 1
                                drain_deadline = time.monotonic() + 0.02
                            elif k2 is None:
                                time.sleep(0.001)
                            else:
                                _key_pushback[0] = k2
                                break
                    picker_sel = order[cur]["id"]
                    if k in ("\r", "\n"):
                        sid = order[cur]["id"]
                        sid_path = order[cur].get("path")
                        force_picker = False
                    else:
                        flush(render_picker(sessions, cols, rows, desktop, picker_sel), cols)
                        time.sleep(tick)
                        continue

            # Load state (only on data interval, not resize)
            if since_data >= data_interval:
                last_data_load = now_mono
                last_fable = read_fable_weekly()
                jp = DATA_DIR / f"{sid}.json"
                try:
                    mt = jp.stat().st_mtime
                except OSError:
                    mt = 0
                last_snap_mt = mt
                if sid_path is not None and mt > 0:
                    # A statusline snapshot appeared (e.g. --session started
                    # before the CLI's first event): it beats the estimate.
                    sid_path = None
                    last_data = None
                    last_mt = 0
                elif sid_path is None and mt == 0:
                    # --session with a desktop app session id: find its transcript.
                    for s in transcripts.cached_desktop_sessions(exclude=[]):
                        if s["id"] == sid:
                            sid_path = s["path"]
                            break

                if sid_path is not None:
                    _refresh_desktop_limits()
                    res = transcripts.load_desktop_state(sid, sid_path)
                    if res:
                        last_data, last_hist = res
                elif mt != last_mt or last_data is None:
                    d = load_state(sid)
                    if d:
                        last_data = d
                        last_mt = mt
                    elif mt == 0:
                        last_mt = 0

            if last_data is None:
                # A desktop transcript is still being read (large files are
                # caught up in steps) — say so instead of "Waiting for...".
                flush(render_picker([], cols, rows, loading=sid_path is not None), cols)
                time.sleep(tick)
                continue

            if sid_path is not None:
                # Desktop session: staleness follows the transcript's mtime.
                upd = _snapshot_mtime(last_data)
                is_stale = (upd is not None and (time.time() - upd) > transcripts.STALE_THRESHOLD
                            and sid not in transcripts.live_session_ids())
            else:
                # Only reload history when file has changed
                try:
                    hmt = (DATA_DIR / f"{sid}.jsonl").stat().st_mtime
                except OSError:
                    hmt = 0
                if hmt != last_hist_mt:
                    # Always replace (even []) so BRN/CTR don't stay stale when jsonl is cleared/truncated
                    last_hist = load_history(sid)
                    last_hist_mt = hmt
                is_stale = _cli_session_stale(sid, last_snap_mt, time.time())
            # A-P2-1: release-check trigger lives in the event loop, not in
            # render_frame. _rls_maybe_check is rate-limited internally
            # (_RLS_TTL) so per-tick invocation here is cheap.
            _rls_maybe_check()
            limits = cached_freshest_rate_limits(last_data.get("rate_limits"))
            limits_mt = cached_rate_limits_mtime()
            if sid_path is not None:
                limits, limits_mt = _desktop_limits(limits, limits_mt)
            try:
                flush(
                    render_frame(
                        last_data, last_hist, cols, rows,
                        show_legend, show_menu, show_cost, stale=is_stale,
                        show_agents=show_agents, agents_active_only=agents_active_only,
                        rate_limits=limits, rate_limits_mtime=limits_mt,
                        fable=last_fable,
                    ),
                    cols,
                )
            except (TypeError, ValueError, KeyError, AttributeError, ZeroDivisionError, OverflowError, OSError) as e:
                _render_errors += 1
                if _render_errors <= 3:
                    sys.stderr.write(f"render error #{_render_errors}: {e}\n")

            time.sleep(tick)

    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
