#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""monitor.main(): keys, screens, session files, limits, terminal hand-over.

Run:
    python -m unittest tests.test_main_loop
    # or directly:
    python tests/test_main_loop.py
"""

import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tests  # noqa: F401  (private temp folder: before the modules under test)

import contextlib
import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import monitor
import shared
import statusline
import transcripts
from shared import _ANSI_RE
from tests._helpers import _full_data


class _LoopCase(unittest.TestCase):
    """Runs main() on a private data folder with scripted keys. frames[i] is the
    screen drawn after keys[i]; `q` follows by itself."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = pathlib.Path(td.name)
        for target, value in (
            ("monitor.DATA_DIR", self.dir), ("statusline.DATA_DIR", self.dir),
            ("monitor._install_crash_logger", MagicMock()),
            ("monitor.acquire_singleton_lock", MagicMock()),
            ("monitor.atexit.register", MagicMock()),
            ("monitor.signal.signal", MagicMock()),
            ("monitor.ensure_utf8_stdout", MagicMock()),
            ("monitor._set_console_utf8", MagicMock()),
            ("monitor._setup_term", MagicMock()), ("monitor._restore_term", MagicMock()),
            ("monitor.pulse.start_pulse_worker", MagicMock()),
            ("monitor._apply_update_action", MagicMock()),
            ("monitor._cost_scan_worker", MagicMock()),
            ("monitor.transcripts.cached_desktop_sessions", MagicMock(return_value=[])),
            ("monitor.shutil.get_terminal_size", MagicMock(return_value=os.terminal_size((100, 200)))),
        ):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(os.environ, {"CC_AIO_MON_NO_UPDATE_CHECK": "1", "TERM": "xterm"})
        p.start()
        self.addCleanup(p.stop)
        monitor._sessions_cache.update({"t": 0.0, "sessions": None})
        monitor._rl_fresh_cache.update({"t": -1e9, "rl": None, "mt": None})
        self.addCleanup(monitor._sessions_cache.update, {"t": 0.0, "sessions": None})
        self.addCleanup(monitor._rl_fresh_cache.update, {"t": -1e9, "rl": None, "mt": None})
        self.addCleanup(monitor._rls_cache.update, monitor._rls_snapshot())

    def session(self, sid="s1", **extra):
        statusline.write_shared_state(_full_data(session_id=sid, session_name=f"Name {sid}", **extra))

    def history(self, sid, points):
        rows = [json.dumps({"_schema_version": shared.SCHEMA_VERSION, "t": t,
                            "cost": {"total_cost_usd": c}}) for t, c in points]
        (self.dir / f"{sid}.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")

    def run_keys(self, *keys, argv=(), max_age=None):
        frames = []
        feed = iter(keys)

        def poll():
            pushed, monitor._key_pushback[0] = monitor._key_pushback[0], None
            return pushed or next(feed, "q")

        def flush(buf, _cols):
            frames.append(_ANSI_RE.sub("", "\n".join(buf)))

        out = MagicMock()
        out.isatty.return_value = True
        with patch("monitor.poll_key", poll), patch("monitor.flush", flush), \
             patch("monitor.time.sleep"), patch.object(sys, "argv", ["monitor.py", *argv]), \
             patch.object(sys, "stdout", out):
            monitor.main()
        return frames


