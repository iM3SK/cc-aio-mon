#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit tests for statusline.py — stdlib only, no pytest required.

Run:
    python -m unittest tests.test_statusline
    # or directly:
    python tests/test_statusline.py
"""

import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tests  # noqa: F401  (private temp folder: before the modules under test)

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

import shared
from shared import (
    _ANSI_RE,
    C_RED,
    C_GRN,
    C_YEL,
    C_DIM,
    C_LABEL,
    C_MONEY,
    STALE_DIM_SEC,
    WARN_BRN,
)

from statusline import (
    _get_terminal_width,
    seg_model,
    seg_ctx,
    seg_5hl,
    seg_7dl,
    seg_cost,
    seg_brn,
    build_line,
    _last_known_rate_limits_at,
    seg_fable,
    seg_cache,
)
import statusline

# ---------------------------------------------------------------------------
# Shared helpers (canonical home: tests/_helpers.py)
# ---------------------------------------------------------------------------
from tests._helpers import _vlen, _full_data


class TestGetTerminalWidth(unittest.TestCase):

    def test_columns_env_override(self):
        import os
        old = os.environ.get("COLUMNS")
        try:
            os.environ["COLUMNS"] = "999"
            self.assertEqual(_get_terminal_width(), 999)
        finally:
            if old is None:
                os.environ.pop("COLUMNS", None)
            else:
                os.environ["COLUMNS"] = old

    def test_fallback_returns_positive(self):
        import os
        old = os.environ.get("COLUMNS")
        try:
            os.environ.pop("COLUMNS", None)
            w = _get_terminal_width(fallback=123)
            self.assertGreater(w, 0)
        finally:
            if old is not None:
                os.environ["COLUMNS"] = old

    def test_fallback_value_used(self):
        import os
        old = os.environ.get("COLUMNS")
        try:
            os.environ.pop("COLUMNS", None)
            # In piped test context, may hit fallback or actual terminal
            w = _get_terminal_width(fallback=77)
            self.assertGreater(w, 0)
        finally:
            if old is not None:
                os.environ["COLUMNS"] = old


# ---------------------------------------------------------------------------
# Segment builders
# ---------------------------------------------------------------------------
class TestSegModel(unittest.TestCase):

    def test_renders_display_name_with_consistent_vlen(self):
        text, vl = seg_model(_full_data())
        self.assertEqual(vl, _vlen(text))
        self.assertIn("Opus 4", _ANSI_RE.sub("", text))

    def test_strips_context_suffix(self):
        d = _full_data(model={"display_name": "Opus 4 (1M context)"})
        text, vl = seg_model(d)
        plain = _ANSI_RE.sub("", text)
        self.assertNotIn("1M context", plain)
        self.assertIn("Opus 4", plain)

    def test_empty_model(self):
        self.assertIsNone(seg_model({"model": {}}))
        line = _ANSI_RE.sub("", build_line({"model": {}, "context_window": {"used_percentage": 42}}, 200))
        self.assertTrue(line.startswith("CTX 42%"), line)


class TestSegCtx(unittest.TestCase):

    def test_renders_ctx_pct_with_token_count(self):
        text, vl = seg_ctx(_full_data())
        self.assertEqual(vl, _vlen(text))
        plain = _ANSI_RE.sub("", text)
        self.assertIn("CTX", plain)
        self.assertIn("42%", plain)

    def test_no_total(self):
        d = _full_data()
        d["context_window"]["context_window_size"] = 0
        text, vl = seg_ctx(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("42%", plain)
        self.assertNotIn("/", plain)  # no token count without total

    def test_pct_clamped_above_100(self):
        # F-25: upstream may send used_percentage > 100 (e.g. 210k/200k);
        # seg_ctx must clamp to 100 so the displayed percentage is never > 100%.
        d = _full_data()
        d["context_window"]["used_percentage"] = 105
        text, vl = seg_ctx(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("100%", plain)
        self.assertNotIn("105%", plain)

    def test_pct_clamped_below_0(self):
        # F-25: negative values (e.g. malformed upstream data) clamp to 0%.
        d = _full_data()
        d["context_window"]["used_percentage"] = -5
        text, vl = seg_ctx(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("0%", plain)
        self.assertNotIn("-5%", plain)


class TestSegCtxTokens(unittest.TestCase):

    # Issue #140: Claude Code v2.1.336+ on a 1M model, auto-compact window 400k.
    ISSUE_140 = {"total_input_tokens": 60256, "total_output_tokens": 16,
                 "context_window_size": 1000000, "used_percentage": 15,
                 "remaining_percentage": 85,
                 "current_usage": {"input_tokens": 2, "output_tokens": 16,
                                   "cache_creation_input_tokens": 510,
                                   "cache_read_input_tokens": 59744}}

    def test_issue_140_shows_tokens_in_context(self):
        text, vl = seg_ctx({"context_window": self.ISSUE_140})
        self.assertEqual(_ANSI_RE.sub("", text), "CTX 15% 60.3k/1M")
        self.assertEqual(vl, _vlen(text))

    def test_older_claude_code_without_usage_keeps_percentage_estimate(self):
        text, _ = seg_ctx({"context_window": {"used_percentage": 42, "context_window_size": 200000}})
        self.assertEqual(_ANSI_RE.sub("", text), "CTX 42% 84.0k/200k")


class TestSeg5hl(unittest.TestCase):

    def test_renders_5hl_label_with_consistent_vlen(self):
        text, vl = seg_5hl(_full_data())
        self.assertEqual(vl, _vlen(text))
        self.assertIn("5HL", _ANSI_RE.sub("", text))

    def test_low_usage_green(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["used_percentage"] = 20
        text, _ = seg_5hl(d)
        self.assertIn(C_GRN, text)
        self.assertNotIn(C_YEL, text)

    def test_mid_usage_yellow(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["used_percentage"] = 55
        text, _ = seg_5hl(d)
        self.assertIn(C_YEL, text)

    def test_high_usage_red(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["used_percentage"] = 85
        text, _ = seg_5hl(d)
        self.assertIn(C_RED, text)

    def test_no_rate_limits(self):
        self.assertIsNone(seg_5hl({"rate_limits": None}))
        self.assertIsNone(seg_5hl({}))

    def test_expired_resets_at(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["resets_at"] = 1000  # far in the past
        text, vl = seg_5hl(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("0%", plain)
        self.assertNotIn("\u2192", plain)  # no arrow when expired

    def test_future_resets_shows_countdown(self):
        # T-P2-1: freeze time so test setup and seg_5hl observe the same
        # epoch; otherwise sub-second race between time.time() here and
        # time.time() inside seg_5hl can flip "2h" \u2192 "1h 59m" intermittently.
        FROZEN = 1_700_000_000.0
        with patch("statusline.time.time", return_value=FROZEN):
            d = _full_data()
            d["rate_limits"]["five_hour"]["resets_at"] = FROZEN + 7260  # ~2h 1m
            text, vl = seg_5hl(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("\u2192", plain)
        self.assertIn("2h", plain)
        self.assertEqual(vl, _vlen(text))

    def test_stale_fallback_is_dim_with_tilde(self):
        # A last-known value older than STALE_DIM_SEC follows the FBL rule.
        d = _full_data()
        d["rate_limits"]["five_hour"]["used_percentage"] = 20
        text, vl = seg_5hl(d, age_s=STALE_DIM_SEC + 1)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("~20%", plain)
        self.assertTrue(text.startswith(C_DIM))
        self.assertNotIn(C_YEL, text)
        self.assertEqual(vl, _vlen(text))

    def test_recent_fallback_keeps_color(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["used_percentage"] = 20
        for age in (None, 0, STALE_DIM_SEC):
            text, _ = seg_5hl(d, age_s=age)
            self.assertTrue(text.startswith(C_LABEL), age)
            self.assertIn(C_GRN, text, age)
            self.assertNotIn("~", _ANSI_RE.sub("", text))

    def test_absent_resets_at_no_arrow(self):
        d = _full_data()
        d["rate_limits"]["five_hour"].pop("resets_at", None)
        text, _ = seg_5hl(d)
        self.assertNotIn("\u2192", _ANSI_RE.sub("", text))

    def test_string_resets_at_handled(self):
        d = _full_data()
        d["rate_limits"]["five_hour"]["resets_at"] = str(int(time.time()) + 3600)
        text, _ = seg_5hl(d)
        self.assertIn("\u2192", _ANSI_RE.sub("", text))


class TestSeg7dl(unittest.TestCase):

    def test_renders_7dl_label_with_consistent_vlen(self):
        text, vl = seg_7dl(_full_data())
        self.assertEqual(vl, _vlen(text))
        self.assertIn("7DL", _ANSI_RE.sub("", text))

    def test_low_usage_green(self):
        d = _full_data()
        d["rate_limits"]["seven_day"]["used_percentage"] = 10
        text, _ = seg_7dl(d)
        self.assertTrue(text.startswith(C_LABEL))
        self.assertIn(C_GRN, text)
        self.assertNotIn(C_YEL, text)

    def test_none(self):
        self.assertIsNone(seg_7dl({}))

    def test_future_resets_shows_countdown(self):
        # T-P2-1: freeze time (see comment in TestSeg5hl with same name).
        FROZEN = 1_700_000_000.0
        with patch("statusline.time.time", return_value=FROZEN):
            d = _full_data()
            d["rate_limits"]["seven_day"]["resets_at"] = FROZEN + 86400 * 6 + 3600 * 12
            text, vl = seg_7dl(d)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("\u2192", plain)
        self.assertIn("6d", plain)
        self.assertEqual(vl, _vlen(text))

    def test_expired_no_arrow(self):
        d = _full_data()
        d["rate_limits"]["seven_day"]["resets_at"] = 1000
        text, _ = seg_7dl(d)
        self.assertNotIn("\u2192", _ANSI_RE.sub("", text))


class TestSegCost(unittest.TestCase):

    def test_renders_cst_label_with_dollar_amount(self):
        text, vl = seg_cost(_full_data())
        self.assertEqual(vl, _vlen(text))
        self.assertIn("CST", _ANSI_RE.sub("", text))
        self.assertIn("1.23", _ANSI_RE.sub("", text))

    def test_amount_is_money_colored(self):
        text, _ = seg_cost(_full_data())
        self.assertIn(C_MONEY, text)

    def test_zero_cost(self):
        d = _full_data()
        d["cost"]["total_cost_usd"] = 0
        text, width = seg_cost(d)
        self.assertIn("0.00 $", text)
        self.assertEqual(width, _vlen(text))

    def test_missing_cost(self):
        text, width = seg_cost({})
        self.assertIn("n/a", text)
        self.assertEqual(width, _vlen(text))


class TestSegBrn(unittest.TestCase):

    def test_renders_brn_label_with_consistent_vlen(self):
        text, vl = seg_brn(0.0512)
        self.assertEqual(vl, _vlen(text))
        self.assertIn("BRN", _ANSI_RE.sub("", text))

    def test_below_warn_is_green(self):
        text, _ = seg_brn(0.05)
        self.assertIn(C_GRN, text)

    def test_above_warn_is_yellow(self):
        text, _ = seg_brn(WARN_BRN + 0.01)
        self.assertIn(C_YEL, text)

    def test_none(self):
        self.assertIsNone(seg_brn(None))

    def test_zero(self):
        self.assertIsNone(seg_brn(0))


# ---------------------------------------------------------------------------
# build_line
# ---------------------------------------------------------------------------
class TestBuildLine(unittest.TestCase):

    def test_basic_output(self):
        line = build_line(_full_data(), 120)
        self.assertIsNotNone(line)
        self.assertGreater(len(line), 0)

    def test_visual_width_fits_cols(self):
        # Line should not exceed terminal width
        for cols in (120, 200, 300):
            line = build_line(_full_data(), cols)
            vl = _vlen(line)
            self.assertLessEqual(vl, cols, f"cols={cols}, got vl={vl}")

    def test_narrow_no_right_segments_shorter_than_cols(self):
        # When all right segments dropped, line is shorter — EL fills the rest
        line = build_line(_full_data(), 80)
        vl = _vlen(line)
        self.assertLessEqual(vl, 80)

    def test_narrow_drops_right_segments(self):
        wide = build_line(_full_data(), 200)
        narrow = build_line(_full_data(), 40)
        # Narrow should have fewer segments
        self.assertGreater(_vlen(wide), _vlen(narrow))

    def test_narrow_width_fits_and_has_content(self):
        # Very narrow width (20 cols): must still produce non-empty line that fits
        line = build_line(_full_data(), 20)
        self.assertIsNotNone(line)
        self.assertGreater(len(line), 0)
        self.assertLessEqual(_vlen(line), 20)
        # Must contain at least one visible character after ANSI stripping
        visible = _ANSI_RE.sub("", line).strip()
        self.assertGreater(len(visible), 0)

    def test_empty_data_graceful(self):
        line = build_line({}, 80)
        # With empty data: no crash, returns valid string fitting cols
        self.assertIsNotNone(line)
        self.assertIsInstance(line, str)
        self.assertLessEqual(_vlen(line), 80)


# ---------------------------------------------------------------------------
# Rate-limit fallback (CC sends rate_limits only intermittently)
# ---------------------------------------------------------------------------
class TestLastKnownRateLimits(unittest.TestCase):
    """Fallback used when the current CC event omits rate_limits."""

    def test_history_hit_returns_most_recent(self):
        hist = [
            {"rate_limits": {"five_hour": {"used_percentage": 1}}},
            {"rate_limits": {"five_hour": {"used_percentage": 9}}},  # newer
        ]
        self.assertEqual(
            _last_known_rate_limits_at(hist)[0],
            {"five_hour": {"used_percentage": 9}},
        )

    def test_history_skips_entries_without_rate_limits(self):
        hist = [
            {"rate_limits": {"seven_day": {"used_percentage": 5}}},
            {"cost": {"total_cost_usd": 1}},  # newer, no rate_limits
        ]
        self.assertEqual(
            _last_known_rate_limits_at(hist)[0],
            {"seven_day": {"used_percentage": 5}},
        )

    def test_snapshot_fallback_when_history_empty(self):
        import json, tempfile, pathlib, statusline
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "snaptest.json").write_text(
                json.dumps({
                    "rate_limits": {"seven_day": {"used_percentage": 5}},
                    "_schema_version": shared.SCHEMA_VERSION,
                }),
                encoding="utf-8",
            )
            with patch.object(statusline, "DATA_DIR", d):
                self.assertEqual(
                    _last_known_rate_limits_at([])[0],
                    {"seven_day": {"used_percentage": 5}},
                )

    def test_reserved_sid_snapshot_ignored(self):
        import json, tempfile, pathlib, statusline
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "stats.json").write_text(
                json.dumps({"rate_limits": {"five_hour": {"used_percentage": 7}}}),
                encoding="utf-8",
            )
            with patch.object(statusline, "DATA_DIR", d):
                self.assertIsNone(_last_known_rate_limits_at([])[0])

    def test_none_when_nothing_available(self):
        import tempfile, pathlib, statusline
        with tempfile.TemporaryDirectory() as td:
            with patch.object(statusline, "DATA_DIR", pathlib.Path(td)):
                self.assertIsNone(_last_known_rate_limits_at([])[0])

    def test_history_skips_newer_schema_version(self):
        # F-17: history entries tagged with _schema_version > SCHEMA_VERSION
        # must be skipped; fall through to an older (acceptable) entry.
        hist = [
            {"rate_limits": {"five_hour": {"used_percentage": 3}},
             "_schema_version": shared.SCHEMA_VERSION},          # acceptable
            {"rate_limits": {"five_hour": {"used_percentage": 9}},
             "_schema_version": shared.SCHEMA_VERSION + 1},      # too new — skip
        ]
        result = _last_known_rate_limits_at(hist)[0]
        self.assertIsNotNone(result)
        self.assertEqual(result["five_hour"]["used_percentage"], 3)

    def test_history_accepts_current_schema_version(self):
        # F-17: entries tagged with exactly SCHEMA_VERSION are accepted.
        hist = [
            {"rate_limits": {"five_hour": {"used_percentage": 7}},
             "_schema_version": shared.SCHEMA_VERSION},
        ]
        result = _last_known_rate_limits_at(hist)[0]
        self.assertEqual(result, {"five_hour": {"used_percentage": 7}})

    def test_history_accepts_missing_schema_version(self):
        # F-17: entries without _schema_version (pre-versioning) are accepted.
        hist = [
            {"rate_limits": {"five_hour": {"used_percentage": 4}}},
        ]
        result = _last_known_rate_limits_at(hist)[0]
        self.assertEqual(result, {"five_hour": {"used_percentage": 4}})

    def test_history_all_newer_schema_falls_through_to_none(self):
        # F-17: if all history entries are from a newer build, fall through to
        # the snapshot branch; with empty DATA_DIR we expect None.
        import tempfile, pathlib, statusline
        hist = [
            {"rate_limits": {"five_hour": {"used_percentage": 9}},
             "_schema_version": shared.SCHEMA_VERSION + 1},
        ]
        with tempfile.TemporaryDirectory() as td:
            with patch.object(statusline, "DATA_DIR", pathlib.Path(td)):
                self.assertIsNone(_last_known_rate_limits_at(hist)[0])

    def test_at_returns_history_row_time(self):
        import tempfile, pathlib, statusline
        t = time.time() - 10
        hist = [{"rate_limits": {"five_hour": {"used_percentage": 9}}, "t": t}]
        with tempfile.TemporaryDirectory() as td:
            with patch.object(statusline, "DATA_DIR", pathlib.Path(td)):
                self.assertEqual(
                    _last_known_rate_limits_at(hist),
                    ({"five_hour": {"used_percentage": 9}}, t),
                )

    def test_at_unknown_time_is_none_not_epoch(self):
        # A row without a usable "t" must not read as 50 years old.
        for row in ({}, {"t": "x"}, {"t": -1}):
            hist = [{"rate_limits": {"five_hour": {"used_percentage": 9}}, **row}]
            self.assertIsNone(_last_known_rate_limits_at(hist)[1], row)

    def test_at_snapshot_uses_file_mtime(self):
        import json, tempfile, pathlib, statusline
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            f = d / "snaptest.json"
            f.write_text(json.dumps({"rate_limits": {"seven_day": {"used_percentage": 5}}}),
                         encoding="utf-8")
            os.utime(f, (1_700_000_100, 1_700_000_100))
            with patch.object(statusline, "DATA_DIR", d):
                rl, t = _last_known_rate_limits_at([])
        self.assertEqual(rl, {"seven_day": {"used_percentage": 5}})
        self.assertEqual(t, {"seven_day": 1_700_000_100})

    def _hist_and_snapshot(self, hist_age, snap_age):
        import json, tempfile, pathlib, statusline
        now = time.time()
        hist = [{"rate_limits": {"five_hour": {"used_percentage": 3}}, "t": now - hist_age}]
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        d = pathlib.Path(td.name)
        f = d / "othersession.json"
        f.write_text(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 9}}}),
                     encoding="utf-8")
        os.utime(f, (now - snap_age, now - snap_age))
        with patch.object(statusline, "DATA_DIR", d):
            return _last_known_rate_limits_at(hist)

    def test_at_stale_own_history_yields_to_fresher_snapshot(self):
        # Limits are per account: an idle session must not dim 5HL while another
        # session already wrote a fresh value.
        rl, _ = self._hist_and_snapshot(hist_age=STALE_DIM_SEC + 600, snap_age=60)
        self.assertEqual(rl["five_hour"]["used_percentage"], 9)

    def test_at_fresh_own_history_wins_without_scan(self):
        rl, _ = self._hist_and_snapshot(hist_age=60, snap_age=5)
        self.assertEqual(rl["five_hour"]["used_percentage"], 3)

    def test_at_stale_own_history_kept_when_snapshots_older(self):
        rl, _ = self._hist_and_snapshot(hist_age=STALE_DIM_SEC + 600, snap_age=STALE_DIM_SEC + 900)
        self.assertEqual(rl["five_hour"]["used_percentage"], 3)

    def test_at_nothing_available(self):
        import tempfile, pathlib, statusline
        with tempfile.TemporaryDirectory() as td:
            with patch.object(statusline, "DATA_DIR", pathlib.Path(td)):
                self.assertEqual(_last_known_rate_limits_at([]), (None, None))


# ---------------------------------------------------------------------------
# Fixed-range bars (BRN/CTR/CST)
# ---------------------------------------------------------------------------
class TestWriteSharedState(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib
        self.tmpdir = tempfile.mkdtemp()
        self._base = pathlib.Path(self.tmpdir) / "claude-aio-monitor"
        import statusline
        self._orig_data_dir = statusline.DATA_DIR
        statusline.DATA_DIR = self._base

    def tearDown(self):
        import shutil, statusline
        statusline.DATA_DIR = self._orig_data_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_creates_snapshot_and_history(self):
        import json
        from statusline import write_shared_state
        data = {"session_id": "test123", "cost": {"total_cost_usd": 1.5}}
        write_shared_state(data)
        snap = self._base / "test123.json"
        hist = self._base / "test123.jsonl"
        self.assertTrue(snap.exists())
        self.assertTrue(hist.exists())
        loaded = json.loads(snap.read_text(encoding="utf-8"))
        self.assertEqual(loaded["session_id"], "test123")

    def test_history_appends(self):
        from statusline import write_shared_state
        data = {"session_id": "test456", "cost": {"total_cost_usd": 1.0}}
        write_shared_state(data)
        write_shared_state(data)
        hist = self._base / "test456.jsonl"
        lines = hist.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)

    def test_invalid_session_id_uses_default(self):
        from statusline import write_shared_state
        data = {"session_id": "../evil", "cost": {"total_cost_usd": 0}}
        write_shared_state(data)
        snap = self._base / "default.json"
        self.assertTrue(snap.exists())

    def test_snapshot_contains_schema_version(self):
        import json
        from statusline import write_shared_state
        data = {"session_id": "schematest", "cost": {"total_cost_usd": 0.5}}
        write_shared_state(data)
        snap = self._base / "schematest.json"
        self.assertTrue(snap.exists(), "snapshot file must be written")
        loaded = json.loads(snap.read_text(encoding="utf-8"))
        self.assertIn("_schema_version", loaded)
        self.assertEqual(loaded["_schema_version"], shared.SCHEMA_VERSION)
        # JSONL history line must also carry _schema_version
        hist = self._base / "schematest.jsonl"
        self.assertTrue(hist.exists(), "history file must be written")
        first_line = hist.read_text(encoding="utf-8").strip().splitlines()[0]
        entry = json.loads(first_line)
        self.assertIn("_schema_version", entry)
        self.assertEqual(entry["_schema_version"], shared.SCHEMA_VERSION)

    def test_snapshot_failure_skips_history_append(self):
        """Alignment guard: if the snapshot write fails, history must NOT be
        appended — otherwise calc_rates would read a fresh JSONL line against a
        stale snapshot and skew BRN/CTR. statusline.py:309-311."""
        import statusline
        from statusline import write_shared_state
        data = {"session_id": "alignfail", "cost": {"total_cost_usd": 2.0}}
        with patch.object(statusline, "atomic_write_text", return_value=False):
            write_shared_state(data)
        hist = self._base / "alignfail.jsonl"
        self.assertFalse(
            hist.exists(),
            "history JSONL must not be created when the snapshot write fails",
        )


class TestTrimHistory(unittest.TestCase):

    def test_trims_when_over_limit(self):
        import tempfile, pathlib
        from statusline import _trim_history, HISTORY_TRIM_TO
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                          delete=False, encoding="utf-8")
        lines = [f'{{"i": {i}}}' for i in range(HISTORY_TRIM_TO + 500)]
        tmp.write("\n".join(lines) + "\n")
        tmp.close()
        p = pathlib.Path(tmp.name)
        _trim_history(p)
        result = p.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(result), HISTORY_TRIM_TO)
        p.unlink()

    def test_trim_drops_malformed_lines(self):
        # FILE-IPC "Trim Policy": lines that fail json.loads() are dropped
        # during trim so a torn write cannot survive rewrites forever.
        import json, tempfile, pathlib
        from statusline import _trim_history, HISTORY_TRIM_TO
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                          delete=False, encoding="utf-8")
        lines = [f'{{"i": {i}}}' for i in range(HISTORY_TRIM_TO + 10)]
        lines[-5] = '{"torn": '  # malformed line inside the kept tail
        tmp.write("\n".join(lines) + "\n")
        tmp.close()
        p = pathlib.Path(tmp.name)
        _trim_history(p)
        result = p.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(result), HISTORY_TRIM_TO - 1)
        for ln in result:
            json.loads(ln)  # every surviving line is valid JSON
        p.unlink()

    def test_trims_file_over_read_cap_with_long_lines(self):
        # F-035: lines of ~3 KiB push the file past HISTORY_READ_MAX before it
        # reaches HISTORY_TRIM_TO lines; the trim must still shrink it.
        import json, tempfile, pathlib
        from statusline import _trim_history, MAX_FILE_SIZE
        from shared import HISTORY_READ_MAX
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                          delete=False, encoding="utf-8")
        pad = "x" * 3000
        lines = [json.dumps({"i": i, "pad": pad}) for i in range(800)]
        tmp.write("\n".join(lines) + "\n")
        tmp.close()
        p = pathlib.Path(tmp.name)
        try:
            self.assertGreater(p.stat().st_size, HISTORY_READ_MAX)
            _trim_history(p)
            self.assertLessEqual(p.stat().st_size, MAX_FILE_SIZE // 2)
            result = p.read_text(encoding="utf-8").strip().splitlines()
            self.assertGreater(len(result), 0)
            self.assertEqual(json.loads(result[-1])["i"], 799)
            for ln in result:
                json.loads(ln)
        finally:
            p.unlink()

    def test_small_file_under_limits_is_not_rewritten(self):
        import tempfile, pathlib
        from statusline import _trim_history
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                          delete=False, encoding="utf-8")
        tmp.write('{"i": 1}\n{"torn": \n')
        tmp.close()
        p = pathlib.Path(tmp.name)
        try:
            _trim_history(p)
            self.assertEqual(p.read_text(encoding="utf-8"), '{"i": 1}\n{"torn": \n')
        finally:
            p.unlink()

    def test_trim_drops_recursionerror_lines(self):
        import json, tempfile, pathlib
        from statusline import _trim_history, HISTORY_TRIM_TO
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl",
                                          delete=False, encoding="utf-8")
        lines = [f'{{"i": {i}}}' for i in range(HISTORY_TRIM_TO + 10)]
        lines[-5] = '{"deep": true}'
        tmp.write("\n".join(lines) + "\n")
        tmp.close()
        p = pathlib.Path(tmp.name)
        orig_loads = json.loads

        def flaky_loads(raw):
            if raw == '{"deep": true}':
                raise RecursionError("json depth")
            return orig_loads(raw)

        try:
            with patch("statusline.json.loads", side_effect=flaky_loads):
                _trim_history(p)
            result = p.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(result), HISTORY_TRIM_TO - 1)
            self.assertNotIn('{"deep": true}', result)
        finally:
            p.unlink()


class TestTrimKeepsCrossSessionCost(unittest.TestCase):
    """TDY / WEK of a history trimmed as it grows match the untrimmed one."""

    def _entries(self, days, per_day, first_cost=0.0):
        from datetime import datetime, timedelta
        noon = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        cost = first_cost
        for back in days:
            start = (noon - timedelta(days=back)).timestamp()
            for i in range(per_day):
                cost += 0.05
                yield {"session_id": "wk", "_schema_version": 1, "pad": "x" * 1500,
                       "context_window": {"used_percentage": 20.0},
                       "cost": {"total_cost_usd": round(cost, 2)}, "t": start + i * 0.05}

    def _totals(self, days, per_day):
        import json, pathlib, tempfile
        import monitor, statusline
        got = []
        for trim in (False, True):
            with tempfile.TemporaryDirectory() as td:
                f = pathlib.Path(td) / "wk.jsonl"
                buf, size, trims = [], 0, 0
                for e in self._entries(days, per_day):
                    buf.append(json.dumps(e) + "\n")
                    size += len(buf[-1])
                    if trim and size > statusline.MAX_FILE_SIZE:
                        f.write_text("".join(buf), encoding="utf-8")
                        statusline._trim_history(f)
                        self.assertLessEqual(f.stat().st_size, statusline.MAX_FILE_SIZE // 2)
                        buf = f.read_text(encoding="utf-8").splitlines(True)
                        size, trims = f.stat().st_size, trims + 1
                f.write_text("".join(buf), encoding="utf-8")
                self.assertEqual(trims > 1, trim)
                with patch.object(monitor, "DATA_DIR", pathlib.Path(td)):
                    got.append(monitor.calc_cross_session_costs())
                    if trim:
                        rates = monitor.load_history("wk", 5000)
                        self.assertFalse([e for e in rates if e.get("_daily")])
        return got

    def test_week_of_events(self):
        plain, trimmed = self._totals(range(9, -1, -1), 250)
        self.assertAlmostEqual(trimmed[0], plain[0])
        self.assertAlmostEqual(trimmed[1], plain[1])
        self.assertGreater(plain[1], plain[0])

    def test_session_resumed_after_a_long_pause(self):
        plain, trimmed = self._totals((30, 20, 3, 0), 600)
        self.assertAlmostEqual(trimmed[0], plain[0])
        self.assertAlmostEqual(trimmed[1], plain[1])


# ---------------------------------------------------------------------------
# _load_history_for_rates
# ---------------------------------------------------------------------------
class TestLoadHistoryForRates(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib, statusline
        self.tmpdir = tempfile.mkdtemp()
        self._orig_dir = statusline.DATA_DIR
        statusline.DATA_DIR = pathlib.Path(self.tmpdir)

    def tearDown(self):
        import shutil, statusline
        statusline.DATA_DIR = self._orig_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_file_returns_empty(self):
        from statusline import _load_history_for_rates
        self.assertEqual(_load_history_for_rates("nonexistent"), [])

    def test_valid_jsonl_returns_entries(self):
        import json, pathlib, statusline
        from statusline import _load_history_for_rates
        p = pathlib.Path(statusline.DATA_DIR) / "sess1.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"i": i, "t": 1000 + i}) for i in range(5)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = _load_history_for_rates("sess1", n=120)
        self.assertEqual(len(result), 5)
        self.assertEqual(result[0]["i"], 0)

    def test_tail_n_limits_entries(self):
        import json, pathlib, statusline
        from statusline import _load_history_for_rates
        p = pathlib.Path(statusline.DATA_DIR) / "sess2.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"i": i}) for i in range(20)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = _load_history_for_rates("sess2", n=5)
        self.assertEqual(len(result), 5)
        self.assertEqual(result[0]["i"], 15)  # last 5 entries

    def test_corrupt_lines_skipped(self):
        import json, pathlib, statusline
        from statusline import _load_history_for_rates
        p = pathlib.Path(statusline.DATA_DIR) / "sess3.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        content = 'not json\n{"i": 1}\n{bad\n{"i": 2}\n'
        p.write_text(content, encoding="utf-8")
        result = _load_history_for_rates("sess3")
        self.assertEqual(len(result), 2)


# ---------------------------------------------------------------------------
# calc_cross_session_costs
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# TestListSessions — monitor.list_sessions
# ---------------------------------------------------------------------------
class TestWriteSharedStateReservedSid(unittest.TestCase):

    def setUp(self):
        import statusline
        self._tmpdir = tempfile.mkdtemp()
        self._base = pathlib.Path(self._tmpdir) / "claude-aio-monitor"
        self._orig_data_dir = statusline.DATA_DIR
        statusline.DATA_DIR = self._base

    def tearDown(self):
        import shutil, statusline
        statusline.DATA_DIR = self._orig_data_dir
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _make_data(self, sid):
        return {
            "session_id": sid,
            "model": {"id": "x", "display_name": "x"},
            "cost": {"total_cost_usd": 0, "total_duration_ms": 0},
        }

    def test_reserved_sid_pulse_not_written(self):
        from statusline import write_shared_state
        write_shared_state(self._make_data("pulse"))
        self.assertFalse((self._base / "pulse.json").exists())

    def test_reserved_sid_rls_not_written(self):
        from statusline import write_shared_state
        write_shared_state(self._make_data("rls"))
        self.assertFalse((self._base / "rls.json").exists())

    def test_reserved_sid_stats_not_written(self):
        from statusline import write_shared_state
        write_shared_state(self._make_data("stats"))
        self.assertFalse((self._base / "stats.json").exists())


# ---------------------------------------------------------------------------
# TestListSessionsPurgesOrphan — no display_name + age > 1h → purge
# ---------------------------------------------------------------------------


class TestStatuslineMainE2E(unittest.TestCase):
    """Audit P1-10: end-to-end smoke test of statusline.main pipeline
    (stdin -> JSON -> build_line -> write_shared_state -> stdout).

    Component-level tests cover each step in isolation, but the integration
    path (does main() actually wire them?) wasn't asserted before v1.11.2.
    """

    def setUp(self):
        import statusline
        self._tmpdir = tempfile.mkdtemp()
        self._base = pathlib.Path(self._tmpdir) / "claude-aio-monitor"
        self._orig_data_dir = statusline.DATA_DIR
        statusline.DATA_DIR = self._base

    def tearDown(self):
        import shutil, statusline
        statusline.DATA_DIR = self._orig_data_dir
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @staticmethod
    def _fake_stdin(payload_bytes):
        """Build a stdin stand-in exposing .buffer.read() returning bytes.

        NEW-002 fix switched statusline.main() to read via
        `sys.stdin.buffer.read()` for encoding independence; tests need a
        binary-capable mock instead of StringIO.
        """
        import io
        from types import SimpleNamespace
        return SimpleNamespace(buffer=io.BytesIO(payload_bytes))

    def test_main_writes_snapshot_and_prints_line(self):
        import io, json as _json
        import statusline as _sl
        sid = "smoketest"
        payload = {
            "session_id": sid,
            "model": {"id": "claude-opus-4-5", "display_name": "Opus 4.5"},
            "cost": {
                "total_cost_usd": 1.23,
                "total_duration_ms": 60000,
                "total_lines_added": 0,
                "total_lines_removed": 0,
            },
        }
        fake_stdin = self._fake_stdin(_json.dumps(payload).encode("utf-8"))
        fake_stdout = io.StringIO()
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", fake_stdout), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None):
            _sl.main()
        # Snapshot file was written
        snap = self._base / f"{sid}.json"
        self.assertTrue(snap.exists(), "main() must persist snapshot via write_shared_state")
        parsed = _json.loads(snap.read_text(encoding="utf-8"))
        self.assertEqual(parsed["session_id"], sid)
        self.assertEqual(parsed["model"]["display_name"], "Opus 4.5")
        # A statusline was emitted to stdout
        self.assertGreater(len(fake_stdout.getvalue()), 0,
                           "main() must print the statusline to stdout")

    def test_main_survives_broken_pipe_on_print(self):
        # #2b: Claude Code may close the read end of the statusline pipe early.
        # print() then raises BrokenPipeError — main() must swallow it (no
        # uncaught traceback) and still feed the monitor via write_shared_state.
        import json as _json
        import statusline as _sl

        class _BrokenStdout:
            def write(self, *_a):
                raise BrokenPipeError("EPIPE")
            def flush(self):
                pass

        sid = "brokenpipe"
        payload = {"session_id": sid,
                   "model": {"id": "claude-opus-4-5", "display_name": "Opus 4.5"},
                   "cost": {"total_cost_usd": 0.5, "total_duration_ms": 1000,
                            "total_lines_added": 0, "total_lines_removed": 0}}
        fake_stdin = self._fake_stdin(_json.dumps(payload).encode("utf-8"))
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", _BrokenStdout()), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None):
            _sl.main()  # must not raise despite the broken pipe
        self.assertTrue((self._base / f"{sid}.json").exists(),
                        "snapshot must still be written after a broken pipe")

    def test_main_empty_stdin_returns_silently(self):
        import io
        import statusline as _sl
        fake_stdin = self._fake_stdin(b"")
        fake_stdout = io.StringIO()
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", fake_stdout), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None):
            _sl.main()  # must not raise
        self.assertEqual(fake_stdout.getvalue(), "")
        self.assertFalse(any(self._base.glob("*.json")) if self._base.exists() else False)

    def test_main_invalid_json_returns_silently(self):
        import io
        import statusline as _sl
        fake_stdin = self._fake_stdin(b"{not valid json")
        fake_stdout = io.StringIO()
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", fake_stdout), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None):
            _sl.main()  # must not raise

    def test_main_recursionerror_returns_silently(self):
        import io, json as _json
        import statusline as _sl
        fake_stdin = self._fake_stdin(_json.dumps({"session_id": "deepjson"}).encode("utf-8"))
        fake_stdout = io.StringIO()
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", fake_stdout), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None), \
             patch.object(_sl.json, "loads", side_effect=RecursionError("json depth")):
            _sl.main()  # must not raise
        self.assertEqual(fake_stdout.getvalue(), "")
        self.assertFalse(any(self._base.glob("*.json")) if self._base.exists() else False)

    def test_main_utf8_session_name_preserved_through_pipeline(self):
        """NEW-002 regression: Slovak diacritics in session_name must
        survive stdin -> json -> write_shared_state -> snapshot file.

        Pre-NEW-002, sys.stdin.read() used the locale codec (cp1250 on
        SK Windows) and mangled `ý`, `š`, `č` etc. into mojibake byte
        pairs before json.loads ever saw them.
        """
        import io, json as _json
        import statusline as _sl
        sid = "utf8test"
        title = "Kompletný audit — diakritika: š č ť ž ý á í é"
        payload = {
            "session_id": sid,
            "model": {"id": "claude-opus-4-5", "display_name": "Opus 4.5"},
            "session_name": title,
        }
        # Emulate Claude Code: emits JSON as raw UTF-8 bytes on stdin.
        fake_stdin = self._fake_stdin(_json.dumps(payload).encode("utf-8"))
        fake_stdout = io.StringIO()
        with patch.object(_sl.sys, "stdin", fake_stdin), \
             patch.object(_sl.sys, "stdout", fake_stdout), \
             patch.object(_sl, "ensure_utf8_stdout", lambda: None):
            _sl.main()
        snap = self._base / f"{sid}.json"
        parsed = _json.loads(snap.read_text(encoding="utf-8"))
        # Title must round-trip unchanged — no `Ă˝` / `Ĺˇ` mojibake.
        self.assertEqual(parsed["session_name"], title)


class TestIPCForwardCompatNoSchemaVersion(unittest.TestCase):
    """Audit P1-6: FILE-IPC-CONTRACT.md guarantees pre-v1.10 snapshots
    (no `_schema_version` field) are tolerated by readers. The contract
    relies on dict.get() everywhere, but no test pinned the actual
    pre-v1.10 shape until v1.11.2.

    `load_state` lives in monitor.py; testing it here keeps the IPC
    forward-compat assertions next to the snapshot writer they pair with.
    """

    def setUp(self):
        import monitor
        self._monitor = monitor
        self._tmpdir = tempfile.mkdtemp()
        self._base = pathlib.Path(self._tmpdir) / "claude-aio-monitor"
        self._base.mkdir(parents=True, exist_ok=True)
        self._orig_data_dir = monitor.DATA_DIR
        monitor.DATA_DIR = self._base

    def tearDown(self):
        import shutil
        self._monitor.DATA_DIR = self._orig_data_dir
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_load_state_without_schema_version_returns_dict(self):
        import json as _json
        sid = "pre110"
        # Snapshot in pre-v1.10 shape — no `_schema_version` key at all.
        snap = {
            "session_id": sid,
            "model": {"id": "claude-opus-4-5", "display_name": "Opus 4.5"},
            "cost": {"total_cost_usd": 0.5, "total_duration_ms": 30000},
        }
        (self._base / f"{sid}.json").write_text(
            _json.dumps(snap), encoding="utf-8"
        )
        loaded = self._monitor.load_state(sid)
        self.assertIsNotNone(loaded, "load_state must accept pre-v1.10 snapshot")
        self.assertEqual(loaded["session_id"], sid)
        # Crucial: the absent field is None / missing, not an exception
        self.assertIsNone(loaded.get("_schema_version"))
        # All pre-existing fields preserved
        self.assertEqual(loaded["model"]["display_name"], "Opus 4.5")
        self.assertEqual(loaded["cost"]["total_cost_usd"], 0.5)


# ---------------------------------------------------------------------------
# Fable weekly pool segment + refresher (v1.16.0)
# ---------------------------------------------------------------------------
_NOW = 2_000_000_000.0


def _fbl(pct=7, age_s=30.0, resets_in=86400.0 * 2):
    return {"used_percentage": pct, "resets_at": _NOW + resets_in, "age_s": age_s}


class TestSegFable(unittest.TestCase):

    def test_renders_label_pct_and_countdown(self):
        with patch("statusline.time.time", return_value=_NOW):
            text, vl = seg_fable(_fbl(), now=_NOW, ttl=300)
        plain = _ANSI_RE.sub("", text)
        self.assertTrue(plain.startswith("FBL 7%"), plain)
        self.assertIn("→ 2d", plain)
        self.assertEqual(vl, _vlen(text))

    def test_absent_bucket_no_segment(self):
        self.assertIsNone(seg_fable(None, now=_NOW, ttl=300))

    def test_hidden_when_too_old_or_past_reset(self):
        self.assertIsNone(seg_fable(_fbl(age_s=90000), now=_NOW, ttl=300))
        self.assertIsNone(seg_fable(_fbl(resets_in=-5), now=_NOW, ttl=300))

    def test_stale_is_dim_with_tilde(self):
        text, vl = seg_fable(_fbl(age_s=STALE_DIM_SEC + 1), now=_NOW, ttl=300)
        plain = _ANSI_RE.sub("", text)
        self.assertIn("~7%", plain)
        self.assertTrue(text.startswith(C_DIM))
        self.assertNotIn(C_YEL, text)
        self.assertEqual(vl, _vlen(text))

    def test_keeps_color_until_stale_dim_threshold(self):
        # Same threshold as 5HL: 20 min old is still a live-looking number.
        text, _ = seg_fable(_fbl(age_s=1200), now=_NOW, ttl=300)
        self.assertTrue(text.startswith(C_LABEL))
        self.assertIn(C_GRN, text)
        self.assertNotIn("~", _ANSI_RE.sub("", text))

    def test_threshold_colors(self):
        text, _ = seg_fable(_fbl(pct=85), now=_NOW, ttl=300)
        self.assertIn(C_RED, text)


class TestBuildLineFable(unittest.TestCase):

    def _plain(self, cols, fable):
        with patch("statusline.time.time", return_value=_NOW):
            return _ANSI_RE.sub("", build_line(_full_data(), cols, fable=fable))

    def test_position_between_5hl_and_7dl(self):
        plain = self._plain(300, _fbl())
        self.assertLess(plain.index("5HL"), plain.index("FBL"))
        self.assertLess(plain.index("FBL"), plain.index("7DL"))

    def test_absent_bucket_leaves_line_unchanged(self):
        with patch("statusline.time.time", return_value=_NOW):
            self.assertEqual(build_line(_full_data(), 300, fable=None), build_line(_full_data(), 300))

    def test_rl_age_dims_both_account_limits(self):
        with patch("statusline.time.time", return_value=_NOW):
            line = build_line(_full_data(), 300, rl_age=STALE_DIM_SEC + 1)
        plain = _ANSI_RE.sub("", line)
        self.assertRegex(plain, r"5HL ~\d+%")
        self.assertRegex(plain, r"7DL ~\d+%")

    def test_7dl_survives_narrowing_before_fable(self):
        full = self._plain(300, _fbl())
        # width that fits everything up to and including 7DL minus the FBL segment
        without = self._plain(300, None)
        cols = len(without.split(" │ CST")[0])
        plain = self._plain(cols, _fbl())
        self.assertIn("7DL", plain)
        self.assertNotIn("FBL", plain)
        self.assertIn("FBL", full)

    def test_line_fits_cols(self):
        for cols in (40, 60, 90, 120, 300):
            with patch("statusline.time.time", return_value=_NOW):
                line = build_line(_full_data(), cols, fable=_fbl())
            self.assertLessEqual(_vlen(line), cols, cols)

    def test_main_reads_separate_fable_cache_without_changing_ipc(self):
        import io
        from datetime import datetime, timezone
        payload = {"session_id": "fable-fixture", "model": {"display_name": "Opus 5"},
                   "rate_limits": {"five_hour": {"used_percentage": 6},
                                   "seven_day": {"used_percentage": 22}}}
        cache = {"oauthAccount": {"accountUuid": "fixture"},
                 "cachedUsageUtilization": {
                     "accountUuid": "fixture", "fetchedAtMs": _NOW * 1000,
                     "utilization": {"limits": [{
                         "kind": "weekly_scoped", "percent": 27,
                         "resets_at": datetime.fromtimestamp(_NOW + 86400, timezone.utc).isoformat(),
                         "scope": {"model": {"id": None, "display_name": "Fable"}},
                     }]}}}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            (pathlib.Path(td) / ".claude.json").write_text(json.dumps(cache), encoding="utf-8")
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": td}), \
                 patch.object(sys, "argv", ["statusline.py"]), \
                 patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))), \
                 patch.object(sys, "stdout", output), \
                 patch("statusline.ensure_utf8_stdout"), \
                 patch("statusline._get_terminal_width", return_value=300), \
                 patch("statusline._load_history_for_rates", return_value=[]), \
                 patch("statusline.write_shared_state") as write, \
                 patch("statusline._maybe_refresh_fable"), \
                 patch("statusline.time.time", return_value=_NOW):
                statusline.main()
        plain = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("5HL 6%", plain)
        self.assertIn("FBL 27%", plain)
        self.assertIn("7DL 22%", plain)
        write.assert_called_once()
        self.assertEqual(write.call_args[0][0], payload)


class TestMaybeRefreshFable(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dd = pathlib.Path(self.tmp.name) / "d"
        self.p = patch.object(statusline, "DATA_DIR", self.dd)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_spawns_detached_when_stale(self):
        with patch("statusline.subprocess.Popen") as po:
            self.assertTrue(statusline._maybe_refresh_fable(_fbl(age_s=400), ttl=300, now=_NOW))
        po.assert_called_once()
        argv = po.call_args[0][0]
        self.assertIn("--refresh-fable", argv)
        kw = po.call_args[1]
        self.assertIs(kw["stdin"], statusline.subprocess.DEVNULL)
        self.assertEqual(kw["cwd"], str(self.dd))

    def test_no_spawn_when_fresh(self):
        with patch("statusline.subprocess.Popen") as po:
            self.assertFalse(statusline._maybe_refresh_fable(_fbl(age_s=100), ttl=300, now=_NOW))
        po.assert_not_called()

    def test_no_spawn_read_only(self):
        with patch("statusline.subprocess.Popen") as po:
            self.assertFalse(statusline._maybe_refresh_fable(_fbl(age_s=99999), ttl=0, now=_NOW))
        po.assert_not_called()

    def test_no_spawn_without_bucket(self):
        # accounts without the Fable pool never pay for a refresh
        with patch("statusline.subprocess.Popen") as po:
            self.assertFalse(statusline._maybe_refresh_fable(None, ttl=300, now=_NOW))
        po.assert_not_called()

    def test_backoff_stamp_blocks_second_spawn(self):
        with patch("statusline.subprocess.Popen") as po:
            self.assertTrue(statusline._maybe_refresh_fable(_fbl(age_s=400), ttl=300, now=_NOW))
            self.assertFalse(statusline._maybe_refresh_fable(_fbl(age_s=400), ttl=300, now=_NOW + 10))
            self.assertTrue(statusline._maybe_refresh_fable(_fbl(age_s=800), ttl=300, now=_NOW + 301))
        self.assertEqual(po.call_count, 2)

    def test_missing_cache_is_due(self):
        # The monitor asks for a desktop app session: no cache yet is no reason to wait.
        with patch("statusline.subprocess.Popen") as po:
            self.assertTrue(shared.spawn_usage_refresh(self.dd, None, ttl=300, now=_NOW))
            self.assertFalse(shared.spawn_usage_refresh(self.dd, None, ttl=300, now=_NOW + 10))
            self.assertFalse(shared.spawn_usage_refresh(self.dd, None, ttl=0, now=_NOW + 999))
        self.assertEqual(pathlib.Path(po.call_args[0][0][1]).name, "statusline.py")
        self.assertEqual(po.call_count, 1)

    def test_spawn_failure_is_swallowed(self):
        with patch("statusline.subprocess.Popen", side_effect=OSError("boom")):
            self.assertFalse(statusline._maybe_refresh_fable(_fbl(age_s=400), ttl=300, now=_NOW))


class TestRunFableRefresh(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dd = pathlib.Path(self.tmp.name) / "d"
        self.p = patch.object(statusline, "DATA_DIR", self.dd)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def _proc(self, timeout=False):
        proc = MagicMock()
        proc.pid = 4242
        proc.returncode = 0
        if timeout:
            proc.communicate.side_effect = [statusline.subprocess.TimeoutExpired("claude", 20), ("", "")]
        else:
            proc.communicate.return_value = ("", "")
        return proc

    def test_runs_get_usage_control_request(self):
        proc = self._proc()
        with patch("statusline.read_account_limits", side_effect=[None, {"age_s": 0.0}]), \
             patch("statusline.which_abs", return_value="/bin/claude"), \
             patch("statusline.subprocess.Popen", return_value=proc) as po:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "refreshed")
        argv = po.call_args[0][0]
        self.assertEqual(argv[0], "/bin/claude")
        for flag in ("-p", "--input-format", "--output-format", "--no-session-persistence",
                     "--strict-mcp-config", "--settings"):
            self.assertIn(flag, argv)
        self.assertNotIn("--bare", argv)
        sent = proc.communicate.call_args[1]["input"]
        req = json.loads(sent)
        self.assertEqual(req["request"]["subtype"], "get_usage")
        self.assertTrue(req["request"]["skip_behaviors"])
        settings = json.loads(pathlib.Path(argv[argv.index("--settings") + 1]).read_text(encoding="utf-8"))
        self.assertTrue(settings["disableAllHooks"])

    def test_nonzero_exit_is_failure_and_releases_lock(self):
        proc = self._proc()
        proc.returncode = 1
        with patch("statusline.read_account_limits", return_value={"age_s": 400.0}), \
             patch("statusline.which_abs", return_value="/bin/claude"), \
             patch("statusline.subprocess.Popen", return_value=proc):
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "error")
        holder = shared.acquire_singleton_lock(self.dd / "fable-refresh.lock")
        self.assertIsNotNone(holder)
        holder.close()

    def test_zero_exit_without_fresh_cache_is_failure(self):
        for after in (None, {"age_s": 400.0}):
            with self.subTest(after=after), \
                 patch("statusline.read_account_limits", side_effect=[{"age_s": 400.0}, after]), \
                 patch("statusline.which_abs", return_value="/bin/claude"), \
                 patch("statusline.subprocess.Popen", return_value=self._proc()):
                self.assertEqual(statusline.run_fable_refresh(ttl=300), "error")

    def test_usage_child_does_not_inherit_nested_session_marker(self):
        with patch.dict(os.environ, {"CLAUDECODE": "1", "FABLE_FIXTURE_ENV": "preserved"}), \
             patch("statusline.read_account_limits", side_effect=[None, {"age_s": 0.0}]), \
             patch("statusline.which_abs", return_value="/bin/claude"), \
             patch("statusline.subprocess.Popen", return_value=self._proc()) as po:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "refreshed")
            self.assertNotIn("CLAUDECODE", po.call_args[1]["env"])
            self.assertEqual(po.call_args[1]["env"]["FABLE_FIXTURE_ENV"], "preserved")
            self.assertEqual(os.environ["CLAUDECODE"], "1")

    def test_communication_error_kills_reaps_and_releases_lock(self):
        proc = self._proc()
        proc.communicate.side_effect = [OSError("fixture pipe error"), ("", "")]
        with patch("statusline.read_account_limits", return_value={"age_s": 400.0}), \
             patch("statusline.which_abs", return_value="/bin/claude"), \
             patch("statusline.subprocess.Popen", return_value=proc), \
             patch("statusline.kill_process_tree") as kt:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "error")
        kt.assert_called_once_with(proc)
        self.assertEqual(proc.communicate.call_count, 2)
        holder = shared.acquire_singleton_lock(self.dd / "fable-refresh.lock")
        self.assertIsNotNone(holder)
        holder.close()

    def test_read_only_manual_entry_never_spawns(self):
        with patch("statusline.subprocess.Popen") as po:
            self.assertEqual(statusline.run_fable_refresh(ttl=0), "disabled")
        po.assert_not_called()

    def test_second_worker_exits_on_held_lock(self):
        holder = shared.ensure_data_dir(self.dd) and shared.acquire_singleton_lock(self.dd / "fable-refresh.lock")
        try:
            with patch("statusline.subprocess.Popen") as po:
                self.assertEqual(statusline.run_fable_refresh(ttl=300), "locked")
            po.assert_not_called()
        finally:
            holder.close()

    def test_skips_when_already_refreshed(self):
        with patch("statusline.read_account_limits", return_value={"age_s": 5.0}), \
             patch("statusline.subprocess.Popen") as po:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "fresh")
        po.assert_not_called()

    def test_missing_claude_binary(self):
        with patch("statusline.read_account_limits", return_value={"age_s": 400.0}), \
             patch("statusline.which_abs", return_value=None), \
             patch("statusline.subprocess.Popen") as po:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "no-claude")
        po.assert_not_called()

    def test_timeout_kills_tree(self):
        proc = self._proc(timeout=True)
        with patch("statusline.read_account_limits", return_value={"age_s": 400.0}), \
             patch("statusline.which_abs", return_value="/bin/claude"), \
             patch("statusline.subprocess.Popen", return_value=proc), \
             patch("statusline.kill_process_tree") as kt:
            self.assertEqual(statusline.run_fable_refresh(ttl=300), "timeout")
        kt.assert_called_once_with(proc)

    def test_main_dispatches_refresh_flag(self):
        with patch.object(sys, "argv", ["statusline.py", "--refresh-fable"]), \
             patch("statusline.run_fable_refresh", return_value="fresh") as rf, \
             patch("statusline.sys.stdin") as stdin:
            statusline.main()
        rf.assert_called_once()
        stdin.buffer.read.assert_not_called()


class TestMalformedJsonInput(unittest.TestCase):
    def test_main_rejects_nonobjects_without_writing(self):
        import io
        import statusline
        for raw in (b"[]", b"1", b'"text"', b"null", b"{", b"[" * 20000 + b"]" * 20000):
            with self.subTest(raw=raw[:20]), \
                 patch.object(statusline, "ensure_utf8_stdout"), \
                 patch.object(statusline.sys, "stdin", io.TextIOWrapper(io.BytesIO(raw))), \
                 patch.object(statusline, "write_shared_state") as write:
                statusline.main()
                write.assert_not_called()

    def test_optional_objects_match_missing_fields(self):
        import statusline
        for key in ("model", "cost", "context_window", "rate_limits"):
            for value in ([1], "wrong", 3, None):
                with self.subTest(key=key, value=value):
                    self.assertEqual(statusline.build_line({key: value}, 200),
                                     statusline.build_line({}, 200))
        for key in ("five_hour", "seven_day"):
            self.assertEqual(statusline.build_line({"rate_limits": {key: [1]}}, 200),
                             statusline.build_line({}, 200))


# ---------------------------------------------------------------------------
# Prompt-cache countdown segment CCH (v1.17.0)
# ---------------------------------------------------------------------------
def _pc(left_s=None, warm=True, ttl="1h", recache=82000, observed=True, **extra):
    """`prompt_cache` payload whose expiry lies `left_s` seconds after _NOW."""
    pc = {"warm": warm, "caching_observed": observed, "ttl": ttl,
          "expires_at": None if left_s is None else int(_NOW + left_s),
          "recache_tokens_if_cold": recache}
    pc.update(extra)
    return {"prompt_cache": pc}


class TestSegCache(unittest.TestCase):

    def _seg(self, data):
        with patch("statusline.time.time", return_value=_NOW):
            return seg_cache(data, now=_NOW)

    def _plain(self, data):
        seg = self._seg(data)
        self.assertIsNotNone(seg)
        return _ANSI_RE.sub("", seg[0])

    def test_hidden_while_more_than_50_min_left(self):
        self.assertIsNone(self._seg(_pc(left_s=3600)))
        self.assertIsNone(self._seg(_pc(left_s=50 * 60 + 1)))

    def test_shown_at_50_min_or_less_in_green(self):
        text, vl = self._seg(_pc(left_s=34 * 60 + 20))
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 34m")
        self.assertIn(C_GRN, text)
        self.assertNotIn(C_YEL, text)
        self.assertEqual(vl, _vlen(text))
        self.assertEqual(self._plain(_pc(left_s=50 * 60)), "CCH 50m")

    def test_yellow_below_20_percent_of_1h_ttl(self):
        text, _ = self._seg(_pc(left_s=12 * 60 + 30))
        self.assertIn(C_GRN, text)
        text, _ = self._seg(_pc(left_s=11 * 60))
        self.assertIn(C_YEL, text)
        self.assertNotIn(C_GRN, text)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 11m")

    def test_yellow_below_20_percent_of_5m_ttl(self):
        text, _ = self._seg(_pc(left_s=4 * 60, ttl="5m"))
        self.assertIn(C_GRN, text)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 4m")
        text, _ = self._seg(_pc(left_s=45, ttl="5m"))
        self.assertIn(C_YEL, text)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH <1m")

    def test_cold_shows_recache_tokens_in_red(self):
        text, vl = self._seg(_pc(left_s=None, warm=False, recache=82000))
        self.assertIn(C_RED, text)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH cold 82.0k")
        self.assertEqual(vl, _vlen(text))
        self.assertEqual(self._plain(_pc(left_s=None, warm=False, recache=387438)),
                         "CCH cold 387k")

    def test_warm_but_expired_counts_as_cold(self):
        self.assertEqual(self._plain(_pc(left_s=-5)), "CCH cold 82.0k")
        self.assertEqual(self._plain(_pc(left_s=0)), "CCH cold 82.0k")

    def test_cold_without_usable_token_count(self):
        for recache in (None, 0, -3, "82000x", True, float("nan"), float("inf")):
            with self.subTest(recache=recache):
                self.assertEqual(self._plain(_pc(left_s=None, warm=False, recache=recache)),
                                 "CCH cold")

    def test_no_object_or_caching_not_observed_means_no_segment(self):
        self.assertIsNone(self._seg({}))
        self.assertIsNone(self._seg({"prompt_cache": None}))
        self.assertIsNone(self._seg({"prompt_cache": [1]}))
        self.assertIsNone(self._seg({"prompt_cache": {}}))
        self.assertIsNone(self._seg(_pc(left_s=600, observed=False)))
        self.assertIsNone(self._seg(_pc(left_s=None, warm=False, observed=False)))
        self.assertIsNone(self._seg(_pc(left_s=600, observed="true")))

    def test_warm_without_valid_expiry_means_no_segment(self):
        for exp in (None, "soon", True, float("nan"), float("inf"), -1, 0, [1]):
            with self.subTest(exp=exp):
                self.assertIsNone(self._seg(_pc(left_s=600, expires_at=exp)))

    def test_unknown_ttl_still_counts_down_without_yellow(self):
        for ttl in (None, "", "2d", "1h ", "10m", "2h", "0005m", "9999h",
                    60, "m"):
            with self.subTest(ttl=ttl):
                text, _ = self._seg(_pc(left_s=60, ttl=ttl))
                self.assertEqual(_ANSI_RE.sub("", text), "CCH 1m")
                self.assertIn(C_GRN, text)

    def test_countdown_uses_given_now_not_wall_clock(self):
        # _NOW lies years away from the real clock: label and colour must
        # both come from the same `now`.
        text, _ = seg_cache(_pc(left_s=10 * 60 + 5), now=_NOW)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 10m")
        text, _ = seg_cache(_pc(left_s=30 * 60), now=_NOW)
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 30m")

    def test_now_defaults_to_wall_clock(self):
        with patch("statusline.time.time", return_value=_NOW):
            text, _ = seg_cache(_pc(left_s=600))
        self.assertEqual(_ANSI_RE.sub("", text), "CCH 10m")


class TestBuildLineCache(unittest.TestCase):

    def _line(self, cols, **pc):
        data = {**_full_data(), **_pc(**pc)}
        with patch("statusline.time.time", return_value=_NOW):
            return build_line(data, cols)

    def test_position_right_after_ctx(self):
        plain = _ANSI_RE.sub("", self._line(300, left_s=600))
        self.assertLess(plain.index("CTX"), plain.index("CCH"))
        self.assertLess(plain.index("CCH"), plain.index("5HL"))

    def test_hidden_segment_leaves_line_unchanged(self):
        with patch("statusline.time.time", return_value=_NOW):
            base = build_line(_full_data(), 300)
        self.assertEqual(self._line(300, left_s=3600), base)

    def test_cost_and_burn_drop_before_cch(self):
        plain = _ANSI_RE.sub("", self._line(300, left_s=None, warm=False))
        cols = len(plain.split(" │ CST")[0])
        narrow = _ANSI_RE.sub("", self._line(cols, left_s=None, warm=False))
        self.assertIn("CCH cold", narrow)
        self.assertNotIn("CST", narrow)

    def test_line_fits_cols(self):
        for cols in (20, 40, 60, 90, 120, 300):
            with self.subTest(cols=cols):
                self.assertLessEqual(_vlen(self._line(cols, left_s=None, warm=False)), cols)

    def test_main_renders_cch_from_stdin(self):
        import io
        payload = {"session_id": "cache-fixture", "model": {"display_name": "Opus 5"},
                   **_pc(left_s=None, warm=False, recache=82000)}
        output = io.StringIO()
        with patch.object(sys, "argv", ["statusline.py"]), \
             patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))), \
             patch.object(sys, "stdout", output), \
             patch("statusline.ensure_utf8_stdout"), \
             patch("statusline._get_terminal_width", return_value=300), \
             patch("statusline._load_history_for_rates", return_value=[]), \
             patch("statusline.read_fable_weekly", return_value=None), \
             patch("statusline.write_shared_state") as write, \
             patch("statusline._maybe_refresh_fable"), \
             patch("statusline.time.time", return_value=_NOW):
            statusline.main()
        self.assertIn("CCH cold 82.0k", _ANSI_RE.sub("", output.getvalue()))
        write.assert_called_once()
        self.assertEqual(write.call_args[0][0], payload)


class TestFableRefresherResolvesToolsByAbsolutePath(unittest.TestCase):
    """The refresher runs with cwd=DATA_DIR; `claude` may not be
    looked up in that directory."""

    def test_refresher_uses_which_abs_for_claude(self):
        import statusline
        src = pathlib.Path(statusline.__file__).read_text(encoding="utf-8")
        self.assertIn('which_abs("claude")', src)
        self.assertNotIn('shutil.which("claude")', src)


class TestSegProject(unittest.TestCase):

    def test_none_without_project(self):
        self.assertIsNone(statusline.seg_project(None))

    def test_renders_prj_label_and_color(self):
        text, vl = statusline.seg_project({"label": "Shop", "color": C_GRN})
        self.assertEqual(_ANSI_RE.sub("", text), "PRJ Shop")
        self.assertIn(C_GRN, text)
        self.assertEqual(vl, _vlen(text))

    def test_wide_label_width(self):
        text, vl = statusline.seg_project({"label": "漢字", "color": C_GRN})
        self.assertEqual(vl, _vlen(text))
        self.assertEqual(vl, len("PRJ ") + 4)


class TestBuildLineProject(unittest.TestCase):
    _P = {"label": "Shop", "color": C_GRN}

    def _plain(self, cols, project):
        return _ANSI_RE.sub("", build_line(_full_data(), cols, brn=0.5, project=project))

    def test_no_project_leaves_line_unchanged(self):
        self.assertEqual(build_line(_full_data(), 300, brn=0.5),
                         build_line(_full_data(), 300, brn=0.5, project=None))

    def test_project_comes_first(self):
        self.assertTrue(self._plain(300, self._P).startswith("PRJ Shop"))

    def test_drop_order_after_brn_and_cost_before_limits(self):
        full = self._plain(300, self._P)
        self.assertIn("BRN", full)
        widths = range(_vlen(build_line(_full_data(), 300, brn=0.5, project=self._P)), 10, -1)
        seen_without_prj = None
        for cols in widths:
            plain = self._plain(cols, self._P)
            if "PRJ" not in plain:
                seen_without_prj = plain
                break
            # while PRJ is still shown, nothing ranked below it may have gone
            self.assertIn("7DL", plain, cols)
            self.assertIn("5HL", plain, cols)
            self.assertIn("CTX", plain, cols)
        self.assertIsNotNone(seen_without_prj)
        self.assertNotIn("BRN", seen_without_prj)
        self.assertNotIn("CST", seen_without_prj)
        self.assertIn("7DL", seen_without_prj)

    def test_fits_cols(self):
        for cols in (40, 80, 120, 300):
            self.assertLessEqual(_vlen(build_line(_full_data(), cols, project=self._P)), cols)


class TestProjectFor(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = pathlib.Path(self._tmp.name) / shared.PROJECTS_FILE_NAME
        self.data = {"session_id": "s1", "workspace": {"project_dir": str(pathlib.Path(self._tmp.name) / "shop")}}

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self):
        with patch("statusline.projects_config_path", return_value=self.cfg):
            return statusline.project_for(self.data)

    def test_no_config_file_means_off(self):
        self.assertIsNone(self._run())

    def test_config_file_switches_it_on(self):
        self.cfg.write_bytes(b"{}")
        self.assertEqual(self._run()["label"], "shop")

    def test_broken_config_is_shown_not_hidden(self):
        self.cfg.write_bytes(b"{broken")
        p = self._run()
        self.assertEqual(p["label"], statusline.PROJECT_CONFIG_ERROR_LABEL)
        self.assertEqual(p["color"], C_RED)

    def test_unresolvable_home_means_off(self):
        # no HOME / no passwd entry: a user who never created the file must
        # not see an error segment
        with patch("statusline.projects_config_path", side_effect=RuntimeError("no home")):
            self.assertIsNone(statusline.project_for(self.data))

    def test_internal_error_never_breaks_the_line(self):
        self.cfg.write_bytes(b"{}")
        with patch("statusline.projects_config_path", return_value=self.cfg), \
             patch("statusline.resolve_project", side_effect=RuntimeError("boom")):
            p = statusline.project_for(self.data)
        self.assertEqual(p["label"], statusline.PROJECT_CONFIG_ERROR_LABEL)


class TestSegEffort(unittest.TestCase):

    def test_renders_eff_level(self):
        text, vl = statusline.seg_effort({"effort": {"level": "xhigh"}})
        self.assertEqual(_ANSI_RE.sub("", text), "EFF xhigh")
        self.assertIn(shared.C_WHT, text)
        self.assertEqual(vl, _vlen(text))

    def test_hidden_without_level(self):
        for data in ({}, {"effort": None}, {"effort": "high"}, {"effort": {}},
                     {"effort": {"level": ""}}, {"effort": {"level": 3}}):
            with self.subTest(data=data):
                self.assertIsNone(statusline.seg_effort(data))

    def test_hostile_level_is_sanitized(self):
        text, vl = statusline.seg_effort({"effort": {"level": "hi\x1b[31mgh\u202e"}})
        self.assertEqual(_ANSI_RE.sub("", text), "EFF hi[31mgh")
        self.assertEqual(vl, _vlen(text))


class TestBuildLineEffort(unittest.TestCase):

    def _data(self, level="high"):
        return _full_data(effort={"level": level})

    def _plain(self, cols, project=None):
        return _ANSI_RE.sub("", build_line(self._data(), cols, brn=0.5, project=project))

    def test_no_effort_leaves_line_unchanged(self):
        self.assertEqual(build_line(_full_data(), 300, brn=0.5),
                         build_line(_full_data(effort={}), 300, brn=0.5))

    def test_right_after_model(self):
        self.assertTrue(self._plain(300).startswith("Opus 4 │ EFF high │ CTX"))

    def test_after_project_when_both_shown(self):
        plain = self._plain(300, project={"label": "Shop", "color": C_GRN})
        self.assertTrue(plain.startswith("PRJ Shop │ Opus 4 │ EFF high │ CTX"))

    def test_drop_order_after_brn_and_cost_before_project(self):
        project = {"label": "Shop", "color": C_GRN}
        widths = range(_vlen(build_line(self._data(), 300, brn=0.5, project=project)), 10, -1)
        without_eff = None
        for cols in widths:
            plain = self._plain(cols, project)
            if "EFF" not in plain:
                without_eff = plain
                break
            # while EFF is still shown, nothing ranked below it may have gone
            for code in ("PRJ", "CTX", "5HL", "7DL"):
                self.assertIn(code, plain, cols)
        self.assertIsNotNone(without_eff)
        self.assertNotIn("BRN", without_eff)
        self.assertNotIn("CST", without_eff)
        self.assertIn("PRJ", without_eff)

    def test_fits_cols(self):
        for cols in (20, 40, 80, 120, 300):
            with self.subTest(cols=cols):
                self.assertLessEqual(_vlen(build_line(self._data(), cols, brn=0.5)), cols)

    def test_main_renders_eff_from_stdin(self):
        import io
        payload = {"session_id": "effort-fixture", "model": {"display_name": "Opus 5.5"},
                   "effort": {"level": "max"}}
        output = io.StringIO()
        with patch.object(sys, "argv", ["statusline.py"]), \
             patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))), \
             patch.object(sys, "stdout", output), \
             patch("statusline.ensure_utf8_stdout"), \
             patch("statusline._get_terminal_width", return_value=300), \
             patch("statusline._load_history_for_rates", return_value=[]), \
             patch("statusline.read_fable_weekly", return_value=None), \
             patch("statusline.project_for", return_value=None), \
             patch("statusline.write_shared_state") as write, \
             patch("statusline._maybe_refresh_fable"):
            statusline.main()
        self.assertIn("Opus 5.5 │ EFF max", _ANSI_RE.sub("", output.getvalue()))
        write.assert_called_once()
        self.assertEqual(write.call_args[0][0], payload)


class TestSegSpend(unittest.TestCase):

    @staticmethod
    def _data(**limit):
        return _full_data(rate_limits={"five_hour": {"used_percentage": 1}, "seven_day": {"used_percentage": 2},
                                       "spend_limit": limit})

    def _text(self, seg):
        text, width = seg
        self.assertEqual(_vlen(text), width)
        return _ANSI_RE.sub("", text)

    def test_only_with_a_limit(self):
        self.assertIsNone(statusline.seg_spend(_full_data()))
        self.assertIsNone(statusline.seg_spend(self._data(limit_usd=5)))
        self.assertIsNone(statusline.seg_spend({"rate_limits": None}))

    def test_percentage_and_reset(self):
        seg = statusline.seg_spend(self._data(used_percentage=81.4, resets_at=time.time() + 3630))
        self.assertRegex(self._text(seg), r"^SPL 81% → 1h ?0?0?m?$")
        self.assertIn(C_RED, seg[0])
        self.assertEqual(self._text(statusline.seg_spend(self._data(used_percentage=81, resets_at=1))), "SPL 0%")

    def test_old_value_is_marked(self):
        seg = statusline.seg_spend(self._data(used_percentage=81), STALE_DIM_SEC + 1)
        self.assertEqual(self._text(seg), "SPL ~81%")
        self.assertNotIn(C_RED, seg[0])

    def test_goes_after_7dl_and_before_5hl(self):
        data = self._data(used_percentage=3)
        seen = []
        for cols in range(200, 0, -1):
            line = _ANSI_RE.sub("", build_line(data, cols))
            codes = tuple(c for c in ("5HL", "7DL", "SPL") if c in line)
            if not seen or seen[-1] != codes:
                seen.append(codes)
        self.assertEqual(seen, [("5HL", "7DL", "SPL"), ("5HL", "SPL"), ("5HL",), ()])


class TestMainPipeline(unittest.TestCase):
    """What main() feeds into the line and the data folder."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = pathlib.Path(td.name) / "data"
        shared._limits_memo.clear()
        self.addCleanup(shared._limits_memo.clear)
        self.now = time.time()
        for target, value in (("DATA_DIR", self.dir), ("ensure_utf8_stdout", lambda: None),
                              ("read_fable_weekly", MagicMock(return_value=None)),
                              ("_maybe_refresh_fable", MagicMock()),
                              ("_get_terminal_width", MagicMock(return_value=200))):
            p = patch.object(statusline, target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_boms_before_the_json_are_accepted(self):
        for count in (1, 2):
            with self.subTest(count=count):
                self.assertIn("CTX", self.run_main(prefix=b"\xef\xbb\xbf" * count,
                                                   context_window={"used_percentage": 42}))

    def run_main(self, prefix=b"", **payload):
        import io
        from types import SimpleNamespace
        out = io.StringIO()
        raw = prefix + json.dumps({"session_id": "s1", **payload}).encode("utf-8")
        with patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw))), \
             patch.object(sys, "stdout", out), patch.object(sys, "argv", ["statusline.py"]):
            statusline.main()
        return out.getvalue()

    def history(self, sid, *rows):
        self.dir.mkdir(exist_ok=True)
        (self.dir / f"{sid}.jsonl").write_text(
            "".join(json.dumps({"_schema_version": shared.SCHEMA_VERSION, **r}) + "\n" for r in rows),
            encoding="utf-8")

    def snapshot(self):
        return json.loads((self.dir / "s1.json").read_text(encoding="utf-8"))

    @staticmethod
    def rl(pct):
        return {"five_hour": {"used_percentage": pct}}

    def test_line_leaves_claude_codes_margin_free(self):
        statusline._get_terminal_width.return_value = 60
        with patch.object(statusline, "build_line", return_value="") as build:
            self.run_main()
        self.assertEqual(build.call_args[0][1], 56)
        statusline._get_terminal_width.return_value = 2
        with patch.object(statusline, "build_line", return_value="") as build:
            self.run_main()
        self.assertEqual(build.call_args[0][1], 1)

    def test_burn_rate_comes_from_this_session(self):
        rows = [{"t": self.now - 60, "cost": {"total_cost_usd": 1.0}},
                {"t": self.now, "cost": {"total_cost_usd": 3.0}}]
        self.history("other", *rows)
        self.assertNotIn("BRN", self.run_main())
        self.history("s1", *rows)
        self.assertRegex(_ANSI_RE.sub("", self.run_main()), r"BRN 2\.0")

    def test_missing_limits_fall_back_with_their_age(self):
        self.history("s1", {"t": self.now - 60, "rate_limits": self.rl(33)})
        line = self.run_main()
        self.assertIn("5HL 33%", _ANSI_RE.sub("", line))
        self.assertNotIn("rate_limits", self.snapshot())
        self.history("s1", {"t": self.now - STALE_DIM_SEC - 60, "rate_limits": self.rl(33)})
        self.assertIn("5HL ~33%", _ANSI_RE.sub("", self.run_main()))

    def test_newer_numbers_of_another_session_win_over_a_redraw(self):
        self.run_main(rate_limits=self.rl(10))
        seen = self.snapshot()["_limits_seen"]["five_hour"]
        self.assertAlmostEqual(seen["at"], time.time(), delta=5)
        # The same numbers an hour later are the old ones.
        snap = self.snapshot()
        snap["_limits_seen"]["five_hour"]["at"] -= 3600
        (self.dir / "s1.json").write_text(json.dumps(snap), encoding="utf-8")
        (self.dir / "s2.json").write_text(json.dumps(
            {"rate_limits": self.rl(70), "_limits_seen": {"five_hour": {"at": time.time() - 60}}}),
            encoding="utf-8")
        self.assertIn("5HL 70%", _ANSI_RE.sub("", self.run_main(rate_limits=self.rl(10))))
        after = self.snapshot()
        self.assertEqual(after["rate_limits"], self.rl(10))
        self.assertAlmostEqual(after["_limits_seen"]["five_hour"]["at"], seen["at"] - 3600, delta=1)
        self.assertIn("5HL 11%", _ANSI_RE.sub("", self.run_main(rate_limits=self.rl(11))))

    def test_old_window_of_another_session_does_not_dim_new_numbers(self):
        old = time.time() - 36000
        self.run_main(rate_limits=self.rl(21))
        path = self.dir / "s2.json"
        for other in ("seven_day", "spend_limit", "unknown_window"):
            path.write_text(json.dumps({"rate_limits": {other: {"used_percentage": 80, "resets_at": 0}}}),
                            encoding="utf-8")
            os.utime(path, (old, old))
            line = _ANSI_RE.sub("", self.run_main(rate_limits=self.rl(22)))
            self.assertIn("5HL 22%", line)
            self.assertNotIn("80%", line)

    def test_stamp_stays_out_of_the_history(self):
        self.run_main(rate_limits=self.rl(10))
        self.assertNotIn("_limits_seen", (self.dir / "s1.jsonl").read_text(encoding="utf-8"))

    def test_long_history_is_trimmed_on_append(self):
        self.history("s1", *[{"t": self.now - 9000 + i, "pad": "x" * 200} for i in range(3000)])
        before = (self.dir / "s1.jsonl").stat().st_size
        with patch.object(statusline, "MAX_FILE_SIZE", before - 1):
            self.run_main()
        text = (self.dir / "s1.jsonl").read_text(encoding="utf-8")
        self.assertLess(len(text), before // 2)
        self.assertIn('"session_id": "s1"', text.splitlines()[-1])

    def test_fable_cache_is_refreshed_after_the_line(self):
        fable = {"percent": 5, "age_s": 9999}
        statusline.read_fable_weekly.return_value = fable
        self.run_main()
        statusline._maybe_refresh_fable.assert_called_once_with(fable)

    def test_dead_sessions_are_cleared_once_a_day(self):
        self.dir.mkdir()
        dead = self.dir / "dead.json"
        for expected in (False, True):
            dead.write_text("{}", encoding="utf-8")
            os.utime(dead, (1, 1))
            self.run_main()
            self.assertEqual(dead.exists(), expected)


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    sys.exit(0 if result.result.wasSuccessful() else 1)
