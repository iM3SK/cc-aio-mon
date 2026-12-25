#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit tests for monitor.py — stdlib only, no pytest required.

Run:
    python -m unittest tests.test_monitor
    # or directly:
    python tests/test_monitor.py
"""

import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tests  # noqa: F401  (private temp folder: before the modules under test)

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock

import shared
from shared import (
    parse_version as _parse_version,
    MAX_FILE_SIZE,
    _ANSI_RE,
    RESERVED_SIDS,
    C_RED,
    C_GRN,
    C_YEL,
    C_ORN,
    C_DIM,
    C_MUT,
    C_LABEL,
    C_MONEY,
)

import monitor
import transcripts
import monitor as _monitor_mod
from monitor import (
    _fit_buf_height,
    calc_rates,
    f_tok,
    f_cost,
    f_dur,
    f_cd,
    _num,
    collect_warnings,
    truncate,
    mkbar,
    calc_cross_session_costs,
    _calc_streaks,
    _total_tokens,
    render_stats,
    render_legend,
    render_frame,
    WARN_BRN,
    BRN_MAX,
    CTR_MAX,
    CST_MAX,
    _rls_cache,
    _rls_blink,
    VERSION,
    _rls_check_worker,
    _rls_maybe_check,
    _RLS_TTL,
    breath_dot,
    SESSION_DOT,
    _BREATH_DOTS,
    char_width,
    spin_rls,
    _SPIN_RLS,
    render_update_modal,
    list_sessions,
    load_state,
    load_history,
    render_picker,
    cached_cross_session_costs,
    _cost_cache,
    cached_freshest_rate_limits,
    _rl_fresh_cache,
    flush,
    SYNC_ON,
    SYNC_OFF,
    render_menu,
    render_cost_breakdown,
    _model_code,
    _cost_thirds,
)
from transcripts import (
    _parse_ts,
    _model_label,
    scan_transcript_stats,
    _model_base,
    _get_pricing,
    _DEFAULT_PRICING,
    _aggregate_session_cost,
    _SESSION_COST_CACHE,
    _SESSION_COST_CACHE_MAX,
)

# Needed for sl_calc_rates identity assertion in TestCalcRates
from statusline import _calc_rates as sl_calc_rates


# ---------------------------------------------------------------------------
# Shared helpers (canonical home: tests/_helpers.py)
# ---------------------------------------------------------------------------
from tests._helpers import (
    _vlen,
    _full_data,
    _strip_ansi,
    _write_session,
    _write_transcript,
    _make_assistant_record,
)


# ---------------------------------------------------------------------------
# _fit_buf_height
# ---------------------------------------------------------------------------
class TestFitBufHeight(unittest.TestCase):

    def test_preserves_tail(self):
        footer = ["sep", "[q]qt"]
        buf = ["line"] * 20 + footer
        self.assertEqual(_fit_buf_height(buf, 10), 12)
        self.assertEqual(len(buf), 10)
        self.assertEqual(buf[-2:], footer)

    def test_pads_above_the_footer_when_short(self):
        buf = ["a", "b", "footer1", "footer2"]
        self.assertEqual(_fit_buf_height(buf, 20), 0)
        self.assertEqual(buf, ["a", "b"] + [""] * 16 + ["footer1", "footer2"])

    def test_blank_lines_go_first(self):
        buf = ["a", "", "b", "", "c", "", "f1", "f2"]
        self.assertEqual(_fit_buf_height(buf, 5), 0)
        self.assertEqual(buf, ["a", "b", "c", "f1", "f2"])

    def test_lowest_rank_goes_first_and_order_stays(self):
        buf = ["a", "sep", "b", "sep", "c", "f1", "f2"]
        ranks = {0: 100, 1: 1, 2: 10, 3: 1, 4: 20}
        self.assertEqual(_fit_buf_height(buf, 6, ranks), 0)  # the lower separator
        self.assertEqual(buf, ["a", "sep", "b", "c", "f1", "f2"])
        buf = ["a", "sep", "b", "sep", "c", "f1", "f2"]
        self.assertEqual(_fit_buf_height(buf, 4, ranks), 1)
        self.assertEqual(buf, ["a", "c", "f1", "f2"])

    def test_tiny_and_bad_heights(self):
        for rows, size in ((2, 2), (1, 1), (0, 1), (-5, 1), (None, 5)):
            buf = ["a", "b", "c", "f1", "f2"]
            _fit_buf_height(buf, rows)
            self.assertEqual(len(buf), 24 if rows is None else size)
        buf = []
        _fit_buf_height(buf, 10)
        self.assertEqual(len(buf), 10)


# ---------------------------------------------------------------------------
# Dashboard color roles — status follows the value, labels/money/info keep one role
# ---------------------------------------------------------------------------
class TestAuditRemediation20261114(unittest.TestCase):
    """AUD-20261114-cc-aio-mon-data-sources: F-001, F-003, F-004, N-001."""

    def _frame(self, data, **kw):
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            return monitor.render_frame(data, [], 80, 60, **kw)

    def _cost(self, data):
        with patch.object(transcripts, "_aggregate_session_cost", return_value=None):
            return _strip_ansi(monitor.render_cost_breakdown(data, [], 70, 60))

    # F-001 — last-request estimate uses the long-prompt tier and fast mode
    def test_last_request_uses_long_prompt_tier(self):
        d = {"model": {"id": "claude-haiku-5-5", "display_name": "Haiku 5.5"},
             "context_window": {"current_usage": {"input_tokens": 1000, "output_tokens": 2000,
                                                  "cache_read_input_tokens": 150000,
                                                  "cache_creation_input_tokens": 0}}}
        lines = self._cost(d)
        self.assertIn("CRD 150k ~0.0075 $", lines)  # 150k x $0.05/M long tier
        self.assertIn("OUT 2.0k ~0.0050 $", lines)

    def test_last_request_short_prompt_keeps_standard_tier(self):
        d = {"model": {"id": "claude-haiku-5-5", "display_name": "Haiku 5.5"},
             "context_window": {"current_usage": {"input_tokens": 1000, "output_tokens": 2000,
                                                  "cache_read_input_tokens": 50000,
                                                  "cache_creation_input_tokens": 0}}}
        self.assertIn("OUT 2.0k ~0.0010 $", self._cost(d))

    def test_last_request_fast_mode(self):
        base = {"model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
                "context_window": {"current_usage": {"output_tokens": 2000}}}
        fast = self._cost(dict(base, fast_mode=True))
        self.assertTrue(any(ln.startswith("LAST REQUEST (est., fast rates)") for ln in fast))
        self.assertIn("OUT 2.0k ~0.08 $", fast)
        std = self._cost(dict(base, fast_mode=False))
        self.assertTrue(any(ln.startswith("LAST REQUEST (est.)") for ln in std))
        self.assertIn("OUT 2.0k ~0.04 $", std)
        unknown = self._cost(base)
        self.assertTrue(any(ln.startswith("LAST REQUEST (est., std rates)") for ln in unknown))

    # F-003 — old rate limits are dimmed and carry their age
    def _rl_line(self, buf, label):
        return next(ln for ln in buf if _ANSI_RE.sub("", ln).startswith(label))

    def _rst_after(self, buf, label):
        i = next(i for i, ln in enumerate(buf) if _ANSI_RE.sub("", ln).startswith(label))
        return buf[i + 1]

    def test_old_rate_limits_dimmed_with_age(self):
        d = _full_data()
        buf = self._frame(d, rate_limits=d["rate_limits"], rate_limits_mtime=time.time() - 2 * 3600)
        line = self._rl_line(buf, "7DL")
        self.assertNotIn(C_GRN, line)
        rst = _ANSI_RE.sub("", self._rst_after(buf, "7DL"))
        self.assertTrue(rst.startswith("    RST:"))
        self.assertIn("(~2h old)", rst)

    def test_age_tag_fits_a_narrow_terminal(self):
        # The tag used to follow the full-width bar and was cut off at 46 cols.
        d = _full_data()
        buf = render_frame(d, [], 46, 60, rate_limits=d["rate_limits"],
                           rate_limits_mtime=time.time() - 14 * 3600)
        shown = [_ANSI_RE.sub("", truncate(ln, 46)) for ln in buf]
        self.assertTrue(any(ln.startswith("    RST:") and ln.endswith("(~14h old)") for ln in shown))

    def test_fresh_rate_limits_untagged(self):
        d = _full_data()
        buf = self._frame(d, rate_limits=d["rate_limits"], rate_limits_mtime=time.time() - 60)
        line = self._rl_line(buf, "5HL")
        self.assertNotIn("old)", _ANSI_RE.sub("", line))
        self.assertNotIn("old)", _ANSI_RE.sub("", self._rst_after(buf, "5HL")))
        self.assertIn(C_GRN, line)

    def test_each_window_dims_by_its_own_age(self):
        d = _full_data()
        now = time.time()
        buf = self._frame(d, rate_limits=d["rate_limits"],
                          rate_limits_mtime={"five_hour": now, "seven_day": now - 7200})
        self.assertIn(C_GRN, self._rl_line(buf, "5HL"))
        self.assertNotIn("old)", _ANSI_RE.sub("", self._rst_after(buf, "5HL")))
        self.assertIn("(~2h old)", _ANSI_RE.sub("", self._rst_after(buf, "7DL")))

    def test_rate_limits_mtime_follows_scan(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "abc-1.json"
            p.write_text(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 5}}}), encoding="utf-8")
            os.utime(p, (time.time() - 7200, time.time() - 7200))
            orig = (dict(monitor._rl_fresh_cache), dict(monitor._rl_last_good))
            try:
                monitor._rl_fresh_cache.update({"t": -1.0, "rl": None, "mt": None})
                monitor._rl_last_good.update({"rl": None, "mt": None})
                with patch.object(monitor, "DATA_DIR", pathlib.Path(td)):
                    monitor.cached_freshest_rate_limits(None, ttl=0)
                self.assertAlmostEqual(time.time() - monitor.cached_rate_limits_mtime()["five_hour"], 7200, delta=5)
            finally:
                monitor._rl_fresh_cache.clear(); monitor._rl_fresh_cache.update(orig[0])
                monitor._rl_last_good.clear(); monitor._rl_last_good.update(orig[1])

    def test_age_format(self):
        self.assertEqual([monitor._f_age(x) for x in (300, 13 * 3600, 3 * 86400)], ["5m", "13h", "3d"])

    # N-001 — CHR counts uncached input like Claude Code's hit ratio
    def test_chr_counts_uncached_input(self):
        cw = {"used_percentage": 10, "context_window_size": 1000000,
              "current_usage": {"input_tokens": 50000, "cache_read_input_tokens": 50000,
                                "cache_creation_input_tokens": 0}}
        line = _ANSI_RE.sub("", self._rl_line(self._frame(_full_data(context_window=cw)), "CHR"))
        self.assertTrue(line.endswith("50.0%"), line)

    # F-004.1 — fast mode, thinking off and cache misses are shown
    def test_settings_flags_and_drop_order(self):
        d = _full_data(fast_mode=True, thinking={"enabled": False}, effort={"level": "high"})
        self.assertEqual(monitor._settings_flags(d), ["fast", "thinking off"])
        line = _ANSI_RE.sub("", monitor._settings_line("Opus 5.5", "high", "", 80, lambda x: x, ["fast", "thinking off"]))
        self.assertEqual(line, "Opus 5.5 │ high │ fast │ thinking off")
        narrow = _ANSI_RE.sub("", monitor._settings_line("Opus 5.5", "high", "", 24, lambda x: x, ["fast", "thinking off"]))
        self.assertEqual(narrow, "Opus 5.5 │ high │ fast")
        self.assertEqual(monitor._settings_flags(_full_data(thinking={"enabled": True})), [])

    def test_cache_miss_tag(self):
        tag = _ANSI_RE.sub("", monitor._cache_miss_tag(
            {"misses": 2, "last_miss_cause": {"causes": ["ttl_expired_5m"]}}, lambda x: x))
        self.assertEqual(tag, " MISS: 2 ttl_expired_5m")
        self.assertEqual(monitor._cache_miss_tag({"misses": 0}, lambda x: x), "")
        self.assertEqual(monitor._cache_miss_tag(None, lambda x: x), "")

    # F-004.2 — Claude Code's session registry keeps an open session live
    def test_live_session_ids_from_registry(self):
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "live-1"}), encoding="utf-8")
            (d / "2.json").write_text(json.dumps({"pid": 999999999, "sessionId": "gone-2"}), encoding="utf-8")
            (d / "3.json").write_text("not json", encoding="utf-8")
            with patch.object(transcripts, "_SESSION_REGISTRY_DIR", d), \
                    patch.dict(transcripts._live_cache, {"t": -1.0, "ids": frozenset()}):
                self.assertEqual(transcripts.live_session_ids(ttl=0), frozenset({"live-1"}))

    def test_pid_alive(self):
        self.assertTrue(transcripts._pid_alive(os.getpid()))
        self.assertFalse(transcripts._pid_alive(0))
        self.assertFalse(transcripts._pid_alive("123"))
        self.assertFalse(transcripts._pid_alive(True))


class TestDashboardColorRoles(unittest.TestCase):

    def _frame(self, stale=False, **overrides):
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            return monitor.render_frame(_full_data(**overrides), [], 80, 60, stale=stale)

    def _line(self, buf, prefix):
        return next(ln for ln in buf if _ANSI_RE.sub("", ln).startswith(prefix))

    def test_ctx_bar_follows_thresholds(self):
        for pct, color in ((20, C_GRN), (60, C_YEL), (90, C_RED)):
            cw = {"used_percentage": pct, "context_window_size": 200000}
            line = self._line(self._frame(context_window=cw), "CTX")
            self.assertTrue(line.startswith(C_LABEL), pct)
            self.assertIn(color, line, pct)

    def test_low_rate_limit_is_green_not_yellow(self):
        line = self._line(self._frame(), "5HL")
        self.assertIn(C_GRN, line)
        self.assertNotIn(C_YEL, line)

    def test_low_cache_hit_rate_is_red(self):
        cw = {"used_percentage": 42, "context_window_size": 200000,
              "current_usage": {"cache_read_input_tokens": 1000,
                                "cache_creation_input_tokens": 9000}}
        line = self._line(self._frame(context_window=cw), "CHR")
        self.assertIn(C_RED, line)

    def test_ctx_tokens_come_from_context_not_percentage(self):
        # Issue #140: 15 % of the auto-compact window, 60.3k tokens, 1M window.
        cw = {"total_input_tokens": 60256, "context_window_size": 1000000,
              "used_percentage": 15,
              "current_usage": {"input_tokens": 2, "output_tokens": 16,
                                "cache_creation_input_tokens": 510,
                                "cache_read_input_tokens": 59744}}
        buf = self._frame(context_window=cw)
        plain = [_ANSI_RE.sub("", ln) for ln in buf]
        i = next(n for n, ln in enumerate(plain) if ln.startswith("CTX"))
        self.assertIn("60.3k", plain[i + 1])
        self.assertNotIn("150.0k", plain[i + 1])

    def test_high_cache_hit_rate_is_green(self):
        cw = {"used_percentage": 42, "context_window_size": 200000,
              "current_usage": {"cache_read_input_tokens": 9000,
                                "cache_creation_input_tokens": 1000}}
        line = self._line(self._frame(context_window=cw), "CHR")
        self.assertIn(C_GRN, line)

    def test_cost_is_money_colored(self):
        buf = self._frame()
        self.assertIn(C_MONEY, self._line(buf, "CST ["))
        self.assertIn(C_MONEY, self._line(buf, "    CST:"))

    def test_lines_changed_carry_signs(self):
        line = _ANSI_RE.sub("", self._line(self._frame(), "LNS:"))
        self.assertEqual(line, "LNS: +150 -30")

    def test_stale_frame_dims_placeholders(self):
        line = self._line(self._frame(stale=True), "    RTE: collecting")
        self.assertIn(C_DIM, line)
        self.assertNotIn(C_MUT, line)


# ---------------------------------------------------------------------------
# calc_rates
# ---------------------------------------------------------------------------
class TestCalcRates(unittest.TestCase):

    def _entry(self, t, cost, ctx_pct):
        return {"t": t, "cost": {"total_cost_usd": cost}, "context_window": {"used_percentage": ctx_pct}}

    def test_two_entries_compute_per_minute_rates(self):
        hist = [self._entry(1_600_000_000, 0.0, 10.0), self._entry(1_600_000_060, 0.06, 20.0)]
        cpm, xpm = calc_rates(hist)
        self.assertAlmostEqual(cpm, 0.06, places=5)
        self.assertAlmostEqual(xpm, 10.0, places=5)

    def test_too_few_entries(self):
        self.assertEqual(calc_rates([]), (None, None))
        self.assertEqual(calc_rates([self._entry(1_600_000_000, 0, 0)]), (None, None))

    def test_dt_too_small(self):
        hist = [self._entry(1_600_000_000, 0, 0), self._entry(1_600_000_005, 1, 10)]
        self.assertEqual(calc_rates(hist), (None, None))

    def test_implausible_timestamp_zero(self):
        hist = [self._entry(0, 0, 0), self._entry(1_600_000_060, 1, 10)]
        self.assertEqual(calc_rates(hist), (None, None))

    def test_implausible_timestamp_pre2020(self):
        # 2019-01-01 = 1546300800
        hist = [self._entry(1_546_300_800, 0, 0), self._entry(1_546_300_860, 1, 10)]
        self.assertEqual(calc_rates(hist), (None, None))

    def test_missing_t_field(self):
        hist = [{"cost": {"total_cost_usd": 0}}, {"t": 1_600_000_060, "cost": {"total_cost_usd": 1}}]
        self.assertEqual(calc_rates(hist), (None, None))

    def test_implausible_t1_pre2020(self):
        """Both endpoints must pass MIN_EPOCH (statusline used to check only t0)."""
        hist = [self._entry(1_600_000_000, 0, 0), self._entry(1_546_300_860, 1, 10)]
        self.assertEqual(calc_rates(hist), (None, None))

    def test_decreasing_cost_brn_none(self):
        hist = [self._entry(1_600_000_000, 1.0, 50.0), self._entry(1_600_000_060, 0.5, 55.0)]
        brn, ctr = calc_rates(hist)
        self.assertIsNone(brn)
        self.assertIsNotNone(ctr)

    def test_decreasing_ctx_ctr_none(self):
        hist = [self._entry(1_600_000_000, 0.0, 60.0), self._entry(1_600_000_060, 0.1, 50.0)]
        brn, ctr = calc_rates(hist)
        self.assertIsNotNone(brn)
        self.assertIsNone(ctr)

    def test_monitor_and_statusline_alias_shared_calc_rates(self):
        """SSoT regression guard: both monitor and statusline must re-export
        shared.calc_rates by identity (not a wrapped/forked copy)."""
        from monitor import calc_rates as m_cr
        self.assertIs(m_cr, shared.calc_rates)
        self.assertIs(sl_calc_rates, shared.calc_rates)

    # H-1 regression: explicit JSON null on cost/context_window must not
    # AttributeError. Statusline.write_shared_state always emits dict shapes,
    # but a corrupt or manually-edited .jsonl can carry `"cost": null` — the
    # render loop must keep running, so calc_rates degrades to the same
    # default-zero path as a missing key (None becomes 0 via _num default).
    def test_explicit_null_cost_does_not_crash(self):
        hist = [
            {"t": 1_600_000_000, "cost": None, "context_window": {"used_percentage": 10.0}},
            {"t": 1_600_000_060, "cost": None, "context_window": {"used_percentage": 20.0}},
        ]
        brn, ctr = calc_rates(hist)
        self.assertEqual(brn, 0.0)
        self.assertAlmostEqual(ctr, 10.0, places=5)

    def test_explicit_null_context_window_does_not_crash(self):
        hist = [
            {"t": 1_600_000_000, "cost": {"total_cost_usd": 0.0}, "context_window": None},
            {"t": 1_600_000_060, "cost": {"total_cost_usd": 0.06}, "context_window": None},
        ]
        brn, ctr = calc_rates(hist)
        self.assertAlmostEqual(brn, 0.06, places=5)
        self.assertEqual(ctr, 0.0)

    def test_mixed_null_and_present_cost_does_not_crash(self):
        # Most realistic corruption: only one endpoint is null. Pre-fix this
        # path triggered `None.get(...)` AttributeError on the null side.
        hist = [
            {"t": 1_600_000_000, "cost": None, "context_window": None},
            {"t": 1_600_000_060, "cost": {"total_cost_usd": 0.06}, "context_window": {"used_percentage": 20.0}},
        ]
        brn, ctr = calc_rates(hist)
        self.assertAlmostEqual(brn, 0.06, places=5)
        self.assertIsNone(ctr)  # one percentage reading gives no rate


# ---------------------------------------------------------------------------
# _num
# ---------------------------------------------------------------------------
class TestNum(unittest.TestCase):

    def test_float(self):
        self.assertEqual(_num(3.14), 3.14)

    def test_int(self):
        self.assertEqual(_num(42), 42.0)

    def test_string_numeric(self):
        self.assertEqual(_num("7.5"), 7.5)

    def test_none_returns_default(self):
        self.assertEqual(_num(None), 0)
        self.assertEqual(_num(None, 99), 99)

    def test_string_invalid(self):
        self.assertEqual(_num("abc"), 0)
        self.assertEqual(_num("abc", -1), -1)

    def test_list_invalid(self):
        self.assertEqual(_num([1, 2]), 0)


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------
class TestFormatters(unittest.TestCase):

    def test_f_tok_none(self):
        self.assertEqual(f_tok(None), "--")

    def test_f_tok_zero(self):
        self.assertEqual(f_tok(0), "--")

    def test_f_tok_small(self):
        self.assertEqual(f_tok(500), "500")

    def test_f_tok_kilo(self):
        self.assertEqual(f_tok(1500), "1.5k")

    def test_f_tok_mega(self):
        self.assertEqual(f_tok(1_000_000), "1M")

    def test_f_cost_none(self):
        self.assertEqual(f_cost(None), "--")

    def test_f_cost_zero(self):
        self.assertEqual(f_cost(0), "--")

    def test_f_cost_small(self):
        self.assertIn("$", f_cost(0.001))

    def test_f_cost_normal(self):
        self.assertEqual(f_cost(1.5), "1.50 $")

    def test_f_dur_none(self):
        self.assertEqual(f_dur(None), "--")

    def test_f_dur_seconds(self):
        self.assertEqual(f_dur(45_000), "45s")

    def test_f_dur_minutes(self):
        self.assertEqual(f_dur(90_000), "1m 30s")

    def test_f_dur_hours(self):
        self.assertEqual(f_dur(3_661_000), "1h 01m")

    def test_f_cd_none(self):
        self.assertEqual(f_cd(None), "--")

    def test_f_cd_past(self):
        self.assertEqual(f_cd(1_000_000), "now")

    def test_f_cd_string(self):
        # string epoch that can be coerced — +7260s = 2h 1m → contains "h"
        import time
        result = f_cd(str(int(time.time()) + 7260))
        self.assertIn("h", result)


# ===========================================================================
# STATUSLINE TESTS
# ===========================================================================
# (_vlen and _full_data already imported above from tests._helpers)


# ---------------------------------------------------------------------------
# _sanitize
# ---------------------------------------------------------------------------
class TestFixedRangeConstants(unittest.TestCase):

    def test_brn_max_value(self):
        self.assertEqual(BRN_MAX, 10.0)

    def test_ctr_max_value(self):
        self.assertEqual(CTR_MAX, 10.0)

    def test_cst_max_value(self):
        self.assertEqual(CST_MAX, 1000.0)

    def test_warn_brn_default(self):
        self.assertEqual(WARN_BRN, 3.0)


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------
class TestCollectWarnings(unittest.TestCase):

    def test_no_warnings_healthy(self):
        data = _full_data()
        self.assertEqual(collect_warnings(data, 0.01, 0.1), [])

    def test_ctf_under_30min(self):
        data = _full_data()
        data["context_window"]["used_percentage"] = 70
        warns = collect_warnings(data, 0.01, 5.0)  # 30% / 5 = 6 min
        self.assertTrue(any("CTF" in w for w in warns))

    def test_ctf_over_30min_no_warn(self):
        data = _full_data()
        data["context_window"]["used_percentage"] = 10
        warns = collect_warnings(data, 0.01, 0.1)  # 90% / 0.1 = 900 min
        self.assertFalse(any("CTF" in w for w in warns))

    def test_5hl_above_80_no_warn(self):
        data = _full_data()
        data["rate_limits"]["five_hour"]["used_percentage"] = 85
        warns = collect_warnings(data, 0.01, 0.1)
        self.assertFalse(any("5HL" in w for w in warns))

    def test_7dl_above_80_no_warn(self):
        data = _full_data()
        data["rate_limits"]["seven_day"]["used_percentage"] = 90
        warns = collect_warnings(data, 0.01, 0.1)
        self.assertFalse(any("7DL" in w for w in warns))

    def test_brn_above_threshold(self):
        warns = collect_warnings(_full_data(), WARN_BRN + 0.01, 0.1)
        self.assertTrue(any("BRN" in w for w in warns))

    def test_brn_below_threshold(self):
        warns = collect_warnings(_full_data(), 0.01, 0.1)
        self.assertFalse(any("BRN" in w for w in warns))

    def test_multiple_warnings(self):
        data = _full_data()
        data["context_window"]["used_percentage"] = 95
        warns = collect_warnings(data, WARN_BRN + 0.5, 5.0)  # CTF + BRN
        self.assertGreaterEqual(len(warns), 2)


# ---------------------------------------------------------------------------
# truncate
# ---------------------------------------------------------------------------
class TestTruncate(unittest.TestCase):

    def test_short_unchanged(self):
        self.assertEqual(truncate("abc", 10), "abc")

    def test_exact_length(self):
        self.assertEqual(_vlen(truncate("abcde", 5)), 5)

    def test_truncates_long(self):
        result = truncate("abcdefghij", 5)
        self.assertEqual(_vlen(result), 5)

    def test_preserves_ansi(self):
        s = f"\033[31mhello world\033[0m"
        result = truncate(s, 5)
        self.assertEqual(_vlen(result), 5)
        self.assertIn("hello", result)

    def test_zero_width(self):
        result = truncate("abc", 0)
        self.assertEqual(_vlen(result), 0)


# ---------------------------------------------------------------------------
# mkbar
# ---------------------------------------------------------------------------
class TestMkbar(unittest.TestCase):

    def test_zero_percent(self):
        result = mkbar(0)
        plain = _ANSI_RE.sub("", result)
        self.assertIn("0.0", plain)
        self.assertIn("[", plain)
        self.assertIn("]", plain)

    def test_100_percent(self):
        result = mkbar(100)
        plain = _ANSI_RE.sub("", result)
        self.assertIn("100.0", plain)

    def test_clamps_negative(self):
        result = mkbar(-10)
        plain = _ANSI_RE.sub("", result)
        self.assertIn("0.0", plain)

    def test_clamps_over_100(self):
        result = mkbar(150)
        plain = _ANSI_RE.sub("", result)
        self.assertIn("100.0", plain)

    def test_green_under_50(self):
        result = mkbar(30)
        self.assertIn(C_GRN, result)

    def test_yellow_50_79(self):
        result = mkbar(60)
        self.assertIn(C_YEL, result)

    def test_red_over_80(self):
        result = mkbar(90)
        self.assertIn(C_RED, result)

    def test_custom_color(self):
        result = mkbar(30, C_ORN)
        self.assertIn(C_ORN, result)

    def test_visual_width(self):
        result = mkbar(50)
        plain = _ANSI_RE.sub("", result)
        # [████░░░]  XX.X %  → brackets + BAR_W + space + percent
        self.assertIn("[", plain)
        self.assertIn("]", plain)


# ---------------------------------------------------------------------------
# IPC — write_shared_state / _trim_history
# ---------------------------------------------------------------------------
class TestCalcCrossSessionCosts(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib
        import monitor
        self.tmpdir = tempfile.mkdtemp()
        self._orig = monitor.DATA_DIR
        monitor.DATA_DIR = pathlib.Path(self.tmpdir)

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_empty_dir(self):
        today, week = calc_cross_session_costs()
        self.assertEqual(today, 0.0)
        self.assertEqual(week, 0.0)

    def test_single_session(self):
        import pathlib, json, time
        from datetime import datetime
        now = time.time()
        today_start = datetime.combine(datetime.today().date(),
                                       datetime.min.time()).timestamp()
        entries = [
            json.dumps({"t": today_start - 100, "cost": {"total_cost_usd": 0.0}}),
            json.dumps({"t": now, "cost": {"total_cost_usd": 5.0}}),
        ]
        jl = pathlib.Path(self.tmpdir) / "sess1.jsonl"
        jl.write_text("\n".join(entries) + "\n", encoding="utf-8")
        today, week = calc_cross_session_costs()
        self.assertAlmostEqual(today, 5.0, places=2)
        self.assertGreater(week, 0.0)

    def test_newer_schema_lines_skipped(self):
        import pathlib, json, time
        from datetime import datetime
        today_start = datetime.combine(datetime.today().date(),
                                       datetime.min.time()).timestamp()
        entries = [
            json.dumps({"t": today_start - 100, "cost": {"total_cost_usd": 0.0}}),
            json.dumps({"t": time.time(), "cost": {"total_cost_usd": 5.0},
                        "_schema_version": shared.SCHEMA_VERSION + 1}),
        ]
        jl = pathlib.Path(self.tmpdir) / "sess2.jsonl"
        jl.write_text("\n".join(entries) + "\n", encoding="utf-8")
        today, _week = calc_cross_session_costs()
        self.assertEqual(today, 0.0)

    def test_invalid_sid_skipped(self):
        import pathlib
        jl = pathlib.Path(self.tmpdir) / "..evil.jsonl"
        jl.write_text('{"t": 1, "cost": {"total_cost_usd": 999}}\n', encoding="utf-8")
        today, week = calc_cross_session_costs()
        self.assertEqual(today, 0.0)


# ---------------------------------------------------------------------------
# cached_cross_session_costs
# ---------------------------------------------------------------------------
class TestCachedCrossSessionCosts(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib, monitor
        self.tmpdir = tempfile.mkdtemp()
        self._orig = monitor.DATA_DIR
        t = monitor._cost_scan_thread
        if t is not None:
            t.join(timeout=10.0)  # a worker left by an earlier test would write into our cache
        self._orig_cache = _cost_cache.copy()
        monitor.DATA_DIR = pathlib.Path(self.tmpdir)
        _cost_cache.update({"t": 0, "today": 0.0, "week": 0.0})
        monitor._cost_scan_thread = None

    def tearDown(self):
        import shutil, monitor
        t = monitor._cost_scan_thread
        if t is not None:
            t.join(timeout=2.0)  # don't let a worker outlive the patched DATA_DIR
        monitor.DATA_DIR = self._orig
        _cost_cache.update(self._orig_cache)
        monitor._cost_scan_thread = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ttl_returns_cached(self):
        import time
        _cost_cache.update({"t": time.monotonic(), "today": 42.0, "week": 99.0})
        today, week = cached_cross_session_costs(ttl=60)
        self.assertEqual(today, 42.0)
        self.assertEqual(week, 99.0)

    def test_ttl_expired_kicks_async_refresh(self):
        # Non-blocking: an expired TTL returns the cached value immediately and
        # refreshes off-thread. Block the worker's compute so the immediate
        # return is deterministically the stale value — otherwise the worker can
        # win the race and overwrite the cache before the assertion (flaky on
        # fast CI).
        import monitor, threading
        from unittest.mock import patch
        gate = threading.Event()

        def blocked_calc(counted=None):
            gate.wait(2.0)
            return (0.0, 0.0)

        _cost_cache.update({"t": 0, "today": 42.0, "week": 99.0})
        with patch.object(monitor, "calc_cross_session_costs", blocked_calc):
            today, week = cached_cross_session_costs(ttl=0)
            self.assertEqual((today, week), (42.0, 99.0))  # worker blocked -> stale
            t = monitor._cost_scan_thread
            self.assertIsNotNone(t)
            gate.set()  # release the worker
            t.join(timeout=2.0)
        self.assertEqual((_cost_cache["today"], _cost_cache["week"]), (0.0, 0.0))

    def test_worker_aggregates_into_cache(self):
        # The worker itself computes and writes the cache (empty dir -> zeros).
        import monitor
        _cost_cache.update({"t": 0, "today": 1.0, "week": 2.0})
        monitor._cost_scan_worker()
        self.assertEqual((_cost_cache["today"], _cost_cache["week"]), (0.0, 0.0))
        self.assertGreater(_cost_cache["t"], 0)


# ---------------------------------------------------------------------------
# cached_freshest_rate_limits
# ---------------------------------------------------------------------------
class TestCachedFreshestRateLimits(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib, monitor
        self.tmpdir = tempfile.mkdtemp()
        self._orig = monitor.DATA_DIR
        self._orig_cache = _rl_fresh_cache.copy()
        self._orig_last_good = monitor._rl_last_good["rl"]
        monitor.DATA_DIR = pathlib.Path(self.tmpdir)
        _rl_fresh_cache.update({"t": -1.0, "rl": None})  # force a fresh scan
        monitor._rl_last_good["rl"] = None  # F-03: reset last-good between tests

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        _rl_fresh_cache.update(self._orig_cache)
        monitor._rl_last_good["rl"] = self._orig_last_good
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, sid, rl, age=0.0):
        import pathlib, json, os, time
        p = pathlib.Path(self.tmpdir) / f"{sid}.json"
        payload = {"model": {"display_name": "X"}, "_schema_version": 1}
        if rl is not None:
            payload["rate_limits"] = rl
        p.write_text(json.dumps(payload), encoding="utf-8")
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return p

    def test_empty_dir_returns_fallback(self):
        fb = {"five_hour": {"used_percentage": 7}}
        self.assertIs(cached_freshest_rate_limits(fb), fb)

    def test_picks_freshest_across_sessions(self):
        # Older snapshot 66%, newer snapshot 53% — newest mtime must win even
        # though we ask while "viewing" the older one.
        sid_old = "11111111-1111-1111-1111-111111111111"
        sid_new = "22222222-2222-2222-2222-222222222222"
        self._write(sid_old, {"five_hour": {"used_percentage": 66}}, age=3600)
        self._write(sid_new, {"five_hour": {"used_percentage": 53}}, age=0)
        fb = {"five_hour": {"used_percentage": 66}}  # the stale viewed session
        out = cached_freshest_rate_limits(fb)
        self.assertEqual(out["five_hour"]["used_percentage"], 53)

    def test_fallback_when_no_snapshot_has_limits(self):
        # A fresher snapshot without rate_limits must not shadow the fallback
        # when last-good is also None (fresh state — _rl_last_good reset in setUp).
        self._write("33333333-3333-3333-3333-333333333333", None, age=0)
        fb = {"five_hour": {"used_percentage": 12}}
        self.assertIs(cached_freshest_rate_limits(fb), fb)

    def test_last_good_survives_snapshot_without_limits(self):
        # F-03 / RL-002: after a scan that found rate_limits, a subsequent scan
        # that finds NO rate_limits (e.g. idle session snapshot) must return the
        # last-known good value rather than blinking back to the fallback.
        import monitor
        good_rl = {"five_hour": {"used_percentage": 42}}
        # First call: snapshot carries rate_limits -> populates last-good.
        sid_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self._write(sid_a, good_rl, age=0)
        result1 = cached_freshest_rate_limits({"five_hour": {"used_percentage": 0}}, ttl=0)
        self.assertEqual(result1["five_hour"]["used_percentage"], 42)
        self.assertEqual(monitor._rl_last_good["rl"]["five_hour"]["used_percentage"], 42)
        # Second call: same snapshot now lacks rate_limits; last-good must be served.
        self._write(sid_a, None, age=0)
        _rl_fresh_cache.update({"t": -1.0, "rl": None})  # force re-scan
        fb2 = {"five_hour": {"used_percentage": 0}}
        result2 = cached_freshest_rate_limits(fb2, ttl=0)
        self.assertEqual(result2["five_hour"]["used_percentage"], 42,
                         "expected last-good, got fallback or wrong value")

    def test_recursionerror_snapshot_returns_fallback(self):
        self._write("33333333-3333-3333-3333-333333333333",
                    {"five_hour": {"used_percentage": 99}}, age=0)
        fb = {"five_hour": {"used_percentage": 12}}
        with patch("monitor.json.loads", side_effect=RecursionError("json depth")):
            self.assertIs(cached_freshest_rate_limits(fb), fb)

    def test_ttl_returns_cached(self):
        import time
        cached = {"five_hour": {"used_percentage": 99}}
        _rl_fresh_cache.update({"t": time.monotonic(), "rl": cached})
        # Even with a snapshot on disk, a warm TTL returns the cached value.
        self._write("44444444-4444-4444-4444-444444444444",
                    {"five_hour": {"used_percentage": 5}}, age=0)
        self.assertIs(cached_freshest_rate_limits({"x": 1}, ttl=60), cached)

    def test_ttl_cached_none_returns_last_good_then_fallback(self):
        # F-03: cache-hit with rl=None should serve last-good if available,
        # otherwise fallback.  Simulates the case where the cache was written
        # with result=None (no limits found) but last-good has a value.
        import time, monitor
        fb = {"five_hour": {"used_percentage": 0}}
        last_good = {"five_hour": {"used_percentage": 77}}
        monitor._rl_last_good["rl"] = last_good
        _rl_fresh_cache.update({"t": time.monotonic(), "rl": None})
        result = cached_freshest_rate_limits(fb, ttl=60)
        self.assertIs(result, last_good)
        # With no last-good, must fall through to fallback.
        monitor._rl_last_good["rl"] = None
        _rl_fresh_cache.update({"t": time.monotonic(), "rl": None})
        self.assertIs(cached_freshest_rate_limits(fb, ttl=60), fb)

    def test_render_frame_override_beats_session_field(self):
        data = _full_data()
        data["rate_limits"] = {"five_hour": {"used_percentage": 11, "resets_at": 9999999999}}
        ov = {"five_hour": {"used_percentage": 88, "resets_at": 9999999999}}
        line = next(l for l in render_frame(data, [], 80, 40, rate_limits=ov) if "5HL" in l)
        self.assertIn("88", _ANSI_RE.sub("", line))


# ---------------------------------------------------------------------------
# _parse_ts
# ---------------------------------------------------------------------------
class TestParseTs(unittest.TestCase):

    def test_iso_basic(self):
        ts = _parse_ts("2026-04-12T17:23:27.144")
        self.assertGreater(ts, 0)

    def test_iso_z_suffix(self):
        ts = _parse_ts("2026-04-12T17:23:27.144Z")
        self.assertGreater(ts, 0)

    def test_iso_positive_offset(self):
        ts = _parse_ts("2026-04-12T17:23:27.144+05:30")
        self.assertGreater(ts, 0)

    def test_iso_negative_offset(self):
        ts = _parse_ts("2026-04-12T17:23:27.144-05:00")
        self.assertGreater(ts, 0)

    def test_empty_string(self):
        self.assertEqual(_parse_ts(""), 0)

    def test_none(self):
        self.assertEqual(_parse_ts(None), 0)

    def test_malformed(self):
        self.assertEqual(_parse_ts("not-a-date"), 0)

    def test_integer_timestamp_returns_zero(self):
        # F-24 / CORRECTNESS-001: integer unix timestamps must return 0,
        # not raise AttributeError (.replace() does not exist on int).
        self.assertEqual(_parse_ts(1_700_000_000), 0)

    def test_float_timestamp_returns_zero(self):
        # Same guard: float input must not propagate AttributeError.
        self.assertEqual(_parse_ts(1_700_000_000.5), 0)

    def test_consistent_across_formats(self):
        """Z is UTC, explicit offsets are honoured; no-tz parses naive local."""
        from datetime import datetime as _dt, timezone as _tz
        naive = _parse_ts("2026-04-12T17:23:27")
        zulu = _parse_ts("2026-04-12T17:23:27Z")
        self.assertEqual(
            zulu, _dt(2026, 4, 12, 17, 23, 27, tzinfo=_tz.utc).timestamp())
        self.assertEqual(naive, _dt(2026, 4, 12, 17, 23, 27).timestamp())
        # The same instant written with a +02:00 offset must equal the Z form
        # (the pre-fix parser stripped the offset and drifted by the local
        # UTC offset).
        self.assertEqual(_parse_ts("2026-04-12T19:23:27+02:00"), zulu)


# ---------------------------------------------------------------------------
# _aggregate_transcript — malformed-record guards
# ---------------------------------------------------------------------------
class TestAggregateTranscriptGuards(unittest.TestCase):
    """A record whose "message" is a *string* containing the substring
    "usage" used to crash the stats aggregation with AttributeError
    (str.get) — uncaught by the OSError/UnicodeDecodeError handler."""

    def test_non_dict_message_and_usage_are_skipped(self):
        import monitor
        with tempfile.TemporaryDirectory() as td:
            jl = pathlib.Path(td) / "sess.jsonl"
            ts = "2026-04-12T17:23:27Z"
            lines = [
                json.dumps({"type": "assistant", "timestamp": ts,
                            "message": "free text mentioning usage"}),
                json.dumps({"type": "assistant", "timestamp": ts,
                            "message": {"model": "m1", "usage": "not-a-dict"}}),
                json.dumps({"type": "assistant", "timestamp": ts,
                            "message": {"model": {"x": 1},
                                        "usage": {"input_tokens": 1}}}),
                json.dumps({"type": "assistant", "timestamp": ts,
                            "message": {"model": "m1",
                                        "usage": {"input_tokens": 5,
                                                  "output_tokens": 7}}}),
            ]
            jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
            st = jl.lstat()
            models, active_days, daily_tokens, session_times = {}, set(), {}, {}
            transcripts._aggregate_transcript(
                jl, st, "sess", False, 0,
                models, active_days, daily_tokens, session_times)
            self.assertEqual(list(models), ["m1"])
            self.assertEqual(models["m1"]["input"], 5)
            self.assertEqual(models["m1"]["calls"], 1)


# ---------------------------------------------------------------------------
# _calc_streaks
# ---------------------------------------------------------------------------
class TestCalcStreaks(unittest.TestCase):

    # Frozen "now" so streak math is deterministic regardless of when the
    # suite runs (T-P2-6). _calc_streaks calls both datetime.now() and
    # datetime.strptime; setUp patches monitor.datetime so .now() returns
    # FROZEN_NOW while .strptime keeps delegating to the real implementation.
    FROZEN_NOW = __import__("datetime").datetime(2026, 5, 25, 12, 0, 0)

    def setUp(self):
        from datetime import datetime as _real_dt
        patcher = patch("monitor.datetime")
        self.mock_dt = patcher.start()
        self.addCleanup(patcher.stop)
        self.mock_dt.now.return_value = self.FROZEN_NOW
        self.mock_dt.strptime = _real_dt.strptime

    def test_empty_returns_0_0(self):
        self.assertEqual(_calc_streaks(set()), (0, 0))

    def test_single_day_today(self):
        today = self.FROZEN_NOW.strftime("%Y-%m-%d")
        current, longest = _calc_streaks({today})
        self.assertEqual(current, 1)
        self.assertEqual(longest, 1)

    def test_single_day_past(self):
        current, longest = _calc_streaks({"2020-01-01"})
        self.assertEqual(current, 0)
        self.assertEqual(longest, 1)

    def test_consecutive_3_days_ending_today(self):
        from datetime import timedelta
        today = self.FROZEN_NOW.date()
        days = {(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)}
        current, longest = _calc_streaks(days)
        self.assertEqual(current, 3)
        self.assertEqual(longest, 3)

    def test_gap_breaks_streak(self):
        from datetime import timedelta
        today = self.FROZEN_NOW.date()
        # today + 3 days ago (gap at yesterday)
        days = {
            today.strftime("%Y-%m-%d"),
            (today - timedelta(days=3)).strftime("%Y-%m-%d"),
        }
        current, longest = _calc_streaks(days)
        self.assertEqual(current, 1)
        self.assertEqual(longest, 1)

    def test_longest_in_past_not_current(self):
        from datetime import timedelta
        today = self.FROZEN_NOW.date()
        # 5-day streak in past, 1-day current
        past = {(today - timedelta(days=20 + i)).strftime("%Y-%m-%d") for i in range(5)}
        current_day = {today.strftime("%Y-%m-%d")}
        current, longest = _calc_streaks(past | current_day)
        self.assertEqual(current, 1)
        self.assertEqual(longest, 5)


# ---------------------------------------------------------------------------
# _model_label
# ---------------------------------------------------------------------------
class TestModelLabel(unittest.TestCase):

    def test_known_opus(self):
        self.assertEqual(_model_label("claude-opus-4-6"), "Opus 4.6")

    def test_known_opus_47(self):
        self.assertEqual(_model_label("claude-opus-4-7"), "Opus 4.7")

    def test_known_sonnet(self):
        self.assertEqual(_model_label("claude-sonnet-4-6"), "Sonnet 4.6")

    def test_known_haiku(self):
        self.assertEqual(_model_label("claude-haiku-4-5-20251001"), "Haiku 4.5")

    def test_short_haiku(self):
        self.assertEqual(_model_label("haiku"), "Haiku")

    def test_short_sonnet(self):
        self.assertEqual(_model_label("sonnet"), "Sonnet")

    def test_short_opus(self):
        self.assertEqual(_model_label("opus"), "Opus")

    def test_unknown_passthrough(self):
        self.assertEqual(_model_label("claude-future-99"), "claude-future-99")

    def test_dynamic_regex_opus(self):
        self.assertEqual(_model_label("claude-opus-99-9"), "Opus 99.9")

    def test_dynamic_regex_sonnet(self):
        self.assertEqual(_model_label("claude-sonnet-5-0"), "Sonnet 5.0")

    def test_dynamic_regex_haiku(self):
        self.assertEqual(_model_label("claude-haiku-5-1"), "Haiku 5.1")

    def test_empty_returns_question(self):
        self.assertEqual(_model_label(""), "?")

    def test_bracket_suffix_stripped(self):
        self.assertEqual(_model_label("claude-opus-4-7[1m]"), "Opus 4.7")

    def test_retired_haiku_35_dated(self):
        self.assertEqual(_model_label("claude-3-5-haiku-20241022"), "Haiku 3.5")

    def test_mythos_5(self):
        self.assertEqual(_model_label("claude-mythos-5"), "Mythos 5")

    def test_fable_5_variants(self):
        self.assertEqual(_model_label("claude-fable-5"), "Fable 5")
        self.assertEqual(_model_label("claude-fable-5-1-20260101[1m]"), "Fable 5.1")

    def test_short_fable(self):
        self.assertEqual(_model_label("fable"), "Fable")

    def test_major_only_family_version(self):
        self.assertEqual(_model_label("claude-opus-5"), "Opus 5")

    def test_unknown_claude_family_is_preserved(self):
        self.assertEqual(_model_label("claude-future-5"), "claude-future-5")


class TestEnvFloat(unittest.TestCase):

    def test_valid_float(self):
        from monitor import _env_float
        os.environ["_TEST_ENV_FLOAT"] = "5.0"
        try:
            self.assertEqual(_env_float("_TEST_ENV_FLOAT", 10.0), 5.0)
        finally:
            os.environ.pop("_TEST_ENV_FLOAT", None)

    def test_missing_uses_default(self):
        from monitor import _env_float
        os.environ.pop("_TEST_ENV_FLOAT_MISSING", None)
        self.assertEqual(_env_float("_TEST_ENV_FLOAT_MISSING", 7.5), 7.5)

    def test_invalid_uses_default(self):
        from monitor import _env_float
        os.environ["_TEST_ENV_FLOAT_BAD"] = "notanumber"
        try:
            self.assertEqual(_env_float("_TEST_ENV_FLOAT_BAD", 2.0), 2.0)
        finally:
            os.environ.pop("_TEST_ENV_FLOAT_BAD", None)


# ---------------------------------------------------------------------------
# scan_transcript_stats
# ---------------------------------------------------------------------------
class TestScanTranscriptStats(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib, monitor
        self.tmpdir = tempfile.mkdtemp()
        self._orig = transcripts._CLAUDE_DIR
        self._orig_cache = transcripts._usage_cache.copy()
        transcripts._CLAUDE_DIR = pathlib.Path(self.tmpdir)
        transcripts._usage_cache.clear()

    def tearDown(self):
        import shutil, monitor
        transcripts._CLAUDE_DIR = self._orig
        transcripts._usage_cache.clear()
        transcripts._usage_cache.update(self._orig_cache)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_empty_dir(self):
        models, ov = scan_transcript_stats("all", ttl=0)
        self.assertEqual(models, {})
        self.assertEqual(ov["sessions"], 0)

    def test_single_session(self):
        import json
        lines = [
            json.dumps({"type": "user", "timestamp": "2026-04-12T10:00:00Z"}),
            json.dumps({
                "type": "assistant",
                "timestamp": "2026-04-12T10:05:00Z",
                "message": {
                    "model": "claude-opus-4-6",
                    "usage": {"input_tokens": 100, "output_tokens": 200},
                },
            }),
            json.dumps({
                "type": "assistant",
                "timestamp": "2026-04-12T10:10:00Z",
                "message": {
                    "model": "claude-opus-4-6",
                    "usage": {"input_tokens": 50, "output_tokens": 80},
                },
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, ov = scan_transcript_stats("all", ttl=0)
        self.assertEqual(models["claude-opus-4-6"]["input"], 150)
        self.assertEqual(models["claude-opus-4-6"]["output"], 280)
        self.assertEqual(models["claude-opus-4-6"]["calls"], 2)
        self.assertEqual(ov["sessions"], 1)
        self.assertIn("2026-04-12", ov["active_days"])

    def test_subagent_excluded_from_session_count(self):
        import json
        main_lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 10, "output_tokens": 20}},
        })]
        sub_lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
            "message": {"model": "claude-haiku-4-5-20251001",
                        "usage": {"input_tokens": 5, "output_tokens": 10}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", main_lines)
        _write_session(self.tmpdir, "proj1", "sess1", sub_lines, subagent=True)
        models, ov = scan_transcript_stats("all", ttl=0)
        # Session count: only main session, not subagent
        self.assertEqual(ov["sessions"], 1)
        # But tokens from subagent are included
        self.assertIn("claude-haiku-4-5-20251001", models)

    def test_malformed_lines_skipped(self):
        import json
        lines = [
            "not json at all",
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 10, "output_tokens": 20}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, ov = scan_transcript_stats("all", ttl=0)
        self.assertEqual(models["claude-opus-4-6"]["calls"], 1)

    def test_ttl_cache(self):
        import json, monitor
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 10, "output_tokens": 20}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        # First call populates cache
        m1, _ = scan_transcript_stats("all", ttl=60)
        self.assertEqual(m1["claude-opus-4-6"]["calls"], 1)
        # Write more data
        lines.append(json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 10, "output_tokens": 20}},
        }))
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        # Cached — should still show 1 call
        m2, _ = scan_transcript_stats("all", ttl=60)
        self.assertEqual(m2["claude-opus-4-6"]["calls"], 1)
        # Force refresh
        m3, _ = scan_transcript_stats("all", ttl=0)
        self.assertEqual(m3["claude-opus-4-6"]["calls"], 2)

    def test_daily_tokens(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 100, "output_tokens": 200}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        _, ov = scan_transcript_stats("all", ttl=0)
        self.assertEqual(ov["daily_tokens"].get("2026-04-12"), 300)

    def test_daily_tokens_includes_cache(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {
                            "input_tokens": 100,
                            "output_tokens": 200,
                            "cache_read_input_tokens": 5000,
                            "cache_creation_input_tokens": 300,
                        }},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        _, ov = scan_transcript_stats("all", ttl=0)
        self.assertEqual(ov["daily_tokens"].get("2026-04-12"), 5600)

    def test_longest_session_duration(self):
        import json
        lines = [
            json.dumps({"type": "user", "timestamp": "2026-04-12T10:00:00Z"}),
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T11:00:00Z",
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 10, "output_tokens": 20}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        _, ov = scan_transcript_stats("all", ttl=0)
        # 1 hour = 3600000 ms
        self.assertAlmostEqual(ov["longest_dur_ms"], 3600000, delta=1000)

    def test_period_7d_filters_old_entries(self):
        import json, time
        from datetime import datetime
        now = time.time()
        old_ts = "2025-01-01T10:00:00Z"  # well outside 7d window
        new_ts = datetime.fromtimestamp(now - 3600).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": old_ts,
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 100, "output_tokens": 200}},
            }),
            json.dumps({
                "type": "assistant", "timestamp": new_ts,
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 50, "output_tokens": 80}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models_all, _ = scan_transcript_stats("all", ttl=0)
        models_7d, _ = scan_transcript_stats("7d", ttl=0)
        self.assertEqual(models_all["claude-opus-4-6"]["input"], 150)
        self.assertEqual(models_7d["claude-opus-4-6"]["input"], 50)

    def test_period_30d_filters_old_entries(self):
        import json, time
        from datetime import datetime
        now = time.time()
        old_ts = "2025-01-01T10:00:00Z"  # well outside 30d window
        new_ts = datetime.fromtimestamp(now - 3600).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": old_ts,
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 100, "output_tokens": 200}},
            }),
            json.dumps({
                "type": "assistant", "timestamp": new_ts,
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 50, "output_tokens": 80}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models_all, _ = scan_transcript_stats("all", ttl=0)
        models_30d, _ = scan_transcript_stats("30d", ttl=0)
        self.assertEqual(models_all["claude-opus-4-6"]["input"], 150)
        self.assertEqual(models_30d["claude-opus-4-6"]["input"], 50)

    def test_synthetic_model_filtered(self):
        import json
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 100, "output_tokens": 200}},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
                "message": {"model": "<synthetic>",
                            "usage": {"input_tokens": 0, "output_tokens": 0}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, _ = scan_transcript_stats("all", ttl=0)
        self.assertNotIn("<synthetic>", models)
        self.assertEqual(len(models), 1)
        self.assertEqual(models["claude-opus-4-6"]["calls"], 1)

    def test_multiple_models(self):
        import json
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 100, "output_tokens": 200}},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
                "message": {"model": "claude-haiku-4-5-20251001",
                            "usage": {"input_tokens": 50, "output_tokens": 80}},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, _ = scan_transcript_stats("all", ttl=0)
        self.assertEqual(len(models), 2)
        self.assertIn("claude-opus-4-6", models)
        self.assertIn("claude-haiku-4-5-20251001", models)

    def test_cache_tokens_summed(self):
        import json
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
                "message": {
                    "model": "claude-opus-4-6",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cache_read_input_tokens": 500,
                        "cache_creation_input_tokens": 200,
                    },
                },
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
                "message": {
                    "model": "claude-opus-4-6",
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "cache_read_input_tokens": 300,
                        "cache_creation_input_tokens": 0,
                    },
                },
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, _ = scan_transcript_stats("all", ttl=0)
        m = models["claude-opus-4-6"]
        self.assertEqual(m["cache_read"], 800)
        self.assertEqual(m["cache_write"], 200)
        self.assertEqual(m["input"], 120)
        self.assertEqual(m["output"], 60)
        self.assertEqual(m["calls"], 2)

    def test_cache_tokens_absent_defaults_zero(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {
                "model": "claude-opus-4-6",
                "usage": {"input_tokens": 10, "output_tokens": 20},
            },
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        models, _ = scan_transcript_stats("all", ttl=0)
        m = models["claude-opus-4-6"]
        self.assertEqual(m.get("cache_read", 0), 0)
        self.assertEqual(m.get("cache_write", 0), 0)


# ---------------------------------------------------------------------------
# render_stats
# ---------------------------------------------------------------------------
class TestRenderStats(unittest.TestCase):

    def setUp(self):
        import tempfile, pathlib, monitor
        self.tmpdir = tempfile.mkdtemp()
        self._orig = transcripts._CLAUDE_DIR
        self._orig_cache = transcripts._usage_cache.copy()
        transcripts._CLAUDE_DIR = pathlib.Path(self.tmpdir)
        transcripts._usage_cache.clear()
        self.refresh = patch.object(monitor, "_stats_refresh_async")
        self.refresh.start()
        self.addCleanup(self.refresh.stop)

    def tearDown(self):
        import shutil, monitor
        transcripts._CLAUDE_DIR = self._orig
        transcripts._usage_cache.clear()
        transcripts._usage_cache.update(self._orig_cache)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_no_data_shows_placeholder(self):
        scan_transcript_stats("all", ttl=0)
        buf = render_stats(80, 24, "all")
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("No transcript data", plain)

    def test_with_data_shows_model(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 100, "output_tokens": 200}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        scan_transcript_stats("all", ttl=0)
        buf = render_stats(80, 40, "all")
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("OP", plain)
        self.assertIn("4.6", plain)
        self.assertIn("100.0", plain)  # 100% single model
        self.assertIn("ALL", plain)

    def test_shows_overview_metrics(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 100, "output_tokens": 200}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        scan_transcript_stats("all", ttl=0)
        buf = render_stats(80, 40, "all")
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("SES", plain)
        self.assertIn("DAY", plain)
        self.assertIn("STK", plain)
        self.assertIn("LSS", plain)

    def test_fable_transcript_uses_fbl_label_and_keeps_its_tokens(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-09-29T10:00:00Z",
            "message": {"model": "claude-fable-5-1-20260901[1m]",
                        "usage": {"input_tokens": 123, "output_tokens": 456}},
        })]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        scan_transcript_stats("all", ttl=0)
        plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 40, "all")))
        self.assertIn("FBL 5.1", plain)
        self.assertNotIn("CLA", plain)
        self.assertIn("INP: 123 OUT: 456 CLS: 1", plain)

    def test_model_bars_start_in_the_same_column(self):
        import json
        lines = [json.dumps({
            "type": "assistant", "timestamp": "2026-09-29T10:00:00Z",
            "message": {"id": model, "model": model, "usage": {"input_tokens": 9, "output_tokens": 9}},
        }) for model in ("claude-fable-5-1", "claude-opus-5-6", "claude-haiku-5-5")]
        _write_session(self.tmpdir, "proj1", "sess1", lines)
        scan_transcript_stats("all", ttl=0)
        rows = [_ANSI_RE.sub("", line) for line in render_stats(80, 40, "all")]
        starts = [row.index("[") for row in rows if row.startswith(("FBL ", "OP ", "HA "))]
        self.assertEqual(starts, [8, 8, 8])

    def test_period_labels(self):
        buf_all = render_stats(80, 24, "all")
        buf_7d = render_stats(80, 24, "7d")
        buf_30d = render_stats(80, 24, "30d")
        self.assertIn("All Time", _ANSI_RE.sub("", "\n".join(buf_all)))
        self.assertIn("Last 7 Days", _ANSI_RE.sub("", "\n".join(buf_7d)))
        self.assertIn("Last 30 Days", _ANSI_RE.sub("", "\n".join(buf_30d)))

    def test_footer_has_keys(self):
        # rows=200: large enough that _window_buf never clips the footer.
        buf = render_stats(80, 200, "all")
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("1", plain)
        self.assertIn("2", plain)
        self.assertIn("3", plain)
        self.assertIn("close", plain)

    def test_render_stats_bar_includes_cache_tokens(self):
        import json
        lines = [
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:00:00Z",
                "message": {"model": "claude-opus-4-6",
                            "usage": {
                                "input_tokens": 100,
                                "output_tokens": 200,
                                "cache_read_input_tokens": 10000,
                            }},
            }),
            json.dumps({
                "type": "assistant", "timestamp": "2026-04-12T10:01:00Z",
                "message": {"model": "claude-haiku-4-5-20251001",
                            "usage": {
                                "input_tokens": 100,
                                "output_tokens": 200,
                            }},
            }),
        ]
        _write_session(self.tmpdir, "proj1", "sess1", lines)

        # Verify _total_tokens directly
        import monitor
        transcripts._usage_cache.clear()
        models, _ = scan_transcript_stats("all", ttl=0)
        a = models["claude-opus-4-6"]
        b = models["claude-haiku-4-5-20251001"]
        self.assertEqual(_total_tokens(a), 10300)
        self.assertEqual(_total_tokens(b), 300)

        total_all = _total_tokens(a) + _total_tokens(b)
        pct_a = _total_tokens(a) / total_all * 100
        pct_b = _total_tokens(b) / total_all * 100
        self.assertGreater(pct_a, 97.0)
        self.assertLess(pct_b, 3.0)


# ---------------------------------------------------------------------------
# render_legend
# ---------------------------------------------------------------------------
class TestRenderLegend(unittest.TestCase):

    def test_returns_buffer(self):
        buf = render_legend(80, 24)
        self.assertIsInstance(buf, list)
        self.assertEqual(len(buf), 24)

    def test_contains_all_metrics(self):
        buf = render_legend(80, 60)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        for label in ["APR", "CHR", "CTX", "5HL", "7DL", "BRN", "CTR", "CST",
                       "TDY", "WEK", "LNS", "NOW", "UPD", "RLS"]:
            self.assertIn(label, plain)

    def test_contains_usage_stats_section(self):
        buf = render_legend(80, 200)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        for label in ["SES", "DAY", "STK", "LSS", "PEAK"]:
            self.assertIn(label, plain)

    def test_contains_keys(self):
        buf = render_legend(80, 60)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        for key in ["q", "r", "s", "u", "l", "1-3", "enter"]:
            self.assertIn(key, plain)

    def test_session_digits_removed(self):
        # The picker is cursor-driven; digit selection is gone from the legend.
        plain = _ANSI_RE.sub("", "\n".join(render_legend(80, 200)))
        self.assertNotIn("1-9", plain)
        self.assertIn("DESKTOP APP", plain)


# ---------------------------------------------------------------------------
# render_menu
# ---------------------------------------------------------------------------
class TestRenderMenu(unittest.TestCase):

    def test_returns_buffer(self):
        buf = render_menu(80, 30)
        self.assertIsInstance(buf, list)
        self.assertGreater(len(buf), 0)

    def test_contains_all_keys(self):
        buf = render_menu(80, 30)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        for key in ["q", "r", "s", "t", "c", "p", "l", "u"]:
            self.assertIn(key, plain)

    def test_contains_sections(self):
        buf = render_menu(80, 30)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("VIEWS", plain)
        self.assertIn("SYSTEM", plain)

    def test_show_menu_flag(self):
        buf = render_frame(_full_data(), [], 80, 35, show_menu=True)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("MENU", plain)
        self.assertIn("Quit", plain)

    def test_menu_contains_cost(self):
        buf = render_menu(80, 30)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("c", plain)
        self.assertIn("Cost Breakdown", plain)


# ---------------------------------------------------------------------------
# render_cost_breakdown
# ---------------------------------------------------------------------------
class TestStatsLoadingRegression(unittest.TestCase):
    def setUp(self):
        self.cache = patch.object(transcripts, "_usage_cache", {})
        self.cache.start()
        self.addCleanup(self.cache.stop)
        self.thread = patch.object(monitor, "_stats_scan_thread", None)
        self.thread.start()
        self.addCleanup(self.thread.stop)

    def test_first_open_and_period_switch_do_not_scan_on_render_thread(self):
        import threading
        for period in ("all", "7d", "30d"):
            with self.subTest(period=period):
                started, release = threading.Event(), threading.Event()
                callers = []
                def scan(selected):
                    callers.append(threading.get_ident())
                    started.set()
                    release.wait(1)
                    return {}, {"sessions": 0, "active_days": set(), "daily_tokens": {}}
                with patch.object(transcripts, "scan_transcript_stats", side_effect=scan):
                    try:
                        plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 24, period)))
                        self.assertTrue(started.wait(1))
                        self.assertNotEqual(callers, [threading.get_ident()])
                        self.assertIn("Loading", plain)
                        self.assertNotIn("No transcript data", plain)
                    finally:
                        release.set()
                        worker = monitor._stats_scan_thread
                        if worker is not None:
                            worker.join(2)

    def test_scan_error_is_visible_and_not_retried_every_frame(self):
        with patch.object(transcripts, "scan_transcript_stats", side_effect=OSError("private path")) as scan:
            render_stats(80, 24, "all")
            worker = monitor._stats_scan_thread
            if worker is not None:
                worker.join(2)
            plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 24, "all")))
            self.assertIn("Unable to load", plain)
            self.assertNotIn("private path", plain)
            self.assertEqual(scan.call_count, 1)

    def test_one_worker_and_results_appear_after_completion(self):
        import threading
        started, release = threading.Event(), threading.Event()
        def scan(period):
            started.set()
            release.wait(2)
            return {}, {"sessions": 0}
        with patch.object(transcripts, "scan_transcript_stats", side_effect=scan) as scanner:
            try:
                render_stats(80, 24, "all")
                self.assertTrue(started.wait(1))
                render_stats(80, 24, "all")
                plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 24, "7d")))
                self.assertIn("Loading", plain)
                self.assertEqual(scanner.call_count, 1)
            finally:
                release.set()
                monitor._stats_scan_thread.join(2)
            plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 24, "all")))
            self.assertIn("No transcript data", plain)
            self.assertEqual(scanner.call_count, 1)
            render_stats(80, 24, "7d")
            monitor._stats_scan_thread.join(2)
            self.assertEqual(scanner.call_count, 2)

    def test_missing_directory_result_is_cached_after_completion(self):
        with patch.object(transcripts, "is_safe_dir", return_value=False) as safe:
            render_stats(80, 24, "all")
            monitor._stats_scan_thread.join(2)
            render_stats(80, 24, "all")
            self.assertEqual(safe.call_count, 1)

    def test_failed_refresh_keeps_previous_models(self):
        models = {"claude-opus-4-6": {"input": 10, "output": 0, "calls": 1,
                                      "cache_read": 0, "cache_write": 0}}
        overview = {"sessions": 1, "active_days": set(), "longest_dur_ms": 0,
                    "daily_tokens": {}, "truncated": False}
        # A runner can have less than 30 seconds of monotonic uptime, so t=0
        # does not guarantee an expired cache. Exercise that case explicitly.
        now = 10.0
        transcripts._usage_cache["all"] = {"t": now - 31.0, "models": models,
                                       "overview": overview}
        with patch.object(monitor.time, "monotonic", return_value=now), \
             patch.object(transcripts, "scan_transcript_stats", side_effect=ValueError) as scanner:
            render_stats(80, 50, "all")
            worker = monitor._stats_scan_thread
            self.assertIsNotNone(worker)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            scanner.assert_called_once_with("all")
            plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 50, "all")))
            self.assertIn("previous results", plain)
            self.assertIn("4.6", plain)
            scanner.assert_called_once_with("all")

    def test_thread_start_failure_is_visible(self):
        with patch.object(monitor.threading.Thread, "start", side_effect=RuntimeError):
            plain = _ANSI_RE.sub("", "\n".join(render_stats(80, 24, "all")))
        self.assertIn("Unable to load", plain)

    def test_slow_scan_cache_ttl_starts_at_completion(self):
        clock = [10.0]
        def scan(period):
            clock[0] = 100.0
            return {}, {"sessions": 0}
        with patch.object(monitor.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(transcripts, "scan_transcript_stats", side_effect=scan) as scanner:
            render_stats(80, 24, "all")
            monitor._stats_scan_thread.join(2)
            render_stats(80, 24, "all")
            self.assertEqual(scanner.call_count, 1)


class TestCostDisplayRegression(unittest.TestCase):
    def plain(self, data, session=None):
        with patch.object(transcripts, "_aggregate_session_cost", return_value=session):
            return _ANSI_RE.sub("", "\n".join(render_cost_breakdown(data, [], 100, 200)))

    def test_missing_cost_and_usage_are_explained(self):
        plain = self.plain({})
        self.assertIn("CST n/a", plain)
        self.assertIn("Claude Code has not supplied", plain)
        self.assertIn("INP n/a", plain)
        self.assertIn("Session estimate unavailable", plain)

    def test_real_zero_is_displayed_as_zero(self):
        data = _full_data()
        data["cost"]["total_cost_usd"] = 0
        data["context_window"]["current_usage"] = dict.fromkeys(
            ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"), 0)
        plain = self.plain(data)
        self.assertIn("CST 0.00 $", plain)
        self.assertIn("INP 0 ~0.00 $", plain)

    def test_session_estimate_is_visible_without_reported_cost(self):
        session = dict.fromkeys(("input", "output", "cache_read", "cache_write",
                                "cost_input", "cost_output", "cost_cache_read", "cost_cache_write"), 0)
        session["cost_total"] = 1.25
        plain = self.plain({}, session)
        self.assertIn("CST n/a", plain)
        self.assertIn("SUM ~1.25 $", plain)
        session["cost_total"] = 0
        plain = self.plain({"cost": {"total_cost_usd": 1.0}}, session)
        self.assertIn("SUM ~0.00 $", plain)

    def test_invalid_cost_is_not_a_zero_or_nonfinite_amount(self):
        for value in (None, "broken", -1, float("nan"), float("inf"), True):
            with self.subTest(value=value):
                plain = self.plain({"cost": {"total_cost_usd": value}})
                self.assertIn("CST n/a", plain)


class TestRenderCostBreakdown(unittest.TestCase):

    def test_returns_buffer(self):
        buf = render_cost_breakdown(_full_data(), [], 80, 35)
        self.assertIsInstance(buf, list)
        self.assertGreater(len(buf), 0)

    def test_contains_cost_info(self):
        buf = render_cost_breakdown(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("COST BREAKDOWN", plain)
        self.assertIn("CST", plain)

    def test_contains_token_breakdown(self):
        buf = render_cost_breakdown(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("INP", plain)
        self.assertIn("OUT", plain)
        self.assertIn("CRD", plain)
        self.assertIn("CWR", plain)

    def test_cache_savings_shown(self):
        data = _full_data()
        data["context_window"]["current_usage"] = {
            "input_tokens": 100,
            "output_tokens": 500,
            "cache_read_input_tokens": 50000,
            "cache_creation_input_tokens": 1000,
        }
        buf = render_cost_breakdown(data, [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("SAV", plain)

    def test_with_history_shows_timeline(self):
        import time
        now = time.time()
        hist = [
            {"t": now - 300, "cost": {"total_cost_usd": 0.0}},
            {"t": now - 200, "cost": {"total_cost_usd": 0.5}},
            {"t": now - 100, "cost": {"total_cost_usd": 1.2}},
            {"t": now, "cost": {"total_cost_usd": 2.0}},
        ]
        buf = render_cost_breakdown(_full_data(), hist, 80, 40)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("BURN RATE OVER TIME", plain)

    def test_show_cost_flag(self):
        buf = render_frame(_full_data(), [], 80, 35, show_cost=True)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("COST BREAKDOWN", plain)

    def test_render_cost_breakdown_relabels_last_request(self):
        buf = render_cost_breakdown(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("LAST REQUEST (est.)", plain)
        self.assertNotIn("TOKEN COSTS", plain)


# ---------------------------------------------------------------------------
# _aggregate_session_cost
# ---------------------------------------------------------------------------
class TestAggregateSessionCost(unittest.TestCase):

    def setUp(self):
        _SESSION_COST_CACHE.clear()

    def tearDown(self):
        # Defensive guard for module-level cache state (audit T-P2-5):
        # if a test mid-run inserts entries into _SESSION_COST_CACHE and
        # raises after the assertion fails, the next class in the same
        # process would inherit them. unittest runs tearDown even on
        # failure, so this guarantees a clean slate.
        _SESSION_COST_CACHE.clear()

    def test_transcript_without_usage_does_not_claim_zero_cost(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory).resolve()
            transcript = root / "empty-session.jsonl"
            transcript.write_text(json.dumps({"type": "assistant", "message": {}}) + "\n",
                                  encoding="utf-8")
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", root):
                self.assertIsNone(_aggregate_session_cost({
                    "session_id": "empty-session", "transcript_path": str(transcript)}))

    def test_aggregate_session_cost_via_transcript_path(self):
        import tempfile, shutil, pathlib as _pathlib
        import monitor as _monitor
        tmpdir = tempfile.mkdtemp()
        try:
            proj_dir = _pathlib.Path(tmpdir) / "proj1"
            proj_dir.mkdir()
            jl = proj_dir / "abcd1234.jsonl"
            jl.write_text(
                _make_assistant_record("claude-opus-4-6",
                                       input_tokens=1000, output_tokens=500) + "\n"
                + _make_assistant_record("claude-sonnet-4-6",
                                         input_tokens=2000, output_tokens=300,
                                         cache_read_input_tokens=4000,
                                         cache_creation_input_tokens=1000) + "\n",
                encoding="utf-8",
            )
            fake_projects = _pathlib.Path(tmpdir).resolve()
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
                _SESSION_COST_CACHE.clear()
                data = {"session_id": "abcd1234", "transcript_path": str(jl)}
                result = _aggregate_session_cost(data)
            self.assertIsNotNone(result)
            self.assertEqual(result["input"], 3000)
            self.assertEqual(result["output"], 800)
            self.assertEqual(result["cache_read"], 4000)
            self.assertEqual(result["cache_write"], 1000)
            # Opus 4.6: 1000*5/1M + 500*25/1M = 0.005 + 0.0125 = 0.0175
            # Sonnet 4.6: 2000*3/1M + 300*15/1M + 4000*0.3/1M + 1000*3.75/1M
            #           = 0.006 + 0.0045 + 0.0012 + 0.00375 = 0.01545
            expected = 0.0175 + 0.01545
            self.assertAlmostEqual(result["cost_total"], expected, places=6)
        finally:
            shutil.rmtree(tmpdir)

    def test_aggregate_session_cost_fallback_glob(self):
        import tempfile, pathlib as _pathlib, shutil
        import monitor as _monitor
        tmpdir = tempfile.mkdtemp()
        # Structure: fake_projects/proj1/abcd5678.jsonl
        proj_dir = _pathlib.Path(tmpdir) / "proj1"
        proj_dir.mkdir(parents=True)
        jl = proj_dir / "abcd5678.jsonl"
        jl.write_text(
            _make_assistant_record("claude-sonnet-4-6",
                                   input_tokens=500, output_tokens=200) + "\n",
            encoding="utf-8",
        )
        fake_projects = _pathlib.Path(tmpdir).resolve()
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
            _SESSION_COST_CACHE.clear()
            data = {"session_id": "abcd5678"}
            result = _aggregate_session_cost(data)
        self.assertIsNotNone(result)
        self.assertEqual(result["input"], 500)
        self.assertEqual(result["output"], 200)
        shutil.rmtree(tmpdir)

    def test_aggregate_session_cost_invalid_sid(self):
        data = {"session_id": "../bad/path"}
        result = _aggregate_session_cost(data)
        self.assertIsNone(result)

    def test_aggregate_session_cost_missing_file(self):
        data = {
            "session_id": "abcd9999",
            "transcript_path": "/nonexistent/path/x.jsonl",
        }
        _SESSION_COST_CACHE.clear()
        with patch("pathlib.Path.home", return_value=pathlib.Path("/nonexistent")):
            result = _aggregate_session_cost(data)
        self.assertIsNone(result)

    def test_aggregate_session_cost_failure_writes_sentinel(self):
        # F-06 / CACHE-06: a failure for a valid sid must write a (ts, None)
        # sentinel into _SESSION_COST_CACHE so repeated render calls within TTL
        # skip the re-scan and return None cheaply.
        sid = "ffff0000-ffff-0000-ffff-000000000000"
        data = {"session_id": sid, "transcript_path": "/nonexistent/x.jsonl"}
        _SESSION_COST_CACHE.clear()
        import monitor as _monitor
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", "/nonexistent"):
            result = _aggregate_session_cost(data)
        self.assertIsNone(result)
        # Sentinel must have been written.
        self.assertIn(sid, _SESSION_COST_CACHE)
        ts, val = _SESSION_COST_CACHE[sid]
        self.assertIsNone(val)
        self.assertGreater(ts, 0)
        # Second call within TTL must return cached None immediately (no re-scan).
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", "/nonexistent"):
            result2 = _aggregate_session_cost(data)
        self.assertIsNone(result2)

    def test_aggregate_session_cost_cache_ttl(self):
        import tempfile, shutil, pathlib as _pathlib
        import monitor as _monitor
        tmpdir = tempfile.mkdtemp()
        try:
            proj_dir = _pathlib.Path(tmpdir) / "proj1"
            proj_dir.mkdir()
            jl = proj_dir / "cachesid1.jsonl"
            jl.write_text(
                _make_assistant_record("claude-sonnet-4-6",
                                       input_tokens=100, output_tokens=50) + "\n",
                encoding="utf-8",
            )
            fake_projects = _pathlib.Path(tmpdir).resolve()
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
                _SESSION_COST_CACHE.clear()
                data = {"session_id": "cachesid1", "transcript_path": str(jl)}
                r1 = _aggregate_session_cost(data)
                self.assertIsNotNone(r1)
                # Second call within TTL — should return cached (same dict object)
                r2 = _aggregate_session_cost(data)
                self.assertIs(r1, r2)
        finally:
            shutil.rmtree(tmpdir)

    def test_render_cost_breakdown_shows_session_breakdown(self):
        import tempfile, shutil, pathlib as _pathlib
        import monitor as _monitor
        tmpdir = tempfile.mkdtemp()
        try:
            proj_dir = _pathlib.Path(tmpdir) / "proj1"
            proj_dir.mkdir()
            jl = proj_dir / "rendersid1.jsonl"
            jl.write_text(
                _make_assistant_record("claude-sonnet-4-6",
                                       input_tokens=1000, output_tokens=400) + "\n",
                encoding="utf-8",
            )
            fake_projects = _pathlib.Path(tmpdir).resolve()
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
                _SESSION_COST_CACHE.clear()
                data = _full_data()
                data["session_id"] = "rendersid1"
                data["transcript_path"] = str(jl)
                buf = render_cost_breakdown(data, [], 80, 50)
            plain = _ANSI_RE.sub("", "\n".join(buf))
            self.assertIn("SESSION BREAKDOWN (est.)", plain)
        finally:
            shutil.rmtree(tmpdir)

    def test_render_cost_breakdown_reconciliation_delta_warn(self):
        import tempfile, shutil, pathlib as _pathlib
        import monitor as _monitor
        tmpdir = tempfile.mkdtemp()
        try:
            proj_dir = _pathlib.Path(tmpdir) / "proj1"
            proj_dir.mkdir()
            jl = proj_dir / "deltasid1.jsonl"
            # 80000 input tokens at Sonnet 3$/M = 0.24, 16000 output at 15$/M = 0.24 → 0.48 est
            # We'll push CST low enough to trigger >15% diff
            jl.write_text(
                _make_assistant_record("claude-sonnet-4-6",
                                       input_tokens=80000, output_tokens=16000) + "\n",
                encoding="utf-8",
            )
            fake_projects = _pathlib.Path(tmpdir).resolve()
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
                _SESSION_COST_CACHE.clear()
                data = _full_data()
                data["session_id"] = "deltasid1"
                data["transcript_path"] = str(jl)
                # est = 0.48, set reported CST to 0.20 → delta 140% → warn
                data["cost"] = {"total_cost_usd": 0.20, "total_duration_ms": 120000}
                buf = render_cost_breakdown(data, [], 80, 60)
            plain = _ANSI_RE.sub("", "\n".join(buf))
            self.assertIn("delta", plain)
        finally:
            shutil.rmtree(tmpdir)


# ---------------------------------------------------------------------------
# render_frame
# ---------------------------------------------------------------------------
class TestRenderFrame(unittest.TestCase):

    def test_basic_render(self):
        buf = render_frame(_full_data(), [], 80, 30)
        self.assertIsInstance(buf, list)
        self.assertEqual(len(buf), 30)

    def test_stale_shows_inactive(self):
        buf = render_frame(_full_data(), [], 80, 30, stale=True)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Inactive", plain)

    def test_legend_mode(self):
        buf = render_frame(_full_data(), [], 80, 50, show_legend=True)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("LEGEND", plain)

    def test_footer_has_keys(self):
        buf = render_frame(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("[m]", plain)
        self.assertIn("menu", plain)


# ---------------------------------------------------------------------------
# _parse_version / RLS
# ---------------------------------------------------------------------------
class TestParseVersion(unittest.TestCase):

    def test_simple(self):
        self.assertEqual(_parse_version("1.7.1"), (1, 7, 1))

    def test_comparison_minor(self):
        self.assertGreater(_parse_version("1.7.2"), _parse_version("1.7.1"))

    def test_comparison_major(self):
        self.assertGreater(_parse_version("2.0.0"), _parse_version("1.99.99"))

    def test_comparison_ten(self):
        # String compare would fail this: "1.10.0" < "1.9.0"
        self.assertGreater(_parse_version("1.10.0"), _parse_version("1.9.0"))

    def test_pre_release_suffix(self):
        # "1.7.2-beta" should parse as (1, 7, 2)
        self.assertEqual(_parse_version("1.7.2-beta"), (1, 7, 2))

    def test_equal(self):
        self.assertEqual(_parse_version("1.7.1"), _parse_version("1.7.1"))

    def test_current_version_parses(self):
        t = _parse_version(VERSION)
        self.assertIsInstance(t, tuple)
        self.assertGreaterEqual(len(t), 3)


class TestRlsBlink(unittest.TestCase):

    def setUp(self):
        # Restore blink globals after each test — test_toggles mutates them and
        # leaked state could flip an unrelated test's first blink read (T-M-4).
        import monitor
        self._old_blink_last = monitor._rls_blink_last
        self._old_blink_on = monitor._rls_blink_on

    def tearDown(self):
        import monitor
        monitor._rls_blink_last = self._old_blink_last
        monitor._rls_blink_on = self._old_blink_on

    def test_returns_bool(self):
        self.assertIsInstance(_rls_blink(), bool)

    def test_toggles(self):
        # Force blink state by manipulating internals
        import monitor
        monitor._rls_blink_last = 0.0  # expired
        monitor._rls_blink_on = True
        result1 = _rls_blink()
        monitor._rls_blink_last = 0.0  # expired again
        result2 = _rls_blink()
        # Should have toggled
        self.assertNotEqual(result1, result2)


class TestRlsCache(unittest.TestCase):

    def test_initial_state(self):
        # status starts as None (not yet checked)
        self.assertIn("status", _rls_cache)
        self.assertIn("t", _rls_cache)

    def test_cache_has_remote_ver(self):
        self.assertIn("remote_ver", _rls_cache)


class TestRlsInDashboard(unittest.TestCase):

    def setUp(self):
        import monitor
        self._old_cache = monitor._rls_cache.copy()
        self._old_blink = monitor._rls_blink_on
        self._old_env = os.environ.get("CC_AIO_MON_NO_UPDATE_CHECK")
        os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = "1"

    def tearDown(self):
        import monitor
        monitor._rls_cache.update(self._old_cache)
        monitor._rls_blink_on = self._old_blink
        if self._old_env is None:
            os.environ.pop("CC_AIO_MON_NO_UPDATE_CHECK", None)
        else:
            os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = self._old_env

    def test_rls_up_to_date(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "ok", "remote_ver": "1.8.0"})
        buf = render_frame(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("RLS", plain)
        self.assertIn("Up to date", plain)

    def test_rls_update_available(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "update", "remote_ver": "9.9.9"})
        monitor._rls_blink_on = True
        monitor._rls_blink_last = time.monotonic()
        buf = render_frame(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("RLS", plain)
        self.assertIn("v9.9.9 available", plain)

    def test_rls_error_silent(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "error", "remote_ver": None})
        buf = render_frame(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertNotIn("RLS", plain)

    def test_rls_check_off(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": None, "remote_ver": None})
        plain = _ANSI_RE.sub("", "\n".join(render_frame(_full_data(), [], 80, 45)))
        self.assertIn("RLS check off", plain)
        self.assertNotIn("Checking", plain)

    def test_rls_checking(self):
        import monitor
        del os.environ["CC_AIO_MON_NO_UPDATE_CHECK"]
        monitor._rls_cache.update({"t": time.monotonic(), "status": None, "remote_ver": None})
        buf = render_frame(_full_data(), [], 80, 35)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("RLS", plain)
        self.assertIn("Checking", plain)

    def test_legend_contains_rls(self):
        buf = render_legend(80, 60)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("RLS", plain)


class TestRlsCheckWorker(unittest.TestCase):
    """Tests for _rls_check_worker() — mocks subprocess.run, no real git."""

    def setUp(self):
        self._orig_cache = dict(_rls_cache)
        # Acquire lock so worker can release it (mirrors _rls_maybe_check behavior)
        _monitor_mod._rls_lock.acquire(blocking=False)

    def tearDown(self):
        _rls_cache.update(self._orig_cache)
        # Ensure lock is released for next test
        try:
            _monitor_mod._rls_lock.release()
        except RuntimeError:
            pass

    def _make_run(self, fetch_rc=0, show_rc=0, show_stdout=""):
        """Return a side_effect callable for subprocess.run."""
        call_count = [0]

        def _run(cmd, **_kw):
            r = MagicMock()
            call_count[0] += 1
            if call_count[0] == 1:          # git fetch
                r.returncode = fetch_rc
                r.stdout = ""
            elif cmd[0] == "rev-parse":
                r.returncode = 0
                r.stdout = "c" * 40 + "\n"
            else:                           # git show
                r.returncode = show_rc
                r.stdout = show_stdout
            return r

        return _run

    # ------------------------------------------------------------------
    # a. git fetch fails → status "error"
    # ------------------------------------------------------------------
    def test_fetch_fail_sets_error(self):
        with patch("monitor.run_git", side_effect=self._make_run(fetch_rc=1)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "error")
        self.assertIsNone(_rls_cache["remote_ver"])

    # ------------------------------------------------------------------
    # b. git show fails → status "error"
    # ------------------------------------------------------------------
    def test_show_fail_sets_error(self):
        with patch("monitor.run_git", side_effect=self._make_run(fetch_rc=0, show_rc=1)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "error")
        self.assertIsNone(_rls_cache["remote_ver"])

    # ------------------------------------------------------------------
    # c. VERSION regex not found in remote output → status "error"
    # ------------------------------------------------------------------
    def test_version_regex_not_found_sets_error(self):
        stdout_no_version = "# some python file\nfoo = 'bar'\n"
        with patch("monitor.run_git",
                   side_effect=self._make_run(show_stdout=stdout_no_version)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "error")
        self.assertIsNone(_rls_cache["remote_ver"])

    # ------------------------------------------------------------------
    # d. Remote version > local → status "update", remote_ver set
    # ------------------------------------------------------------------
    def test_remote_newer_sets_update(self):
        local_parts = [int(p) for p in VERSION.split(".")]
        # Bump the last component to guarantee remote > local
        local_parts[-1] += 1
        remote_ver = ".".join(str(p) for p in local_parts)
        stdout = f'VERSION = "{remote_ver}"\n'
        with patch("monitor.run_git", side_effect=self._make_run(show_stdout=stdout)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "update")
        self.assertEqual(_rls_cache["remote_ver"], remote_ver)

    # ------------------------------------------------------------------
    # e. Remote version == local → status "ok"
    # ------------------------------------------------------------------
    def test_remote_same_sets_ok(self):
        stdout = f'VERSION = "{VERSION}"\n'
        with patch("monitor.run_git", side_effect=self._make_run(show_stdout=stdout)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "ok")
        self.assertEqual(_rls_cache["remote_ver"], VERSION)

    # ------------------------------------------------------------------
    # f. FileNotFoundError (no git binary) → status "no_git"
    # ------------------------------------------------------------------
    def test_no_git_sets_no_git(self):
        with patch("monitor.run_git", side_effect=FileNotFoundError):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "no_git")
        self.assertIsNone(_rls_cache["remote_ver"])

    # ------------------------------------------------------------------
    # g. TimeoutExpired → status "timeout"
    # ------------------------------------------------------------------
    def test_timeout_sets_timeout(self):
        with patch("monitor.run_git",
                   side_effect=subprocess.TimeoutExpired(cmd="git", timeout=15)):
            _rls_check_worker()
        self.assertEqual(_rls_cache["status"], "timeout")
        self.assertIsNone(_rls_cache["remote_ver"])


class TestRlsMaybeCheck(unittest.TestCase):
    """Tests for _rls_maybe_check() — verifies thread spawning decisions."""

    def setUp(self):
        self._orig_cache = dict(_rls_cache)
        # Ensure lock is free
        try:
            _monitor_mod._rls_lock.release()
        except RuntimeError:
            pass
        # Expire the cache so TTL check would normally pass
        _rls_cache.update({"t": time.monotonic() - _RLS_TTL - 1, "status": None, "remote_ver": None})
        # Remove the env var if set
        self._env_var_was_set = "CC_AIO_MON_NO_UPDATE_CHECK" in os.environ
        os.environ.pop("CC_AIO_MON_NO_UPDATE_CHECK", None)

    def tearDown(self):
        _rls_cache.update(self._orig_cache)
        try:
            _monitor_mod._rls_lock.release()
        except RuntimeError:
            pass
        if self._env_var_was_set:
            os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = "1"
        else:
            os.environ.pop("CC_AIO_MON_NO_UPDATE_CHECK", None)

    # ------------------------------------------------------------------
    # a. NO_UPDATE_CHECK=1 → no thread spawned
    # ------------------------------------------------------------------
    def test_no_update_check_env_skips(self):
        os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = "1"
        with patch("monitor.threading.Thread") as mock_thread:
            _rls_maybe_check()
        mock_thread.assert_not_called()

    # ------------------------------------------------------------------
    # b. Lock already held → no thread spawned
    # ------------------------------------------------------------------
    def test_already_fetching_skips(self):
        # Acquire lock to simulate in-progress fetch
        _monitor_mod._rls_lock.acquire(blocking=False)
        with patch("monitor.threading.Thread") as mock_thread:
            _rls_maybe_check()
        mock_thread.assert_not_called()

    # ------------------------------------------------------------------
    # c. Cache TTL not expired → no thread spawned
    # ------------------------------------------------------------------
    def test_ttl_not_expired_skips(self):
        _rls_cache.update({"t": time.monotonic(), "status": "ok", "remote_ver": VERSION})
        with patch("monitor.threading.Thread") as mock_thread:
            _rls_maybe_check()
        mock_thread.assert_not_called()

    # ------------------------------------------------------------------
    # d. TTL expired, not fetching → thread spawned and started
    # ------------------------------------------------------------------
    def test_ttl_expired_spawns_thread(self):
        # Force cache TTL to be expired (monotonic=0 may be within TTL on fresh CI runners)
        _rls_cache.update({"t": time.monotonic() - _RLS_TTL - 1, "status": None, "remote_ver": None})
        mock_thread_instance = MagicMock()
        with patch("monitor.threading.Thread", return_value=mock_thread_instance) as mock_thread_cls:
            _rls_maybe_check()
        mock_thread_cls.assert_called_once_with(
            target=_rls_check_worker, daemon=True
        )
        mock_thread_instance.start.assert_called_once()


# ---------------------------------------------------------------------------
# TestUpdate — update.py
# ---------------------------------------------------------------------------
class TestBreathDot(unittest.TestCase):

    def test_cycle_starts_small_and_dark(self):
        self.assertEqual(breath_dot(0.0), ("[38;2;72;86;66m", "·"))

    def test_cycle_peak_is_large_palette_green(self):
        self.assertEqual(breath_dot(1.0), (C_GRN, "●"))

    def test_grows_then_shrinks(self):
        sizes = [_BREATH_DOTS.index(breath_dot(t / 10)[1]) for t in range(21)]
        peak = sizes.index(max(sizes))
        self.assertEqual(sizes[:peak + 1], sorted(sizes[:peak + 1]))
        self.assertEqual(sizes[peak:], sorted(sizes[peak:], reverse=True))
        self.assertEqual(set(sizes), set(range(len(_BREATH_DOTS))))

    def test_repeats_every_two_seconds(self):
        self.assertEqual(breath_dot(0.5), breath_dot(2.5))

    def test_default_uses_monotonic_clock(self):
        with patch("monitor.time.monotonic", return_value=1.0):
            self.assertEqual(breath_dot(), (C_GRN, "●"))

    def test_every_size_is_one_cell(self):
        for glyph in _BREATH_DOTS:
            self.assertEqual(char_width(glyph), 1, glyph)

    def _status_line(self, stale):
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            lines = _strip_ansi(render_frame(_full_data(), [], 70, 40, stale=stale))
        return lines[3]  # separator, title, settings line, session line

    def test_active_line_is_dot_and_name_only(self):
        line = self._status_line(False)
        self.assertIn(line[0], _BREATH_DOTS)
        self.assertEqual(line[1:], " default")

    def test_stale_line_keeps_inactive_label(self):
        self.assertTrue(self._status_line(True).startswith(f"{SESSION_DOT} Session Inactive"))


# ---------------------------------------------------------------------------
# spin_rls
# ---------------------------------------------------------------------------
class TestSpinRls(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig_idx = monitor._spin_rls_idx
        self._orig_last = monitor._spin_rls_last

    def tearDown(self):
        import monitor
        monitor._spin_rls_idx = self._orig_idx
        monitor._spin_rls_last = self._orig_last

    def test_returns_valid_char(self):
        result = spin_rls()
        self.assertIn(result, _SPIN_RLS)


# ---------------------------------------------------------------------------
# _git_cmd
# ---------------------------------------------------------------------------
class TestRenderUpdateModal(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig_cache = monitor._rls_cache.copy()
        self._orig_result = monitor._update_result
        self._orig_env = os.environ.get("CC_AIO_MON_NO_UPDATE_CHECK")
        os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = "1"

    def tearDown(self):
        import monitor
        monitor._rls_cache.update(self._orig_cache)
        monitor._update_result = self._orig_result
        if self._orig_env is None:
            os.environ.pop("CC_AIO_MON_NO_UPDATE_CHECK", None)
        else:
            os.environ["CC_AIO_MON_NO_UPDATE_CHECK"] = self._orig_env

    def test_up_to_date(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "ok", "remote_ver": VERSION})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Up to date", plain)

    def test_checked_timestamp_shown(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic() - 125, "status": "ok", "remote_ver": VERSION})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Checked", plain)
        self.assertRegex(plain, r"Checked \d+m ago")

    def test_repo_url_present(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "ok", "remote_ver": VERSION})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("github.com/iM3SK/cc-aio-mon", plain)

    def test_update_available(self):
        import monitor
        remote_ver = "9.9.9"
        monitor._rls_cache.update({"t": time.monotonic(), "status": "update", "remote_ver": remote_ver})
        monitor._update_result = None
        with patch("monitor._get_new_commits", return_value=["abc new feature"]):
            with patch("monitor._update_checks", return_value=[]):
                with patch("monitor._get_remote_changelog_preview", return_value=[]):
                    buf = render_update_modal(80, 40)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn(remote_ver, plain)

    def test_check_off_state(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": None, "remote_ver": None})
        plain = _ANSI_RE.sub("", "\n".join(render_update_modal(80, 24)))
        self.assertIn("update check is off", plain)
        self.assertNotIn("Checking", plain)

    def test_checking_state(self):
        import monitor
        del os.environ["CC_AIO_MON_NO_UPDATE_CHECK"]
        monitor._rls_cache.update({"t": time.monotonic(), "status": None, "remote_ver": None})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Checking", plain)

    def test_no_git_state(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "no_git", "remote_ver": None})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Git is not installed", plain)

    def test_timeout_state(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "timeout", "remote_ver": None})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("timeout", plain.lower())

    def test_unknown_error_state(self):
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "error", "remote_ver": None})
        buf = render_update_modal(80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Unknown error", plain)

    def test_result_colors(self):
        # A running update is not an error: only failed and blocked ones are red.
        import monitor
        monitor._rls_cache.update({"t": time.monotonic(), "status": "update", "remote_ver": "9.9.9"})
        cases = (
            (monitor._UPDATE_RUNNING, monitor.C_MUT),
            ("Update complete. Restart monitor to apply.", monitor.C_GRN),
            ("Update failed: x.", monitor.C_RED),
            ("Update blocked: x", monitor.C_RED),
        )
        with patch("monitor._get_new_commits", return_value=[]), \
                patch("monitor._update_checks", return_value=[]), \
                patch("monitor._get_remote_changelog_preview", return_value=[]):
            for text, color in cases:
                with self.subTest(text=text):
                    monitor._set_update_result(text)
                    line = next(ln for ln in render_update_modal(80, 40) if text in ln)
                    self.assertTrue(line.startswith(color), repr(line))


import pathlib
import json


# ---------------------------------------------------------------------------
# TestListSessions — monitor.list_sessions
# ---------------------------------------------------------------------------
class TestListSessions(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig = monitor.DATA_DIR
        self._tmp = tempfile.mkdtemp()
        monitor.DATA_DIR = pathlib.Path(self._tmp)

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_empty_dir_returns_empty_list(self):
        result = list_sessions()
        self.assertEqual(result, [])

    def test_fable_refresher_settings_file_is_reserved(self):
        # statusline.run_fable_refresh writes its --settings JSON into DATA_DIR.
        # Its stem matches _SID_RE, so unless reserved, list_sessions() treats it
        # as a model-less "dead artifact" and deletes it after 1 h — possibly
        # between the refresher's write and `claude` reading it.
        import statusline
        f = pathlib.Path(self._tmp) / statusline._FABLE_SETTINGS
        f.write_text(json.dumps({"disableAllHooks": True}), encoding="utf-8")
        old = time.time() - 2 * 3600
        os.utime(f, (old, old))
        self.assertEqual(list_sessions(), [])
        self.assertTrue(f.exists())
        self.assertIn(f.stem, RESERVED_SIDS)

    def test_newer_schema_snapshot_not_offered(self):
        # F-035: load_state refuses it, so the picker must not offer it either.
        p = pathlib.Path(self._tmp) / "newerSchema1.json"
        p.write_text(json.dumps({"model": {"display_name": "Opus"},
                                 "_schema_version": shared.SCHEMA_VERSION + 1}), encoding="utf-8")
        self.assertEqual(list_sessions(), [])
        self.assertTrue(p.exists())

    def test_valid_session_found(self):
        sid = "validSession123"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_text(json.dumps({"model": {"display_name": "Opus"}, "session_name": "", "cwd": ""}), encoding="utf-8")
        result = list_sessions()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], sid)

    def test_recursionerror_snapshot_skipped(self):
        sid = "deepSession"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_text(json.dumps({"model": {"display_name": "Opus"}, "session_name": "", "cwd": ""}), encoding="utf-8")
        with patch("monitor.json.loads", side_effect=RecursionError("json depth")):
            self.assertEqual(list_sessions(), [])

    def test_rls_json_skipped(self):
        p = pathlib.Path(self._tmp) / "rls.json"
        p.write_text(json.dumps({"status": "ok"}), encoding="utf-8")
        result = list_sessions()
        self.assertEqual(result, [])

    def test_stats_json_skipped(self):
        p = pathlib.Path(self._tmp) / "stats.json"
        p.write_text(json.dumps({"data": 1}), encoding="utf-8")
        result = list_sessions()
        self.assertEqual(result, [])

    def test_invalid_sid_skipped(self):
        # Dots in stem make SID invalid per _SID_RE
        p = pathlib.Path(self._tmp) / "..evil.json"
        p.write_text(json.dumps({"model": {}}), encoding="utf-8")
        result = list_sessions()
        self.assertEqual(result, [])

    def test_oversized_file_skipped(self):
        import monitor
        sid = "bigSession"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        # Write content slightly over MAX_FILE_SIZE
        p.write_bytes(b"x" * (MAX_FILE_SIZE + 1))
        result = list_sessions()
        self.assertEqual(result, [])

    def test_stale_tmp_files_cleaned_up(self):
        tmp_file = pathlib.Path(self._tmp) / "orphan.tmp"
        tmp_file.write_text("garbage", encoding="utf-8")
        # Force mtime to be old (> 60s ago)
        old_time = time.time() - 120
        os.utime(str(tmp_file), (old_time, old_time))
        list_sessions()
        self.assertFalse(tmp_file.exists())

    def test_recent_tmp_files_not_cleaned_up(self):
        tmp_file = pathlib.Path(self._tmp) / "recent.tmp"
        tmp_file.write_text("garbage", encoding="utf-8")
        # mtime is now — should NOT be cleaned
        list_sessions()
        self.assertTrue(tmp_file.exists())

    def test_dead_session_purged_after_48h(self):
        import monitor
        sid = "oldSession"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        h = pathlib.Path(self._tmp) / f"{sid}.jsonl"
        p.write_text('{"model": {}}', encoding="utf-8")
        h.write_text('{"t": 1}\n', encoding="utf-8")
        # Snapshot 49h old; its history is kept for the WEK window
        old_time = time.time() - 176400
        os.utime(p, (old_time, old_time))
        os.utime(h, (old_time, old_time))
        list_sessions()
        self.assertFalse(p.exists())
        self.assertTrue(h.exists())

    def test_history_purged_after_wek_window(self):
        import monitor
        h = pathlib.Path(self._tmp) / "oldSession.jsonl"
        h.write_text('{"t": 1}\n', encoding="utf-8")
        old_time = time.time() - shared.HISTORY_RETENTION_SEC - 60
        os.utime(h, (old_time, old_time))
        list_sessions()
        self.assertFalse(h.exists())

    def test_history_kept_inside_wek_window(self):
        h = pathlib.Path(self._tmp) / "weekSession.jsonl"
        h.write_text('{"t": 1}\n', encoding="utf-8")
        old_time = time.time() - 5 * 86400
        os.utime(h, (old_time, old_time))
        list_sessions()
        self.assertTrue(h.exists())

    def test_reserved_history_never_purged(self):
        h = pathlib.Path(self._tmp) / "pulse.jsonl"
        h.write_text('{"t": 1}\n', encoding="utf-8")
        old_time = time.time() - 30 * 86400
        os.utime(h, (old_time, old_time))
        list_sessions()
        self.assertTrue(h.exists())

    def test_wek_counts_session_ended_three_days_ago(self):
        import json
        import monitor
        sid = "endedSession"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        h = pathlib.Path(self._tmp) / f"{sid}.jsonl"
        t0 = time.time() - 3 * 86400
        p.write_text('{"model": {}}', encoding="utf-8")
        h.write_text(json.dumps({"t": t0, "cost": {"total_cost_usd": 1.0}}) + "\n"
                     + json.dumps({"t": t0 + 60, "cost": {"total_cost_usd": 3.5}}) + "\n",
                     encoding="utf-8")
        os.utime(p, (t0 + 60, t0 + 60))
        os.utime(h, (t0 + 60, t0 + 60))
        list_sessions()
        self.assertFalse(p.exists())
        _today, week = monitor.calc_cross_session_costs()
        self.assertAlmostEqual(week, 2.5)


    def test_recent_session_not_purged(self):
        import monitor
        sid = "recentSession"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_text('{"model": {"display_name": "Opus"}, "session_name": "", "cwd": ""}', encoding="utf-8")
        result = list_sessions()
        self.assertTrue(p.exists())
        self.assertEqual(len(result), 1)


class TestCliSessionStale(unittest.TestCase):

    def test_old_snapshot_is_stale_when_picked(self):
        import monitor
        with patch.object(monitor.transcripts, "live_session_ids", return_value=frozenset()):
            self.assertTrue(monitor._cli_session_stale("s1", 1000.0, 1000.0 + 3600))

    def test_fresh_snapshot_is_live(self):
        import monitor
        with patch.object(monitor.transcripts, "live_session_ids", return_value=frozenset()):
            self.assertFalse(monitor._cli_session_stale("s1", 1000.0, 1000.0 + 60))

    def test_missing_snapshot_is_stale(self):
        import monitor
        with patch.object(monitor.transcripts, "live_session_ids", return_value=frozenset()):
            self.assertTrue(monitor._cli_session_stale("s1", 0, 1000.0))

    def test_listed_live_session_is_never_stale(self):
        import monitor
        with patch.object(monitor.transcripts, "live_session_ids", return_value=frozenset({"s1"})):
            self.assertFalse(monitor._cli_session_stale("s1", 1000.0, 1000.0 + 3600))


# ---------------------------------------------------------------------------
# TestLoadState — monitor.load_state
# ---------------------------------------------------------------------------
class TestLoadState(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig = monitor.DATA_DIR
        self._tmp = tempfile.mkdtemp()
        monitor.DATA_DIR = pathlib.Path(self._tmp)

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_valid_json_returns_dict(self):
        sid = "sess001"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        payload = {"session_id": sid, "cost": {"total_cost_usd": 1.5}}
        p.write_text(json.dumps(payload), encoding="utf-8")
        result = load_state(sid)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["session_id"], sid)

    def test_recursionerror_returns_none(self):
        sid = "deepSess"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_text(json.dumps({"session_id": sid}), encoding="utf-8")
        with patch("monitor.json.loads", side_effect=RecursionError("json depth")):
            self.assertIsNone(load_state(sid))

    def test_invalid_sid_returns_none(self):
        result = load_state("../evil")
        self.assertIsNone(result)

    def test_reserved_sid_returns_none(self):
        # FILE-IPC "Invalid SID Handling": reserved stems are internal files
        # (release state / stats / pulse), never session snapshots.
        for sid in ("rls", "stats", "pulse"):
            p = pathlib.Path(self._tmp) / f"{sid}.json"
            p.write_text(json.dumps({"session_id": sid}), encoding="utf-8")
            self.assertIsNone(load_state(sid), sid)

    def test_missing_file_returns_none(self):
        result = load_state("nonExistentSid")
        self.assertIsNone(result)

    def test_oversized_file_returns_none(self):
        sid = "bigSess"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_bytes(b"{}" + b" " * MAX_FILE_SIZE)
        result = load_state(sid)
        self.assertIsNone(result)

    def _write_snapshot(self, sid, payload):
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")

    def test_current_schema_version_is_readable(self):
        """A snapshot tagged with the current _schema_version loads normally."""
        import shared
        sid = "curSchema"
        self._write_snapshot(sid, {"session_id": sid, "_schema_version": shared.SCHEMA_VERSION})
        result = load_state(sid)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["session_id"], sid)

    def test_newer_schema_version_degrades_to_none(self):
        """IPC schema gate (M-cross-2): a snapshot from a newer build than this
        one may be shaped incompatibly, so load_state must refuse it (None)
        rather than risk misreading fields."""
        import shared
        sid = "newSchema"
        self._write_snapshot(sid, {"session_id": sid, "_schema_version": shared.SCHEMA_VERSION + 1})
        self.assertIsNone(load_state(sid))

    def test_missing_schema_version_stays_readable(self):
        """Pre-versioning snapshots (no tag, e.g. left on disk after a git pull)
        default to schema 0 and must remain readable — no hard break."""
        sid = "noSchema"
        self._write_snapshot(sid, {"session_id": sid, "cost": {"total_cost_usd": 1.0}})
        result = load_state(sid)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["session_id"], sid)

    def test_non_int_schema_version_is_ignored(self):
        """A non-integer _schema_version (corrupt/manual edit) is not a valid
        version claim — the gate ignores it and the snapshot stays readable."""
        sid = "badSchema"
        self._write_snapshot(sid, {"session_id": sid, "_schema_version": "weird"})
        result = load_state(sid)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["session_id"], sid)


# ---------------------------------------------------------------------------
# TestLoadHistory — monitor.load_history
# ---------------------------------------------------------------------------
class TestLoadHistory(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig = monitor.DATA_DIR
        self._tmp = tempfile.mkdtemp()
        monitor.DATA_DIR = pathlib.Path(self._tmp)

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_valid_jsonl_returns_list(self):
        sid = "histSess"
        p = pathlib.Path(self._tmp) / f"{sid}.jsonl"
        lines = [json.dumps({"t": 1_600_000_000 + i, "v": i}) for i in range(5)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = load_history(sid)
        self.assertEqual(len(result), 5)
        self.assertEqual(result[0]["v"], 0)

    def test_invalid_sid_returns_empty(self):
        result = load_history("../../etc/passwd")
        self.assertEqual(result, [])

    def test_missing_file_returns_empty(self):
        result = load_history("noSuchSession")
        self.assertEqual(result, [])

    def test_corrupt_json_lines_skipped(self):
        sid = "partialSess"
        p = pathlib.Path(self._tmp) / f"{sid}.jsonl"
        lines = [
            "not valid json",
            json.dumps({"t": 1_600_000_000, "ok": True}),
            "{broken",
            json.dumps({"t": 1_600_000_060, "ok": True}),
        ]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = load_history(sid)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(r.get("ok") for r in result))


# ---------------------------------------------------------------------------
# TestRenderPicker — monitor.render_picker
# ---------------------------------------------------------------------------
class TestRenderPicker(unittest.TestCase):

    def test_empty_sessions_shows_waiting_message(self):
        buf = render_picker([], 80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("Waiting", plain)

    def test_non_empty_sessions_shows_session_list(self):
        sessions = [
            {
                "id": "sess001",
                "session_name": "MyProject",
                "model": "Opus 4",
                "cwd": "/home/user",
                "stale": False,
            }
        ]
        buf = render_picker(sessions, 80, 24)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("MyProject", plain)

    def test_returns_buffer_of_correct_length(self):
        # Modals no longer pad to the terminal height (flush erases to end of
        # screen); _window_buf returns at most `rows` lines.
        buf = render_picker([], 80, 24)
        self.assertLessEqual(len(buf), 24)
        self.assertGreater(len(buf), 0)

    def test_stale_session_shows_stale_label(self):
        sessions = [
            {
                "id": "staleSess",
                "session_name": "",
                "model": "Haiku",
                "cwd": "/tmp",
                "stale": True,
            }
        ]
        buf = render_picker(sessions, 80, 30)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("stale", plain)

    def test_live_session_shows_live_label(self):
        sessions = [
            {
                "id": "liveSess",
                "session_name": "Active",
                "model": "Sonnet",
                "cwd": "/workspace",
                "stale": False,
            }
        ]
        buf = render_picker(sessions, 80, 30)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("live", plain)


# ---------------------------------------------------------------------------
# TestCollectWarningsCTFMin — CTF <1m fix (never shows <0m)
# ---------------------------------------------------------------------------
class TestCollectWarningsCTFMin(unittest.TestCase):

    def test_ctf_shows_1m_minimum(self):
        # xpm so large that eta_mins rounds to 0 — must clamp to 1
        data = {"context_window": {"used_percentage": 99.99}}
        warns = collect_warnings(data, None, 50.0)
        self.assertTrue(any("CTF" in w for w in warns))
        ctf = [w for w in warns if "CTF" in w][0]
        self.assertIn("<1m", ctf)
        self.assertNotIn("<0m", ctf)

    def test_ctf_shows_actual_minutes_when_above_1(self):
        # 100 - 70 = 30% remaining; xpm = 5 → eta = 6 min
        data = {"context_window": {"used_percentage": 70}}
        warns = collect_warnings(data, None, 5.0)
        ctf = [w for w in warns if "CTF" in w]
        self.assertTrue(ctf)
        self.assertIn("<6m", ctf[0])
        # 7.45 min left is not "under 7 minutes".
        self.assertEqual(collect_warnings({"context_window": {"used_percentage": 77.5}}, None, 3.02), ["CTF <8m"])

    def test_warnings_end_with_the_activity(self):
        data = _full_data()
        data["context_window"]["used_percentage"] = 80

        def frame(idle, **last):
            end = time.time() - idle
            hist = [{"t": end - 120, "cost": {"total_cost_usd": 0.0}, "context_window": {"used_percentage": 60}},
                    {"t": end, "cost": {"total_cost_usd": 100.0}, "context_window": {"used_percentage": 80}}]
            hist += [dict({"t": time.time()}, **last)] if last else []
            with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
                return _ANSI_RE.sub("", "\n".join(render_frame(data, hist, 100, 60)))
        busy, idle = frame(5), frame(300)
        self.assertIn("CTF <2m", busy)
        self.assertRegex(busy, r"BRN \d+\.\d+\$/min")
        self.assertNotIn("CTF <", idle)
        self.assertNotRegex(idle, r"BRN \d+\.\d+\$/min")
        self.assertIn("RTE: 10.00 %/min", idle)  # the row keeps the last rate
        # A working subagent brings new costs, but no context reading.
        agent = frame(300, cost={"total_cost_usd": 200.0}, context_window={})
        self.assertNotIn("CTF <", agent)
        self.assertRegex(agent, r"BRN \d+\.\d+\$/min")

    def test_estimate_tag_dims_with_a_stale_session(self):
        data = dict(_full_data(), _source="desktop", _mtime=time.time(), _session_cost={"agents_missing": 1})
        with patch.object(monitor, "cached_cross_session_costs", return_value=(1.0, 1.0)), \
             patch.dict(monitor._cost_cache, {"est": True}):
            lines = [ln for ln in render_frame(data, [], 100, 60, stale=True) if "est." in ln]
        tags = [ln.split("est.")[0].rsplit("\033[", 1)[1] for ln in lines]
        self.assertEqual(len(tags), 3)
        self.assertEqual({"\033[" + t for t in tags}, {monitor.C_DIM})


# ---------------------------------------------------------------------------
# TestSanitizeBidi — bidi control character stripping
# ---------------------------------------------------------------------------
class TestFormatterEdgeCases(unittest.TestCase):

    def test_f_cost_negative(self):
        self.assertEqual(f_cost(-1.0), "--")

    def test_f_tok_99999_is_one_decimal_k(self):
        # 99999 < 100_000, so uses 1-decimal format: "100.0k"
        self.assertEqual(f_tok(99999), "100.0k")

    def test_f_tok_100k_boundary(self):
        # 100000 >= 100_000, so uses 0-decimal format: "100k"
        self.assertEqual(f_tok(100000), "100k")

    def test_f_tok_very_large(self):
        self.assertEqual(f_tok(1_000_000_000), "1000M")

    def test_f_dur_negative(self):
        self.assertEqual(f_dur(-1000), "--")

    def test_f_dur_zero(self):
        self.assertEqual(f_dur(0), "--")

    def test_f_cost_very_small_positive(self):
        result = f_cost(0.0001)
        self.assertIn("$", result)
        self.assertIn("0.0001", result)


# ---------------------------------------------------------------------------
# TestReservedFiles — RESERVED_SIDS contains expected sentinel names
# ---------------------------------------------------------------------------
class TestFlush(unittest.TestCase):

    def test_contains_sync_markers(self):
        from io import StringIO
        buf = ["line1", "line2"]
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            flush(buf, cols=80)
            output = mock_out.getvalue()
        self.assertIn(SYNC_ON, output)
        self.assertIn(SYNC_OFF, output)

    def test_correct_line_count(self):
        from io import StringIO
        buf = ["a", "b", "c"]
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            flush(buf, cols=80)
            output = mock_out.getvalue()
        # Should have exactly len(buf)-1 newlines between lines
        newline_count = output.count("\n")
        self.assertEqual(newline_count, len(buf) - 1)

    def test_empty_buf(self):
        from io import StringIO
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            flush([], cols=80)
            output = mock_out.getvalue()
        self.assertIn(SYNC_ON, output)
        self.assertIn(SYNC_OFF, output)

    def test_full_width_line_is_not_followed_by_erase(self):
        """A line filling the last column must not be followed by EL: in the
        pending-wrap state EL also erases that last character ("liv")."""
        from io import StringIO
        import monitor as _m
        full = "x" * 9 + "live"   # 13 columns
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            flush([full, "foot"], cols=13)
            output = mock_out.getvalue()
        self.assertIn(_m.EL + full + "\n", output)
        self.assertNotIn(full + _m.EL, output)

    def test_last_line_keeps_one_column_free(self):
        from io import StringIO
        import monitor as _m
        with patch("sys.stdout", new_callable=StringIO) as mock_out:
            flush(["head", "y" * 20], cols=10)
            output = mock_out.getvalue()
        self.assertIn(_m.EL + "y" * 9, output)
        self.assertNotIn("y" * 10, output)


class TestNarrowKeyHints(unittest.TestCase):
    """Menu and legend key hints wrap whole items instead of being cut."""

    def test_pack_items_fits_on_one_line(self):
        from monitor import _pack_items
        self.assertEqual(_pack_items(["ab", "cd"], 10), ["ab  cd"])

    def test_pack_items_wraps_with_indent(self):
        from monitor import _pack_items
        self.assertEqual(_pack_items(["abcd", "efgh"], 6, gap=" ", indent="  "),
                         ["abcd", "  efgh"])

    def _plain(self, lines):
        import monitor as _m
        return [_m._ANSI_RE.sub("", ln) for ln in lines]

    def test_menu_navigation_fits_narrow_terminal(self):
        import monitor as _m
        lines = self._plain(_m.render_menu(44, 60))
        self.assertTrue(all(_m._vis_width(ln) <= 44 for ln in lines))
        text = "\n".join(lines)
        for hint in ("[↑↓ jk] Scroll", "[PgUp/Dn] Page", "[Home/End] Jump"):
            self.assertIn(hint, text)

    def test_legend_scroll_hint_fits_narrow_terminal(self):
        import monitor as _m
        lines = self._plain(_m.render_legend(44, 200))
        self.assertTrue(all(_m._vis_width(ln) <= 44 for ln in lines))
        text = "\n".join(lines)
        self.assertIn("[↑↓ jk] Scroll modal / move picker", text)
        self.assertIn("PgUp/Dn Home/End", text)

    def test_legend_long_entries_wrap_without_losing_words(self):
        import monitor as _m
        wide = " ".join(self._plain(_m.render_legend(200, 400)))
        narrow = self._plain(_m.render_legend(44, 400))
        joined = " ".join(" ".join(narrow).split())
        for phrase in ("other tags name the Claude Code entrypoint",
                       "incl. subagents, from transcripts",
                       "(narrow: est.)"):
            self.assertIn(phrase, " ".join(wide.split()))
            self.assertIn(phrase, joined)

    def test_wrap_ansi_resumes_colour_on_continuation(self):
        import monitor as _m
        line = f"{_m.C_DIM}one two three four five six{_m.R}"
        parts = _m._wrap_ansi(line, 12)
        self.assertGreater(len(parts), 1)
        self.assertTrue(parts[1].lstrip(" ").startswith(_m.C_DIM))
        self.assertTrue(all(_m._vis_width(p) <= 12 for p in parts))


# ---------------------------------------------------------------------------
# TestModelCode — _model_code()
# ---------------------------------------------------------------------------
class TestModelCode(unittest.TestCase):

    def test_known_opus_47(self):
        self.assertEqual(_model_code("claude-opus-4-7"), ("OP", "4.7"))

    def test_known_opus(self):
        self.assertEqual(_model_code("claude-opus-4-6"), ("OP", "4.6"))

    def test_known_haiku(self):
        self.assertEqual(_model_code("claude-haiku-4-5-20251001"), ("HA", "4.5"))

    def test_known_sonnet(self):
        self.assertEqual(_model_code("claude-sonnet-4-6"), ("SO", "4.6"))

    def test_short_opus(self):
        self.assertEqual(_model_code("opus"), ("OP", ""))

    def test_unknown_foo_bar(self):
        # base[:3].upper() → "FOO", version → ""
        self.assertEqual(_model_code("foo-bar"), ("FOO", ""))

    def test_with_1m_suffix(self):
        # "[1m]" stripped before lookup
        self.assertEqual(_model_code("claude-opus-4-6[1m]"), ("OP", "4.6"))

    def test_dynamic_regex_fallback(self):
        self.assertEqual(_model_code("claude-opus-99-9"), ("OP", "99.9"))

    def test_dynamic_regex_sonnet(self):
        self.assertEqual(_model_code("claude-sonnet-5-0"), ("SO", "5.0"))

    def test_dynamic_regex_haiku(self):
        self.assertEqual(_model_code("claude-haiku-5-1"), ("HA", "5.1"))

    def test_retired_haiku_35_dated(self):
        self.assertEqual(_model_code("claude-3-5-haiku-20241022"), ("HA", "3.5"))

    def test_mythos_5(self):
        self.assertEqual(_model_code("claude-mythos-5"), ("MY", "5"))

    def test_fable_5_variants(self):
        self.assertEqual(_model_code("claude-fable-5"), ("FBL", "5"))
        self.assertEqual(_model_code("claude-fable-5-1-20260101[1m]"), ("FBL", "5.1"))

    def test_short_fable(self):
        self.assertEqual(_model_code("fable"), ("FBL", ""))

    def test_major_only_family_version(self):
        self.assertEqual(_model_code("claude-opus-5"), ("OP", "5"))

    def test_unknown_claude_family_is_preserved(self):
        self.assertEqual(_model_code("claude-future-5"), ("CLA", ""))


# ---------------------------------------------------------------------------
# TestCostThirds — _cost_thirds()
# ---------------------------------------------------------------------------
class TestCostThirds(unittest.TestCase):

    def _entry(self, t, cost):
        return {"t": t, "cost": {"total_cost_usd": cost}}

    def test_empty_history(self):
        self.assertEqual(_cost_thirds([]), [])

    def test_one_entry(self):
        self.assertEqual(_cost_thirds([self._entry(1_600_000_000, 0.1)]), [])

    def test_span_under_30s(self):
        hist = [self._entry(1_600_000_000, 0.0), self._entry(1_600_000_020, 1.0)]
        self.assertEqual(_cost_thirds(hist), [])

    def test_valid_history_returns_3_tuples(self):
        now = 1_600_000_000
        hist = [
            self._entry(now, 0.0),
            self._entry(now + 20, 0.3),
            self._entry(now + 40, 0.6),
            self._entry(now + 60, 1.0),
        ]
        result = _cost_thirds(hist)
        self.assertEqual(len(result), 3)

    def test_labels_are_early_mid_late(self):
        now = 1_600_000_000
        hist = [
            self._entry(now, 0.0),
            self._entry(now + 20, 0.3),
            self._entry(now + 40, 0.6),
            self._entry(now + 60, 1.0),
        ]
        result = _cost_thirds(hist)
        labels = [r[0] for r in result]
        self.assertEqual(labels, ["early", "mid", "late"])

    def test_costs_non_negative(self):
        now = 1_600_000_000
        hist = [
            self._entry(now, 0.0),
            self._entry(now + 20, 0.5),
            self._entry(now + 40, 0.8),
            self._entry(now + 60, 1.2),
        ]
        result = _cost_thirds(hist)
        for label, cost, rate in result:
            self.assertGreaterEqual(cost, 0.0)

    def test_rate_equals_cost_over_third_minutes(self):
        now = 1_600_000_000
        # 3 equal thirds of 60s each (total span = 180s, third = 60s = 1min)
        hist = [
            self._entry(now, 0.0),
            self._entry(now + 60, 0.6),
            self._entry(now + 120, 1.2),
            self._entry(now + 180, 1.8),
        ]
        result = _cost_thirds(hist)
        for label, cost, rate in result:
            third_minutes = 60 / 60  # 60s / 60 = 1 min
            expected_rate = cost / third_minutes if cost > 0 else 0.0
            self.assertAlmostEqual(rate, expected_rate, places=5)


# ---------------------------------------------------------------------------
# TestGetPricing — _get_pricing()
# ---------------------------------------------------------------------------
class TestGetPricing(unittest.TestCase):

    def test_known_opus(self):
        p = _get_pricing("claude-opus-4-6")
        self.assertIn("input", p)
        self.assertIn("output", p)
        self.assertIn("cache_read", p)
        self.assertIn("cache_write", p)
        self.assertEqual(p["input"], 5.0)
        self.assertEqual(p["output"], 25.0)

    def test_known_opus_47(self):
        p = _get_pricing("claude-opus-4-7")
        self.assertEqual(p["input"], 5.0)
        self.assertEqual(p["output"], 25.0)

    def test_with_1m_suffix(self):
        p_base = _get_pricing("claude-opus-4-6")
        p_suffix = _get_pricing("claude-opus-4-6[1m]")
        self.assertEqual(p_base, p_suffix)

    def test_unknown_model_returns_default(self):
        p = _get_pricing("claude-future-99")
        self.assertEqual(p, _DEFAULT_PRICING)

    def test_empty_string_returns_default(self):
        p = _get_pricing("")
        self.assertEqual(p, _DEFAULT_PRICING)

    # --- Haiku 4.5: bare alias (statusline) and dated (transcript) must match ---
    def test_haiku_45_bare_alias(self):
        p = _get_pricing("claude-haiku-4-5")
        self.assertEqual((p["input"], p["output"]), (1.0, 5.0))

    def test_haiku_45_dated_form(self):
        p = _get_pricing("claude-haiku-4-5-20251001")
        self.assertEqual((p["input"], p["output"]), (1.0, 5.0))

    def test_haiku_45_with_1m_suffix(self):
        p = _get_pricing("claude-haiku-4-5[1m]")
        self.assertEqual((p["input"], p["output"]), (1.0, 5.0))

    # --- Retired Haiku 3.5: real dated transcript ID must price correctly ---
    def test_haiku_35_retired_dated_id(self):
        p = _get_pricing("claude-3-5-haiku-20241022")
        self.assertEqual((p["input"], p["output"]), (0.8, 4.0))

    # --- Dated transcript forms of bare-keyed models hit the right tier ---
    def test_opus_45_dated_form(self):
        self.assertEqual(_get_pricing("claude-opus-4-5-20251101")["input"], 5.0)

    def test_sonnet_45_dated_form(self):
        self.assertEqual(_get_pricing("claude-sonnet-4-5-20250929")["input"], 3.0)

    def test_mythos_5(self):
        p = _get_pricing("claude-mythos-5")
        self.assertEqual((p["input"], p["output"]), (10.0, 50.0))

    # --- 5.x generation must not fall back to _DEFAULT_PRICING (Sonnet tier) ---
    def _rates(self, model_id, speed=None):
        p = _get_pricing(model_id, speed)
        return (p["input"], p["output"], p["cache_read"], p["cache_write"])

    def test_opus_55(self):
        # $4 / $20, cache read $0.20 (0.05x), 5m cache write 1.25x
        self.assertEqual(self._rates("claude-opus-5-5"), (4.0, 20.0, 0.20, 5.00))

    def test_opus_55_context_suffix(self):
        self.assertEqual(self._rates("claude-opus-5-5[1m]"), (4.0, 20.0, 0.20, 5.00))

    def test_opus_5(self):
        self.assertEqual(self._rates("claude-opus-5"), (5.0, 25.0, 0.50, 6.25))

    def test_fable_51(self):
        # same per-token price as Fable 5, cache read $0.25 (0.025x)
        self.assertEqual(self._rates("claude-fable-5-1"), (10.0, 50.0, 0.25, 12.50))

    def test_fable_51_dated_suffix(self):
        self.assertEqual(self._rates("claude-fable-5-1-20260901[1m]"),
                         (10.0, 50.0, 0.25, 12.50))

    def test_sonnet_55(self):
        self.assertEqual(self._rates("claude-sonnet-5-5"), (2.0, 10.0, 0.10, 2.50))

    def test_5x_labels_and_codes(self):
        self.assertEqual(monitor._model_code("claude-opus-5-5"), ("OP", "5.5"))
        self.assertEqual(transcripts._model_label("claude-opus-5"), "Opus 5")
        self.assertEqual(monitor._model_code("claude-fable-5-1"), ("FBL", "5.1"))
        self.assertEqual(transcripts._model_label("claude-sonnet-5-5"), "Sonnet 5.5")

    # --- Short-ID fallbacks must not fall back to _DEFAULT_PRICING (F-11) ---
    def test_short_id_haiku_has_real_pricing(self):
        p = _get_pricing("haiku")
        self.assertEqual((p["input"], p["output"]), (0.10, 0.50))
        self.assertNotEqual(p, _DEFAULT_PRICING)

    def test_short_id_sonnet_has_real_pricing(self):
        p = _get_pricing("sonnet")
        self.assertEqual((p["input"], p["output"]), (2.0, 10.0))

    def test_short_id_opus_has_real_pricing(self):
        p = _get_pricing("opus")
        self.assertEqual((p["input"], p["output"]), (4.0, 20.0))

    def test_short_ids_match_current_release(self):
        for alias, current in (("opus", "claude-opus-5-6"), ("sonnet", "claude-sonnet-5-6"),
                               ("haiku", "claude-haiku-5-5"), ("fable", "claude-fable-5-2"),
                               ("mythos", "claude-mythos-5-2")):
            for speed, prompt in ((None, 1), ("fast", 1), (None, 150_000)):
                self.assertEqual(_get_pricing(alias, speed, prompt), _get_pricing(current, speed, prompt), alias)

    def test_opus_56_and_sonnet_56(self):
        self.assertEqual(self._rates("claude-opus-5-6[1m]"), (4.0, 20.0, 0.20, 5.00))
        self.assertEqual(self._rates("claude-opus-5-6", "fast"), (8.0, 40.0, 0.40, 10.00))
        self.assertEqual(self._rates("claude-sonnet-5-6"), (2.0, 10.0, 0.10, 2.50))
        self.assertEqual(self._rates("claude-sonnet-5-6", "fast"), (2.0, 10.0, 0.10, 2.50))
        self.assertEqual(monitor._model_code("claude-opus-5-6"), ("OP", "5.6"))
        self.assertEqual(transcripts._model_label("claude-sonnet-5-6"), "Sonnet 5.6")

    def test_retired_opus_4_dated_id(self):
        self.assertEqual(self._rates("claude-opus-4-20250514"), (15.0, 75.0, 1.50, 18.75))

    def test_has_price(self):
        for mid in ("claude-opus-5-6", "claude-haiku-4-5-20251001", "opus", "claude-opus-4-6[1m]"):
            self.assertTrue(transcripts.has_price(mid), mid)
        for mid in ("claude-future-99", "", None):
            self.assertFalse(transcripts.has_price(mid), mid)

    # --- Fast mode (speed="fast") selects premium rates where defined ---
    def test_fast_opus_55(self):
        for model_id in ("claude-opus-5-5", "claude-opus-5-5-20261001[1m]"):
            with self.subTest(model_id=model_id):
                self.assertEqual(self._rates(model_id, "fast"), (8.0, 40.0, 0.40, 10.0))

    def test_fast_opus_5(self):
        for model_id in ("claude-opus-5", "claude-opus-5-20260801[1m]"):
            with self.subTest(model_id=model_id):
                self.assertEqual(self._rates(model_id, "fast"), (10.0, 50.0, 1.0, 12.5))

    def test_fast_opus_48(self):
        # F-12 resolved (Anthropic pricing page, 2026-06): Opus 4.8 fast = $10/$50,
        # distinct from Opus 4.7/4.6 fast ($30/$150).
        p = _get_pricing("claude-opus-4-8", "fast")
        self.assertEqual((p["input"], p["output"]), (10.0, 50.0))

    def test_fast_opus_47(self):
        p = _get_pricing("claude-opus-4-7", "fast")
        self.assertEqual((p["input"], p["output"]), (30.0, 150.0))

    def test_fast_opus_46(self):
        p = _get_pricing("claude-opus-4-6", "fast")
        self.assertEqual((p["input"], p["output"]), (30.0, 150.0))

    def test_standard_speed_uses_standard_rates(self):
        p = _get_pricing("claude-opus-4-8", "standard")
        self.assertEqual((p["input"], p["output"]), (5.0, 25.0))

    def test_fast_on_model_without_fast_falls_back_to_standard(self):
        # Sonnet 4.6 has no fast tier → standard rates even with speed="fast"
        p = _get_pricing("claude-sonnet-4-6", "fast")
        self.assertEqual((p["input"], p["output"]), (3.0, 15.0))

    def test_fast_on_unknown_model_returns_default(self):
        self.assertEqual(_get_pricing("claude-future-99", "fast"), _DEFAULT_PRICING)


# ---------------------------------------------------------------------------
# TestModelBase — _model_base() ID normalization
# ---------------------------------------------------------------------------
class TestModelBase(unittest.TestCase):

    def test_strips_date_suffix(self):
        self.assertEqual(_model_base("claude-haiku-4-5-20251001"), "claude-haiku-4-5")

    def test_strips_bracket_suffix(self):
        self.assertEqual(_model_base("claude-opus-4-8[1m]"), "claude-opus-4-8")

    def test_strips_both(self):
        self.assertEqual(_model_base("claude-opus-4-8-20251101[1m]"), "claude-opus-4-8")

    def test_bare_id_unchanged(self):
        self.assertEqual(_model_base("claude-opus-4-8"), "claude-opus-4-8")

    def test_none_and_empty(self):
        self.assertEqual(_model_base(None), "")
        self.assertEqual(_model_base(""), "")


# ---------------------------------------------------------------------------
# TestCharWidth — shared.char_width()
# ---------------------------------------------------------------------------
class TestSessionAutoConnect(unittest.TestCase):
    """Test the auto-connect condition: connect only when exactly 1 session exists."""

    def _auto_connect(self, sessions):
        """Replicate the condition used in main(): connect iff len(sessions)==1."""
        active = [s for s in sessions if not s["stale"]]
        return len(active) == 1 and len(sessions) == 1

    def test_one_active_zero_stale_auto_connects(self):
        sessions = [{"id": "s1", "stale": False}]
        self.assertTrue(self._auto_connect(sessions))

    def test_one_active_one_stale_no_auto_connect(self):
        sessions = [{"id": "s1", "stale": False}, {"id": "s2", "stale": True}]
        self.assertFalse(self._auto_connect(sessions))

    def test_zero_sessions_no_auto_connect(self):
        self.assertFalse(self._auto_connect([]))

    def test_two_active_no_auto_connect(self):
        sessions = [{"id": "s1", "stale": False}, {"id": "s2", "stale": False}]
        self.assertFalse(self._auto_connect(sessions))


# ---------------------------------------------------------------------------
# TestRenderPickerLimit — render_picker with >9 sessions
# ---------------------------------------------------------------------------
class TestRenderPickerLimit(unittest.TestCase):

    def _make_sessions(self, n):
        return [
            {
                "id": f"sess{i:03d}",
                "session_name": f"Session {i}",
                "model": "Sonnet",
                "cwd": "/tmp",
                "stale": False,
            }
            for i in range(1, n + 1)
        ]

    def test_all_sessions_shown_without_digits(self):
        sessions = self._make_sessions(15)
        buf = render_picker(sessions, 80, 40)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        for i in range(1, 16):
            self.assertIn(f"Session {i}", plain)
        self.assertNotIn("[1]", plain)
        self.assertNotIn("more", plain)

    def test_short_terminal_scrolls_to_cursor(self):
        sessions = self._make_sessions(15)
        monitor._picker_scroll = 0
        buf = render_picker(sessions, 80, 14, selected="sess015")
        self.assertLessEqual(len(buf), 14)
        plain = _ANSI_RE.sub("", "\n".join(buf))
        self.assertIn("▸ Session 15", plain)   # cursor row visible
        self.assertNotIn("Session 1 ", plain)       # top scrolled away
        self.assertIn("15/15", plain)               # position hint

    def test_tiny_terminal_never_overflows(self):
        sessions = self._make_sessions(15)
        for rows in range(1, 9):
            self.assertLessEqual(len(render_picker(sessions, 80, rows, selected="sess008")), rows)


# ---------------------------------------------------------------------------
# Pulse — scoring + extraction
# ---------------------------------------------------------------------------
import pulse


class TestListSessionsPurgesOrphan(unittest.TestCase):

    def setUp(self):
        import monitor
        self._orig = monitor.DATA_DIR
        self._tmp = tempfile.mkdtemp()
        monitor.DATA_DIR = pathlib.Path(self._tmp)

    def tearDown(self):
        import shutil, monitor
        monitor.DATA_DIR = self._orig
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_purges_orphan_without_display_name_after_1h(self):
        import monitor
        sid = "orphanSession1"
        p = pathlib.Path(self._tmp) / f"{sid}.json"
        h = pathlib.Path(self._tmp) / f"{sid}.jsonl"
        p.write_text('{"model": {}}', encoding="utf-8")
        h.write_text('{"t": 1}\n', encoding="utf-8")
        old_time = time.time() - 3700
        os.utime(str(p), (old_time, old_time))
        result = list_sessions()
        self.assertFalse(p.exists())
        self.assertFalse(h.exists())
        self.assertNotIn(sid, [s["id"] for s in result])


# ---------------------------------------------------------------------------
# TestScanTranscriptCacheOnly — cache_read with no input/output tokens
# ---------------------------------------------------------------------------
class TestScanTranscriptCacheOnly(unittest.TestCase):

    def setUp(self):
        import monitor
        self._tmpdir = tempfile.mkdtemp()
        self._orig = transcripts._CLAUDE_DIR
        self._orig_cache = transcripts._usage_cache.copy()
        transcripts._CLAUDE_DIR = pathlib.Path(self._tmpdir)
        transcripts._usage_cache.clear()

    def tearDown(self):
        import shutil, monitor
        transcripts._CLAUDE_DIR = self._orig
        transcripts._usage_cache.clear()
        transcripts._usage_cache.update(self._orig_cache)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_cache_read_only_no_input_no_output(self):
        import json as _json
        record = {
            "type": "assistant",
            "timestamp": "2026-04-17T10:00:00Z",
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {"cache_read_input_tokens": 500},
            },
        }
        _write_session(self._tmpdir, "proj1", "sess_cache_only", [_json.dumps(record)])
        models, _ = scan_transcript_stats("all", ttl=0)
        agg = models.get("claude-sonnet-4-6", {})
        self.assertEqual(agg.get("cache_read"), 500)
        self.assertEqual(agg.get("input"), 0)
        self.assertEqual(agg.get("output"), 0)
        self.assertEqual(agg.get("calls"), 1)


# ---------------------------------------------------------------------------
# Security: transcript_path containment (FIX 1)
# ---------------------------------------------------------------------------
class TestAggregateSessionCostSecurity(unittest.TestCase):

    def setUp(self):
        _SESSION_COST_CACHE.clear()

    def tearDown(self):
        # Audit T-P2-5 defensive guard — see TestAggregateSessionCost.tearDown.
        _SESSION_COST_CACHE.clear()

    def test_transcript_path_traversal_rejected(self):
        import monitor as _monitor
        # Path outside ~/.claude/projects/ — must return None
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR",
                          pathlib.Path("/nonexistent/projects").resolve()):
            data = {"session_id": "abcd1234", "transcript_path": "/etc/passwd"}
            result = _aggregate_session_cost(data)
        self.assertIsNone(result)

    def test_transcript_path_symlink_rejected(self):
        import tempfile, shutil
        import monitor as _monitor
        with tempfile.TemporaryDirectory() as td:
            real = pathlib.Path(td) / "real.jsonl"
            real.write_text(
                '{"type":"assistant","message":{"model":"x","usage":{"input_tokens":1}}}\n'
            )
            link = pathlib.Path(td) / "link.jsonl"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks not supported")
            fake_projects = pathlib.Path(td).resolve()
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_projects):
                _SESSION_COST_CACHE.clear()
                data = {"session_id": "abcd1234", "transcript_path": str(link)}
                result = _aggregate_session_cost(data)
        self.assertIsNone(result)

    def test_claude_projects_root_symlink_rejected(self):
        import monitor as _monitor
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            real_root = base / "real-projects"
            real_root.mkdir()
            proj = real_root / "proj"
            proj.mkdir()
            sid = "rootsymlinksid"
            jl = proj / f"{sid}.jsonl"
            jl.write_text(
                '{"type":"assistant","message":{"model":"x","usage":{"input_tokens":1}}}\n',
                encoding="utf-8",
            )
            link_root = base / "projects-link"
            try:
                link_root.symlink_to(real_root, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks not supported")
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", link_root):
                data = {"session_id": sid, "transcript_path": str(jl)}
                result = _aggregate_session_cost(data)
        self.assertIsNone(result)

    def test_transcript_path_non_string_rejected(self):
        import monitor as _monitor
        for bad in (None, 42, ["/tmp/x"], {"path": "/tmp/x"}):
            _SESSION_COST_CACHE.clear()
            data = {"session_id": "abcd1234", "transcript_path": bad}
            result = _aggregate_session_cost(data)
            self.assertIsNone(result, f"expected None for transcript_path={bad!r}")


# ---------------------------------------------------------------------------
# Security: _model_code sanitizes unknown input (FIX 2)
# ---------------------------------------------------------------------------
class TestModelCodeSanitization(unittest.TestCase):

    def test_unknown_model_control_chars_stripped(self):
        code, ver = _model_code("claude-\x1b[31mhack\x1b[0m")
        self.assertNotIn("\x1b", code)
        self.assertNotIn("\x1b", ver)

    def test_unknown_model_known_fallback_unchanged(self):
        code, ver = _model_code("claude-opus-4-7")
        self.assertEqual((code, ver), ("OP", "4.7"))


# ---------------------------------------------------------------------------
# Security: run_git env whitelist (FIX 3)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Regression: _SID_RE rejects Windows reserved device names (SEC-002 v1.9.1)
# ---------------------------------------------------------------------------
class TestRlsCheckWorkerUsesRunGit(unittest.TestCase):
    """Ensures the RLS background worker goes through monitor.run_git
    (shared env whitelist) and does NOT fall back to inline subprocess.run."""

    def test_worker_invokes_run_git_and_not_subprocess(self):
        """SEC-001 + SEC-010: worker uses run_git exclusively, never raw subprocess.run."""
        from unittest.mock import patch as _patch, MagicMock
        import monitor as _m
        def git(args, **_kw):
            out = "c" * 40 if args[0] == "rev-parse" else 'VERSION = "99.0.0"'
            return MagicMock(returncode=0, stdout=out, stderr="")

        self.addCleanup(_m._rls_cache.update, _m._rls_snapshot())
        try:
            if _m._rls_lock.locked():
                _m._rls_lock.release()
        except RuntimeError:
            pass
        _m._rls_lock.acquire(blocking=False)
        with _patch("monitor.run_git", side_effect=git) as mock_rg, \
             _patch("subprocess.run") as mock_sp:
            _m._rls_check_worker()
        # The version comes from the commit that is offered, not from a name
        # another fetch can move.
        self.assertEqual([c.args[0] for c in mock_rg.call_args_list], [
            ["fetch", "origin", "main"],
            ["rev-parse", "--verify", "origin/main^{commit}"],
            ["show", "c" * 40 + ":shared.py"]])
        self.assertEqual(_m._rls_snapshot()["commit"], "c" * 40)
        # Worker must NOT bypass run_git to call subprocess.run directly
        mock_sp.assert_not_called()

    def test_remote_version_is_sanitized(self):
        """The remote VERSION string is shown in the RLS line and update modal."""
        from unittest.mock import patch as _patch, MagicMock
        import monitor as _m
        def git(args, **_kw):
            out = "c" * 40 if args[0] == "rev-parse" else 'VERSION = "99.0.0\x1b]52;c;eA==\x07"'
            return MagicMock(returncode=0, stdout=out, stderr="")

        saved = _m._rls_snapshot()
        self.addCleanup(_m._rls_cache.update, saved)
        # The worker releases _rls_lock in `finally`; take it as _rls_maybe_check does.
        _m._rls_lock.acquire(blocking=False)
        with _patch("monitor.run_git", side_effect=git):
            _m._rls_check_worker()
        snap = _m._rls_snapshot()
        self.assertEqual(snap["status"], "update")
        self.assertNotIn("\x1b", snap["remote_ver"])
        self.assertNotIn("\x07", snap["remote_ver"])
        self.assertTrue(snap["remote_ver"].startswith("99.0.0"))


# ---------------------------------------------------------------------------
# Regression: _SESSION_COST_CACHE LRU eviction (DEBT-017 v1.9.1)
# ---------------------------------------------------------------------------
class TestSessionCostCacheEviction(unittest.TestCase):
    """Verifies that the OrderedDict cache actually evicts oldest entries beyond cap.
    Simulates the insert pattern used by _aggregate_session_cost without filesystem I/O."""

    def setUp(self):
        _SESSION_COST_CACHE.clear()

    def tearDown(self):
        _SESSION_COST_CACHE.clear()

    def test_cache_evicts_oldest_beyond_cap(self):
        # Insert MAX + 5 distinct sids, simulating the eviction pattern in _aggregate_session_cost
        total = _SESSION_COST_CACHE_MAX + 5
        for i in range(total):
            sid = f"sid{i:04d}"
            _SESSION_COST_CACHE[sid] = (float(i), {"cost_total": float(i)})
            _SESSION_COST_CACHE.move_to_end(sid)
            while len(_SESSION_COST_CACHE) > _SESSION_COST_CACHE_MAX:
                _SESSION_COST_CACHE.popitem(last=False)
        self.assertEqual(len(_SESSION_COST_CACHE), _SESSION_COST_CACHE_MAX)
        # Oldest 5 evicted
        for i in range(5):
            self.assertNotIn(f"sid{i:04d}", _SESSION_COST_CACHE,
                             f"sid{i:04d} should have been evicted")
        # Newest MAX retained
        for i in range(5, total):
            self.assertIn(f"sid{i:04d}", _SESSION_COST_CACHE)

    def test_cache_move_to_end_on_hit_preserves_recent(self):
        # Populate cache to cap
        for i in range(_SESSION_COST_CACHE_MAX):
            _SESSION_COST_CACHE[f"sid{i:04d}"] = (float(i), {})
        # Touch oldest key (simulating cache hit → move_to_end)
        _SESSION_COST_CACHE.move_to_end("sid0000")
        # Insert new sid; eviction should now remove sid0001, not sid0000
        new_sid = "sidNEW"
        _SESSION_COST_CACHE[new_sid] = (999.0, {})
        _SESSION_COST_CACHE.move_to_end(new_sid)
        while len(_SESSION_COST_CACHE) > _SESSION_COST_CACHE_MAX:
            _SESSION_COST_CACHE.popitem(last=False)
        self.assertIn("sid0000", _SESSION_COST_CACHE, "recently touched sid should survive")
        self.assertNotIn("sid0001", _SESSION_COST_CACHE, "untouched oldest should be evicted")
        self.assertIn(new_sid, _SESSION_COST_CACHE)


# ---------------------------------------------------------------------------
# Regression: SIGPIPE handler installed on Unix (PERF-001 v1.9.1)
# ---------------------------------------------------------------------------
class TestSigpipeHandler(unittest.TestCase):
    """Verifies statusline.main() installs SIGPIPE=SIG_DFL on non-Windows."""

    def test_sigpipe_installed_on_unix(self):
        import signal as _signal
        if not hasattr(_signal, "SIGPIPE"):
            self.skipTest("SIGPIPE not available on this platform (Windows)")
        import statusline
        with patch("sys.stdin") as mock_stdin, \
             patch.object(_signal, "signal") as mock_sig:
            # NEW-002: statusline.main reads via sys.stdin.buffer.read() at
            # byte level. Empty bytes → main() returns early after the
            # SIGPIPE handler is installed (which is what this test asserts).
            mock_stdin.buffer.read.return_value = b""
            statusline.main()
        # Among all signal.signal calls, at least one must be SIGPIPE -> SIG_DFL
        calls = [(c.args[0], c.args[1]) for c in mock_sig.call_args_list if len(c.args) >= 2]
        self.assertIn((_signal.SIGPIPE, _signal.SIG_DFL), calls,
                      f"SIGPIPE handler missing; got {calls}")


# ---------------------------------------------------------------------------
# Regression: _rls_cache snapshot/write helpers are thread-safe (DEBT-020 v1.9.1)
# ---------------------------------------------------------------------------
class TestRlsCacheHelpers(unittest.TestCase):
    """Verifies _rls_snapshot returns a coherent copy and _rls_write updates all 3 fields."""

    def test_snapshot_returns_copy(self):
        import monitor as _m
        snap1 = _m._rls_snapshot()
        snap1["status"] = "MUTATED"  # mutate local copy
        snap2 = _m._rls_snapshot()
        self.assertNotEqual(snap2["status"], "MUTATED", "_rls_snapshot must return a copy")

    def test_write_sets_all_three_fields(self):
        import monitor as _m
        orig = _m._rls_snapshot()
        try:
            _m._rls_write("update", remote_ver="9.9.9")
            after = _m._rls_snapshot()
            self.assertEqual(after["status"], "update")
            self.assertEqual(after["remote_ver"], "9.9.9")
            self.assertIsNotNone(after["t"])
        finally:
            # restore
            _m._rls_write(orig["status"], remote_ver=orig.get("remote_ver"))


# ---------------------------------------------------------------------------
# v1.10.1 audit regression tests (H-1, M-1, M-5)
# ---------------------------------------------------------------------------
class TestScanTranscriptStatsSafeDir(unittest.TestCase):
    """M-1: scan_transcript_stats must use is_safe_dir (not bare .is_dir) on _CLAUDE_DIR.

    Guards against symlink/junction on ~/.claude/projects pointing to attacker-controlled
    directory being scanned for JSONL files.
    """

    def test_unsafe_dir_returns_empty(self):
        import monitor as _m
        with patch.object(transcripts, "is_safe_dir", return_value=False):
            models, overview = transcripts.scan_transcript_stats(period="all")
        self.assertEqual(models, {})
        self.assertEqual(overview["sessions"], 0)

    def test_safe_dir_check_called(self):
        import monitor as _m
        with patch.object(transcripts, "is_safe_dir", return_value=False) as mock_safe:
            transcripts.scan_transcript_stats(period="all")
        mock_safe.assert_called()


class TestInvalidSessionIdSanitized(unittest.TestCase):
    """L-2: CLI --session error path must sanitize before echoing to terminal."""

    def test_source_wraps_sid_in_sanitize(self):
        # Running main() with evil stdin requires full TTY mock; simpler to pin
        # the shape of the fix: the 'Invalid session ID' print site must call
        # _sanitize(sid) before interpolating.
        import monitor as _m
        src = pathlib.Path(_m.__file__).read_text(encoding="utf-8")
        # Find the print line and check it sanitizes
        idx = src.find("Invalid session ID:")
        self.assertGreater(idx, -1, "Invalid session ID print site missing")
        snippet = src[idx:idx + 120]
        self.assertIn("_sanitize(sid)", snippet,
                      "'Invalid session ID' print must pass sid through _sanitize")


class TestMainStartupNoUnboundLocal(unittest.TestCase):
    """v1.10.3 — monitor.main() crashed on Windows with UnboundLocalError.

    Root cause: the M-6 SIGPIPE fix had `import signal` inside main() inside
    an `if sys.platform != "win32":` block. Python's scope rule makes `signal`
    a function-local for the entire main(), so `signal.signal(SIGTERM, ...)`
    later in the same function failed on Windows where the `import` branch
    never executed.

    This test runs main() via --list flag (early return, no TUI needed) and
    asserts no UnboundLocalError propagates — the early SIGTERM wiring still
    runs before --list check only after the fix reorder (actually: SIGTERM
    wiring happens AFTER --list returns, so --list doesn't trip the bug).

    Plus source-level guard: no local `import signal` anywhere in main().
    """

    def test_no_inline_signal_import_in_main(self):
        import monitor as _m
        src = pathlib.Path(_m.__file__).read_text(encoding="utf-8")
        # Find main() definition
        idx = src.find("def main():")
        self.assertGreater(idx, -1, "main() function missing")
        # Extract until the next top-level 'def' (or EOF)
        tail = src[idx:]
        next_def = tail.find("\ndef ", 1)
        main_body = tail if next_def == -1 else tail[:next_def]
        # Strip comments — we're guarding against CODE not prose
        code_lines = []
        for line in main_body.splitlines():
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue  # whole-line comment
            # Strip inline comments (naive but sufficient — no '#' in our strings)
            if "#" in line:
                line = line.split("#", 1)[0].rstrip()
            code_lines.append(line)
        code_only = "\n".join(code_lines)
        self.assertNotIn(
            "import signal",
            code_only,
            "main() must NOT contain a local `import signal` — that shadows "
            "the module-level import and breaks signal.SIGTERM on Windows "
            "(v1.10.3 regression). Use module-level import only."
        )

    def test_main_list_mode_runs_without_unbound_local(self):
        import monitor as _m
        # --list exits early after listing sessions; it runs past the SIGPIPE
        # block that used to contain the bad import. Enough to exercise the
        # scope rule on Windows.
        with patch.object(sys, "argv", ["monitor.py", "--list"]):
            with patch("builtins.print"):
                try:
                    _m.main()
                except UnboundLocalError as e:
                    self.fail(f"UnboundLocalError in main() — scope bug regressed: {e}")
                except SystemExit:
                    pass  # normal for --list or TTY fallback


class TestCrashLoggerInstalled(unittest.TestCase):
    """v1.10.3 — sys.excepthook must write crash to $TMPDIR/claude-aio-monitor/monitor-crash.log.

    Alt-buffer wipes tracebacks on terminal; the crash log is the only
    post-mortem signal for bugs like the v1.10.3 scope regression.
    """

    def test_install_crash_logger_sets_excepthook(self):
        import monitor as _m
        original = sys.excepthook
        try:
            _m._install_crash_logger()
            self.assertIsNot(sys.excepthook, original,
                             "_install_crash_logger must replace sys.excepthook")
        finally:
            sys.excepthook = original

    def test_crash_logger_writes_log_file(self):
        import monitor as _m
        original = sys.excepthook
        log_path = _m.DATA_DIR / "monitor-crash.log"
        if log_path.exists():
            try:
                log_path.unlink()
            except OSError:
                pass
        try:
            _m._install_crash_logger()
            # Trigger via the hook directly
            try:
                raise RuntimeError("test-crash-for-regression")
            except RuntimeError:
                exc_type, exc_value, tb = sys.exc_info()
                # Avoid default handler printing to stderr
                with patch("sys.__excepthook__"):
                    sys.excepthook(exc_type, exc_value, tb)
            self.assertTrue(log_path.exists(), "crash log should be written")
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("test-crash-for-regression", content)
            self.assertIn("platform:", content)
            self.assertIn("encoding:", content)
        finally:
            sys.excepthook = original
            if log_path.exists():
                try:
                    log_path.unlink()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# v1.10.5 audit regression tests — SEC-008/009/010 + DEBT-014/018/022
# ---------------------------------------------------------------------------
class TestAuditRegressionV1105(unittest.TestCase):
    """Regression guards for the v1.10.5 audit fixes.

    Each test locks in a specific behavior introduced or restored by the audit
    so future refactors cannot silently undo the fix.
    """

    def test_debt014_signal_imported_at_module_level(self):
        """DEBT-014: statusline/update/monitor import `signal` at module level,
        not inside main() — the v1.10.3 Windows UnboundLocalError was caused
        by an in-function `import signal` shadowing the module-level name."""
        import statusline, update, monitor
        import signal as sig_mod
        # Module-level signal binding must be the real signal module on all three
        self.assertIs(statusline.signal, sig_mod)
        self.assertIs(update.signal, sig_mod)
        self.assertIs(monitor.signal, sig_mod)

    def test_debt014_shared_subprocess_module_level(self):
        """DEBT-014: shared.run_git uses module-level subprocess (not in-function import)."""
        import subprocess
        self.assertIs(shared.subprocess, subprocess)

    def test_debt014_monitor_bisect_traceback_module_level(self):
        """DEBT-014: monitor.py exposes bisect and traceback at module scope."""
        import bisect, traceback
        import monitor
        self.assertIs(monitor.bisect, bisect)
        self.assertIs(monitor.traceback, traceback)

    def test_debt016_monitor_loc_tripwire(self):
        """Guard monitor.py size so maintainability regressions are explicit."""
        import monitor
        with open(monitor.__file__, encoding="utf-8") as fh:
            src = fh.read()
        loc = src.count("\n") + (0 if src.endswith("\n") else 1)
        # Threshold raised from 3800 → 4000: v1.15.x audit remediation added
        # ~140 net lines of functional code (sentinel caching, last-good RL,
        # async update-checks worker, F-08/F-09/F-13/F-28 guards). The 3800
        # baseline reflected pre-audit state; 4000 re-establishes the guard.
        # Raised 4000 → 4500: desktop app sessions add ~370 lines (incremental
        # transcript parser, transcript-only session discovery, scrolling
        # two-section picker). The five-runtime-file constraint keeps them in
        # monitor.py, their only consumer.
        # Raised 4500 → 4700: the 2026-11 audit fixes add per-request usage
        # dedup, current-model pricing tiers, the two-pass desktop scan and
        # narrow-terminal fitting (~60 lines) to the same single consumer.
        # Raised 4700 → 4900: the Nord color roles (legend COLORS section,
        # hotkey chip), the session settings line, the Pulse coding scope with
        # scheduled maintenance, rate-limit age marking and the Claude Code
        # session registry add ~250 lines, all rendered or read only here.
        # Lowered 4900 → 3700: the transcript layer (usage scanner, desktop
        # sessions, session cost, subagents, pricing, session registry) moved
        # to transcripts.py; monitor.py keeps the TUI.
        self.assertLess(
            loc, 3700,
            f"monitor.py is {loc} LOC, past the 3700-line maintainability trigger. "
            f"Reduce the file or raise this trigger with a technical rationale."
        )


    def test_h1_render_loop_catches_attributeerror(self):
        """H-1 defense-in-depth: the main() render loop's except guarding
        flush(render_frame(...)) must include AttributeError, so a corrupt
        snapshot (e.g. None.get(...) from an explicit JSON null) degrades to a
        counted render error instead of crashing the tick. Pins the v1.12.4 fix
        against silent removal of AttributeError from the catch tuple."""
        import ast
        import monitor
        src = pathlib.Path(monitor.__file__).read_text(encoding="utf-8")
        main_fn = next(
            n for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.FunctionDef) and n.name == "main"
        )
        found = False
        for node in ast.walk(main_fn):
            if not isinstance(node, ast.Try):
                continue
            dump = ast.dump(node)
            if "flush" not in dump or "render_frame" not in dump:
                continue
            for handler in node.handlers:
                exc = handler.type
                names = []
                if isinstance(exc, ast.Tuple):
                    names = [e.id for e in exc.elts if isinstance(e, ast.Name)]
                elif isinstance(exc, ast.Name):
                    names = [exc.id]
                if "AttributeError" in names:
                    found = True
        self.assertTrue(
            found,
            "main() render-loop except must catch AttributeError (H-1 defense-in-depth)"
        )

    def test_debt015_monitor_load_history_delegates_to_shared(self):
        """DEBT-015: monitor.load_history is a thin wrapper over shared.load_history.

        Patch monitor's local reference (via `from shared import load_history
        as _shared_load_history`) — patching shared.load_history would not
        intercept the already-bound name inside monitor.
        """
        import monitor
        sentinel = object()
        with patch("monitor._shared_load_history", return_value=sentinel) as m:
            result = monitor.load_history("abc", 7)
            self.assertIs(result, sentinel)
            m.assert_called_once()
            args, kwargs = m.call_args
            self.assertEqual(args[0], "abc")
            self.assertEqual(args[1], 7)
            self.assertEqual(kwargs.get("data_dir"), monitor.DATA_DIR)

    def test_debt015_statusline_delegates_to_shared(self):
        """DEBT-015: statusline._load_history_for_rates is a thin wrapper too."""
        import statusline
        sentinel = object()
        with patch("statusline._shared_load_history", return_value=sentinel) as m:
            result = statusline._load_history_for_rates("xyz", 42)
            self.assertIs(result, sentinel)
            args, kwargs = m.call_args
            self.assertEqual(args[0], "xyz")
            self.assertEqual(args[1], 42)
            self.assertEqual(kwargs.get("data_dir"), statusline.DATA_DIR)

    def test_debt018_max_transcript_files_constant(self):
        """DEBT-018: transcripts.MAX_TRANSCRIPT_FILES is the named constant
        (was magic literal 1000 inline before v1.10.5)."""
        import monitor
        self.assertTrue(hasattr(transcripts, "MAX_TRANSCRIPT_FILES"))
        self.assertIsInstance(transcripts.MAX_TRANSCRIPT_FILES, int)
        self.assertGreaterEqual(transcripts.MAX_TRANSCRIPT_FILES, 100)  # sanity

    def test_debt021_models_dict_has_all_known_families(self):
        """DEBT-021: _MODELS dict consolidates name + code + pricing."""
        import monitor
        for known_id in ("claude-opus-4-7", "claude-sonnet-4-6",
                         "claude-haiku-4-5", "claude-opus-4-1"):
            self.assertIn(known_id, transcripts._MODELS, f"missing {known_id}")
            entry = transcripts._MODELS[known_id]
            self.assertIn("name", entry)
            self.assertIn("code", entry)
            self.assertIn("pricing", entry)
            # Each code is a 2-tuple (short, version)
            self.assertEqual(len(entry["code"]), 2)

    def test_debt022_model_code_from_label(self):
        """DEBT-022: render_picker uses _model_code_from_label, not an
        inline regex duplicate of _model_code's logic."""
        import monitor
        self.assertEqual(monitor._model_code_from_label("Opus 4.6"), ("OP", "4.6"))
        self.assertEqual(monitor._model_code_from_label("Sonnet 4.5 (1M context)"),
                         ("SO", "4.5"))
        self.assertEqual(monitor._model_code_from_label("Haiku 3.5"), ("HA", "3.5"))
        self.assertEqual(monitor._model_code_from_label("Fable 5.1 (1M context)"),
                         ("FBL", "5.1"))
        self.assertEqual(monitor._model_code_from_label("Opus 5"), ("OP", "5"))
        # Unknown label — fallback path, no crash
        code, ver = monitor._model_code_from_label("Unknown Model")
        self.assertEqual(ver, "")
        # Empty input — returns ("", "")
        self.assertEqual(monitor._model_code_from_label(""), ("", ""))
        self.assertEqual(monitor._model_code_from_label(None), ("", ""))

    def test_sec008_claude_dir_resolved_and_symlink_reject(self):
        """SEC-008: scan_transcript_stats resolves _CLAUDE_DIR and rejects
        symlinked transcript files (mirrors _safe_transcript_path hardening)."""
        import monitor
        # Build a fake _CLAUDE_DIR with one real transcript and one symlink to /etc/passwd-like.
        tmpdir = tempfile.mkdtemp()
        try:
            fake_claude = pathlib.Path(tmpdir) / "projects"
            fake_claude.mkdir()
            # Real transcript (1 assistant message with usage)
            (fake_claude / "real.jsonl").write_text(
                '{"type":"assistant","timestamp":"2026-04-19T10:00:00Z",'
                '"message":{"model":"claude-opus-4-6","usage":{"input_tokens":100}}}\n',
                encoding="utf-8",
            )
            # Symlinked transcript — point at outside-root file
            outside = pathlib.Path(tmpdir) / "outside.jsonl"
            outside.write_text(
                '{"type":"assistant","timestamp":"2026-04-19T10:00:00Z",'
                '"message":{"model":"claude-opus-4-1","usage":{"input_tokens":999999}}}\n',
                encoding="utf-8",
            )
            try:
                (fake_claude / "link.jsonl").symlink_to(outside)
                symlinks_supported = True
            except (OSError, NotImplementedError):
                symlinks_supported = False

            orig = transcripts._CLAUDE_DIR
            transcripts._CLAUDE_DIR = fake_claude
            transcripts._usage_cache.clear()
            try:
                models, _ov = transcripts.scan_transcript_stats(period="all", ttl=0.0)
                # The real transcript was scanned
                self.assertIn("claude-opus-4-6", models)
                # The symlink was NOT scanned (Opus 4.1 token count didn't leak in)
                if symlinks_supported:
                    self.assertNotIn("claude-opus-4-1", models)
            finally:
                transcripts._CLAUDE_DIR = orig
                transcripts._usage_cache.clear()
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_sec009_update_get_local_version_uses_safe_read(self):
        """SEC-009: get_local_version enforces a size cap via safe_read,
        returning a clear error on oversized shared.py rather than OOM."""
        import update
        # Monkey-patch REPO_ROOT to a tempdir with an oversized shared.py
        tmpdir = tempfile.mkdtemp()
        try:
            mpath = pathlib.Path(tmpdir) / "shared.py"
            # Write slightly over MAX_FILE_SIZE (1 MB) — safe_read rejects it
            mpath.write_bytes(b'VERSION = "9.9.9"\n' + b"x" * (shared.MAX_FILE_SIZE + 10))
            orig = update.REPO_ROOT
            update.REPO_ROOT = pathlib.Path(tmpdir)
            try:
                with self.assertRaises(RuntimeError) as ctx:
                    update.get_local_version()
                # Error message mentions the size cap (not a generic read error)
                self.assertIn("too large", str(ctx.exception).lower())
            finally:
                update.REPO_ROOT = orig
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_sec010_pulse_proxy_env_scrubbed(self):
        """SEC-010: pulse.py builds a proxy-scrubbed opener at import time
        so HTTP(S)_PROXY env vars do not silently route Anthropic Pulse
        fetches through an attacker-controlled intermediary.

        `build_opener(ProxyHandler({}))` creates an opener where no
        ProxyHandler remains in `.handlers` (CPython filters handlers that
        register no open-methods — an empty ProxyHandler has none). The
        invariant we lock in: after `import pulse`, the module-local
        `pulse._OPENER` exists AND contains no ProxyHandler — so its
        `.open(...)` never consults HTTP(S)_PROXY env vars. A-P2-2
        moved the opener from process-global (`install_opener`) to
        module-local to avoid surprising other modules' urllib calls.
        """
        import pulse
        import urllib.request
        self.assertTrue(
            hasattr(pulse, "_OPENER"),
            "pulse must define a module-local _OPENER",
        )
        self.assertFalse(
            any(isinstance(h, urllib.request.ProxyHandler)
                for h in pulse._OPENER.handlers),
            "pulse._OPENER must contain NO ProxyHandler (env-proxy scrub)",
        )


class TestScanAiTitle(unittest.TestCase):
    """Coverage for _scan_ai_title — transcript JSONL ai-title extractor."""

    def setUp(self):
        import monitor as _monitor
        self._monitor = _monitor
        self._tmpdir = tempfile.mkdtemp()
        self._proj = pathlib.Path(self._tmpdir) / "proj"
        self._proj.mkdir()
        self._fake_root = pathlib.Path(self._tmpdir).resolve()
        transcripts._AI_TITLE_CACHE.clear()

    def tearDown(self):
        import shutil as _sh
        transcripts._AI_TITLE_CACHE.clear()
        _sh.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, sid, lines):
        return _write_transcript(self._proj, sid, lines)

    def test_extracts_ai_title(self):
        jl = self._write("session1", [
            json.dumps({"type": "user", "content": "hi"}),
            json.dumps({"type": "ai-title", "aiTitle": "Refactor cost modal"}),
            json.dumps({"type": "assistant", "content": "ok"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertEqual(result, "Refactor cost modal")

    def test_last_title_wins(self):
        jl = self._write("session2", [
            json.dumps({"type": "ai-title", "aiTitle": "Old title"}),
            json.dumps({"type": "user", "content": "x"}),
            json.dumps({"type": "ai-title", "aiTitle": "New title"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertEqual(result, "New title")

    def test_missing_returns_none(self):
        jl = self._write("session3", [
            json.dumps({"type": "user", "content": "no title here"}),
            json.dumps({"type": "assistant", "content": "ok"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertIsNone(result)

    def test_sanitizes_ansi(self):
        jl = self._write("session4", [
            json.dumps({"type": "ai-title", "aiTitle": "Title \x1b[31mred\x1b[0m"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertNotIn("\x1b", result or "")
        self.assertIn("Title", result or "")

    def test_invalid_json_lines_skipped(self):
        jl = self._proj / "session5.jsonl"
        jl.write_text(
            "not json\n"
            + json.dumps({"type": "ai-title", "aiTitle": "Survived"}) + "\n"
            + "{broken\n",
            encoding="utf-8",
        )
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertEqual(result, "Survived")

    def test_recursionerror_line_skipped(self):
        jl = self._proj / "session5b.jsonl"
        jl.write_text(
            json.dumps({"type": "user", "content": "deep"}) + "\n"
            + json.dumps({"type": "ai-title", "aiTitle": "Survived depth"}) + "\n",
            encoding="utf-8",
        )
        orig_loads = json.loads
        calls = {"n": 0}

        def flaky_loads(raw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RecursionError("json depth")
            return orig_loads(raw)

        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root), \
             patch("monitor.json.loads", side_effect=flaky_loads):
            result = transcripts._scan_ai_title(str(jl))
        self.assertEqual(result, "Survived depth")

    def test_oversize_file_returns_none(self):
        jl = self._proj / "session6.jsonl"
        # Title at the head still must be ignored when the transcript exceeds the cap.
        jl.write_text(
            json.dumps({"type": "ai-title", "aiTitle": "Too large"}) + "\n" + ("x" * 64),
            encoding="utf-8",
        )
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root), \
             patch.object(transcripts, "DESKTOP_TRANSCRIPT_MAX_BYTES", 10):
            result = transcripts._scan_ai_title(str(jl))
        self.assertIsNone(result)

    def test_custom_title_wins_and_tail_is_read(self):
        # The generated title sits past the head window; a rename wins over it.
        filler = [json.dumps({"type": "user", "content": "x" * 1000}) for _ in range(120)]
        jl = self._write("session10", filler + [
            json.dumps({"type": "ai-title", "aiTitle": "Generated"}),
            json.dumps({"type": "custom-title", "customTitle": "Renamed"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            self.assertEqual(transcripts._scan_ai_title(str(jl)), "Renamed")

    def test_ai_title_past_head_found(self):
        filler = [json.dumps({"type": "user", "content": "x" * 1000}) for _ in range(120)]
        jl = self._write("session11", filler + [
            json.dumps({"type": "ai-title", "aiTitle": "Late title"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            self.assertEqual(transcripts._scan_ai_title(str(jl)), "Late title")

    def test_empty_string_title_ignored(self):
        jl = self._write("session7", [
            json.dumps({"type": "ai-title", "aiTitle": "   "}),
            json.dumps({"type": "ai-title", "aiTitle": ""}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            result = transcripts._scan_ai_title(str(jl))
        self.assertIsNone(result)

    def test_path_outside_root_rejected(self):
        # Write outside the fake root, ensure containment check rejects it
        outside = pathlib.Path(self._tmpdir).parent / "evil.jsonl"
        try:
            outside.write_text(
                json.dumps({"type": "ai-title", "aiTitle": "Pwn"}) + "\n",
                encoding="utf-8",
            )
            with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
                result = transcripts._scan_ai_title(str(outside))
            self.assertIsNone(result)
        finally:
            try:
                outside.unlink()
            except OSError:
                pass

    def test_cache_hit_skips_reparse(self):
        jl = self._write("session8", [
            json.dumps({"type": "ai-title", "aiTitle": "First read"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            r1 = transcripts._scan_ai_title(str(jl))
            # Overwrite contents but DON'T touch mtime — cache should serve old value
            old_mt = jl.stat().st_mtime
            jl.write_text(
                json.dumps({"type": "ai-title", "aiTitle": "Changed"}) + "\n",
                encoding="utf-8",
            )
            os.utime(str(jl), (old_mt, old_mt))
            r2 = transcripts._scan_ai_title(str(jl))
        self.assertEqual(r1, "First read")
        self.assertEqual(r2, "First read")  # cached

    def test_cache_invalidates_on_mtime_change(self):
        jl = self._write("session9", [
            json.dumps({"type": "ai-title", "aiTitle": "v1"}),
        ])
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            r1 = transcripts._scan_ai_title(str(jl))
            # Write new content + bump mtime
            jl.write_text(
                json.dumps({"type": "ai-title", "aiTitle": "v2"}) + "\n",
                encoding="utf-8",
            )
            os.utime(str(jl), (time.time() + 10, time.time() + 10))
            r2 = transcripts._scan_ai_title(str(jl))
        self.assertEqual(r1, "v1")
        self.assertEqual(r2, "v2")

    def test_invalid_input_returns_none(self):
        self.assertIsNone(transcripts._scan_ai_title(None))
        self.assertIsNone(transcripts._scan_ai_title(""))
        self.assertIsNone(transcripts._scan_ai_title(12345))


class TestListSessionsAiTitle(unittest.TestCase):
    """ai_title surfaces into list_sessions output dict."""

    def setUp(self):
        import monitor as _monitor
        self._monitor = _monitor
        self._orig_data = _monitor.DATA_DIR
        self._tmpdir = tempfile.mkdtemp()
        self._proj_root = pathlib.Path(self._tmpdir) / "projects"
        self._proj_root.mkdir()
        self._proj_dir = self._proj_root / "proj"
        self._proj_dir.mkdir()
        self._data_dir = pathlib.Path(self._tmpdir) / "data"
        self._data_dir.mkdir()
        _monitor.DATA_DIR = self._data_dir
        transcripts._AI_TITLE_CACHE.clear()

    def tearDown(self):
        import shutil as _sh
        self._monitor.DATA_DIR = self._orig_data
        transcripts._AI_TITLE_CACHE.clear()
        _sh.rmtree(self._tmpdir, ignore_errors=True)

    def test_ai_title_surfaces_into_session_dict(self):
        sid = "abc123validsid"
        # Transcript inside fake projects root with ai-title record
        jl = self._proj_dir / f"{sid}.jsonl"
        jl.write_text(
            json.dumps({"type": "ai-title", "aiTitle": "My session goal"}) + "\n",
            encoding="utf-8",
        )
        # State snapshot pointing at transcript
        snap = self._data_dir / f"{sid}.json"
        snap.write_text(
            json.dumps({
                "model": {"display_name": "Opus"},
                "session_name": "",
                "cwd": "",
                "transcript_path": str(jl),
            }),
            encoding="utf-8",
        )
        fake_root = self._proj_root.resolve()
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", fake_root):
            sessions = self._monitor.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["ai_title"], "My session goal")

    def test_missing_transcript_yields_empty_ai_title(self):
        sid = "noTranscriptSid"
        snap = self._data_dir / f"{sid}.json"
        snap.write_text(
            json.dumps({
                "model": {"display_name": "Opus"},
                "session_name": "",
                "cwd": "",
            }),
            encoding="utf-8",
        )
        sessions = self._monitor.list_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["ai_title"], "")


class TestServerToolUseAggregation(unittest.TestCase):
    """C: server_tool_use + cache 1h/5m split surface in _aggregate_session_cost."""

    # NOTE: helper merged with TestAggregateSessionCost._make_record into
    # tests._helpers._make_assistant_record (callers pass raw JSON keys).
    _USAGE_DEFAULTS = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }

    def _make_record(self, **usage_overrides):
        return _make_assistant_record(
            "claude-opus-4-7", **{**self._USAGE_DEFAULTS, **usage_overrides}
        )

    def setUp(self):
        from transcripts import _SESSION_COST_CACHE as _cache
        self._cache = _cache
        _cache.clear()
        self._tmpdir = tempfile.mkdtemp()
        self._proj_dir = pathlib.Path(self._tmpdir) / "proj"
        self._proj_dir.mkdir()
        self._fake_root = pathlib.Path(self._tmpdir).resolve()

    def tearDown(self):
        import shutil as _sh
        self._cache.clear()
        _sh.rmtree(self._tmpdir, ignore_errors=True)

    def _run(self, sid, lines):
        import monitor as _m
        jl = _write_transcript(self._proj_dir, sid, lines)
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            return transcripts._aggregate_session_cost(
                {"session_id": sid, "transcript_path": str(jl)}
            )

    def test_counts_web_search_and_fetch(self):
        result = self._run("svrtoolssid", [
            self._make_record(server_tool_use={
                "web_search_requests": 5, "web_fetch_requests": 2,
            }),
            self._make_record(server_tool_use={
                "web_search_requests": 7, "web_fetch_requests": 1,
            }),
        ])
        self.assertEqual(result["web_search_requests"], 12)
        self.assertEqual(result["web_fetch_requests"], 3)

    def test_counts_cache_creation_split(self):
        result = self._run("cachesplitsid", [
            self._make_record(cache_creation={
                "ephemeral_1h_input_tokens": 34117,
                "ephemeral_5m_input_tokens": 0,
            }),
            self._make_record(cache_creation={
                "ephemeral_1h_input_tokens": 1000,
                "ephemeral_5m_input_tokens": 500,
            }),
        ])
        self.assertEqual(result["cache_1h"], 35117)
        self.assertEqual(result["cache_5m"], 500)

    def test_backwards_compat_no_server_tool_use(self):
        # Old transcript records without server_tool_use / cache_creation
        result = self._run("oldsid", [
            self._make_record(input_tokens=100, output_tokens=50),
        ])
        self.assertEqual(result["web_search_requests"], 0)
        self.assertEqual(result["web_fetch_requests"], 0)
        self.assertEqual(result["cache_1h"], 0)
        self.assertEqual(result["cache_5m"], 0)

    def test_non_dict_server_tool_use_ignored(self):
        # Defensive: malformed sub-objects must not crash
        result = self._run("badtypesid", [
            self._make_record(server_tool_use="not-a-dict",
                              cache_creation=12345),
        ])
        self.assertEqual(result["web_search_requests"], 0)
        self.assertEqual(result["cache_1h"], 0)


class TestRenderCostBreakdownServerTool(unittest.TestCase):
    """C: WSR/WFR/TIE/T5M rows render conditionally on non-zero values."""

    def setUp(self):
        from transcripts import _SESSION_COST_CACHE as _cache
        self._cache = _cache
        _cache.clear()
        self._tmpdir = tempfile.mkdtemp()
        self._proj_dir = pathlib.Path(self._tmpdir) / "proj"
        self._proj_dir.mkdir()
        self._fake_root = pathlib.Path(self._tmpdir).resolve()

    def tearDown(self):
        import shutil as _sh
        self._cache.clear()
        _sh.rmtree(self._tmpdir, ignore_errors=True)

    def _render(self, sid, usage):
        import monitor as _m
        jl = self._proj_dir / f"{sid}.jsonl"
        jl.write_text(
            json.dumps({"type": "assistant",
                        "message": {"model": "claude-opus-4-7", "usage": usage}}) + "\n",
            encoding="utf-8",
        )
        data = {
            "session_id": sid,
            "transcript_path": str(jl),
            "model": {"id": "claude-opus-4-7", "display_name": "Opus 4.7"},
            "cost": {"total_cost_usd": 0.5, "total_duration_ms": 60000},
            "context_window": {
                "current_usage": {"input_tokens": 100, "output_tokens": 50,
                                   "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0},
                "total_input_tokens": 100, "total_output_tokens": 50,
            },
        }
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self._fake_root):
            buf = _m.render_cost_breakdown(data, [], 80, 50)
        return "\n".join(_strip_ansi(buf))

    def test_wsr_wfr_visible_when_nonzero(self):
        plain = self._render("wsrvisible", {
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "server_tool_use": {"web_search_requests": 7, "web_fetch_requests": 2},
        })
        self.assertIn("WSR:", plain)
        self.assertIn("WFR:", plain)
        self.assertIn("7", plain)

    def test_wsr_wfr_hidden_when_zero(self):
        plain = self._render("wsrhidden", {
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
        })
        self.assertNotIn("WSR:", plain)
        self.assertNotIn("WFR:", plain)

    def test_cache_split_visible_when_nonzero(self):
        plain = self._render("cachesplit", {
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_creation": {
                "ephemeral_1h_input_tokens": 5000,
                "ephemeral_5m_input_tokens": 200,
            },
        })
        self.assertIn("TIE:", plain)
        self.assertIn("T5M:", plain)



# ---------------------------------------------------------------------------
# TestMainSingleton — main() exits with code 1 when lock already held
# ---------------------------------------------------------------------------
class TestMainSingleton(unittest.TestCase):
    """Verify main() calls sys.exit(msg) when acquire_singleton_lock returns None."""

    def _run_main_with_lock_none(self):
        """Patch enough of main() to reach the singleton-lock check and no further."""
        import io
        stderr_capture = io.StringIO()
        with patch("sys.argv", ["monitor"]), \
             patch("monitor.ensure_data_dir", return_value=True), \
             patch("monitor.acquire_singleton_lock", return_value=None), \
             patch("monitor._install_crash_logger"), \
             patch("sys.stderr", stderr_capture):
            import monitor as _m
            with self.assertRaises(SystemExit) as cm:
                _m.main()
        return cm.exception, stderr_capture.getvalue()

    def test_singleton_lock_none_raises_system_exit(self):
        exc, _ = self._run_main_with_lock_none()
        # sys.exit(msg) sets code to the message string (non-zero equivalent)
        self.assertIsNotNone(exc.code)
        # Truthy code — either a non-empty string or integer != 0
        self.assertTrue(exc.code)

    def test_singleton_lock_none_exit_message_contains_already_running(self):
        exc, _ = self._run_main_with_lock_none()
        msg = str(exc.code)
        self.assertIn("already running", msg)

    def test_singleton_lock_none_exit_code_is_1_via_stderr(self):
        """When called via subprocess the process exits with code 1.

        We verify the exit *value* type: sys.exit(string) maps to exit code 1
        in CPython — confirmed by checking that exc.code is a non-empty string
        (not an integer 0).
        """
        exc, _ = self._run_main_with_lock_none()
        # A string exit message always causes Python to print to stderr and exit 1
        self.assertIsInstance(exc.code, str)
        self.assertGreater(len(exc.code), 0)

    def test_main_list_mode_skips_singleton_lock(self):
        """--list exits before acquire_singleton_lock is called (exempt path)."""
        with patch("sys.argv", ["monitor.py", "--list"]), \
             patch("monitor.ensure_data_dir", return_value=True), \
             patch("monitor.ensure_utf8_stdout"), \
             patch("monitor.acquire_singleton_lock") as mock_lock, \
             patch("monitor.list_sessions", return_value=[]):
            import monitor as _m
            _m.main()
        mock_lock.assert_not_called()

    def test_main_list_mode_restores_terminal(self):
        """--list sets UTF-8 output mode, then restores it before returning."""
        with patch("sys.argv", ["monitor.py", "--list"]), \
             patch("monitor.ensure_utf8_stdout"), \
             patch("monitor._set_console_utf8") as mock_set, \
             patch("monitor._restore_term") as mock_restore, \
             patch("monitor.list_sessions", return_value=[]):
            import monitor as _m
            _m.main()
        mock_set.assert_called_once()
        mock_restore.assert_called_once()


# ---------------------------------------------------------------------------
# scan_subagents / render_agents — Agents fan-out modal
# ---------------------------------------------------------------------------
class TestScanSubagents(unittest.TestCase):
    """Subagent/Workflow fan-out scanner reads <proj>/<session>/subagents/."""

    def setUp(self):
        import tempfile, pathlib, monitor, json
        self._json = json
        self.tmpdir = tempfile.mkdtemp()
        self._orig_root = transcripts.CLAUDE_PROJECTS_DIR
        transcripts.CLAUDE_PROJECTS_DIR = pathlib.Path(self.tmpdir)
        transcripts._subagents_cache.clear()
        # transcript = <root>/proj/sess.jsonl ; subagents = <root>/proj/sess/subagents/
        self.proj = pathlib.Path(self.tmpdir) / "proj"
        self.proj.mkdir(parents=True, exist_ok=True)
        self.tp = self.proj / "sess.jsonl"
        self.tp.write_text('{"type":"user"}\n', encoding="utf-8")
        self.subdir = self.proj / "sess" / "subagents"
        self.subdir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        import shutil, monitor
        transcripts.CLAUDE_PROJECTS_DIR = self._orig_root
        transcripts._subagents_cache.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _agent(self, name, in_tok=0, out_tok=0, cache_r=0, tool=None):
        msg = {"usage": {"input_tokens": in_tok, "output_tokens": out_tok,
                         "cache_read_input_tokens": cache_r}}
        if tool:
            msg["content"] = [{"type": "tool_use", "name": tool}]
        line = self._json.dumps({"type": "assistant", "message": msg})
        (self.subdir / name).write_text(line + "\n", encoding="utf-8")

    def test_aggregates_tokens_and_counts(self):
        import monitor
        self._agent("agent-aaa.jsonl", in_tok=100, out_tok=50, cache_r=200, tool="Read")
        self._agent("agent-bbb.jsonl", in_tok=10, out_tok=5, tool="Grep")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertIsNotNone(info)
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["total_tokens"], 100 + 50 + 200 + 10 + 5)
        ids = {a["id"] for a in info["agents"]}
        self.assertEqual(ids, {"aaa", "bbb"})

    def test_workflow_journal_excluded(self):
        import monitor
        self._agent("agent-aaa.jsonl", in_tok=10)
        wf = self.subdir / "workflows" / "wf_x"
        wf.mkdir(parents=True, exist_ok=True)
        (wf / "journal.jsonl").write_text('{"type":"system"}\n', encoding="utf-8")
        (wf / "agent-w1.jsonl").write_text(
            self._json.dumps({"type": "assistant",
                              "message": {"usage": {"input_tokens": 7}}}) + "\n",
            encoding="utf-8")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        # agent-aaa + workflow agent-w1, journal.jsonl excluded
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["total_tokens"], 17)

    def test_active_flag_by_mtime(self):
        import os, time, monitor
        self._agent("agent-fresh.jsonl", in_tok=1)
        self._agent("agent-stale.jsonl", in_tok=1)
        old = time.time() - 3600
        os.utime(self.subdir / "agent-stale.jsonl", (old, old))
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["active"], 1)  # only the fresh one

    def test_no_subagents_dir_returns_none(self):
        import pathlib, monitor
        bare = self.proj / "lonely.jsonl"
        bare.write_text('{"type":"user"}\n', encoding="utf-8")
        self.assertIsNone(transcripts.scan_subagents(str(bare), ttl=0))

    def test_invalid_path_returns_none(self):
        import monitor
        self.assertIsNone(transcripts.scan_subagents(None, ttl=0))
        self.assertIsNone(transcripts.scan_subagents("/etc/passwd", ttl=0))

    def test_render_agents_no_data_does_not_crash(self):
        import monitor
        buf = monitor.render_agents({}, 80, 24)
        self.assertTrue(any("No subagents" in ln for ln in _strip_ansi(buf)))

    def test_render_agents_lists_agents(self):
        import monitor
        self._agent("agent-aaa.jsonl", in_tok=1000, tool="Read")
        transcripts.scan_subagents(str(self.tp), ttl=0)  # warm cache (render is async)
        buf = monitor.render_agents({"transcript_path": str(self.tp)}, 80, 24)
        flat = "\n".join(_strip_ansi(buf))
        self.assertIn("total", flat)
        self.assertIn("aaa", flat)

    def test_non_dict_json_line_skipped_not_crash(self):
        # Review finding: a valid-JSON-but-non-object line ([1,2,3], 42, "x")
        # used to raise AttributeError on o.get("message"), blanking the modal
        # and defeating the TTL cache. Must be skipped and the cache populated.
        import monitor
        (self.subdir / "agent-bad.jsonl").write_text(
            '[1,2,3]\n42\n"hi"\n'
            + self._json.dumps({"type": "assistant",
                                "message": {"usage": {"input_tokens": 5}}}) + "\n",
            encoding="utf-8")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertIsNotNone(info)
        self.assertEqual(info["total_tokens"], 5)  # only the valid object counts
        # cache must be populated (perf guard not defeated)
        self.assertTrue(transcripts._subagents_cache)

    def test_malformed_jsonl_line_skipped(self):
        import monitor
        (self.subdir / "agent-x.jsonl").write_text(
            "not json at all\n"
            + self._json.dumps({"message": {"usage": {"input_tokens": 99}}}) + "\n",
            encoding="utf-8")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertEqual(info["total_tokens"], 99)

    def test_symlink_leaf_rejected(self):
        # Security: a symlinked agent file must not be read (no escape outside
        # the projects root). The dir-leaf guard alone didn't cover leaf files.
        import os, monitor
        self._agent("agent-real.jsonl", in_tok=10)
        outside = pathlib.Path(self.tmpdir) / "evil.jsonl"
        outside.write_text(
            self._json.dumps({"message": {"usage": {"input_tokens": 99999}}}) + "\n",
            encoding="utf-8")
        try:
            os.symlink(str(outside), str(self.subdir / "agent-evil.jsonl"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported here")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        ids = {a["id"] for a in info["agents"]}
        self.assertNotIn("evil", ids)
        self.assertEqual(info["total_tokens"], 10)  # symlink target not read

    def test_too_large_file_marked_not_counted(self):
        import monitor
        self._agent("agent-small.jsonl", in_tok=3)
        big = self._json.dumps({"message": {"usage": {"input_tokens": 9999}}})
        (self.subdir / "agent-big.jsonl").write_text((big + "\n") * 100, encoding="utf-8")
        orig = transcripts._SUBAGENT_FILE_MAX
        # Cap between the small agent (~90 B) and the big one (~5 KB).
        transcripts._SUBAGENT_FILE_MAX = 500
        try:
            info = transcripts.scan_subagents(str(self.tp), ttl=0)
        finally:
            transcripts._SUBAGENT_FILE_MAX = orig
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["total_tokens"], 3)  # big one contributes 0
        big_a = [a for a in info["agents"] if a["id"] == "big"][0]
        self.assertTrue(big_a["too_large"])

    def test_ttl_cache_hit(self):
        # Second call within TTL returns the cached result (perf guarantee).
        import monitor
        self._agent("agent-a.jsonl", in_tok=1)
        first = transcripts.scan_subagents(str(self.tp), ttl=100)
        self.assertEqual(first["total"], 1)
        self._agent("agent-b.jsonl", in_tok=1)  # add a file after caching
        cached = transcripts.scan_subagents(str(self.tp), ttl=100)
        self.assertEqual(cached["total"], 1)  # cache hit: new file not seen
        fresh = transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertEqual(fresh["total"], 2)  # ttl=0 forces refresh

    def test_lru_cache_bounded(self):
        import monitor
        self._agent("agent-a.jsonl", in_tok=1)
        # Scan more distinct dirs than the cache cap to force eviction.
        for i in range(transcripts._SUBAGENTS_CACHE_MAX + 3):
            p = pathlib.Path(self.tmpdir) / f"p{i}"
            (p).mkdir(parents=True, exist_ok=True)
            tpi = p / "s.jsonl"
            tpi.write_text('{"type":"user"}\n', encoding="utf-8")
            sd = p / "s" / "subagents"
            sd.mkdir(parents=True, exist_ok=True)
            (sd / "agent-x.jsonl").write_text(
                self._json.dumps({"message": {"usage": {"input_tokens": 1}}}) + "\n",
                encoding="utf-8")
            transcripts.scan_subagents(str(tpi), ttl=100)
        self.assertLessEqual(len(transcripts._subagents_cache), transcripts._SUBAGENTS_CACHE_MAX)

    def test_render_frame_dispatch_show_agents(self):
        # render_frame must route show_agents=True to the AGENTS modal,
        # like its sibling show_cost / show_legend flags.
        import monitor
        self._agent("agent-aaa.jsonl", in_tok=10)
        transcripts.scan_subagents(str(self.tp), ttl=0)  # warm cache (render is async)
        buf = monitor.render_frame(
            {"transcript_path": str(self.tp)}, [], 80, 24, show_agents=True)
        self.assertTrue(any("AGENTS" in ln for ln in _strip_ansi(buf)))

    def test_active_only_filter_hides_idle(self):
        # "clear board" filter: active_only must hide idle (○) agents but keep
        # the active (●) ones — purely visual, nothing on disk is touched.
        import os, time, monitor
        self._agent("agent-live.jsonl", in_tok=1)
        self._agent("agent-idle.jsonl", in_tok=1)
        old = time.time() - 3600
        os.utime(self.subdir / "agent-idle.jsonl", (old, old))
        data = {"transcript_path": str(self.tp)}
        transcripts.scan_subagents(str(self.tp), ttl=0)  # warm cache (render is async)
        all_flat = "\n".join(_strip_ansi(monitor.render_agents(data, 80, 24, active_only=False)))
        self.assertIn("live", all_flat)
        self.assertIn("idle", all_flat)
        act_flat = "\n".join(_strip_ansi(monitor.render_agents(data, 80, 24, active_only=True)))
        self.assertIn("live", act_flat)
        self.assertNotIn("idle", act_flat)        # idle hidden
        self.assertIn("[active]", act_flat)        # filter indicated in title
        # idle file still on disk (non-destructive)
        self.assertTrue((self.subdir / "agent-idle.jsonl").exists())

    def test_attribution_agent_label_used_in_scan(self):
        # F-08: attributionAgent field in a record should be read as the agent label.
        import monitor, json
        line = json.dumps({
            "type": "assistant",
            "attributionAgent": "haiku-scout",
            "message": {"usage": {"input_tokens": 7}},
        })
        (self.subdir / "agent-xyz.jsonl").write_text(line + "\n", encoding="utf-8")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        agent = next(a for a in info["agents"] if a["id"] == "xyz")
        self.assertEqual(agent["label"], "haiku-scout")

    def test_attribution_agent_label_shown_in_render(self):
        # F-08: render_agents must display the label instead of the short id.
        import monitor, json
        line = json.dumps({
            "type": "assistant",
            "attributionAgent": "sonnet-worker",
            "message": {"usage": {"input_tokens": 3}},
        })
        (self.subdir / "agent-abc.jsonl").write_text(line + "\n", encoding="utf-8")
        transcripts.scan_subagents(str(self.tp), ttl=0)
        buf = monitor.render_agents({"transcript_path": str(self.tp)}, 80, 24)
        flat = "\n".join(_strip_ansi(buf))
        self.assertIn("sonnet-worker", flat)

    def test_agent_id_sanitized(self):
        # F-28: agent id with ANSI-escape chars must be sanitized before display.
        import monitor, json
        bad_id_name = "agent-\x1b[31mevil\x1b[0m.jsonl"
        try:
            (self.subdir / bad_id_name).write_text(
                json.dumps({"message": {"usage": {"input_tokens": 1}}}) + "\n",
                encoding="utf-8")
        except (OSError, ValueError):
            self.skipTest("filesystem rejects ANSI chars in filename")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        for a in info["agents"]:
            self.assertNotIn("\x1b", a["id"])

    def test_attribution_label_sanitized(self):
        # F-28: attributionAgent value with ANSI escapes must be sanitized.
        import monitor, json
        line = json.dumps({
            "type": "assistant",
            "attributionAgent": "\x1b[31mbad-label\x1b[0m",
            "message": {"usage": {"input_tokens": 2}},
        })
        (self.subdir / "agent-q.jsonl").write_text(line + "\n", encoding="utf-8")
        info = transcripts.scan_subagents(str(self.tp), ttl=0)
        agent = next(a for a in info["agents"] if a["id"] == "q")
        self.assertNotIn("\x1b", agent.get("label") or "")

    def test_render_is_async_non_blocking(self):
        # Perf: with an empty cache the render shows "Scanning…" and kicks a
        # background scan instead of blocking on the read. Stub the refresh to a
        # no-op so the worker can't win the race and populate the cache before
        # the render reads it (that race made this flaky on fast CI).
        import monitor
        from unittest.mock import patch
        self._agent("agent-aaa.jsonl", in_tok=5)
        transcripts._subagents_cache.clear()
        called = {"n": 0}

        def fake_refresh(tp, d=None):
            called["n"] += 1

        with patch.object(monitor, "_subagents_refresh_async", fake_refresh):
            flat = "\n".join(_strip_ansi(
                monitor.render_agents({"transcript_path": str(self.tp)}, 80, 24)))
        self.assertIn("Scanning", flat)   # empty cache -> "Scanning" shown
        self.assertEqual(called["n"], 1)  # render kicked the off-thread refresh
        # The scan itself populates the cache when actually run.
        transcripts.scan_subagents(str(self.tp), ttl=0)
        self.assertTrue(transcripts._subagents_cache)


class TestModalScroll(unittest.TestCase):
    """_window_buf / _apply_scroll: modals taller than the terminal must be
    scrollable instead of clipped (content was previously unreachable)."""

    def tearDown(self):
        import monitor
        monitor._modal_scroll = 0

    def test_short_buffer_unchanged(self):
        import monitor
        monitor._modal_scroll = 0
        buf = ["a", "b", "c"]
        out = monitor._window_buf(buf, 24)
        self.assertEqual(out, ["a", "b", "c"])  # fits — no indicator added

    def test_long_buffer_windows_and_indicates(self):
        import monitor
        buf = [f"line{i}" for i in range(50)]
        monitor._modal_scroll = 0
        out = monitor._window_buf(list(buf), 10)
        self.assertLessEqual(len(out), 10)
        self.assertIn("line0", out[0])  # pinned header stays at top
        flat = _strip_ansi(out)
        self.assertTrue(any(re.search(r"\d+-\d+/\d+", ln) for ln in flat))  # position indicator

    def test_header_pinned_when_scrolled(self):
        # The title/header lines (first _MODAL_HEADER_LINES) must stay at the top
        # even when scrolled — they used to scroll away ("floating content").
        import monitor
        buf = ["=HDR=", "TITLE", "=HDR=" ] + [f"line{i}" for i in range(50)]
        monitor._modal_scroll = 9999  # scrolled to the bottom
        out = monitor._window_buf(list(buf), 10)
        self.assertEqual(_strip_ansi([out[0]])[0], "=HDR=")   # header still on top
        self.assertIn("TITLE", _strip_ansi([out[1]])[0])
        monitor._modal_scroll = 0

    def test_offset_clamped_to_bottom(self):
        import monitor
        buf = [f"line{i}" for i in range(50)]
        monitor._modal_scroll = 9999  # overshoot
        monitor._window_buf(list(buf), 10)
        self.assertLess(monitor._modal_scroll, 50)        # clamped
        self.assertGreater(monitor._modal_scroll, 0)

    def test_apply_scroll_keys(self):
        import monitor
        self.assertEqual(monitor._apply_scroll(10, "<DOWN>", 20), 11)
        self.assertEqual(monitor._apply_scroll(10, "j", 20), 11)
        self.assertEqual(monitor._apply_scroll(10, "<UP>", 20), 9)
        self.assertEqual(monitor._apply_scroll(10, "k", 20), 9)
        self.assertEqual(monitor._apply_scroll(0, "<UP>", 20), 0)        # clamp at top
        self.assertEqual(monitor._apply_scroll(10, "<HOME>", 20), 0)
        self.assertGreater(monitor._apply_scroll(10, "<PGDN>", 20), 11)  # page > 1
        self.assertEqual(monitor._apply_scroll(100, "<PGUP>", 20), max(0, 100 - 17))


class TestPollKeyEscape(unittest.TestCase):
    """poll_key must parse escape sequences (arrow keys / Page keys / mouse-
    wheel scroll) into nav tokens for scrolling, and swallow anything else,
    so their bytes don't get misread as key presses that close open modals."""

    def setUp(self):
        import monitor
        if not monitor.IS_WIN:
            monitor._esc_buf[0] = ""  # isolate from any leftover partial seq
            monitor._key_buf[0] = ""
            monitor._key_decoder.reset()

    def _poll_with(self, seq):
        return self._poll_calls([seq])[0]

    def _poll_calls(self, chunks):
        """Write each chunk to a real pipe standing in for the terminal and call
        poll_key() once per chunk. Returns the list of results."""
        import monitor
        from unittest.mock import patch
        r, w = os.pipe()
        out = []
        try:
            with os.fdopen(r, "r", encoding="utf-8") as stdin, patch.object(sys, "stdin", stdin):
                for chunk in chunks:
                    if chunk:
                        os.write(w, "".join(chunk).encode("utf-8"))
                    out.append(monitor.poll_key())
        finally:
            os.close(w)
        return out

    def test_keys_waiting_together_come_one_per_call(self):
        # Everything the terminal delivered at once must come out without
        # another key press: arrows, plain keys and a multi-byte character.
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_calls([list("\x1b[B\x1b[Ajľ\r"), "", "", "", "", ""]),
                         ["<DOWN>", "<UP>", "j", "ľ", "\r", None])

    def test_multibyte_character_split_across_reads(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        from unittest.mock import patch
        r, w = os.pipe()
        try:
            with os.fdopen(r, "r", encoding="utf-8") as stdin, patch.object(sys, "stdin", stdin):
                raw = "ľ".encode("utf-8")
                os.write(w, raw[:1])
                self.assertIsNone(monitor.poll_key())
                os.write(w, raw[1:])
                self.assertEqual(monitor.poll_key(), "ľ")
        finally:
            os.close(w)

    def test_split_sequence_never_leaks_raw_bytes(self):
        # ESC, then '[', then 'A' arriving in three separate poll_key() calls
        # must NOT surface '[' or 'A' as keys (which would close a modal); the
        # nav token appears only once the sequence completes.
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_calls([["\x1b"], ["["], ["A"]]), [None, None, "<UP>"])

    def test_bare_esc_does_not_eat_next_key(self):
        # A bare ESC followed (later) by a real key must surface that key, not
        # swallow it.
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_calls([["\x1b"], ["q"]]), [None, "q"])

    def test_pushback_returned_first(self):
        # A key stashed in _key_pushback (by the scroll-burst drain) is returned
        # by the next poll_key before any stdin/select (Unix) or msvcrt (Windows)
        # read — so call poll_key() directly rather than via _poll_with, whose
        # select patch is Unix-only (monitor.select does not exist on Windows).
        import monitor
        monitor._key_pushback[0] = "q"
        try:
            self.assertEqual(monitor.poll_key(), "q")
            self.assertIsNone(monitor._key_pushback[0])
        finally:
            monitor._key_pushback[0] = None

    def test_ss3_arrow_maps_to_nav_token(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_with(["\x1b", "O", "A"]), "<UP>")
        self.assertEqual(self._poll_with(["\x1b", "O", "B"]), "<DOWN>")

    def test_mouse_report_dropped(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        # SGR mouse wheel report must be consumed, not leaked as keystrokes.
        self.assertIsNone(self._poll_with(list("\x1b[<64;1;1M")))

    def test_x10_mouse_report_consumed_no_leak(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        # X10 mouse: ESC [ M + 3 coordinate bytes. The coords are chosen as 'A'
        # (0x41), which is itself a CSI final byte — so without the X10-specific
        # buffering the parser would resolve at ESC[M and leak the three 'A's as
        # key presses. All six bytes must be consumed and yield no key.
        monitor._esc_buf[0] = ""
        self.assertIsNone(self._poll_with(list("\x1b[MAAA")))
        self.assertEqual(monitor._esc_buf[0], "")

    def test_arrow_sequence_maps_to_nav_token(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_with(["\x1b", "[", "A"]), "<UP>")    # Up arrow
        self.assertEqual(self._poll_with(["\x1b", "[", "B"]), "<DOWN>")  # Down arrow
        self.assertEqual(self._poll_with(["\x1b", "[", "5", "~"]), "<PGUP>")
        self.assertEqual(self._poll_with(["\x1b", "[", "6", "~"]), "<PGDN>")

    def test_unknown_escape_swallowed(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        # An unrecognised CSI (e.g. a mouse report) must not surface as a key.
        self.assertIsNone(self._poll_with(["\x1b", "[", "Z"]))

    def test_plain_char_returned(self):
        import monitor
        if monitor.IS_WIN:
            self.skipTest("Unix poll_key only")
        self.assertEqual(self._poll_with(["q"]), "q")


class TestAuditFixesV1130(unittest.TestCase):
    """Behavioural coverage for the v1.13.0 audit-remediation batch: agents/
    scroll inline findings (L2-L7) + audit #4 backlog (timestamp robustness,
    error edge-cases, concurrency, perf, quality)."""

    # ---- #4: truncate fast-path is equivalent to the per-char scan ----
    def test_truncate_fast_path_plain_ascii_unchanged(self):
        s = "a plain ascii status line"
        self.assertEqual(monitor.truncate(s, 80), s)

    def test_truncate_still_clips_when_over_width(self):
        # Over-width still clips to 3 visible cols (a trailing reset may be
        # appended to guard against colour bleed — strip ANSI to compare).
        self.assertEqual(_ANSI_RE.sub("", monitor.truncate("abcdef", 3)), "abc")

    def test_truncate_fast_path_bypassed_for_ansi(self):
        # ANSI escapes make isprintable() False, so coloured lines take the
        # accurate path and keep their escape bytes intact.
        colored = f"{C_RED}hi{monitor.R}"
        self.assertEqual(monitor.truncate(colored, 80), colored)

    def test_truncate_control_char_does_not_crash(self):
        # A tab is ASCII but not printable -> fast path is skipped; the accurate
        # scan handles it without raising.
        self.assertIsInstance(monitor.truncate("a\tb", 80), str)

    # ---- agents modal: compact tool labels ----
    def test_tool_abbr_builtin_and_mcp(self):
        self.assertEqual(monitor._tool_abbr("Read"), "READ")
        self.assertEqual(monitor._tool_abbr("Bash"), "BASH")
        # Long MCP name compacts to the first 4 letters of its method.
        self.assertEqual(
            monitor._tool_abbr("mcp__google-ads__execute_gaql_query"), "EXEC")
        # Unknown tool -> first 4 letters uppercased; None -> placeholder.
        self.assertEqual(monitor._tool_abbr("CustomThing"), "CUST")
        self.assertEqual(monitor._tool_abbr(None), "--")
        # Every label stays short enough to keep the agent line compact.
        for v in monitor._TOOL_ABBR.values():
            self.assertLessEqual(len(v), 4)

    def test_tool_abbr_strips_control_chars(self):
        self.assertEqual(monitor._tool_abbr("Bad\x1bTool"), "BAD")
        self.assertNotIn("\x1b", monitor._tool_abbr("mcp__x__\x1b[31mtool"))

    # ---- #6: _picker_order is the single source of truth ----
    def test_picker_order_active_first_uncapped(self):
        sessions = [{"id": str(i), "stale": (i % 2 == 0)} for i in range(20)]
        order = monitor._picker_order(sessions)
        self.assertEqual(len(order), 20)           # no cap — the picker scrolls
        self.assertFalse(order[0]["stale"])        # active (stale=False) first
        # Matches a plain stable sort — what render_picker and main share.
        self.assertEqual([s["id"] for s in order],
                         [s["id"] for s in sorted(sessions, key=lambda s: s["stale"])])

    # ---- L7: _window_buf never overflows a short terminal ----
    def test_window_buf_never_exceeds_rows(self):
        monitor._modal_scroll = 0
        big = [f"line{i}" for i in range(40)]
        for rows in (1, 2, 3, 4, 5, 10, 24):
            out = monitor._window_buf(list(big), rows)
            self.assertLessEqual(
                len(out), rows,
                f"_window_buf emitted {len(out)} lines for rows={rows}")
        monitor._modal_scroll = 0

    def test_window_buf_returns_short_buffer_unchanged(self):
        monitor._modal_scroll = 0
        buf = ["alpha", "beta", "gamma"]
        self.assertEqual(monitor._window_buf(list(buf), 24), buf)

    # ---- #1b: _baseline_delta skips unplaceable (t<=0) entries ----
    def test_baseline_delta_ignores_zero_t_entries(self):
        # An entry with t<=0 (missing/invalid) must not be treated as a
        # pre-cutoff baseline. Window cutoff at t=100: baseline is the t=50
        # entry ($1.00), final is the t=150 entry ($3.00) -> delta 2.00. A
        # leading t=0/$9.99 garbage entry must not become the baseline.
        entries = [
            {"t": 0, "cost": {"total_cost_usd": 9.99}},     # unplaceable
            {"t": 50, "cost": {"total_cost_usd": 1.00}},    # pre-cutoff baseline
            {"t": 150, "cost": {"total_cost_usd": 3.00}},   # in-window final
        ]
        self.assertAlmostEqual(monitor._baseline_delta(entries, 100), 2.00)

    # ---- #1a: period scope excludes records with no parseable timestamp ----
    def test_period_scope_excludes_unplaceable_ts(self):
        import json, tempfile, pathlib, shutil
        tmp = tempfile.mkdtemp()
        orig_dir, orig_cache = transcripts._CLAUDE_DIR, transcripts._usage_cache.copy()
        transcripts._CLAUDE_DIR = pathlib.Path(tmp)
        transcripts._usage_cache.clear()
        try:
            rec = json.dumps({  # no "timestamp" -> _parse_ts == 0
                "type": "assistant",
                "message": {"model": "claude-opus-4-6",
                            "usage": {"input_tokens": 100, "output_tokens": 0}},
            })
            _write_session(tmp, "proj1", "sess1", [rec])
            models_all, _ = scan_transcript_stats("all", ttl=0)
            self.assertEqual(models_all["claude-opus-4-6"]["input"], 100)
            transcripts._usage_cache.clear()
            models_7d, _ = scan_transcript_stats("7d", ttl=0)
            self.assertNotIn("claude-opus-4-6", models_7d)  # excluded from window
        finally:
            transcripts._CLAUDE_DIR = orig_dir
            transcripts._usage_cache.clear()
            transcripts._usage_cache.update(orig_cache)
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- #2a: a corrupt huge timestamp doesn't abort the whole transcript ----
    def test_overflowing_timestamp_does_not_abort_aggregation(self):
        import json, tempfile, pathlib, shutil, datetime as _dt

        class _BoomDT(_dt.datetime):
            @classmethod
            def fromtimestamp(cls, *a, **k):
                raise OverflowError("simulated out-of-range timestamp")

        tmp = tempfile.mkdtemp()
        orig_dir, orig_cache = transcripts._CLAUDE_DIR, transcripts._usage_cache.copy()
        transcripts._CLAUDE_DIR = pathlib.Path(tmp)
        transcripts._usage_cache.clear()
        recs = [json.dumps({
            "type": "assistant", "timestamp": f"2026-04-12T10:0{i}:00Z",
            "message": {"model": "claude-opus-4-6",
                        "usage": {"input_tokens": 10, "output_tokens": 0}},
        }) for i in range(2)]
        _write_session(tmp, "proj1", "sess1", recs)
        try:
            with patch.object(transcripts, "datetime", _BoomDT):
                models, ov = scan_transcript_stats("all", ttl=0)
            # Both records' tokens are aggregated (fromtimestamp raising must not
            # abort the file); only the per-day attribution is skipped.
            self.assertEqual(models["claude-opus-4-6"]["input"], 20)
            self.assertEqual(models["claude-opus-4-6"]["calls"], 2)
            self.assertEqual(len(ov["active_days"]), 0)
        finally:
            transcripts._CLAUDE_DIR = orig_dir
            transcripts._usage_cache.clear()
            transcripts._usage_cache.update(orig_cache)
            shutil.rmtree(tmp, ignore_errors=True)

    # ---- #3: cleanup join is bounded and finishes a quick worker ----
    def test_join_update_worker_waits_for_quick_worker(self):
        import threading
        done = threading.Event()

        def quick():
            time.sleep(0.02)
            done.set()

        t = threading.Thread(target=quick, daemon=True)
        orig = monitor._update_thread
        monitor._update_thread = t
        try:
            t.start()
            monitor._join_update_worker(timeout=1.0)
            self.assertTrue(done.is_set())   # joined to completion
            self.assertFalse(t.is_alive())
        finally:
            t.join(timeout=1.0)
            monitor._update_thread = orig

    def test_join_update_worker_is_bounded_on_hung_worker(self):
        import threading
        stop = threading.Event()

        def hang():
            stop.wait(5.0)

        t = threading.Thread(target=hang, daemon=True)
        orig = monitor._update_thread
        monitor._update_thread = t
        try:
            t.start()
            t0 = time.monotonic()
            monitor._join_update_worker(timeout=0.05)
            elapsed = time.monotonic() - t0
            # Returns promptly even though the worker is still running.
            self.assertLess(elapsed, 1.0)
            self.assertTrue(t.is_alive())
        finally:
            stop.set()
            t.join(timeout=1.0)
            monitor._update_thread = orig

    def test_join_update_worker_noop_when_idle(self):
        orig = monitor._update_thread
        monitor._update_thread = None
        try:
            monitor._join_update_worker(timeout=0.01)  # must not raise
        finally:
            monitor._update_thread = orig


# ---------------------------------------------------------------------------
# Fable weekly pool row (v1.16.0)
# ---------------------------------------------------------------------------
class TestFableRow(unittest.TestCase):

    _RL = {"five_hour": {"used_percentage": 25, "resets_at": 9999999999},
           "seven_day": {"used_percentage": 10, "resets_at": 9999999999}}

    def _plain(self, fable, rl=_RL):
        buf = render_frame(_full_data(), [], 80, 60, rate_limits=rl, fable=fable)
        return [_ANSI_RE.sub("", l) for l in buf]

    def test_row_between_5hl_and_7dl(self):
        lines = self._plain({"used_percentage": 7, "resets_at": 9999999999, "age_s": 20})
        idx = {lbl: next(i for i, l in enumerate(lines) if l.startswith(lbl)) for lbl in ("5HL", "FBL", "7DL")}
        self.assertLess(idx["5HL"], idx["FBL"])
        self.assertLess(idx["FBL"], idx["7DL"])
        self.assertIn("RST:", lines[idx["FBL"] + 1])

    def test_absent_bucket_no_row(self):
        self.assertFalse(any(l.startswith("FBL") for l in self._plain(None)))

    def test_stale_row_tagged(self):
        lines = self._plain({"used_percentage": 7, "resets_at": 9999999999, "age_s": 5000})
        i = next(i for i, l in enumerate(lines) if l.startswith("FBL"))
        self.assertNotIn("(stale", lines[i])
        self.assertTrue(lines[i + 1].startswith("    RST:"))
        self.assertIn("(stale", lines[i + 1])

    def test_hidden_when_too_old(self):
        lines = self._plain({"used_percentage": 7, "resets_at": 9999999999, "age_s": 90000})
        self.assertFalse(any(l.startswith("FBL") for l in lines))

    def test_fable_alone_without_rate_limits(self):
        lines = self._plain({"used_percentage": 7, "resets_at": 9999999999, "age_s": 20}, rl=None)
        self.assertTrue(any(l.startswith("FBL") for l in lines))
        self.assertFalse(any("subscription data unavailable" in l for l in lines))

    def test_rows_and_legend_share_one_table(self):
        labels = [row[1] for row in monitor._RL_ROWS]
        self.assertEqual(labels, ["5HL", "FBL", "7DL", "SPL"])
        plain = _ANSI_RE.sub("", "\n".join(render_legend(80, 80)))
        for row in monitor._RL_ROWS:
            self.assertIn(f"{row[1]} {row[2]}", plain)


class TestJsonReadersRejectInvalidShapes(unittest.TestCase):
    def test_snapshots_are_rejected_without_modifying_file(self):
        import monitor
        for raw in ('[]', '1', '"text"', 'null', '{', '[' * 20000 + ']' * 20000):
            with self.subTest(raw=raw[:20]), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td)
                path = root / "session.json"
                path.write_text(raw, encoding="utf-8")
                with patch.object(monitor, "DATA_DIR", root):
                    self.assertIsNone(monitor.load_state("session"))
                    self.assertEqual(monitor.list_sessions(), [])
                self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_transcript_continues_after_bad_rows(self):
        import json
        import monitor
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "session.jsonl"
            valid = {"type": "assistant", "message": {"model": "test",
                     "usage": {"input_tokens": 7, "output_tokens": 2}}}
            path.write_text("\n".join(['[]', '1', 'null', '{',
                            '[' * 20000 + ']' * 20000, json.dumps(valid)]), encoding="utf-8")
            models = {}
            transcripts._aggregate_transcript(path, path.stat(), "session", False, 0,
                                          models, set(), {}, {})
            self.assertEqual(models["test"]["input"], 7)
            self.assertEqual(models["test"]["output"], 2)

    def test_cross_session_history_keeps_valid_rows(self):
        import json
        import monitor
        now = time.time()
        rows = ['[]', '1', 'null', '{', '[' * 20000 + ']' * 20000]
        rows += [json.dumps({"t": now - 10, "cost": {"total_cost_usd": 1}}),
                 json.dumps({"t": now, "cost": {"total_cost_usd": 3}})]
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "session.jsonl").write_text("\n".join(rows), encoding="utf-8")
            with patch.object(monitor, "DATA_DIR", root):
                self.assertEqual(monitor.calc_cross_session_costs(), (2.0, 2.0))


# ---------------------------------------------------------------------------
# Desktop app sessions — transcript-only sessions + two-section picker
# ---------------------------------------------------------------------------
_projects_patch = None


def setUpModule():
    # The cost-scan thread reads transcripts: never the developer's own ones.
    global _projects_patch
    _projects_patch = patch.object(transcripts, "CLAUDE_PROJECTS_DIR",
                                   pathlib.Path(tempfile.gettempdir()) / "cc-aio-mon-no-projects")
    _projects_patch.start()


def tearDownModule():
    _projects_patch.stop()


def _desk_rec(rtype, ts="2026-11-13T20:00:00.000Z", **extra):
    rec = {"type": rtype, "timestamp": ts, "sessionId": "x"}
    rec.update(extra)
    return json.dumps(rec)


def _desk_assistant(mid, ts, model="claude-opus-5-5", block="text", **usage):
    return _desk_rec("assistant", ts=ts, entrypoint="claude-desktop", cwd="C:\\work",
                     message={"id": mid, "model": model, "usage": usage,
                              "content": [{"type": block}]})


class TestDesktopSessions(unittest.TestCase):

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.proj = self.root / "C--work"
        self.proj.mkdir()
        transcripts._desktop_state.clear()
        transcripts._desktop_meta_cache.clear()
        transcripts._desktop_sessions_cache.update({"t": 0.0, "key": None, "sessions": None})
        self._patch = patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self.root)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        transcripts._desktop_state.clear()
        self._td.cleanup()

    def _write(self, sid, lines, mode="w"):
        p = self.proj / f"{sid}.jsonl"
        with open(p, mode, encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return p

    def _basic(self, sid="desk-1"):
        return self._write(sid, [
            _desk_rec("custom-title", customTitle="Desk work"),
            # One request, written as two content-block records with the same usage.
            _desk_assistant("m1", "2026-11-13T20:00:00.000Z", block="thinking",
                            input_tokens=10, output_tokens=1000, cache_read_input_tokens=50_000,
                            cache_creation_input_tokens=1_000),
            _desk_assistant("m1", "2026-11-13T20:00:01.000Z", block="tool_use",
                            input_tokens=10, output_tokens=1000, cache_read_input_tokens=50_000,
                            cache_creation_input_tokens=1_000),
            _desk_assistant("m2", "2026-11-13T20:05:00.000Z",
                            input_tokens=5, output_tokens=500, cache_read_input_tokens=80_000,
                            cache_creation_input_tokens=0),
        ])

    def test_list_finds_transcript_only_session(self):
        self._basic()
        s = transcripts.list_desktop_sessions()
        self.assertEqual([x["id"] for x in s], ["desk-1"])
        self.assertEqual(s[0]["source"], "desktop")
        self.assertEqual(s[0]["origin"], "desk")
        self.assertEqual(s[0]["session_name"], "Desk work")
        self.assertEqual(s[0]["model"], "Opus 5.5")

    def test_list_excludes_cli_sessions_and_subagents(self):
        self._basic("desk-1")
        sub = self.proj / "desk-1" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a.jsonl").write_text(
            _desk_assistant("s1", "2026-11-13T20:00:00.000Z", input_tokens=1) + "\n", encoding="utf-8")
        self.assertEqual(transcripts.list_desktop_sessions(exclude={"desk-1"}), [])

    def test_list_skips_session_without_reply(self):
        self._write("desk-2", [_desk_rec("user", entrypoint="claude-desktop")])
        self.assertEqual(transcripts.list_desktop_sessions(), [])

    def test_old_transcripts_do_not_crowd_out_fresh_one(self):
        old = time.time() - transcripts.DESKTOP_SESSION_TTL - 60
        for i in range(30):
            p = self.proj / f"aaa-old-{i:03d}.jsonl"   # sorts before the fresh file
            p.write_text("{}\n", encoding="utf-8")
            os.utime(p, (old, old))
        self._basic("zzz-fresh")
        with patch.object(transcripts, "_DESKTOP_SCAN_CAP", 5):
            ids = [s["id"] for s in transcripts.list_desktop_sessions()]
        self.assertEqual(ids, ["zzz-fresh"])

    def test_infinite_ctx_env_does_not_crash_import(self):
        env = dict(os.environ, CC_MON_DESKTOP_CTX="inf")
        r = subprocess.run([sys.executable, "-c", "import monitor, transcripts; print(transcripts.DESKTOP_CTX_SIZE)"],
                           cwd=str(pathlib.Path(monitor.__file__).parent), env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "0")

    def test_loading_screen(self):
        plain = _ANSI_RE.sub("", "\n".join(render_picker([], 80, 24, loading=True)))
        self.assertIn("Loading session transcript", plain)
        self.assertNotIn("Waiting", plain)

    def test_list_skips_old_transcripts(self):
        p = self._basic()
        old = time.time() - transcripts.DESKTOP_SESSION_TTL - 60
        os.utime(p, (old, old))
        self.assertEqual(transcripts.list_desktop_sessions(), [])

    def test_origin_tag(self):
        self.assertEqual(transcripts._origin_tag("claude-desktop"), "desk")
        self.assertEqual(transcripts._origin_tag("sdk-py"), "sdk-py")
        self.assertEqual(transcripts._origin_tag(""), "?")
        self.assertEqual(transcripts._origin_tag(None), "?")
        self.assertNotIn("\x1b", transcripts._origin_tag("\x1b[31mevil"))

    def test_state_counts_each_message_once(self):
        p = self._basic()
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        price = transcripts._get_pricing("claude-opus-5-5")
        expected = ((10 + 5) * price["input"] + (1000 + 500) * price["output"]
                    + 130_000 * price["cache_read"] + 1_000 * price["cache_write"]) / 1_000_000
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], expected)
        self.assertEqual(len(hist), 2)
        cw = data["context_window"]
        self.assertEqual(cw["context_window_size"], 400_000)  # Opus 5.5: auto-compact window
        self.assertAlmostEqual(cw["used_percentage"], 80_005 / 400_000 * 100)
        self.assertEqual(cw["current_usage"]["output_tokens"], 500)
        # total_* follow the statusline meaning: current context, not session sums
        self.assertEqual(cw["total_input_tokens"], 80_005)
        self.assertEqual(cw["total_output_tokens"], 500)
        self.assertEqual(data["session_name"], "Desk work")
        self.assertEqual(data["_source"], "desktop")
        self.assertEqual(data["cost"]["total_duration_ms"], 300_000)
        sc = data["_session_cost"]
        self.assertAlmostEqual(sc["cost_total"], expected)
        self.assertEqual(sc["output"], 1500)

    def test_window_follows_model(self):
        p = self._write("desk-3", [_desk_assistant(
            "m1", "2026-11-13T20:00:00.000Z", model="claude-haiku-4-5-20251001",
            input_tokens=1, cache_read_input_tokens=150_000)])
        data, _ = transcripts.load_desktop_state("desk-3", str(p))
        self.assertEqual(data["context_window"]["context_window_size"], 200_000)
        self.assertAlmostEqual(data["context_window"]["used_percentage"], 75.0005)

    def test_one_hour_cache_write_priced_double_input(self):
        p = self._write("desk-4", [_desk_assistant(
            "m1", "2026-11-13T20:00:00.000Z", cache_creation_input_tokens=1_000_000,
            cache_creation={"ephemeral_1h_input_tokens": 600_000, "ephemeral_5m_input_tokens": 400_000})])
        data, _ = transcripts.load_desktop_state("desk-4", str(p))
        # Opus 5.5: input $4 → 1h write $8/M; 5m write $5/M
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], 0.6 * 8.0 + 0.4 * 5.0)
        self.assertEqual(data["_session_cost"]["cache_1h"], 600_000)

    def test_large_transcript_read_in_chunks(self):
        lines = [_desk_assistant(f"m{i}", "2026-11-13T20:00:00.000Z", input_tokens=1, output_tokens=1)
                 for i in range(40)]
        p = self._write("desk-5", lines)
        size = p.stat().st_size
        with patch.object(transcripts, "_DESKTOP_READ_BUDGET", size // 3):
            results = [transcripts.load_desktop_state("desk-5", str(p)) for _ in range(5)]
        self.assertIsNone(results[0])          # still catching up
        data, hist = results[-1]
        self.assertEqual(len(hist), 40)        # every request ingested once

    def test_cost_breakdown_uses_desktop_breakdown(self):
        p = self._basic()
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertIs(transcripts._aggregate_session_cost(data), data["_session_cost"])

    def test_window_is_the_auto_compact_window(self):
        f = transcripts._desktop_ctx_size
        plain, long = {"requested": ""}, {"requested": "claude-x[1m]"}
        self.assertEqual(f(plain, "claude-opus-5-6", 399_000), 400_000)
        self.assertEqual(f(long, "claude-opus-5-6", 399_000), 400_000)   # native 1M: same window
        self.assertEqual(f(plain, "claude-opus-5-6", 400_001), 1_000_000)  # runs past 400K
        self.assertEqual(f(plain, "claude-future-9", 1), 400_000)
        self.assertEqual(f(plain, "claude-opus-4-6", 1), 200_000)
        self.assertEqual(f(long, "claude-opus-4-6", 1), 1_000_000)
        self.assertEqual(f(plain, "claude-sonnet-4-6", 1), 200_000)

    def test_context_warning_reachable_before_compaction(self):
        # Compaction runs at about 367K tokens: the red threshold must come first.
        p = self._write("desk-6", [_desk_assistant(
            "m1", "2026-11-13T20:00:00.000Z", input_tokens=1, cache_read_input_tokens=330_000)])
        data, _ = transcripts.load_desktop_state("desk-6", str(p))
        self.assertGreaterEqual(data["context_window"]["used_percentage"], shared.CRIT_PCT)

    def _agent(self, sid, name, *lines):
        d = self.proj / sid / "subagents" / pathlib.PurePath(name).parent
        d.mkdir(parents=True, exist_ok=True)
        f = self.proj / sid / "subagents" / name
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return f

    def test_subagents_count_in_cost_not_in_context(self):
        p = self._basic()
        alone, _ = transcripts.load_desktop_state("desk-1", str(p))
        self._agent("desk-1", "agent-a.jsonl",
                    _desk_assistant("m1", "2026-11-13T20:00:00.000Z", input_tokens=9),  # parent's request repeated
                    _desk_assistant("s1", "2026-11-13T20:02:00.000Z", input_tokens=350_000, output_tokens=1_000))
        self._agent("desk-1", "workflows/w1/agent-b.jsonl",
                    _desk_assistant("s2", "2026-11-13T20:09:00.000Z", model="claude-haiku-5-5", output_tokens=2_000_000))
        self._agent("desk-1", "workflows/w1/journal.jsonl",
                    _desk_assistant("x9", "2026-11-13T20:09:00.000Z", output_tokens=5_000_000))
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        extra = (350_000 * 4 + 1_000 * 20) / 1e6 + 2 * 0.50
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], alone["cost"]["total_cost_usd"] + extra)
        self.assertAlmostEqual(data["_session_cost"]["cost_subagents"], extra)
        self.assertEqual(data["context_window"], alone["context_window"])
        self.assertAlmostEqual(hist[-1]["cost"]["total_cost_usd"], data["cost"]["total_cost_usd"])
        self.assertEqual([h["t"] for h in hist], sorted(h["t"] for h in hist))
        self.assertEqual(len(hist), 4)

    def test_running_subagent_updates_cost(self):
        p = self._basic()
        f = self._agent("desk-1", "agent-a.jsonl", _desk_assistant("s1", "2026-11-13T20:06:00.000Z", output_tokens=1_000))
        one, _ = transcripts.load_desktop_state("desk-1", str(p))
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(_desk_assistant("s2", "2026-11-13T20:07:00.000Z", output_tokens=1_000) + "\n")
        two, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(two["cost"]["total_cost_usd"] - one["cost"]["total_cost_usd"], 0.02)

    def test_unknown_model_marked_on_screen(self):
        p = self._write("desk-7", [_desk_assistant("m1", "2026-11-13T20:00:00.000Z",
                                                   model="claude-future-9", input_tokens=1_000, output_tokens=1_000)])
        data, hist = transcripts.load_desktop_state("desk-7", str(p))
        self.assertEqual(data["_session_cost"]["unpriced"], ["claude-future-9"])
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            frame = _ANSI_RE.sub("", "\n".join(render_frame(data, hist, 100, 60)))
        self.assertIn("model price unknown", frame)
        modal = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(data, hist, 100, 90)))
        self.assertIn("LAST REQUEST (est., model price unknown)", modal)
        self.assertIn("No price for claude-future-9", modal)

    def test_env_override_window(self):
        p = self._basic()
        with patch.object(transcripts, "DESKTOP_CTX_SIZE", 600_000):
            data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(data["context_window"]["context_window_size"], 600_000)

    def test_busy_subagents_keep_context_rate(self):
        def at(sec):
            return f"2026-11-13T20:{sec // 60:02d}:{sec % 60:02d}.000Z"
        p = self._write("desk-8", [
            _desk_assistant("m1", at(0), input_tokens=280_000),
            _desk_assistant("m2", at(300), input_tokens=320_000)])
        agents = p.parent / "desk-8" / "subagents"
        agents.mkdir(parents=True)
        (agents / "agent-a.jsonl").write_text("".join(
            _desk_assistant(f"s{i}", at(i + 1), output_tokens=1_000) + "\n" for i in range(250)),
            encoding="utf-8")
        data, hist = transcripts.load_desktop_state("desk-8", str(p))
        self.assertAlmostEqual(hist[-1]["cost"]["total_cost_usd"], data["cost"]["total_cost_usd"])
        self.assertAlmostEqual(shared.calc_rates(hist)[1], 2.0, places=3)  # 70 % -> 80 % in 5 min

    def test_subagent_change_with_equal_tokens_refreshes_cost(self):
        p = self._basic()
        agents = p.parent / "desk-1" / "subagents"
        agents.mkdir(parents=True)
        f = agents / "agent-a.jsonl"
        rec = json.loads(_desk_assistant("s1", "2026-11-13T20:06:00.000Z", output_tokens=1_000,
                                         model="claude-opus-5-6"))
        f.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        one = transcripts.load_desktop_state("desk-1", str(p))[0]["_session_cost"]["cost_subagents"]
        rec["message"]["usage"]["speed"] = "fast"
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        two = transcripts.load_desktop_state("desk-1", str(p))[0]["_session_cost"]["cost_subagents"]
        self.assertAlmostEqual(two, one * 2)

    def test_incremental_append_and_partial_line(self):
        p = self._basic()
        transcripts.load_desktop_state("desk-1", str(p))
        full = _desk_assistant("m3", "2026-11-13T20:10:00.000Z", input_tokens=1, output_tokens=7)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(full[:20])  # half-written record: must wait for its newline
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(len(hist), 2)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(full[20:] + "\n")
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(len(hist), 3)
        self.assertEqual(data["context_window"]["current_usage"]["output_tokens"], 7)

    def test_rewritten_file_restarts_parse(self):
        p = self._basic()
        transcripts.load_desktop_state("desk-1", str(p))
        self._write("desk-1", [_desk_assistant("z1", "2026-11-13T21:00:00.000Z", input_tokens=3)])
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(len(hist), 1)

    def test_rejects_path_outside_projects(self):
        with tempfile.TemporaryDirectory() as other:
            p = pathlib.Path(other) / "desk-9.jsonl"
            p.write_text(_desk_assistant("m1", "2026-11-13T20:00:00.000Z", input_tokens=1) + "\n",
                         encoding="utf-8")
            self.assertIsNone(transcripts.load_desktop_state("desk-9", str(p)))
        self.assertIsNone(transcripts.load_desktop_state("../bad", str(self.proj / "x.jsonl")))

    def test_snapshot_mtime_uses_transcript(self):
        self.assertEqual(monitor._snapshot_mtime({"_source": "desktop", "_mtime": 123.0}), 123.0)
        self.assertIsNone(monitor._snapshot_mtime({"_source": "desktop"}))

    def test_render_frame_marks_estimates(self):
        p = self._basic()
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            plain = _ANSI_RE.sub("", "\n".join(render_frame(data, hist, 100, 60)))
        self.assertIn("desktop app, estimated", plain)
        self.assertIn("API: n/a", plain)
        self.assertIn("est.", plain)
        self.assertIn("Rate limits: n/a (desktop app)", plain)

    def _cost_state(self, total, start="2026-11-13T19:59:59Z"):
        # Claude Code writes the record without a timestamp.
        return json.dumps({"type": "cost-state", "totalCostUSD": total,
                           "startTime": transcripts._parse_ts(start) * 1000})

    def test_api_time_from_request_and_response(self):
        p = self._write("desk-1", [
            _desk_rec("api-request", "2026-11-13T20:00:00.000Z", id="r1"),
            self._with(_desk_assistant("m1", "2026-11-13T20:00:04.000Z", input_tokens=5), requestRef="r1"),
            self._with(_desk_assistant("m1", "2026-11-13T20:00:10.000Z", input_tokens=5), requestRef="r1"),
            _desk_rec("api-request", "2026-11-13T20:00:30.000Z", id="r2"),
            self._with(_desk_assistant("m2", "2026-11-13T20:00:40.000Z", input_tokens=5), requestRef="r2"),
            _desk_rec("api-request", "2026-11-13T20:00:40.000Z", id="r3"),  # still waiting
            self._with(_desk_assistant("m4", "2026-11-13T20:00:40.000Z", input_tokens=5), requestRef="other"),
        ])
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_api_duration_ms"], 20_000, places=3)
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            plain = _ANSI_RE.sub("", "\n".join(render_frame(data, hist, 100, 60)))
        self.assertRegex(plain, r"APR .* 50\.0%")
        self.assertRegex(plain, r"API: 20s est\.")

    def test_session_total_adds_what_no_transcript_holds(self):
        p = self._basic()
        listed = transcripts.load_desktop_state("desk-1", str(p))[0]["cost"]["total_cost_usd"]
        self._write("desk-1", [self._cost_state(listed + 3.0)], mode="a")
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], listed + 3.0)
        self.assertAlmostEqual(data["_session_cost"]["cost_unlisted"], 3.0)
        # Not a burst: BRN sees only the listed requests.
        self.assertAlmostEqual(hist[-1]["cost"]["total_cost_usd"], listed + 3.0)
        self.assertLess(hist[-1]["cost"]["total_cost_usd"] - hist[0]["cost"]["total_cost_usd"], listed)
        modal = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(data, hist, 100, 90)))
        self.assertIn("incl. ~3.00 $ not in transcripts", modal)
        # A repeat of the same total changes nothing; a later request comes on top.
        self._write("desk-1", [self._cost_state(listed + 3.0),
                               _desk_assistant("m3", "2026-11-13T20:10:00.000Z", output_tokens=100_000)], mode="a")
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], listed + 3.0 + 2.0)

    def test_session_total_that_restarts_adds_up(self):
        def req(mid, ts):  # $1 each
            return _desk_assistant(mid, ts, output_tokens=50_000)
        p = self._write("desk-1", [
            req("m1", "2026-11-13T20:00:00.000Z"), self._cost_state(4.0),
            req("m2", "2026-11-13T20:10:00.000Z"), self._cost_state(6.0),      # goes on: +2
            req("m3", "2026-11-13T20:20:00.000Z"), self._cost_state(1.5),      # restarted from zero
            req("m4", "2026-11-13T21:00:00.000Z"),
            self._cost_state(5.0, start="2026-11-13T20:59:59Z")])              # new start
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], 6.0 + 1.5 + 5.0)

    def test_request_counted_by_the_next_total_is_not_added_twice(self):
        p = self._write("desk-1", [
            _desk_assistant("m1", "2026-11-13T20:00:00.000Z", output_tokens=50_000),  # $1
            _desk_assistant("m2", "2026-11-13T20:01:00.000Z", output_tokens=50_000),  # $1
            self._cost_state(1.0),
            _desk_rec("user", "2026-11-13T20:02:00.000Z"), self._cost_state(2.0)])
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], 2.0)

    def test_session_total_below_the_estimate_is_ignored(self):
        p = self._basic()
        listed = transcripts.load_desktop_state("desk-1", str(p))[0]["cost"]["total_cost_usd"]
        self._write("desk-1", [self._cost_state(0.0), json.dumps({"type": "cost-state", "totalCostUSD": "x"})],
                    mode="a")
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertAlmostEqual(data["cost"]["total_cost_usd"], listed)

    def test_deleted_agent_keeps_its_cost(self):
        p = self._basic()
        agents = p.parent / "desk-1" / "subagents"
        agents.mkdir(parents=True)
        (agents / "agent-a1.jsonl").write_text(
            _desk_assistant("s1", "2026-11-13T20:06:00.000Z", output_tokens=50_000) + "\n", encoding="utf-8")
        one = transcripts.load_desktop_state("desk-1", str(p))[0]["_session_cost"]
        self.assertAlmostEqual(one["cost_subagents"], 1.0)
        shutil.rmtree(agents)
        self._write("desk-1", [_desk_rec("user", toolUseResult={"agentId": "a1"})], mode="a")
        two = transcripts.load_desktop_state("desk-1", str(p))[0]["_session_cost"]
        self.assertAlmostEqual(two["cost_subagents"], 1.0)
        self.assertEqual(two["agents_missing"], 0)

    def test_agents_without_transcript_are_reported(self):
        p = self._basic()
        wf = p.parent / "desk-1" / "subagents" / "workflows" / "wf_ok"
        wf.mkdir(parents=True)
        (wf / "agent-w.jsonl").write_text(
            _desk_assistant("s1", "2026-11-13T20:06:00.000Z", output_tokens=1) + "\n", encoding="utf-8")
        at = "2026-11-13T20:06:00.000Z"
        self._write("desk-1", [_desk_rec("user", at, toolUseResult={"agentId": "gone"}),
                               _desk_rec("user", at, toolUseResult={"runId": "wf_gone"}),
                               _desk_rec("user", at, toolUseResult={"runId": "wf_ok"}),
                               _desk_rec("user", at, toolUseResult={"agentId": "../x"})], mode="a")
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(data["_session_cost"]["agents_missing"], 2)
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            plain = _ANSI_RE.sub("", "\n".join(render_frame(data, hist, 100, 60)))
        self.assertIn("est., 2 agent runs missing", plain)
        modal = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(data, hist, 100, 90)))
        self.assertIn("Not counted: 2 agent runs", modal)
        # Claude Code's own total covers them.
        self._write("desk-1", [self._cost_state(9.0)], mode="a")
        data, _ = transcripts.load_desktop_state("desk-1", str(p))
        self.assertEqual(data["_session_cost"]["agents_missing"], 0)

    def test_transcript_costs_windows_and_exclusion(self):
        def req(mid, ts):  # $1 each
            return _desk_assistant(mid, ts, output_tokens=50_000)
        p = self._write("desk-1", [req("old", "2026-11-01T12:00:00Z"), req("wk", "2026-11-10T12:00:00Z"),
                                   req("td", "2026-11-13T12:00:00Z"), self._cost_state(5.0, "2026-11-01T11:00:00Z")])
        self._write("fork", [req("td", "2026-11-13T12:00:00Z"), req("own", "2026-11-13T13:00:00Z")])
        self._write("cli-1", [req("cli", "2026-11-13T12:00:00Z")])
        agents = p.parent / "desk-1" / "subagents"
        agents.mkdir(parents=True)
        (agents / "agent-a.jsonl").write_text(req("ag", "2026-11-13T11:00:00Z") + "\n", encoding="utf-8")
        cut = [transcripts._parse_ts(t) for t in ("2026-11-13T00:00:00Z", "2026-11-07T00:00:00Z")]
        # Listed: td + own + agent today, wk this week; the total adds $1 at its own time.
        for _ in range(2):  # the second pass reads nothing new
            today, week = transcripts.transcript_costs(cut, exclude={"cli-1"})
            self.assertAlmostEqual(today, 4.0)
            self.assertAlmostEqual(week, 5.0)
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self.root / "none"):
            self.assertEqual(transcripts.transcript_costs(cut), [0.0, 0.0])

    def test_cost_scan_adds_sessions_without_history(self):
        now = time.time()
        iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
        for sid in ("desk-1", "cli-1"):
            self._write(sid, [_desk_assistant(sid, iso, output_tokens=50_000)])  # $1
        with tempfile.TemporaryDirectory() as td, patch.object(monitor, "DATA_DIR", pathlib.Path(td)), \
             patch.dict(monitor._cost_cache):
            (pathlib.Path(td) / "cli-1.jsonl").write_text("".join(
                json.dumps({"t": now - 2 + i, "cost": {"total_cost_usd": 7.0 * i}}) + "\n" for i in range(2)),
                encoding="utf-8")
            monitor._cost_scan_worker()
            self.assertAlmostEqual(monitor._cost_cache["week"], 8.0)  # cli-1 counts once, from its history
            self.assertTrue(monitor._cost_cache["est"])

    def test_desktop_limits_take_the_newer_source(self):
        acct = {"rate_limits": {"seven_day": {"used_percentage": 12, "resets_at": 0}},
                "fetched_at": 1_000_000.0, "age_s": 60.0}
        cli = {"five_hour": {"used_percentage": 5, "resets_at": 0}}
        with patch.object(monitor, "read_account_limits", return_value=acct):
            week, at = acct["rate_limits"], 1_000_000.0
            self.assertEqual(monitor._desktop_limits(None, None), (week, {"seven_day": at}))
            # The cache lacks 5HL: it stays unless it is much older.
            self.assertEqual(monitor._desktop_limits(cli, {"five_hour": at - 60}),
                             ({**cli, **week}, {"five_hour": at - 60, "seven_day": at}))
            self.assertEqual(monitor._desktop_limits(cli, {"five_hour": at - 7200}), (week, {"seven_day": at}))
            # Both know 7DL: the newer one.
            both = {"seven_day": {"used_percentage": 30, "resets_at": 0}}
            self.assertEqual(monitor._desktop_limits(both, {"seven_day": at - 1}), (week, {"seven_day": at}))
            self.assertEqual(monitor._desktop_limits(both, {"seven_day": at + 1}), (both, {"seven_day": at + 1}))
        for bad in (None, dict(acct, rate_limits={}), dict(acct, age_s=90_000.0)):
            with patch.object(monitor, "read_account_limits", return_value=bad):
                self.assertEqual(monitor._desktop_limits(cli, 5.0), (cli, 5.0))

    def test_desktop_refresh_asks_without_a_cache_and_when_old(self):
        with patch.object(monitor, "spawn_usage_refresh") as spawn:
            for acct, age in ((None, None), ({"age_s": 400.0}, 400.0)):
                with patch.object(monitor, "read_account_limits", return_value=acct):
                    monitor._refresh_desktop_limits()
                spawn.assert_called_with(monitor.DATA_DIR, age)

    def test_render_frame_narrow_keeps_line_ends(self):
        p = self._basic()
        data, hist = transcripts.load_desktop_state("desk-1", str(p))
        data["session_name"] = "A very long desktop session name ľščťž"
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            lines = _strip_ansi(render_frame(data, hist, 40, 60))
        status = next(ln for ln in lines if "A very long" in ln)
        self.assertTrue(status.endswith("est."), status)   # short tag kept
        self.assertIn("…", status)                          # name cut instead
        self.assertLessEqual(monitor._vis_width(status), 40)
        self.assertIn("Rate limits: n/a (desktop app)", lines)

    def test_render_frame_cli_unchanged(self):
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            plain = _ANSI_RE.sub("", "\n".join(render_frame(_full_data(), [], 100, 60)))
        self.assertNotIn("desktop app", plain)
        self.assertNotIn("est.", plain)

    @staticmethod
    def _with(rec_json, **extra):
        rec = json.loads(rec_json)
        rec.update(extra)
        return json.dumps(rec)

    def _settings_transcript(self, sid):
        return self._write(sid, [
            _desk_rec("user", permissionMode="default"),
            self._with(_desk_assistant("m1", "2026-11-13T20:00:00.000Z", input_tokens=5), effort="high"),
            _desk_rec("user", permissionMode="bypassPermissions"),
            self._with(_desk_assistant("m2", "2026-11-13T20:01:00.000Z", input_tokens=5), effort="xhigh"),
            # Subagent records inside the main transcript do not change the session.
            _desk_rec("user", permissionMode="plan", isSidechain=True),
            self._with(_desk_assistant("m3", "2026-11-13T20:02:00.000Z", input_tokens=5),
                       effort="low", isSidechain=True),
        ])

    def test_desktop_snapshot_carries_effort_and_permission_mode(self):
        p = self._settings_transcript("desk-3")
        data, _ = transcripts.load_desktop_state("desk-3", str(p))
        self.assertEqual(data["effort"], {"level": "xhigh"})
        self.assertEqual(data["permission_mode"], "bypassPermissions")

    def test_cli_settings_fill_permission_mode_from_transcript(self):
        p = self._settings_transcript("cli-3")
        transcripts._AI_TITLE_CACHE.clear()
        data = {"transcript_path": str(p), "effort": {"level": "medium"}}
        # The statusline effort wins; the permission mode comes from the transcript.
        self.assertEqual(monitor._session_settings(data), ("medium", "bypassPermissions"))
        self.assertEqual(monitor._session_settings({}), ("", ""))

    def test_header_title_and_settings_line(self):
        p = self._settings_transcript("desk-4")
        data, hist = transcripts.load_desktop_state("desk-4", str(p))
        with patch.object(monitor, "cached_cross_session_costs", return_value=(0.0, 0.0)):
            wide = render_frame(data, hist, 80, 60)
            narrow = _strip_ansi(render_frame(data, hist, 20, 60))
            tiny = _strip_ansi(render_frame(data, hist, 12, 60))
        plain = _strip_ansi(wide)
        self.assertEqual(plain[1].rstrip(), f"CC AIO MON {monitor.VERSION}")
        self.assertEqual(plain[2], "Opus 5.5 │ xhigh │ bypass")
        self.assertIn(f"{monitor.C_ORN}bypass", wide[2])
        self.assertEqual(narrow[2], "Opus 5.5 │ xhigh")
        self.assertEqual(tiny[2], "Opus 5.5")


class TestTwoSectionPicker(unittest.TestCase):

    def _s(self, sid, stale=False, source=None):
        d = {"id": sid, "session_name": f"name-{sid}", "model": "Opus 5.5", "cwd": "", "stale": stale}
        if source:
            d.update({"source": source, "origin": "desk", "path": "p"})
        return d

    def setUp(self):
        monitor._picker_scroll = 0

    def test_sections_and_order(self):
        cli = [self._s("c1", stale=True), self._s("c2")]
        desk = [self._s("d1", source="desktop")]
        order = monitor._picker_rows(cli, desk)
        self.assertEqual([s["id"] for s in order], ["c2", "c1", "d1"])
        plain = _ANSI_RE.sub("", "\n".join(render_picker(cli, 80, 40, desk, "d1")))
        self.assertLess(plain.index("CLI SESSIONS"), plain.index("DESKTOP APP SESSIONS"))
        self.assertIn("\u25b8 name-d1", plain)
        self.assertIn("desk", plain)
        self.assertIn("enter", plain)

    def test_empty_sections_explain(self):
        plain = _ANSI_RE.sub("", "\n".join(render_picker([], 80, 40, [self._s("d1", source="desktop")])))
        self.assertIn("No CLI session", plain)
        plain = _ANSI_RE.sub("", "\n".join(render_picker([self._s("c1")], 80, 40, [])))
        self.assertIn("No desktop app session", plain)

    def test_narrow_picker_cuts_name_not_tags(self):
        s = self._s("d1", source="desktop")
        s["session_name"] = "Nezávislá kontrola opráv cc-aio-mon a ďalšie"
        lines = _strip_ansi(render_picker([], 36, 40, [s], "d1"))
        row = next(ln for ln in lines if "Nezávislá" in ln)
        self.assertTrue(row.endswith("desk live"), row)
        self.assertIn("…", row)
        self.assertLessEqual(monitor._vis_width(row), 36)
        self.assertIn("DESKTOP APP SESSIONS", lines)  # note dropped, title intact

    def test_ellipsize(self):
        self.assertEqual(monitor._ellipsize("abcdef", 10), "abcdef")
        self.assertEqual(monitor._ellipsize("abcdef", 4), "abc…")
        self.assertEqual(monitor._ellipsize("abcdef", 0), "")

    def test_cursor_defaults_to_first_row(self):
        plain = _ANSI_RE.sub("", "\n".join(render_picker([self._s("c1")], 80, 40, [], "missing")))
        self.assertIn("\u25b8 name-c1", plain)

    def test_picker_move_clamps(self):
        self.assertEqual(monitor._picker_move(0, "<UP>", 5, 3), 0)
        self.assertEqual(monitor._picker_move(0, "j", 5, 3), 1)
        self.assertEqual(monitor._picker_move(4, "<DOWN>", 5, 3), 4)
        self.assertEqual(monitor._picker_move(1, "<PGDN>", 5, 3), 4)
        self.assertEqual(monitor._picker_move(4, "<PGUP>", 5, 3), 1)
        self.assertEqual(monitor._picker_move(2, "<HOME>", 5, 3), 0)
        self.assertEqual(monitor._picker_move(0, "<END>", 5, 3), 4)
        self.assertEqual(monitor._picker_move(0, "<DOWN>", 0, 3), 0)

    def test_main_has_no_digit_session_selection(self):
        src = pathlib.Path(monitor.__file__).read_text(encoding="utf-8")
        self.assertNotIn("k.isdigit()", src)


# ---------------------------------------------------------------------------
# Usage counted once per request; current model prices
# ---------------------------------------------------------------------------
def _block_records(mid, model="claude-opus-5-5", blocks=3, **usage):
    """One API request as Claude Code writes it: one record per content block,
    each repeating the request's usage."""
    return [json.dumps({"type": "assistant", "timestamp": "2026-11-13T20:00:00.000Z",
                        "requestId": f"req_{mid}",
                        "message": {"id": mid, "model": model, "usage": usage,
                                    "content": [{"type": "text"}]}})
            for _ in range(blocks)]


class TestUsageCountedOncePerRequest(unittest.TestCase):

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._td.name)
        self.proj = self.root / "proj"
        self.proj.mkdir()
        transcripts._SESSION_COST_CACHE.clear()
        transcripts._subagents_cache.clear()
        transcripts._usage_cache.clear()

    def tearDown(self):
        transcripts._SESSION_COST_CACHE.clear()
        transcripts._subagents_cache.clear()
        transcripts._usage_cache.clear()
        self._td.cleanup()

    def _lines(self):
        return (_block_records("m1", input_tokens=10, output_tokens=100)
                + _block_records("m2", blocks=2, input_tokens=20, output_tokens=200))

    def test_session_cost_dedups(self):
        jl = _write_transcript(self.proj, "sess-a", self._lines())
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self.root):
            res = transcripts._aggregate_session_cost({"session_id": "sess-a", "transcript_path": str(jl)})
        self.assertEqual(res["input"], 30)
        self.assertEqual(res["output"], 300)

    def test_token_stats_dedup(self):
        _write_transcript(self.proj, "sess-b", self._lines())
        with patch.object(transcripts, "_CLAUDE_DIR", self.root):
            models, overview = transcripts.scan_transcript_stats("all", ttl=0)
        m = models["claude-opus-5-5"]
        self.assertEqual((m["input"], m["output"], m["calls"]), (30, 300, 2))
        self.assertEqual(sum(overview["daily_tokens"].values()), 330)

    def test_records_without_id_still_counted_each(self):
        lines = [json.dumps({"type": "assistant", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 5}}})] * 2
        jl = _write_transcript(self.proj, "sess-c", lines)
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self.root):
            res = transcripts._aggregate_session_cost({"session_id": "sess-c", "transcript_path": str(jl)})
        self.assertEqual(res["input"], 10)

    def test_subagent_tokens_dedup(self):
        (self.proj / "sess-d.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
        sub = self.proj / "sess-d" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-x.jsonl").write_text(
            "\n".join(_block_records("s1", input_tokens=7, output_tokens=3)) + "\n", encoding="utf-8")
        with patch.object(transcripts, "CLAUDE_PROJECTS_DIR", self.root):
            info = transcripts.scan_subagents(str(self.proj / "sess-d.jsonl"), ttl=0)
        self.assertEqual(info["total_tokens"], 10)


class TestCurrentModelPricing(unittest.TestCase):

    def test_new_models_have_own_prices(self):
        cases = {
            "claude-fable-5-2": (8.0, 40.0, 0.20),
            "claude-mythos-5-2": (8.0, 40.0, 0.20),
            "claude-mythos-5-1": (10.0, 50.0, 0.25),
            "claude-sonnet-5": (2.0, 10.0, 0.20),
            "claude-haiku-5-5": (0.10, 0.50, 0.01),
        }
        for mid, (i, o, cr) in cases.items():
            p = _get_pricing(mid)
            self.assertEqual((p["input"], p["output"], p["cache_read"]), (i, o, cr), mid)

    def test_fable_5_2_fast(self):
        p = _get_pricing("claude-fable-5-2", "fast")
        self.assertEqual((p["input"], p["output"]), (16.0, 80.0))

    def test_haiku_5_5_long_prompt_tier(self):
        self.assertEqual(_get_pricing("claude-haiku-5-5", prompt_tokens=100_000)["input"], 0.10)
        self.assertEqual(_get_pricing("claude-haiku-5-5", prompt_tokens=100_001)["input"], 0.50)
        c = transcripts._usage_cost("claude-haiku-5-5", None, 150_000, 1_000, 0, 0)
        self.assertAlmostEqual(c["input"], 150_000 * 0.50 / 1e6)

    def test_one_hour_write_rate(self):
        c = transcripts._usage_cost("claude-opus-5-5", None, 0, 0, 0, 1_000_000, 1_000_000)
        self.assertAlmostEqual(c["cache_write"], 8.0)  # 2x the $4 input
        c = transcripts._usage_cost("claude-opus-5-5", None, 0, 0, 0, 1_000_000, 0)
        self.assertAlmostEqual(c["cache_write"], 5.0)

    def test_context_windows(self):
        self.assertEqual(transcripts._model_context_window("claude-opus-5-5"), 1_000_000)
        self.assertEqual(transcripts._model_context_window("claude-haiku-4-5-20251001"), 200_000)
        self.assertEqual(transcripts._model_context_window("claude-future-9"), transcripts.DEFAULT_CTX_WINDOW)

    def test_aliases(self):
        self.assertEqual(_get_pricing("fable")["input"], 8.0)
        self.assertEqual(_model_code("mythos"), ("MY", ""))


class TestSessionCostFiles(unittest.TestCase):
    """Session cost of a CLI session: main transcript plus subagent files."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = pathlib.Path(self._td.name).resolve()
        self.proj = root / "proj"
        self.proj.mkdir()
        self.jl = self.proj / "cli-1.jsonl"
        for target in (patch.object(transcripts, "CLAUDE_PROJECTS_DIR", root),
                       patch.object(transcripts, "_CLAUDE_DIR", root),
                       patch.object(transcripts, "_SESSION_COST_TTL", 0.0)):
            target.start()
            self.addCleanup(target.stop)
        for cache in (transcripts._SESSION_COST_CACHE, transcripts._usage_files, transcripts._usage_cache):
            cache.clear()
            self.addCleanup(cache.clear)
        self.data = {"session_id": "cli-1", "transcript_path": str(self.jl)}

    def _rec(self, mid, out, model="claude-opus-5-6"):
        return _desk_assistant(mid, "2026-11-13T20:00:00.000Z", model=model, output_tokens=out) + "\n"

    def _cost(self):
        return transcripts._aggregate_session_cost(self.data)

    def _add_agent(self, name, text):
        d = self.proj / "cli-1" / "subagents"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text, encoding="utf-8")

    def test_sum_includes_subagents(self):
        self.jl.write_text(self._rec("m1", 1_000_000), encoding="utf-8")
        self._add_agent("agent-a.jsonl", self._rec("s1", 500_000))
        c = self._cost()
        self.assertAlmostEqual(c["cost_total"], 30.0)
        self.assertAlmostEqual(c["cost_subagents"], 10.0)
        with patch.object(monitor, "load_history", return_value=[]):
            text = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(
                dict(self.data, cost={"total_cost_usd": 30.0}, model={"id": "claude-opus-5-6"}), [], 100, 90)))
        self.assertIn("incl. subagents", text)
        self.assertNotIn("delta", text)

    def test_append_and_rewrite_are_followed(self):
        self.jl.write_text(self._rec("m1", 1_000_000), encoding="utf-8")
        self.assertAlmostEqual(self._cost()["cost_total"], 20.0)
        with open(self.jl, "a", encoding="utf-8") as fh:
            fh.write(self._rec("m2", 1_000_000))
        self.assertAlmostEqual(self._cost()["cost_total"], 40.0)
        self.jl.write_text(self._rec("z", 2_000_000) + self._rec("y", 2_000_000) + self._rec("x", 3_000_000),
                           encoding="utf-8")
        self.assertAlmostEqual(self._cost()["cost_total"], 140.0)

    def test_last_record_without_newline_counts_once(self):
        self.jl.write_text(self._rec("m1", 1_000_000).rstrip("\n"), encoding="utf-8")
        self.assertAlmostEqual(self._cost()["cost_total"], 20.0)
        with open(self.jl, "a", encoding="utf-8") as fh:
            fh.write("\n" + self._rec("m2", 1_000_000)[:30])  # next record half-written
        self.assertAlmostEqual(self._cost()["cost_total"], 20.0)

    def test_large_session_read_in_steps(self):
        self.jl.write_text("".join(self._rec(f"m{i}", 1_000) for i in range(40)), encoding="utf-8")
        self._add_agent("agent-a.jsonl", "".join(self._rec(f"s{i}", 1_000) for i in range(40)))
        with patch.object(transcripts, "_DESKTOP_READ_BUDGET", self.jl.stat().st_size // 3):
            first = self._cost()
            self.assertIsNone(first)
            self.assertTrue(transcripts.session_cost_loading(self.data))
            text = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(self.data, [], 100, 90)))
            self.assertIn("reading the transcripts", text)
            for _ in range(12):
                last = self._cost()
        self.assertFalse(transcripts.session_cost_loading(self.data))
        self.assertEqual(last["output"], 80_000)  # nothing lost or doubled at the step edges

    def test_oversized_subagent_is_reported(self):
        self.jl.write_text(self._rec("m1", 1_000), encoding="utf-8")
        self._add_agent("agent-a.jsonl", self._rec("s1", 1_000) * 5)
        with patch.object(transcripts, "TRANSCRIPT_MAX_BYTES", self.jl.stat().st_size * 2):
            c = self._cost()
            text = _ANSI_RE.sub("", "\n".join(monitor.render_cost_breakdown(self.data, [], 100, 90)))
        self.assertEqual(c["subagents_skipped"], 1)
        self.assertIn("Not counted: 1 subagent transcript(s)", text)

    def test_stats_report_skipped_transcripts(self):
        self.jl.write_text(self._rec("m1", 1_000), encoding="utf-8")
        (self.proj / "cli-2.jsonl").write_text(self._rec("n1", 7_000) * 5, encoding="utf-8")
        with patch.object(transcripts, "TRANSCRIPT_MAX_BYTES", self.jl.stat().st_size * 2):
            models, ov = transcripts.scan_transcript_stats("all")
        self.assertEqual(models["claude-opus-5-6"]["output"], 1_000)
        self.assertEqual((ov["sessions"], ov["skipped_large"]), (1, 1))
        transcripts._usage_cache.clear()
        models, ov = transcripts.scan_transcript_stats("all")
        self.assertEqual(models["claude-opus-5-6"]["output"], 8_000)
        self.assertEqual(ov["skipped_large"], 0)

    def test_stats_name_the_limit_when_every_transcript_is_skipped(self):
        self.jl.write_text(self._rec("m1", 1_000), encoding="utf-8")
        with patch.object(transcripts, "TRANSCRIPT_MAX_BYTES", 10):
            transcripts.scan_transcript_stats("all")
        with patch.object(monitor, "_stats_refresh_async"):
            text = _ANSI_RE.sub("", "\n".join(monitor.render_stats(100, 60, "all")))
        self.assertIn("Not counted: 1 transcript(s)", text)

    def test_repeat_without_usage_keeps_the_request(self):
        blank = json.loads(self._rec("m1", 0))
        blank["message"].pop("usage")
        self.jl.write_text(self._rec("m1", 10_000) + json.dumps(blank) + "\n", encoding="utf-8")
        self.assertEqual(self._cost()["output"], 10_000)

    def test_agent_without_usage_gives_no_zero_estimate(self):
        self.jl.write_text('{"type":"user"}\n', encoding="utf-8")
        blank = json.loads(self._rec("s1", 0))
        blank["message"].pop("usage")
        self._add_agent("agent-a.jsonl", json.dumps(blank) + "\n")
        self.assertIsNone(self._cost())

    def test_transcript_limit(self):
        self.assertEqual(shared.TRANSCRIPT_MAX_BYTES, 1024 ** 3)


class TestCostWindows(unittest.TestCase):
    """TDY/WEK windows and the CTF warning on incomplete readings."""

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
    def test_week_starts_at_local_midnight_across_clock_change(self):
        class Now(datetime):
            @classmethod
            def today(cls):
                return cls(2026, 10, 26, 12, 0)
        starts = []
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"TZ": "Europe/Bratislava"}):
            time.tzset()
            try:
                d = pathlib.Path(td)
                (d / "s1.jsonl").write_text(json.dumps(
                    {"_schema_version": 1, "t": 1_792_000_000, "cost": {"total_cost_usd": 1}}) + "\n",
                    encoding="utf-8")
                with patch.object(monitor, "DATA_DIR", d), patch.object(monitor, "datetime", Now), \
                        patch.object(monitor, "is_own_dir", return_value=True), \
                        patch.object(monitor, "_baseline_delta",
                                     side_effect=lambda e, s: starts.append(s) or 0.0):
                    monitor.calc_cross_session_costs()
                expected = datetime(2026, 10, 20).timestamp()
            finally:
                os.environ.pop("TZ", None)
                time.tzset()
        self.assertEqual(starts[1], expected)

    def test_missing_cost_is_not_a_zero_baseline(self):
        entries = [{"t": 100, "cost": {"total_cost_usd": 10}}, {"t": 200, "cost": {}},
                   {"t": 400, "cost": {"total_cost_usd": 15}}]
        self.assertEqual(monitor._baseline_delta(entries, 300), 5)

    def test_no_ctf_without_a_context_reading(self):
        self.assertEqual(monitor.collect_warnings({"context_window": {}}, None, 20.0), [])
        self.assertEqual(monitor.collect_warnings(
            {"context_window": {"used_percentage": 90}}, None, 20.0), ["CTF <1m"])


class TestSetupGuides(unittest.TestCase):
    """The commands the setup guides tell people to paste."""

    DOCS = pathlib.Path(monitor.__file__).resolve().parent / "docs"

    def test_statusline_path_is_quoted(self):
        for name in ("windows", "macos", "linux"):
            text = (self.DOCS / f"setup-{name}.md").read_text(encoding="utf-8")
            commands = re.findall(r'"command": "((?:[^"\\]|\\.)*)"', text)
            commands = [c for c in commands if "$p" not in c]  # the tip that prints the line
            self.assertGreaterEqual(len(commands), 2, name)
            for raw in commands:
                value = json.loads(f'"{raw}"')
                self.assertRegex(value, r'^(py|python3) "[^"]+/statusline\.py"$', name)

    def test_windows_guide_never_overwrites_settings(self):
        text = (self.DOCS / "setup-windows.md").read_text(encoding="utf-8")
        for line in text.splitlines():
            if "New-Item" in line and "Directory" not in line:
                self.assertIn("if (-not (Test-Path", line)
                self.assertNotIn("-Force", line)
        self.assertIn("-ItemType File -Value '{}'", text)

if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    sys.exit(0 if result.result.wasSuccessful() else 1)