class TestKeys(_LoopCase):

    def test_each_key_opens_its_screen_and_any_key_closes_it(self):
        self.session()
        for key, title in (("l", "HOTKEYS"), ("m", "MENU"), ("c", "COST BREAKDOWN"), ("t", "TOKEN STATS"),
                           ("u", "UPDATE"), ("p", "PULSE"), ("a", "AGENTS")):
            with self.subTest(key=key):
                before, opened, closed = self.run_keys(None, key, "x")
                self.assertIn("Name s1", before)
                self.assertNotIn(title, before)
                self.assertIn(title, opened)
                self.assertIn("press any key to close", opened)
                self.assertIn("Name s1", closed)
                self.assertNotIn(title, closed)

    def test_each_menu_entry_opens_the_screen_it_names(self):
        self.session()
        menu = self.run_keys("m")[0]
        for key, name, title in (("l", "Legend", "HOTKEYS"), ("c", "Cost", "COST BREAKDOWN"),
                                 ("t", "Token", "TOKEN STATS"), ("u", "Update", "UPDATE"),
                                 ("p", "Pulse", "PULSE"), ("a", "Agents", "AGENTS")):
            with self.subTest(key=key):
                self.assertRegex(menu, rf"\[{key}\]\s*.*{name}")
                opened = self.run_keys("m", key)[1]
                self.assertIn(title, opened)
                self.assertNotIn("VIEWS", opened)

    def test_stats_period_keys(self):
        self.session()
        frames = self.run_keys("t", "2", "3", "1")
        for frame, title in zip(frames, ("All", "7", "30", "All")):
            head = frame.split("\n")[1]
            self.assertIn(title.lower(), head.lower())

    def test_scroll_keys_move_an_open_screen_and_do_not_close_it(self):
        self.session()
        with patch("monitor.shutil.get_terminal_size", return_value=os.terminal_size((80, 20))):
            first, moved = self.run_keys("l", "<DOWN>", None)[:2]
        self.assertNotEqual(first, moved)
        self.assertIn(moved.split("\n")[0], first)

    def test_r_reads_the_files_at_once(self):
        self.session()
        with patch("monitor.load_state", wraps=monitor.load_state) as load:
            self.run_keys(None, None, None, argv=("--refresh", "60000"))
            self.assertEqual(load.call_count, 1)
            self.run_keys(None, None, "r", None, "m", "r", None, argv=("--refresh", "60000"))
            self.assertEqual(load.call_count, 1 + 3)

    def test_agents_filter_key_stays_in_the_screen(self):
        self.session()
        frames = self.run_keys("a", "f", "f")
        self.assertTrue(all("AGENTS" in f for f in frames))

    def test_picker_moves_and_opens_the_chosen_session(self):
        self.session("s1")
        self.session("s2")
        frames = self.run_keys(None, "\r")
        self.assertIn("move", frames[0])
        chosen = "s1" if "Name s1" in frames[1] else "s2"
        other = {"s1": "s2", "s2": "s1"}[chosen]
        frames = self.run_keys(None, "<DOWN>", None, None, "\r")
        self.assertIn(f"Name {other}", frames[-1])
        self.assertNotIn(f"Name {chosen}", frames[-1])

    def test_s_returns_to_the_picker(self):
        self.session()
        # At once, also with a long refresh interval.
        self.assertIn("move", self.run_keys(None, "s", argv=("--refresh", "60000"))[1])

    def test_a_applies_only_an_offered_update(self):
        self.session()
        monitor._set_update_result(None)
        for status, calls in (("ok", 0), ("error", 0), ("update", 1)):
            monitor._apply_update_action.reset_mock()
            monitor._rls_cache.update({"t": time.monotonic(), "status": status,
                                       "remote_ver": "9.9.9", "commit": "b" * 40})
            with self.subTest(status=status), patch("monitor._cached_get_new_commits", return_value=[]), \
                 patch("monitor._cached_get_remote_changelog_preview", return_value=[]), \
                 patch("monitor._cached_update_checks", return_value=[]):
                self.run_keys("u", "a")
                self.assertEqual(monitor._apply_update_action.call_count, calls)

    def test_quit_waits_for_a_running_update(self):
        self.session()
        worker = MagicMock()
        worker.is_alive.side_effect = [True, True, False, False, False]
        with patch("monitor._update_thread", worker):
            self.assertEqual(len(self.run_keys("q", "q", "q")), 2)

    def test_opening_the_update_screen_asks_for_a_fresh_check(self):
        self.session()
        with patch("monitor._rls_maybe_check") as check:
            self.run_keys(None, "u")
        self.assertEqual([c.args for c in check.call_args_list], [(), (monitor._RLS_OPEN_TTL,)])


class TestLoopData(_LoopCase):

    def test_history_reaches_the_dashboard(self):
        now = time.time()
        self.session()
        self.history("s1", [(now - 120, 1.0), (now, 2.0)])
        self.assertIn("0.5000 $/min", self.run_keys(None)[0])

    def test_refresh_is_bounded(self):
        self.session()
        for given, used in (("1", 0.1), ("500", 0.5), ("99999999", 60.0)):
            clock = [1000.0]
            loads = []

            def load(sid):
                loads.append(clock[0])
                return None

            def poll():
                clock[0] += used / 4
                return "q" if clock[0] > 1000 + 2.9 * used else None

            out = MagicMock()
            out.isatty.return_value = True
            with self.subTest(given=given), patch("monitor.poll_key", poll), patch("monitor.flush"), \
                 patch("monitor.time.monotonic", lambda: clock[0]), patch("monitor.time.sleep"), \
                 patch("monitor.load_state", load), patch.object(sys, "stdout", out), \
                 patch.object(sys, "argv", ["monitor.py", "--session", "s1", "--refresh", given]):
                monitor.main()
                gaps = [b - a for a, b in zip(loads, loads[1:])]
                self.assertTrue(gaps)
                self.assertAlmostEqual(min(gaps), used, delta=used / 3)

    def test_start_clears_dead_sessions(self):
        self.session()
        dead = self.dir / "dead.json"
        dead.write_text("{}", encoding="utf-8")
        old = time.time() - shared.DEAD_SESSION_TTL - 60
        os.utime(dead, (old, old))
        self.run_keys(argv=("--session", "s1"))
        self.assertFalse(dead.exists())

    def test_held_lock_message_gives_safe_advice(self):
        with patch("monitor.acquire_singleton_lock", return_value=None), \
             self.assertRaises(SystemExit) as raised:
            self.run_keys()
        text = str(raised.exception.code)
        self.assertIn("Do not delete the lock file", text)
        self.assertNotIn("PID", text)

    def test_session_list_is_cached_for_the_picker(self):
        with patch("monitor.list_sessions", side_effect=[["a"], ["b"]]) as scan:
            self.assertEqual(monitor.cached_list_sessions(ttl=100), ["a"])
            self.assertEqual(monitor.cached_list_sessions(ttl=100), ["a"])
            self.assertEqual(monitor.cached_list_sessions(ttl=0), ["b"])
        self.assertEqual(scan.call_count, 2)


@unittest.skipUnless(sys.platform == "win32", "Windows console keys")
class TestWindowsKeys(unittest.TestCase):

    def _keys(self, *raw):
        waiting = list(raw)
        con = MagicMock()
        con.kbhit.side_effect = lambda: bool(waiting)
        con.getch.side_effect = lambda: waiting.pop(0)
        with patch("monitor.msvcrt", con):
            out = []
            while waiting:
                out.append(monitor.poll_key())
            return out + [monitor.poll_key()]

    def test_navigation_keys(self):
        for prefix in (b"\x00", b"\xe0"):
            raw = [b for code in (b"H", b"P", b"I", b"Q", b"G", b"O", b"K") for b in (prefix, code)]
            self.assertEqual(self._keys(*raw), ["<UP>", "<DOWN>", "<PGUP>", "<PGDN>", "<HOME>", "<END>",
                                                None, None])

    def test_plain_keys(self):
        self.assertEqual(self._keys(b"q", b"\r", b"\x1b"), ["q", "\r", "\x1b", None])

    def test_terminal_setup_turns_escape_sequences_on(self):
        kernel = MagicMock()
        kernel.GetStdHandle.return_value = 7
        kernel.GetConsoleMode.side_effect = lambda _h, ref: setattr(ref._obj, "value", 0x0008) or 1
        kernel.GetConsoleOutputCP.return_value = 1250
        with patch("monitor.ctypes.windll", MagicMock(kernel32=kernel)), \
             patch("monitor._orig_console_output_cp", None):
            monitor._setup_term()
            kernel.SetConsoleMode.assert_called_once_with(7, 0x0008 | 0x0004 | 0x0001)
            monitor._restore_term()
        self.assertEqual([c.args for c in kernel.SetConsoleOutputCP.call_args_list], [(65001,), (1250,)])
        kernel.GetConsoleMode.side_effect = None
        kernel.GetConsoleMode.return_value = 0
        with patch("monitor.ctypes.windll", MagicMock(kernel32=kernel)), \
             patch("monitor._orig_console_output_cp", 1250), self.assertRaises(SystemExit):
            monitor._setup_term()


@unittest.skipIf(sys.platform == "win32", "Unix terminal")
class TestUnixTerminal(unittest.TestCase):

    def setUp(self):
        monitor._esc_buf[0] = monitor._key_buf[0] = ""
        self.addCleanup(monitor._esc_buf.__setitem__, 0, "")

    def test_escape_key_alone_is_a_key(self):
        r, w = os.pipe()
        clock = [100.0]
        try:
            with os.fdopen(r, "r", encoding="utf-8") as stdin, patch.object(sys, "stdin", stdin), \
                 patch("monitor.time.monotonic", lambda: clock[0]):
                os.write(w, b"\x1b")
                self.assertIsNone(monitor.poll_key())
                clock[0] += monitor._ESC_WAIT / 2
                self.assertIsNone(monitor.poll_key())
                clock[0] += monitor._ESC_WAIT
                self.assertEqual(monitor.poll_key(), "\x1b")
                self.assertIsNone(monitor.poll_key())
        finally:
            os.close(w)

    def test_suspend_gives_the_terminal_back_and_takes_it_again(self):
        """Ctrl+Z and fg on a real pseudo-terminal."""
        import pty
        import termios
        with tempfile.TemporaryDirectory() as td:
            env = {**os.environ, "TMPDIR": td, "TERM": "xterm", "CC_AIO_MON_NO_PULSE": "1",
                   "CC_AIO_MON_NO_UPDATE_CHECK": "1", "CC_AIO_MON_FABLE_REFRESH_SEC": "0"}
            master, slave = pty.openpty()
            # Only what a program sets: macOS turns PENDIN on by itself.
            mask = termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN

            def flags():
                return termios.tcgetattr(slave)[3] & mask

            before = flags()
            # Not the controlling terminal: macOS revokes that one when the
            # process ends, and its settings could not be read any more.
            proc = subprocess.Popen(
                [sys.executable, str(pathlib.Path(monitor.__file__))], stdin=slave, stdout=slave,
                stderr=slave, env=env, start_new_session=True)
            try:
                self._read_until(master, b"\x1b[?1049h")
                self.assertNotEqual(flags(), before)
                # The monitor leads an orphaned group, where the kernel drops
                # SIGTSTP's stop; the hand-over runs either way.
                os.kill(proc.pid, signal.SIGTSTP)
                self._read_until(master, b"\x1b[?1049l")
                os.kill(proc.pid, signal.SIGCONT)
                self._read_until(master, b"\x1b[?1049h")
                os.write(master, b"q")
                self._read_until(master, b"\x1b[?1049l")
                self.assertEqual(proc.wait(timeout=10), 0)
                self.assertEqual(flags(), before)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                os.close(master)
                os.close(slave)

    def test_suspend_waits_for_the_main_loop(self):
        """The signal can arrive inside a write, where a second write fails."""
        out = io.StringIO()
        with patch("monitor._suspend_asked", False), patch("monitor._screen_on", True), \
             contextlib.redirect_stdout(out):
            monitor._ask_suspend(20, None)
            self.assertTrue(monitor._suspend_asked)
            self.assertTrue(monitor._screen_on)
        self.assertEqual(out.getvalue(), "")

    def _read_until(self, fd, marker, timeout=10):
        """Wait for the marker; what came after it stays for the next call."""
        import select
        seen = getattr(self, "_unread", b"")
        deadline = time.monotonic() + timeout
        while marker not in seen:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                self.fail(f"{marker!r} not seen in {seen[-200:]!r}")
            seen += os.read(fd, 65536)
        self._unread = seen.split(marker, 1)[1]


class TestCrashHook(unittest.TestCase):

    def test_leaves_the_screen_before_the_traceback_and_names_the_log(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as td, patch("monitor.DATA_DIR", pathlib.Path(td)), \
             patch("monitor._screen_on", True), patch("monitor._restore_term"), \
             patch.object(sys, "excepthook", sys.excepthook), \
             patch.object(sys, "stdout", out), patch.object(sys, "stderr", out):
            monitor._install_crash_logger()
            try:
                raise RuntimeError("boom-fixture")
            except RuntimeError as e:
                with patch.object(sys, "__excepthook__",
                                  lambda *a: out.write(f"TRACEBACK {a[1]}\n")):
                    sys.excepthook(type(e), e, e.__traceback__)
            log = pathlib.Path(td) / "monitor-crash.log"
            self.assertIn("boom-fixture", log.read_text(encoding="utf-8"))
        text = out.getvalue()
        self.assertLess(text.index(monitor.ALT_OFF), text.index("TRACEBACK boom-fixture"))
        self.assertLess(text.index("TRACEBACK"), text.index(str(log)))

    def test_leaving_twice_writes_once(self):
        out = io.StringIO()
        with patch("monitor._screen_on", True), patch("monitor._restore_term"), \
             contextlib.redirect_stdout(out):
            monitor._leave_screen()
            monitor._leave_screen()
        self.assertEqual(out.getvalue().count(monitor.ALT_OFF), 1)

    def test_failed_write_is_tried_again(self):
        class Broken(io.StringIO):
            def write(self, _text):
                raise RuntimeError("reentrant call")
        out = io.StringIO()
        with patch("monitor._screen_on", True), patch("monitor._restore_term"):
            with patch.object(sys, "stdout", Broken()), self.assertRaises(RuntimeError):
                monitor._leave_screen()
            with contextlib.redirect_stdout(out):
                monitor._leave_screen()
        self.assertIn(monitor.ALT_OFF, out.getvalue())


class TestScreens(unittest.TestCase):

    def _plain(self, buf):
        return _ANSI_RE.sub("", "\n".join(buf))

    def test_low_window_keeps_cost_and_limits_and_says_what_is_hidden(self):
        data = _full_data(session_id="s1", session_name="Work")
        tall = self._plain(monitor.render_frame(data, [], 80, 60))
        self.assertNotIn("hidden", tall)
        for rows in range(8, 34):
            buf = monitor.render_frame(data, [], 80, rows)
            plain = self._plain(buf)
            with self.subTest(rows=rows):
                self.assertEqual(len(buf), rows)
                self.assertIn("CST: 1.23 $", plain)
                self.assertIn("Work", plain)
                self.assertIn("[q] quit", buf and _ANSI_RE.sub("", buf[-1]))
                shown = [ln for ln in tall.split("\n") if ln.strip() and set(ln) != {"-"}]
                kept = [ln for ln in plain.split("\n") if ln.strip() and set(ln) != {"-"}]
                gone = len(shown) - len(kept)
                self.assertEqual(f"{gone} rows hidden" in plain, gone > 0)
                if rows >= 14:
                    for label in ("5HL", "7DL", "CTX"):
                        self.assertIn(label, plain)

    def test_narrow_and_low_window_still_counts_hidden_rows(self):
        buf = monitor.render_frame(_full_data(), [], 40, 12)
        last = _ANSI_RE.sub("", buf[-1])
        self.assertRegex(last, r"\+\d+$")
        self.assertLessEqual(monitor._vis_width(last), 40)

    def test_zero_rate_is_a_number(self):
        now = time.time()
        hist = [{"t": now - 60 + i * 30, "cost": {"total_cost_usd": 1.0},
                 "context_window": {"used_percentage": 10}} for i in range(3)]
        plain = self._plain(monitor.render_frame(_full_data(), hist, 80, 60))
        self.assertIn("0.0000 $/min", plain)
        self.assertIn("0.00 %/min", plain)
        self.assertNotIn("collecting", plain)
        self.assertIn("collecting...", self._plain(monitor.render_frame(_full_data(), [], 80, 60)))

    def test_spend_limit_row(self):
        limits = {"five_hour": {"used_percentage": 1}, "spend_limit": {
            "used_percentage": 24.8, "resets_at": time.time() + 3000,
            "used_usd": 12.4, "limit_usd": 50, "period": "daily"}}
        plain = self._plain(monitor.render_frame(_full_data(rate_limits=limits), [], 80, 60))
        self.assertRegex(plain, r"SPL \[.*\] 24\.8%")
        self.assertIn("12.40 $ of 50.00 $ daily", plain)
        self.assertNotIn("SPL", self._plain(monitor.render_frame(_full_data(), [], 80, 60)))

    def test_failed_cost_scan_shows_na(self):
        with patch.dict(monitor._cost_cache, {"t": time.monotonic(), "today": None, "week": None}):
            self.assertIn("TDY: n/a WEK: n/a", self._plain(monitor.render_frame(_full_data(), [], 80, 60)))

    def _last_request(self, model="claude-opus-5-5", **data):
        d = _full_data(model={"id": model, "display_name": "X"}, **data)
        d["context_window"]["current_usage"] = {
            "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 1_000_000, **data.get("usage", {})}
        plain = self._plain(monitor.render_cost_breakdown(d, [], 90, 80))
        return {code: plain.split(f"\n{code} ", 1)[1].split("\n", 1)[0].split("~")[1] for code in ("INP", "CWR")}

    def test_last_request_uses_the_price_of_its_cache_ttl_and_region(self):
        self.assertEqual(self._last_request(), {"INP": "4.00 $", "CWR": "5.00 $"})
        self.assertEqual(self._last_request(prompt_cache={"ttl": "5m"})["CWR"], "5.00 $")
        self.assertEqual(self._last_request(prompt_cache={"ttl": "1h"})["CWR"], "8.00 $")
        self.assertEqual(self._last_request(usage={"cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}})["CWR"],
                         "8.00 $")
        self.assertEqual(self._last_request(usage={"inference_geo": "us"}), {"INP": "4.40 $", "CWR": "5.50 $"})

    def test_burn_over_time_covers_the_whole_history(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td, patch("monitor.DATA_DIR", pathlib.Path(td)):
            rows = [json.dumps({"t": now - 7200 + i * 60, "cost": {"total_cost_usd": 10.0 if i < 60 else 20.0}})
                    for i in range(121)]
            (pathlib.Path(td) / "long.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
            data = _full_data(session_id="long")
            hist = monitor.load_history("long")
            self.assertLess(len(hist), 121)
            plain = self._plain(monitor.render_cost_breakdown(data, hist, 90, 90))
        body = plain.split("BURN RATE OVER TIME", 1)[1]
        start = time.strftime("%d.%m. %H:%M", time.localtime(now - 7200))
        self.assertIn(f"{start} - ", body)
        self.assertRegex(body, r"(?s)ERL.*CST: --.*MID.*CST: 10\.00 \$.*LAT.*CST: --")

    def test_agents_over_the_cap_are_named(self):
        info = {"total": 300, "active": 0, "total_tokens": 1, "not_shown": 44,
                "agents": [{"id": "a", "tokens": 1, "tool": None, "active": False,
                            "mtime": time.time(), "too_large": False, "label": None}]}
        with patch("monitor._subagents_refresh_async"), \
             patch("monitor.transcripts._subagents_dir_for", return_value=pathlib.Path("x")), \
             patch.dict(monitor.transcripts._subagents_cache, {"x": {"t": time.monotonic(), "data": info}}):
            plain = self._plain(monitor.render_agents({"transcript_path": "x"}, 80, 40))
        self.assertIn("+44 older agents, not read", plain)

    def test_no_footer_is_cut_on_a_narrow_terminal(self):
        rows = [{"id": "s1", "model": "Opus", "session_name": "n", "cwd": "", "stale": False, "mtime": time.time()}]
        screens = [monitor.render_picker(rows, 34, 40), monitor.render_agents({}, 34, 40),
                   monitor.render_menu(34, 60), monitor.render_update_modal(34, 60)]
        for buf in screens:
            footer = buf[max(i for i, ln in enumerate(buf) if ln == monitor.sep(34)):]
            self.assertIn("quit", _ANSI_RE.sub("", "\n".join(footer)))
            for line in footer:
                self.assertLessEqual(monitor._vis_width(line), 34, line)

    def test_every_screen_fits_40_columns(self):
        now = time.time()
        rows = [{"id": "s1", "model": "Opus 5.6", "session_name": "A very long session name that goes on",
                 "cwd": "", "stale": True, "mtime": now, "origin": "desk"}]
        agents = {"active": 1, "total": 300, "total_tokens": 9_999_999_999, "not_shown": 44, "agents": [
            {"id": "a" * 17, "label": "general-purpose", "tokens": 999_999_999, "tool": "mcp__long__tool",
             "active": True, "mtime": now}]}
        data = _full_data(session_id="s1", session_name="A very long session name that goes on")
        with tempfile.TemporaryDirectory() as td, \
             patch("monitor.transcripts._subagents_dir_for", return_value=pathlib.Path(td)), \
             patch("monitor._subagents_refresh_async"), \
             patch.dict(monitor.transcripts._subagents_cache, {td: {"t": time.monotonic(), "data": agents}}):
            screens = {"agents": monitor.render_agents({"transcript_path": "x"}, 40, 60)}
        self.assertIn("general-purpos", self._plain(screens["agents"]))
        with patch("monitor.cached_cross_session_costs", return_value=(1.0, 2.0)):
            screens["dashboard"] = monitor.render_frame(data, [], 40, 60)
        screens.update({
            "no agents": monitor.render_agents({}, 40, 60),
            "picker": monitor.render_picker(rows, 40, 60, desktop=rows),
            "empty CLI list": monitor.render_picker([], 40, 60, desktop=rows),
            "empty desktop list": monitor.render_picker(rows, 40, 60),
            "nothing": monitor.render_picker([], 40, 60),
            "loading": monitor.render_picker([], 40, 60, loading=True),
            "menu": monitor.render_menu(40, 60),
            "legend": monitor.render_legend(40, 400),
            "update": monitor.render_update_modal(40, 60),
            "pulse": monitor.render_pulse_modal(40, 60),
            "stats": monitor.render_stats(40, 60, "all"),
            "cost": monitor.render_cost_breakdown(data, [], 40, 90),
        })
        for name, buf in screens.items():
            wide = [_ANSI_RE.sub("", line) for line in buf if monitor._vis_width(line) > 40]
            with self.subTest(screen=name):
                self.assertEqual(wide, [])

    def test_failed_update_is_shown_in_full_whatever_the_check_says(self):
        text = "Update failed: git fast-forward failed. Recover with: git reset --hard " + "a" * 40
        self.addCleanup(monitor._set_update_result, None)
        self.addCleanup(monitor._rls_cache.update, monitor._rls_snapshot())
        monitor._set_update_result(text)
        for status in ("ok", "error", "timeout", None):
            monitor._rls_cache.update({"t": time.monotonic(), "status": status, "remote_ver": "1.0.0", "commit": None})
            plain = self._plain(monitor.render_update_modal(50, 60))
            self.assertIn(text.replace(" ", ""), plain.replace("\n", "").replace(" ", ""), status)
            self.assertNotIn("[a] apply", plain)

    def test_update_screen_names_the_commit(self):
        self.addCleanup(monitor._rls_cache.update, monitor._rls_snapshot())
        monitor._rls_cache.update({"t": time.monotonic(), "status": "update", "remote_ver": "9.9.9",
                                   "commit": "c" * 40})
        with patch("monitor._cached_get_new_commits", return_value=[]) as commits, \
             patch("monitor._cached_get_remote_changelog_preview", return_value=[]) as log, \
             patch("monitor._cached_update_checks", return_value=[]) as checks:
            plain = self._plain(monitor.render_update_modal(80, 60))
        self.assertIn("commit " + "c" * 12, plain)
        commits.assert_called_once_with("c" * 40)
        log.assert_called_once_with("9.9.9", "c" * 40)
        checks.assert_called_once_with("c" * 40)

    def test_maintenance_window_text(self):
        a = time.mktime((2026, 12, 24, 10, 0, 0, 0, 0, -1))
        self.assertEqual(monitor._pulse_window(a, a + 5400), "24.12. 10:00–11:30")
        self.assertEqual(monitor._pulse_window(a, a + 86400), "24.12. 10:00–25.12. 10:00")
        self.assertEqual(monitor._pulse_window(a, None), "24.12. 10:00")
        self.assertEqual(monitor._pulse_window(None, a), "")
        self.assertEqual(monitor._pulse_window("x", a), "")

    def test_streaks(self):
        self.assertEqual(monitor._calc_streaks(
            {"2020-01-01", "2020-01-02", "2020-01-03", "2020-01-05", "2020-01-06"}), (0, 3))
        self.assertEqual(monitor._calc_streaks({"2020-01-01", "2020-01-03", "2020-01-05"}), (0, 1))

    def test_failed_release_check_is_repeated_sooner(self):
        for status, age, runs in (("error", monitor._RLS_ERR_TTL + 1, 1), ("error", monitor._RLS_ERR_TTL - 5, 0),
                                  ("ok", monitor._RLS_ERR_TTL + 1, 0), ("ok", monitor._RLS_TTL + 1, 1)):
            with self.subTest(status=status, age=age), \
                 patch.dict(monitor._rls_cache, {"t": time.monotonic() - age, "status": status}), \
                 patch("monitor.threading.Thread") as thread:
                monitor._rls_maybe_check()
                self.assertEqual(thread.call_count, runs)
                if runs:
                    monitor._rls_lock.release()

    def test_opening_the_update_screen_checks_after_a_minute(self):
        for age, runs in ((30, 0), (monitor._RLS_OPEN_TTL + 1, 1)):
            with patch.dict(monitor._rls_cache, {"t": time.monotonic() - age, "status": "ok"}), \
                 patch("monitor.threading.Thread") as thread:
                monitor._rls_maybe_check(monitor._RLS_OPEN_TTL)
                self.assertEqual(thread.call_count, runs)
                if runs:
                    monitor._rls_lock.release()

    def test_week_is_seven_local_days(self):
        from datetime import datetime, timedelta
        today, week = monitor._cost_window_starts()
        first = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(datetime.fromtimestamp(today), first)
        self.assertEqual(datetime.fromtimestamp(week), first - timedelta(days=6))


if __name__ == "__main__":
    unittest.main(verbosity=2)
