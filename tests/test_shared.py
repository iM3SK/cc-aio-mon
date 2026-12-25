#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit tests for shared.py — stdlib only, no pytest required.

Run:
    python -m unittest tests.test_shared
    # or directly:
    python tests/test_shared.py
"""

import sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import tests  # noqa: F401  (private temp folder: before the modules under test)

import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

import shared
from shared import (
    MAX_FILE_SIZE,
    _SID_RE,
    _sanitize,
    RESERVED_SIDS,
    C_RED,
    C_GRN,
    C_YEL,
    char_width,
    is_safe_dir,
    ensure_data_dir,
)

class TestSuiteIsolation(unittest.TestCase):

    def test_data_folder_is_private_to_the_suite(self):
        root = pathlib.Path(tests.TEST_TMP).resolve()
        for path in (shared.DATA_DIR, pathlib.Path(tempfile.gettempdir())):
            path = path.resolve()
            self.assertTrue(path == root or root in path.parents, path)


class TestSanitize(unittest.TestCase):

    def test_strips_c0_controls(self):
        self.assertEqual(_sanitize("hello\x00world\x1b"), "helloworld")

    def test_strips_c1_controls(self):
        self.assertEqual(_sanitize("abc\x80\x9fdef"), "abcdef")

    def test_preserves_normal_text(self):
        self.assertEqual(_sanitize("Hello World 123!"), "Hello World 123!")

    def test_preserves_unicode(self):
        self.assertEqual(_sanitize("ěščřžýáíé"), "ěščřžýáíé")

    def test_coerces_non_string(self):
        self.assertEqual(_sanitize(42), "42")
        self.assertEqual(_sanitize(None), "None")


# ---------------------------------------------------------------------------
# _get_terminal_width
# ---------------------------------------------------------------------------
class TestSanitizeBidi(unittest.TestCase):

    def test_strips_bidi_override(self):
        self.assertEqual(_sanitize("hello\u202eworld"), "helloworld")

    def test_strips_bidi_isolate(self):
        self.assertEqual(_sanitize("a\u2066b\u2069c"), "abc")

    def test_strips_lrm_rlm(self):
        self.assertEqual(_sanitize("a\u200eb\u200fc"), "abc")

    def test_strips_lre_rle(self):
        self.assertEqual(_sanitize("a\u202ab\u202bc"), "abc")

    def test_preserves_regular_unicode(self):
        self.assertEqual(_sanitize("café résumé"), "café résumé")


# ---------------------------------------------------------------------------
# TestFormatterEdgeCases — f_cost negative, f_tok boundary, f_dur negative
# ---------------------------------------------------------------------------
class TestReservedFiles(unittest.TestCase):

    def test_rls_in_reserved(self):
        self.assertIn("rls", RESERVED_SIDS)

    def test_stats_in_reserved(self):
        self.assertIn("stats", RESERVED_SIDS)

    def test_pulse_in_reserved(self):
        self.assertIn("pulse", RESERVED_SIDS)

    def test_reserved_is_a_set(self):
        self.assertIsInstance(RESERVED_SIDS, (set, frozenset))


# ---------------------------------------------------------------------------
# TestUpdateFlowFunctions — update.py check_repo, check_branch, fetch_remote, etc.
# ---------------------------------------------------------------------------
class TestCharWidth(unittest.TestCase):

    def test_ascii_a(self):
        self.assertEqual(char_width("a"), 1)

    def test_cjk_zhong(self):
        self.assertEqual(char_width("中"), 2)

    def test_fullwidth_A(self):
        # U+FF21 FULLWIDTH LATIN CAPITAL LETTER A
        self.assertEqual(char_width("\uff21"), 2)

    def test_emoji_does_not_crash(self):
        # Just verify it doesn't raise; result is implementation-defined
        result = char_width("\U0001f600")
        self.assertIn(result, (1, 2))


# ---------------------------------------------------------------------------
# TestIsSafeDir — shared.is_safe_dir()
# ---------------------------------------------------------------------------
class TestIsSafeDir(unittest.TestCase):

    def test_real_directory_returns_true(self):
        import pathlib
        d = pathlib.Path(tempfile.mkdtemp())
        try:
            self.assertTrue(is_safe_dir(d))
        finally:
            d.rmdir()

    def test_nonexistent_path_returns_false(self):
        import pathlib
        p = pathlib.Path(tempfile.gettempdir()) / "cc_aio_mon_nonexistent_xyz"
        self.assertFalse(is_safe_dir(p))

    def test_regular_file_returns_false(self):
        import pathlib
        with tempfile.NamedTemporaryFile(delete=False) as f:
            p = pathlib.Path(f.name)
        try:
            self.assertFalse(is_safe_dir(p))
        finally:
            p.unlink(missing_ok=True)

    def test_windows_junction_rejected_via_reparse_point_bit(self):
        """Audit P3-3: shared.py:269-274 has a Windows-only branch that
        rejects junction-style reparse points (FILE_ATTRIBUTE_REPARSE_POINT
        = 0x400). Native testing requires admin to create a junction, so
        mock sys.platform + the lstat result instead. Runs cross-platform."""
        import pathlib
        # Mock stat result: directory mode + reparse point attribute set.
        fake_st = MagicMock()
        fake_st.st_mode = 0o040000  # S_IFDIR — passes the directory check
        fake_st.st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT
        fake_path = MagicMock(spec=pathlib.Path)
        fake_path.lstat.return_value = fake_st
        with patch("shared.sys.platform", "win32"):
            self.assertFalse(shared.is_safe_dir(fake_path))

    def test_windows_real_directory_without_reparse_bit_accepted(self):
        """Complement to the junction test — same Windows branch must
        return True when the reparse-point bit is clear."""
        import pathlib
        fake_st = MagicMock()
        fake_st.st_mode = 0o040000  # S_IFDIR
        fake_st.st_file_attributes = 0  # no reparse point
        fake_path = MagicMock(spec=pathlib.Path)
        fake_path.lstat.return_value = fake_st
        with patch("shared.sys.platform", "win32"):
            self.assertTrue(shared.is_safe_dir(fake_path))


# ---------------------------------------------------------------------------
# TestEnsureDataDir — shared.ensure_data_dir()
# ---------------------------------------------------------------------------
class TestEnsureDataDir(unittest.TestCase):

    def test_new_directory_returns_true_and_exists(self):
        import pathlib, shutil
        base = pathlib.Path(tempfile.mkdtemp())
        target = base / "testdir"
        try:
            result = ensure_data_dir(target)
            self.assertTrue(result)
            self.assertTrue(target.is_dir())
        finally:
            shutil.rmtree(str(base), ignore_errors=True)

    def test_existing_directory_returns_true(self):
        import pathlib, shutil
        base = pathlib.Path(tempfile.mkdtemp())
        try:
            result1 = ensure_data_dir(base)
            result2 = ensure_data_dir(base)
            self.assertTrue(result1)
            self.assertTrue(result2)
        finally:
            shutil.rmtree(str(base), ignore_errors=True)

    def test_foreign_uid_owner_rejected(self):
        """S-P2-1: directory owned by another UID must be refused (CWE-377/732).

        Cross-platform: mocks the Unix branch via `hasattr(os, "geteuid")`
        + `os.geteuid` so the regression guard runs everywhere — Windows
        runners would silently skip the Unix branch otherwise.
        """
        import pathlib, shutil
        from unittest.mock import patch
        base = pathlib.Path(tempfile.mkdtemp())
        target = base / "foreign"
        target.mkdir()
        # Mock: pretend we are running as Unix with a *different* UID than
        # the one that owns `target` (st_uid). os.stat is real; only
        # geteuid is patched. On real Unix we'd also need sys.platform to
        # be non-win32, which is patched via sys-module attribute below.
        try:
            real_uid = target.stat().st_uid
            with patch.object(sys, "platform", "linux"), \
                 patch("os.geteuid", return_value=real_uid + 1, create=True):
                # ensure os.geteuid attribute exists on Windows test runs
                import os as _os
                if not hasattr(_os, "geteuid"):
                    _os.geteuid = lambda: real_uid + 1  # pragma: no cover
                try:
                    result = ensure_data_dir(target)
                finally:
                    if hasattr(_os, "geteuid") and _os.geteuid.__module__ == "tests.test_shared":
                        del _os.geteuid
            self.assertFalse(
                result,
                "ensure_data_dir must refuse a directory owned by another UID",
            )
        finally:
            shutil.rmtree(str(base), ignore_errors=True)


# ---------------------------------------------------------------------------
# TestSessionAutoConnect — auto-connect condition logic
# ---------------------------------------------------------------------------
class TestRunGitEnvWhitelist(unittest.TestCase):

    def _run(self, **env):
        """(argv, environment) git was started with."""
        proc = MagicMock(returncode=0)
        proc.communicate.return_value = ("", "")
        with patch("shared.subprocess.Popen", return_value=proc) as m, \
             patch("shared._GIT_BIN", shared._GIT_BIN or os.path.abspath("git")), \
             patch.dict("os.environ", env):
            shared.run_git(["status"], cwd=".", timeout=5)
        return m.call_args[0][0], m.call_args[1]["env"]

    def test_git_ssh_command_not_propagated(self):
        env = self._run(GIT_SSH_COMMAND="evil", PATH="/usr/bin")[1]
        self.assertNotIn("GIT_SSH_COMMAND", env)
        self.assertIn("PATH", env)

    def test_git_terminal_prompt_always_set(self):
        self.assertEqual(self._run(GIT_TERMINAL_PROMPT="1")[1].get("GIT_TERMINAL_PROMPT"), "0")

    def test_ssh_agent_reaches_git(self):
        # A key that only the agent holds must work for a git@ origin.
        env = self._run(SSH_AUTH_SOCK="/run/agent.1", SSH_AGENT_PID="1")[1]
        self.assertEqual(env.get("SSH_AUTH_SOCK"), "/run/agent.1")

    def test_git_binary_resolved_to_absolute_path(self):
        # SEC (PATH injection): argv[0] must be the import-time absolute
        # resolution, not a bare "git" re-resolved per call (on Windows
        # CreateProcess would even consult the CWD).
        self.assertTrue(os.path.isabs(self._run()[0][0]))


class TestRunGitTimeout(unittest.TestCase):
    """The limit holds although a child of git keeps the output pipe open."""

    def test_ends_within_the_limit_with_a_hanging_child(self):
        # Stands in for git: starts a child that inherits stdout and waits, as
        # git-remote-https does with a server that never answers.
        child = "import time; time.sleep(30)"
        code = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]).wait()"
        real = subprocess.Popen
        if sys.platform != "win32":  # git ends its children itself on SIGTERM
            code = ("import signal, subprocess, sys; "
                    f"p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
                    "signal.signal(signal.SIGTERM, lambda *a: (p.kill(), sys.exit(1))); p.wait()")

        def popen(argv, **kw):
            if argv[:1] == ["fake-git"]:
                kw.pop("env", None)
                argv = [sys.executable, "-c", code]
            return real(argv, **kw)

        t0 = time.monotonic()
        with patch("shared._GIT_BIN", "fake-git"), patch("shared.subprocess.Popen", side_effect=popen):
            with self.assertRaises(subprocess.TimeoutExpired):
                shared.run_git(["fetch"], cwd=".", timeout=1)
        self.assertLess(time.monotonic() - t0, 12)

    def test_kill_tree_uses_absolute_taskkill_on_windows(self):
        with patch("shared.sys.platform", "win32"), patch("shared.subprocess.run") as run, \
             patch.dict("os.environ", {"SystemRoot": r"C:\Windows"}):
            shared.kill_process_tree(MagicMock(pid=4242))
        # os.path.join uses "/" when the test runs on Linux/macOS.
        argv0 = run.call_args[0][0][0].replace("/", "\\").lower()
        self.assertEqual(argv0, r"c:\windows\system32\taskkill.exe")


class TestNumRejectsOverflowAndNonFinite(unittest.TestCase):
    """A huge integer or inf/nan in Claude Code JSON or a transcript must fall
    back to the default instead of raising OverflowError downstream."""

    def test_huge_integer_returns_default(self):
        self.assertEqual(shared._num(10 ** 400, 7), 7)
        self.assertEqual(shared._num(json.loads("1" + "0" * 400)), 0)

    def test_non_finite_values_return_default(self):
        for v in (float("inf"), float("-inf"), float("nan"), "1e999", "nan"):
            self.assertEqual(shared._num(v, 3), 3, v)

    def test_regular_values_unchanged(self):
        self.assertEqual(shared._num("2.5"), 2.5)
        self.assertEqual(shared._num(42), 42.0)
        self.assertEqual(shared._num(None, 1), 1)
        self.assertEqual(shared._num("x", 1), 1)

    def test_int_of_num_never_raises(self):
        for v in (10 ** 400, "1e999", float("nan")):
            int(shared._num(v))


class TestWhichAbs(unittest.TestCase):
    """PATH injection: an executable in the current directory must
    not shadow the one on PATH (shutil.which on Windows checks CWD first)."""

    def _make_exe(self, folder, name):
        fname = name + (".exe" if sys.platform == "win32" else "")
        p = os.path.join(folder, fname)
        with open(p, "wb") as fh:
            fh.write(b"#!/bin/sh\n")
        os.chmod(p, 0o700)
        return p

    def test_current_directory_is_not_searched(self):
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as cwd_dir, \
             tempfile.TemporaryDirectory() as path_dir:
            self._make_exe(cwd_dir, "fakegit")
            on_path = self._make_exe(path_dir, "fakegit")
            old = os.getcwd()
            os.chdir(cwd_dir)
            try:
                with _patch.dict("os.environ", {"PATH": path_dir}):
                    found = shared.which_abs("fakegit")
            finally:
                os.chdir(old)
        self.assertEqual(os.path.normcase(found), os.path.normcase(on_path))

    def test_relative_and_empty_path_entries_are_skipped(self):
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as cwd_dir:
            self._make_exe(cwd_dir, "fakegit")
            old = os.getcwd()
            os.chdir(cwd_dir)
            try:
                with _patch.dict("os.environ",
                                 {"PATH": os.pathsep.join(["", ".", "sub"])}):
                    found = shared.which_abs("fakegit")
            finally:
                os.chdir(old)
        self.assertIsNone(found)

    def test_missing_executable_returns_none(self):
        from unittest.mock import patch as _patch
        with tempfile.TemporaryDirectory() as path_dir:
            with _patch.dict("os.environ", {"PATH": path_dir}):
                self.assertIsNone(shared.which_abs("no-such-tool-xyz"))


# ---------------------------------------------------------------------------
# Security: self-update origin pinning
# ---------------------------------------------------------------------------
class TestVerifyOriginRemote(unittest.TestCase):

    @staticmethod
    def _cp(rc=0, out=""):
        import subprocess as _sp
        return _sp.CompletedProcess(["git"], rc, stdout=out, stderr="")

    def test_canonical_urls_pass(self):
        for url in ("https://github.com/iM3SK/cc-aio-mon",
                    "https://github.com/iM3SK/cc-aio-mon.git",
                    "git@github.com:iM3SK/cc-aio-mon.git",
                    "ssh://git@github.com/iM3SK/cc-aio-mon"):
            with patch("shared.run_git", return_value=self._cp(out=url + "\n")):
                self.assertIsNone(shared.verify_origin_remote(pathlib.Path(".")), url)

    def test_foreign_url_rejected(self):
        with patch("shared.run_git",
                   return_value=self._cp(out="https://github.com/evil/cc-aio-mon\n")):
            problem = shared.verify_origin_remote(pathlib.Path("."))
            self.assertIsNotNone(problem)
            self.assertIn("evil", problem)

    def _problem(self, url, **env):
        with patch("shared.run_git", return_value=self._cp(out=url + "\n")), \
             patch.dict(os.environ, env):
            return shared.verify_origin_remote(pathlib.Path("."))

    def test_similar_urls_rejected(self):
        for url in ("https://github.com/iM3SK/cc-aio-mon-evil",
                    "https://github.com/iM3SK/cc-aio-mon.git.evil.example",
                    "https://github.com/iM3SK/cc-aio-mon/evil",
                    "https://github.com.evil.example/iM3SK/cc-aio-mon",
                    "https://evil.example/iM3SK/cc-aio-mon",
                    "https://evil.example/github.com/iM3SK/cc-aio-mon",
                    "https://evil.example/https://github.com/iM3SK/cc-aio-mon",
                    "git@evil.example:iM3SK/cc-aio-mon.git",
                    "http://github.com/iM3SK/cc-aio-mon",
                    "file:///github.com/iM3SK/cc-aio-mon",
                    "https://github.com/iM3SK/cc-aio-mon\nx"):
            self.assertIn("unexpected origin URL", self._problem(url) or "", url)

    def test_override_must_be_https_or_ssh(self):
        # Even when origin matches it exactly.
        for url in ("http://example.com/f.git", "file:///tmp/f", "ext::sh -c evil", "/tmp/f"):
            self.assertIn("must be an https or ssh", self._problem(url, CC_AIO_MON_REMOTE=url) or "", url)

    def test_credentials_never_reach_the_message(self):
        secret = "hunter2fixture"
        for url, env in (
            (f"https://user:{secret}@example.com/x.git", {}),
            (f"https://{secret}@example.com/x.git", {}),
            (f"https://example.com/x.git?token={secret}", {}),
            ("https://example.com/x.git", {"CC_AIO_MON_REMOTE": f"https://{secret}@example.com/y.git"}),
            (f"https://{secret}@example.com/x.git", {"CC_AIO_MON_REMOTE": "https://example.com/y.git"}),
            ("x", {"CC_AIO_MON_REMOTE": f"http://{secret}@example.com/y.git"}),
        ):
            problem = self._problem(url, **env)
            self.assertNotIn(secret, problem)
            self.assertIn("example.com", problem)

    def test_missing_origin_rejected(self):
        with patch("shared.run_git", return_value=self._cp(rc=2)):
            self.assertIsNotNone(shared.verify_origin_remote(pathlib.Path(".")))

    def test_override_env_exact_match(self):
        url = "https://example.com/fork/cc-aio-mon.git"
        with patch("shared.run_git", return_value=self._cp(out=url + "\n")):
            with patch.dict(os.environ, {"CC_AIO_MON_REMOTE": url}):
                self.assertIsNone(shared.verify_origin_remote(pathlib.Path(".")))
            with patch.dict(os.environ,
                            {"CC_AIO_MON_REMOTE": "https://example.com/other.git"}):
                self.assertIsNotNone(shared.verify_origin_remote(pathlib.Path(".")))


# ---------------------------------------------------------------------------
# lock_file_handle / unlock_file_handle (statusline history append/trim lock)
# ---------------------------------------------------------------------------
class TestLockFileHandle(unittest.TestCase):

    def test_lock_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            lockf = pathlib.Path(td) / "x.jsonl.lock"
            with open(lockf, "a", encoding="utf-8") as fh:
                self.assertTrue(shared.lock_file_handle(fh))
                shared.unlock_file_handle(fh)  # must not raise


# ---------------------------------------------------------------------------
# Security: pre-push hook scans new branch tips
# ---------------------------------------------------------------------------
class TestSidWindowsReservedRejected(unittest.TestCase):
    """Prevents CON.json / PRN.jsonl / AUX.json from being created on Windows
    (would open the console/printer device instead of a file)."""

    def test_core_device_names_rejected_uppercase(self):
        for name in ("CON", "PRN", "AUX", "NUL"):
            with self.subTest(name=name):
                self.assertIsNone(_SID_RE.match(name))

    def test_core_device_names_rejected_lowercase(self):
        for name in ("con", "prn", "aux", "nul"):
            with self.subTest(name=name):
                self.assertIsNone(_SID_RE.match(name))

    def test_core_device_names_rejected_mixed_case(self):
        for name in ("Con", "cOn", "Nul", "Aux"):
            with self.subTest(name=name):
                self.assertIsNone(_SID_RE.match(name))

    def test_com_lpt_ports_rejected(self):
        for i in range(10):
            for prefix in ("COM", "LPT", "com", "lpt"):
                name = f"{prefix}{i}"
                with self.subTest(name=name):
                    self.assertIsNone(_SID_RE.match(name))

    def test_conrad_as_prefix_allowed(self):
        """CON at start of longer name must still be valid."""
        self.assertIsNotNone(_SID_RE.match("Conrad"))
        self.assertIsNotNone(_SID_RE.match("console"))
        self.assertIsNotNone(_SID_RE.match("congress"))

    def test_com10_allowed(self):
        """COM10 is not a reserved device name (only COM0-9)."""
        self.assertIsNotNone(_SID_RE.match("COM10"))
        self.assertIsNotNone(_SID_RE.match("LPT99"))

    def test_normal_session_ids_still_allowed(self):
        for sid in ("abc123-def456", "session_01", "a-b-c-d", "x" * 128):
            with self.subTest(sid=sid):
                self.assertIsNotNone(_SID_RE.match(sid))


# ---------------------------------------------------------------------------
# Regression: _rls_check_worker uses shared.run_git
# ---------------------------------------------------------------------------
class TestSafeRead(unittest.TestCase):
    """shared.safe_read: bounded file read. Core of v1.10.2 TOCTOU hardening."""

    def test_returns_bytes_on_small_file(self):
        with tempfile.NamedTemporaryFile(delete=False, mode="wb") as f:
            f.write(b"hello")
            p = f.name
        try:
            self.assertEqual(shared.safe_read(p, 100), b"hello")
        finally:
            os.unlink(p)

    def test_returns_none_when_over_cap(self):
        with tempfile.NamedTemporaryFile(delete=False, mode="wb") as f:
            f.write(b"x" * 100)
            p = f.name
        try:
            # Cap 50, file has 100 bytes → must return None
            self.assertIsNone(shared.safe_read(p, 50))
        finally:
            os.unlink(p)

    def test_returns_none_on_missing_file(self):
        self.assertIsNone(shared.safe_read("/nonexistent/path/xyz", 100))

    def test_reads_exactly_at_cap(self):
        with tempfile.NamedTemporaryFile(delete=False, mode="wb") as f:
            f.write(b"x" * 100)
            p = f.name
        try:
            # Cap exactly matches size → pass
            self.assertEqual(shared.safe_read(p, 100), b"x" * 100)
        finally:
            os.unlink(p)

    def test_returns_none_on_permission_error(self):
        """An unreadable existing file (any OSError, not just missing)
        must return None — caller treats the read as a failed datapoint
        rather than propagating an exception into the render path."""
        with patch("builtins.open", side_effect=PermissionError("denied")):
            self.assertIsNone(shared.safe_read("any/path", 100))


class TestVersionSingleSourceOfTruth(unittest.TestCase):
    """I-1: VERSION lives in shared.py; monitor + pulse import from there."""

    def test_shared_version_is_string(self):
        self.assertIsInstance(shared.VERSION, str)
        self.assertRegex(shared.VERSION, r"^\d+\.\d+\.\d+$")

    def test_monitor_version_matches_shared(self):
        import monitor as _m
        self.assertEqual(_m.VERSION, shared.VERSION)

    def test_pulse_user_agent_uses_shared_version(self):
        import pulse as _p
        self.assertIn(shared.VERSION, _p.USER_AGENT,
                      f"pulse.USER_AGENT must embed shared.VERSION, got {_p.USER_AGENT!r}")


class TestParseAheadBehind(unittest.TestCase):
    """shared.parse_ahead_behind — parses git rev-list --left-right --count output."""

    def test_valid_input_returns_tuple(self):
        from shared import parse_ahead_behind
        ahead, behind = parse_ahead_behind("3 5")
        self.assertEqual(ahead, 3)
        self.assertEqual(behind, 5)

    def test_zero_values(self):
        from shared import parse_ahead_behind
        ahead, behind = parse_ahead_behind("0 0")
        self.assertEqual(ahead, 0)
        self.assertEqual(behind, 0)

    def test_empty_string_raises_value_error(self):
        from shared import parse_ahead_behind
        with self.assertRaises(ValueError):
            parse_ahead_behind("")

    def test_single_token_raises_value_error(self):
        from shared import parse_ahead_behind
        with self.assertRaises(ValueError):
            parse_ahead_behind("1")

    def test_non_integer_tokens_raise_value_error(self):
        from shared import parse_ahead_behind
        with self.assertRaises(ValueError):
            parse_ahead_behind("abc def")

    def test_three_tokens_raises_value_error(self):
        from shared import parse_ahead_behind
        with self.assertRaises(ValueError):
            parse_ahead_behind("1 2 3")

    def test_tab_separated_valid(self):
        # Real git output uses tab separator — split() handles both space and tab.
        from shared import parse_ahead_behind
        ahead, behind = parse_ahead_behind("3\t5")
        self.assertEqual((ahead, behind), (3, 5))

    def test_negative_integer_rejected(self):
        from shared import parse_ahead_behind
        with self.assertRaises(ValueError):
            parse_ahead_behind("-3\t5")


class TestAcquireSingletonLock(unittest.TestCase):
    """shared.acquire_singleton_lock — exclusive non-blocking file lock."""

    def test_happy_path_returns_handle_and_writes_pid(self):
        from shared import acquire_singleton_lock
        with tempfile.TemporaryDirectory() as d:
            lock_path = pathlib.Path(d) / "monitor.lock"
            fh = acquire_singleton_lock(lock_path)
            try:
                self.assertIsNotNone(fh, "lock acquire should succeed on fresh path")
                # PID written into the lock file — read via the open handle
                # (Windows msvcrt.locking holds a byte-range lock; re-opening the
                # same path would trigger a sharing violation on some Python builds).
                fh.seek(0)
                content = fh.read()
                self.assertEqual(content.strip(), str(os.getpid()))
            finally:
                if fh is not None:
                    fh.close()

    def test_contention_second_acquire_returns_none(self):
        from shared import acquire_singleton_lock
        with tempfile.TemporaryDirectory() as d:
            lock_path = pathlib.Path(d) / "monitor.lock"
            fh1 = acquire_singleton_lock(lock_path)
            try:
                self.assertIsNotNone(fh1, "first acquire must succeed")
                fh2 = acquire_singleton_lock(lock_path)
                self.assertIsNone(fh2, "second acquire on held lock must return None")
                if fh2 is not None:
                    fh2.close()
            finally:
                if fh1 is not None:
                    fh1.close()

    def test_missing_parent_dir_returns_none(self):
        from shared import acquire_singleton_lock
        # Use a path whose parent does not exist — open() must fail → None
        lock_path = pathlib.Path(tempfile.gettempdir()) / "cc_aio_nonexistent_xyz" / "monitor.lock"
        result = acquire_singleton_lock(lock_path)
        self.assertIsNone(result)
        if result is not None:
            result.close()

    def test_contention_across_processes(self):
        """A separate OS process must not acquire a lock another process holds.
        This is the real update.py-vs-monitor.py mutual exclusion guarantee
        (CI-M-2) — the same-process test above cannot prove it because both
        acquires share one interpreter. Spawns a child that tries to acquire."""
        import subprocess
        import sys
        from shared import acquire_singleton_lock
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as d:
            lock_path = pathlib.Path(d) / "monitor.lock"
            child = (
                "import sys; sys.path.insert(0, %r);"
                "from shared import acquire_singleton_lock;"
                "fh = acquire_singleton_lock(%r);"
                "print('ACQUIRED' if fh is not None else 'NONE')"
                % (str(repo_root), str(lock_path))
            )
            # 1) Parent holds the lock → a child process must fail to acquire it.
            fh1 = acquire_singleton_lock(lock_path)
            try:
                self.assertIsNotNone(fh1, "parent acquire must succeed")
                r = subprocess.run(
                    [sys.executable, "-c", child],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(
                    r.stdout.strip(), "NONE",
                    f"child must NOT acquire a held lock (stderr: {r.stderr})",
                )
            finally:
                if fh1 is not None:
                    fh1.close()
            # 2) Once the parent releases, a fresh child process CAN acquire it.
            r2 = subprocess.run(
                [sys.executable, "-c", child],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(
                r2.stdout.strip(), "ACQUIRED",
                f"child must acquire a free lock (stderr: {r2.stderr})",
            )


class TestRotateCrashLog(unittest.TestCase):
    """shared.rotate_crash_log — rotates oversized crash logs."""

    def test_small_file_not_rotated(self):
        from shared import rotate_crash_log, MAX_FILE_SIZE
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            f.write(b"x" * 10)
            p = pathlib.Path(f.name)
        try:
            rotate_crash_log(p, max_bytes=MAX_FILE_SIZE)
            # Original must still exist unchanged
            self.assertTrue(p.exists())
            backup = p.with_suffix(p.suffix + ".1")
            self.assertFalse(backup.exists())
        finally:
            p.unlink(missing_ok=True)

    def test_large_file_rotates_to_dot_one(self):
        from shared import rotate_crash_log
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            f.write(b"y" * 200)
            p = pathlib.Path(f.name)
        backup = p.with_suffix(p.suffix + ".1")
        try:
            rotate_crash_log(p, max_bytes=50)
            self.assertFalse(p.exists(), "original must be gone after rotation")
            self.assertTrue(backup.exists(), ".1 backup must exist")
            self.assertEqual(backup.read_bytes(), b"y" * 200)
        finally:
            p.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)

    def test_existing_dot_one_dropped_before_rotate(self):
        from shared import rotate_crash_log
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            f.write(b"new" * 100)
            p = pathlib.Path(f.name)
        backup = p.with_suffix(p.suffix + ".1")
        backup.write_bytes(b"old")
        try:
            rotate_crash_log(p, max_bytes=50)
            self.assertTrue(backup.exists())
            # old .1 content replaced by new
            self.assertEqual(backup.read_bytes(), b"new" * 100)
        finally:
            p.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)

    def test_missing_path_silent_no_op(self):
        from shared import rotate_crash_log
        nonexistent = pathlib.Path(tempfile.gettempdir()) / "cc_aio_rotate_nonexist_xyz.log"
        # Must not raise
        rotate_crash_log(nonexistent, max_bytes=100)

    def test_always_rotates_small_file(self):
        """always=True must rotate even when file is well under max_bytes.
        Guards against two-crashes-in-quick-succession losing first traceback."""
        from shared import rotate_crash_log, MAX_FILE_SIZE
        with tempfile.NamedTemporaryFile(delete=False, suffix=".log") as f:
            f.write(b"first crash traceback")
            p = pathlib.Path(f.name)
        backup = p.with_suffix(p.suffix + ".1")
        try:
            rotate_crash_log(p, max_bytes=MAX_FILE_SIZE, always=True)
            self.assertFalse(p.exists(), "original must be gone after always-rotate")
            self.assertTrue(backup.exists(), ".1 backup must exist")
            self.assertEqual(backup.read_bytes(), b"first crash traceback")
        finally:
            p.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)

    def test_always_no_op_when_path_missing(self):
        """always=True must not raise when the source path does not exist."""
        from shared import rotate_crash_log
        nonexistent = pathlib.Path(tempfile.gettempdir()) / "cc_aio_rotate_always_nonexist_xyz.log"
        rotate_crash_log(nonexistent, always=True)
        self.assertFalse(nonexistent.exists())


class TestPyFilesSingleSourceOfTruth(unittest.TestCase):
    """I-2: PY_FILES in shared.py is the single source of truth for syntax-check list."""

    def test_shared_py_files_contains_all_modules(self):
        expected = {"monitor.py", "statusline.py", "shared.py", "pulse.py", "update.py", "transcripts.py"}
        self.assertEqual(set(shared.PY_FILES), expected)

    def test_update_uses_shared_py_files(self):
        import update as _u
        src = pathlib.Path(_u.__file__).read_text(encoding="utf-8")
        # Must import PY_FILES from shared AND delegate the syntax-check
        # iteration to the shared helper — no parallel loop in update.py.
        self.assertIn("PY_FILES", src)
        self.assertIn("check_syntax_after_pull", src)
        self.assertNotIn("for f in PY_FILES", src)

    def test_monitor_uses_shared_py_files(self):
        # monitor needs no PY_FILES import: it delegates the whole post-pull
        # check (and so the file list) to shared.check_syntax_after_pull.
        import monitor as _m
        src = pathlib.Path(_m.__file__).read_text(encoding="utf-8")
        self.assertIn("check_syntax_after_pull", src)
        self.assertNotIn("for f in PY_FILES", src)

    def test_shared_owns_py_files_iteration(self):
        """The actual PY_FILES loop lives exactly once — in shared.py."""
        src = pathlib.Path(shared.__file__).read_text(encoding="utf-8")
        self.assertIn("for f in py_files", src)


class TestLoadHistory(unittest.TestCase):
    """Regression guards for shared.load_history defensive branches."""

    def test_reserved_sid_returns_empty(self):
        """RESERVED_SIDS (rls/stats/pulse) must not be readable via session
        history API — prevents monitor from misinterpreting internal JSONL
        files as session history. shared.py:142."""
        for sid in RESERVED_SIDS:
            with self.subTest(sid=sid):
                self.assertEqual(shared.load_history(sid), [])

    def test_binary_garbage_returns_empty(self):
        """Binary garbage in a .jsonl file must be tolerated (return []),
        not raise. shared.py:151 UnicodeDecodeError branch."""
        with tempfile.TemporaryDirectory() as td:
            dd = pathlib.Path(td)
            sid = "binsession"
            (dd / f"{sid}.jsonl").write_bytes(
                b"\xff\xfe\x00\x01binary\x80garbage\xc3\x28\xa0"
            )
            self.assertEqual(shared.load_history(sid, data_dir=dd), [])

    def test_load_history_with_lock_returns_records(self):
        """F-05 RACE-002: load_history must return parsed entries even when the
        advisory .jsonl.lock sidecar is present and acquired successfully."""
        with tempfile.TemporaryDirectory() as td:
            dd = pathlib.Path(td)
            sid = "locksession"
            entry = {"t": 1_700_000_060, "cost": {"total_cost_usd": 0.5},
                     "context_window": {"used_percentage": 10.0}}
            import json as _json
            (dd / f"{sid}.jsonl").write_text(_json.dumps(entry) + "\n", encoding="utf-8")
            result = shared.load_history(sid, n=10, data_dir=dd)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].get("t"), 1_700_000_060)

    def test_load_history_lock_failure_still_returns_records(self):
        """F-05 RACE-002: if lock acquisition fails (OSError), load_history
        must degrade gracefully — still read and return the JSONL entries."""
        with tempfile.TemporaryDirectory() as td:
            dd = pathlib.Path(td)
            sid = "lockfailsession"
            import json as _json
            entry = {"t": 1_700_000_120, "cost": {"total_cost_usd": 1.0},
                     "context_window": {"used_percentage": 20.0}}
            (dd / f"{sid}.jsonl").write_text(_json.dumps(entry) + "\n", encoding="utf-8")
            # Simulate lock_file_handle always failing.
            with patch.object(shared, "lock_file_handle", return_value=False):
                result = shared.load_history(sid, n=10, data_dir=dd)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].get("t"), 1_700_000_120)


class TestEnvPct(unittest.TestCase):
    """Audit P1-8: _env_pct is the SSoT for WARN_PCT / CRIT_PCT parsing.
    Its 4 input classes (valid float, empty string, invalid string, missing
    var) had no direct unit tests — only implicit coverage via WARN_PCT
    module-init."""

    def test_valid_float_parsed(self):
        with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": "65.5"}):
            self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 65.5)

    def test_empty_string_uses_default(self):
        with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": ""}):
            self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 50.0)

    def test_invalid_string_uses_default(self):
        with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": "notanumber"}):
            self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 50.0)

    def test_missing_uses_default(self):
        # Remove the var for the assertion, then restore whatever was there
        # so test order can't leak state between tests.
        prev = os.environ.pop("CLAUDE_STATUS_TESTVAR", None)
        try:
            self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 50.0)
        finally:
            if prev is not None:
                os.environ["CLAUDE_STATUS_TESTVAR"] = prev

    def test_integer_string_parsed(self):
        with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": "80"}):
            self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 80.0)

    def test_non_finite_and_out_of_range_use_default(self):
        # nan would disable the threshold (pct >= nan is always False).
        for raw in ("nan", "inf", "-inf", "-1", "100.5", "1e400"):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": raw}):
                    self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), 50.0)

    def test_range_bounds_accepted(self):
        for raw, want in (("0", 0.0), ("100", 100.0)):
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"CLAUDE_STATUS_TESTVAR": raw}):
                    self.assertEqual(shared._env_pct("CLAUDE_STATUS_TESTVAR", 50.0), want)


class TestEnsureUtf8Stdout(unittest.TestCase):
    """Audit P1-9: ensure_utf8_stdout is called by every entry point
    (statusline/monitor/update) — silent failure would tank glyph rendering
    on Windows. No direct test prior to v1.11.2."""

    def test_utf8_stdout_is_no_op(self):
        """If sys.stdout encoding is already utf-8, do not reassign stdout."""
        fake_stdout = MagicMock()
        fake_stdout.encoding = "utf-8"
        with patch("shared.sys.stdout", fake_stdout):
            shared.ensure_utf8_stdout()
        # When the encoding is already utf-8, the function must not flush
        # nor swap sys.stdout — the MagicMock would record .flush() / .fileno()
        # if it tried to.
        fake_stdout.flush.assert_not_called()
        fake_stdout.fileno.assert_not_called()

    def test_non_utf8_stdout_triggers_reassign(self):
        """cp1250 (Windows legacy) must trigger flush + reopen as utf-8."""
        fake_stdout = MagicMock()
        fake_stdout.encoding = "cp1250"
        fake_stdout.fileno.return_value = 1  # stdout fd
        # We patch `open` at the shared module level so we capture the call
        # without actually reopening real fd 1.
        with patch("shared.sys.stdout", fake_stdout), \
             patch("shared.open", create=True) as mock_open:
            mock_open.return_value = MagicMock()
            shared.ensure_utf8_stdout()
        fake_stdout.flush.assert_called_once()
        mock_open.assert_called_once()
        # Inspect the kwargs to confirm utf-8 + errors=replace + closefd=False
        _, kwargs = mock_open.call_args
        self.assertEqual(kwargs.get("encoding"), "utf-8")
        self.assertEqual(kwargs.get("errors"), "replace")
        self.assertFalse(kwargs.get("closefd"))


class TestAcquireSingletonLockCrossPlatform(unittest.TestCase):
    """Audit P1-7: the Windows (msvcrt) and Unix (fcntl) branches of
    acquire_singleton_lock are only exercised on the runner's actual
    platform. Mock the opposite branch so both code paths are covered
    on a single OS."""

    def test_unix_path_via_mock(self):
        """Force sys.platform != 'win32' and verify fcntl.flock is called."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = pathlib.Path(td) / "x.lock"
            mock_fcntl = MagicMock()
            mock_fcntl.LOCK_EX = 2
            mock_fcntl.LOCK_NB = 4
            with patch("shared.sys.platform", "linux"), \
                 patch.object(shared, "fcntl", mock_fcntl, create=True):
                fh = shared.acquire_singleton_lock(lock_path)
            self.assertIsNotNone(fh)
            mock_fcntl.flock.assert_called_once()
            # Cleanup: close handle so the temp dir teardown can unlink.
            try:
                fh.close()
            except OSError:
                pass

    def test_windows_path_via_mock(self):
        """Force sys.platform == 'win32' and verify msvcrt.locking is called."""
        with tempfile.TemporaryDirectory() as td:
            lock_path = pathlib.Path(td) / "y.lock"
            mock_msvcrt = MagicMock()
            mock_msvcrt.LK_NBLCK = 1
            with patch("shared.sys.platform", "win32"), \
                 patch.object(shared, "msvcrt", mock_msvcrt, create=True):
                fh = shared.acquire_singleton_lock(lock_path)
            self.assertIsNotNone(fh)
            mock_msvcrt.locking.assert_called_once()
            try:
                fh.close()
            except OSError:
                pass


class TestExtractChangelogEntry(unittest.TestCase):
    """Direct unit tests for shared.extract_changelog_entry. Previously
    covered only indirectly via test_update (TestUpdate / TestGetRemoteChangelogPreview)."""

    def test_extracts_middle_entry(self):
        text = (
            "## v1.2.0\n"
            "feat: middle\n"
            "\n"
            "## v1.1.0\n"
            "fix: old\n"
        )
        out = shared.extract_changelog_entry(text, "1.2.0")
        self.assertIn("## v1.2.0", out)
        self.assertIn("feat: middle", out)
        self.assertNotIn("v1.1.0", out)

    def test_extracts_last_entry_at_eof(self):
        """Final entry has no following '## v' — pattern must anchor on \\Z."""
        text = "## v0.9.0\nfeat: trailing\n"
        out = shared.extract_changelog_entry(text, "0.9.0")
        self.assertIn("feat: trailing", out)
        self.assertTrue(out.startswith("## v0.9.0"))

    def test_missing_version_returns_empty_string(self):
        text = "## v1.0.0\nfeat: only\n"
        self.assertEqual(shared.extract_changelog_entry(text, "9.9.9"), "")

    def test_empty_input_returns_empty_string(self):
        self.assertEqual(shared.extract_changelog_entry("", "1.0.0"), "")

    def test_max_lines_truncates(self):
        body = "\n".join(f"line {i}" for i in range(20))
        text = f"## v2.0.0\n{body}\n"
        out = shared.extract_changelog_entry(text, "2.0.0", max_lines=5)
        self.assertEqual(len(out.splitlines()), 5)

    def test_version_with_regex_metachars_is_escaped(self):
        """Versions like 1.0.0+build.1 contain regex metachars — re.escape
        must prevent them from acting as the regex's '.' wildcard."""
        text = "## v1.0.0+build.1\nfeat: a\n\n## v1X0X0PbuildX1\nfeat: b\n"
        out = shared.extract_changelog_entry(text, "1.0.0+build.1")
        self.assertIn("feat: a", out)
        self.assertNotIn("feat: b", out)


class TestContextSuffixHelpers(unittest.TestCase):
    """Direct unit tests for shared.strip_context_suffix and
    compact_context_suffix. Previously only covered implicitly through
    statusline rendering tests."""

    def test_strip_removes_1m_context(self):
        self.assertEqual(shared.strip_context_suffix("Opus 4.7 (1M context)"), "Opus 4.7")

    def test_strip_removes_200k_context(self):
        self.assertEqual(shared.strip_context_suffix("Sonnet 4.6 (200k context)"), "Sonnet 4.6")

    def test_strip_no_suffix_unchanged(self):
        self.assertEqual(shared.strip_context_suffix("Opus 4.7"), "Opus 4.7")

    def test_strip_empty_input(self):
        self.assertEqual(shared.strip_context_suffix(""), "")

    def test_compact_inlines_1m(self):
        self.assertEqual(shared.compact_context_suffix("Opus 4.7 (1M context)"), "Opus 4.7 1M")

    def test_compact_inlines_200k(self):
        self.assertEqual(shared.compact_context_suffix("Sonnet 4.6 (200k context)"), "Sonnet 4.6 200k")

    def test_compact_no_suffix_unchanged(self):
        self.assertEqual(shared.compact_context_suffix("Opus 4.7"), "Opus 4.7")

    def test_compact_empty_input(self):
        self.assertEqual(shared.compact_context_suffix(""), "")

    def test_badge_1m(self):
        self.assertEqual(
            shared.badge_context_suffix("Opus 4.7 (1M context)"), "Opus 4.7 (1M CTX)")

    def test_badge_generalises_beyond_1m(self):
        # The old dashboard literal only matched "(1M context)"; the helper must
        # also compact other units so a future 200k suffix isn't left verbose.
        self.assertEqual(
            shared.badge_context_suffix("Sonnet 4.6 (200k context)"),
            "Sonnet 4.6 (200k CTX)")

    def test_badge_no_suffix_unchanged(self):
        self.assertEqual(shared.badge_context_suffix("Opus 4.7"), "Opus 4.7")

    def test_badge_empty_input(self):
        self.assertEqual(shared.badge_context_suffix(""), "")


class TestHistoryReadersHardening(unittest.TestCase):
    """F-035: oversized history, huge timestamps and newer-schema records."""

    _T = 1_700_000_000.0

    def test_calc_rates_huge_or_non_finite_t_does_not_raise(self):
        for bad in (10 ** 400, float("inf"), float("nan"), "1e999"):
            with self.subTest(bad=repr(bad)[:12]):
                hist = [{"t": self._T, "cost": {"total_cost_usd": 1.0}},
                        {"t": bad, "cost": {"total_cost_usd": 2.0}}]
                self.assertEqual(shared.calc_rates(hist), (None, None))

    def test_read_tail_small_and_large_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "h.jsonl"
            p.write_bytes(b"a\nbb\nccc\n")
            self.assertEqual(shared.read_tail(p, 100), b"a\nbb\nccc\n")
            # Last 6 bytes are "b\nccc\n": the partial "b" line is dropped.
            self.assertEqual(shared.read_tail(p, 6), b"ccc\n")
            self.assertIsNone(shared.read_tail(pathlib.Path(td) / "missing", 10))

    def test_load_history_over_read_cap_returns_newest_lines(self):
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            dd = pathlib.Path(td)
            sid = "bigsession"
            pad = "x" * 3000  # ~3 KiB lines: 800 of them exceed HISTORY_READ_MAX
            lines = [_json.dumps({"t": self._T + i, "pad": pad}) for i in range(800)]
            data = "\n".join(lines) + "\n"
            self.assertGreater(len(data), shared.HISTORY_READ_MAX)
            (dd / f"{sid}.jsonl").write_text(data, encoding="utf-8")
            result = shared.load_history(sid, n=5, data_dir=dd)
            self.assertEqual([e["t"] for e in result], [self._T + i for i in range(795, 800)])

    def test_load_history_skips_newer_schema_lines(self):
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            dd = pathlib.Path(td)
            sid = "schemasession"
            rows = [{"t": self._T, "_schema_version": shared.SCHEMA_VERSION},
                    {"t": self._T + 1, "_schema_version": shared.SCHEMA_VERSION + 1},
                    {"t": self._T + 2}]
            (dd / f"{sid}.jsonl").write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            result = shared.load_history(sid, n=10, data_dir=dd)
            self.assertEqual([e["t"] for e in result], [self._T, self._T + 2])

    def test_schema_readable(self):
        self.assertTrue(shared.schema_readable({}))
        self.assertTrue(shared.schema_readable({"_schema_version": shared.SCHEMA_VERSION}))
        self.assertTrue(shared.schema_readable({"_schema_version": "9"}))
        self.assertFalse(shared.schema_readable({"_schema_version": shared.SCHEMA_VERSION + 1}))


class TestCalcRatesOrdering(unittest.TestCase):
    """#1c: calc_rates must order history by time before reading endpoints, so
    a clock-skew-scrambled history doesn't silently compute the rate over the
    wrong interval."""

    def _mk(self, t, cost, ctx):
        return {"t": t, "cost": {"total_cost_usd": cost},
                "context_window": {"used_percentage": ctx}}

    # Epochs above MIN_EPOCH (2020-01-01) so calc_rates doesn't reject them.
    _T = 1_700_000_000.0

    def test_scrambled_history_matches_sorted(self):
        ordered = [self._mk(self._T, 1.0, 10.0),
                   self._mk(self._T + 60, 2.0, 20.0),
                   self._mk(self._T + 120, 4.0, 40.0)]
        scrambled = [ordered[2], ordered[0], ordered[1]]
        result = shared.calc_rates(scrambled)
        self.assertEqual(result, shared.calc_rates(ordered))
        self.assertIsNotNone(result[0])  # guard: a real rate, not a trivial None==None

    def test_endpoints_use_true_min_max_time(self):
        # Span 120s, cost 1->4 ($3 over 2 min = $1.5/min), ctx 10->40 (15%/min).
        scrambled = [self._mk(self._T + 120, 4.0, 40.0),
                     self._mk(self._T, 1.0, 10.0),
                     self._mk(self._T + 60, 2.0, 20.0)]
        brn, ctr = shared.calc_rates(scrambled)
        self.assertAlmostEqual(brn, 1.5, places=4)
        self.assertAlmostEqual(ctr, 15.0, places=4)

    def test_ctr_counts_from_the_last_context_reset(self):
        # 70 -> 90 %, compaction to 10 %, then +2 %/min for 20 minutes.
        hist = [self._mk(self._T + i * 60, i * 0.01, 70 + i) for i in range(21)]
        hist += [self._mk(self._T + (21 + i) * 60, 0.21 + i * 0.01, 10 + 2 * i) for i in range(21)]
        brn, ctr = shared.calc_rates(hist)
        self.assertAlmostEqual(brn, 0.01, places=4)
        self.assertAlmostEqual(ctr, 2.0, places=4)

    def test_ctr_right_after_reset_is_unknown(self):
        hist = [self._mk(self._T, 0.0, 80.0), self._mk(self._T + 60, 0.1, 90.0),
                self._mk(self._T + 120, 0.2, 10.0)]
        self.assertIsNone(shared.calc_rates(hist)[1])

    def test_ctr_ignores_small_dips_and_missing_readings(self):
        hist = [self._mk(self._T, 0.0, 10.0), self._mk(self._T + 60, 0.0, 14.0),
                self._mk(self._T + 120, 0.0, 12.0), self._mk(self._T + 180, 0.0, None),
                self._mk(self._T + 240, 0.0, 18.0)]
        self.assertAlmostEqual(shared.calc_rates(hist)[1], 2.0, places=4)

    def test_non_dict_entries_do_not_crash(self):
        self.assertEqual(shared.calc_rates([None, "x"]), (None, None))


class TestAtomicWriteTextCleanup(unittest.TestCase):
    """Coverage for atomic_write_text's failure branch: a write error must
    return False and never leak a .tmp file behind."""

    def test_write_failure_returns_false_and_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            target = pathlib.Path(d) / "out.txt"
            boom_name = str(pathlib.Path(d) / "boom.tmp")

            class _BoomFile:
                def __init__(self, *a, **k):
                    self.name = boom_name
                    open(self.name, "w").close()  # materialise so unlink runs
                def write(self, *_a):
                    raise OSError("disk full")
                def writelines(self, *_a):
                    raise OSError("disk full")
                def close(self):
                    pass

            with patch.object(shared.tempfile, "NamedTemporaryFile", _BoomFile):
                ok = shared.atomic_write_text(target, "payload")
            self.assertFalse(ok)
            self.assertFalse(target.exists())
            self.assertEqual(list(pathlib.Path(d).glob("*.tmp")), [])


class TestCheckSyntaxAfterPull(unittest.TestCase):
    """Behavioural coverage for the post-self-update integrity guard.

    The except-SyntaxError branch is the entire reason this function exists:
    update.py:apply_update() and the monitor TUI worker both gate a pull as
    safe only when the result is empty. Prior tests fed it valid Python
    (test_update.py) or a None safe_read — never genuinely broken syntax — so
    a regression in the except branch (wrong exception type, "eval"/"exec"
    typo) would pass the whole green suite while the guard silently let a
    corrupt self-update through. shared.py:391-394."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.root = pathlib.Path(self.tmpdir)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_broken_file_reported_valid_file_excluded(self):
        (self.root / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")
        (self.root / "good.py").write_text("x = 1\n", encoding="utf-8")
        bad = shared.check_syntax_after_pull(self.root, ["broken.py", "good.py"])
        self.assertEqual(bad, ["broken.py"])

    def test_all_valid_returns_empty(self):
        (self.root / "good.py").write_text("y = 2\n", encoding="utf-8")
        self.assertEqual(shared.check_syntax_after_pull(self.root, ["good.py"]), [])

    def test_missing_runtime_file_is_a_failure(self):
        self.assertEqual(shared.check_syntax_after_pull(self.root, ["nope.py"]), ["nope.py"])


# ---------------------------------------------------------------------------
# Fable weekly pool — cachedUsageUtilization reader (v1.16.0)
# ---------------------------------------------------------------------------
_FABLE_UUID = "11111111-2222-3333-4444-555555555555"
_FABLE_FETCHED = 1_790_000_000.0


def _fable_doc(percent=7, resets="2026-09-27T16:00:00.002602+00:00", *,
               uuid=_FABLE_UUID, cache_uuid=_FABLE_UUID, fetched=_FABLE_FETCHED,
               display_name="Fable", kind="weekly_scoped", extra_limits=()):
    """Minimal .claude.json shape as persisted by Claude Code 2.1.28x."""
    limits = [
        {"kind": "session", "group": "session", "percent": 14,
         "resets_at": "2026-09-25T22:20:00.002277+00:00", "scope": None},
        {"kind": "weekly_all", "group": "weekly", "percent": 19,
         "resets_at": "2026-09-27T16:00:00.002307+00:00", "scope": None},
        {"kind": kind, "group": "weekly", "percent": percent, "resets_at": resets,
         "scope": {"model": {"id": None, "display_name": display_name}, "surface": None}},
    ] + list(extra_limits)
    return {
        "oauthAccount": {"accountUuid": uuid},
        "cachedUsageUtilization": {
            "fetchedAtMs": int(fetched * 1000),
            "accountUuid": cache_uuid,
            "utilization": {"five_hour": {"utilization": 14}, "limits": limits},
        },
    }


class TestIsoToEpoch(unittest.TestCase):

    def test_offset_with_microseconds(self):
        self.assertAlmostEqual(
            shared.iso_to_epoch("2026-09-27T16:00:00.002602+00:00"), 1790524800.002602, places=5)

    def test_zulu_suffix(self):
        self.assertEqual(shared.iso_to_epoch("2026-09-27T16:00:00Z"), 1790524800.0)

    def test_nonstandard_fraction_digits(self):
        # 3.8 fromisoformat accepts only 3 or 6 fraction digits — normalized
        self.assertAlmostEqual(shared.iso_to_epoch("2026-09-27T16:00:00.5+00:00"), 1790524800.5, places=5)
        self.assertAlmostEqual(
            shared.iso_to_epoch("2026-09-27T16:00:00.123456789+00:00"), 1790524800.123456, places=5)

    def test_naive_is_utc(self):
        self.assertEqual(shared.iso_to_epoch("2026-09-27T16:00:00"), 1790524800.0)

    def test_garbage_returns_zero(self):
        for bad in (None, "", "tomorrow", 42, {"x": 1}):
            self.assertEqual(shared.iso_to_epoch(bad), 0.0)

    def test_timestamp_platform_error_returns_zero(self):
        class BadTimestamp:
            tzinfo = shared.timezone.utc

            def timestamp(self):
                raise OSError("outside platform epoch range")

        fake_datetime = MagicMock()
        fake_datetime.fromisoformat.return_value = BadTimestamp()
        with patch.object(shared, "datetime", fake_datetime):
            self.assertEqual(shared.iso_to_epoch("2026-09-27T16:00:00Z"), 0.0)


class TestExtractFableWeekly(unittest.TestCase):

    def test_bucket_present(self):
        e = shared.extract_fable_weekly(_fable_doc())
        self.assertEqual(e["used_percentage"], 7)
        self.assertAlmostEqual(e["resets_at"], 1790524800.002602, places=5)
        self.assertAlmostEqual(e["fetched_at"], _FABLE_FETCHED, places=2)

    def test_bucket_absent(self):
        doc = _fable_doc(kind="weekly_all")
        self.assertIsNone(shared.extract_fable_weekly(doc))

    def test_other_scoped_model_ignored(self):
        doc = _fable_doc(display_name="Sonnet")
        self.assertIsNone(shared.extract_fable_weekly(doc))

    def test_selected_by_name_not_index(self):
        doc = _fable_doc(percent=7)
        lim = doc["cachedUsageUtilization"]["utilization"]["limits"]
        lim.insert(0, {"kind": "weekly_scoped", "percent": 55,
                       "scope": {"model": {"display_name": "Sonnet"}}})
        self.assertEqual(shared.extract_fable_weekly(doc)["used_percentage"], 7)

    def test_versioned_display_name_matches(self):
        doc = _fable_doc(display_name="Fable 5.1")
        self.assertEqual(shared.extract_fable_weekly(doc)["used_percentage"], 7)

    def test_wrong_account_rejected(self):
        doc = _fable_doc(cache_uuid="99999999-0000-0000-0000-000000000000")
        self.assertIsNone(shared.extract_fable_weekly(doc))

    def test_missing_oauth_account_accepted(self):
        doc = _fable_doc()
        del doc["oauthAccount"]
        self.assertIsNotNone(shared.extract_fable_weekly(doc))

    def test_no_cache(self):
        self.assertIsNone(shared.extract_fable_weekly({"oauthAccount": {}}))

    def test_non_dict_shapes(self):
        for doc in (None, [], "x", {"cachedUsageUtilization": []},
                    {"cachedUsageUtilization": {"utilization": "x"}},
                    {"cachedUsageUtilization": {"utilization": {"limits": {"a": 1}}}},
                    {"cachedUsageUtilization": {"utilization": {"limits": ["x", None, 3]}}}):
            self.assertIsNone(shared.extract_fable_weekly(doc))

    def test_non_numeric_percent_rejected(self):
        self.assertIsNone(shared.extract_fable_weekly(_fable_doc(percent="lots")))
        self.assertIsNone(shared.extract_fable_weekly(_fable_doc(percent=None)))

    def test_nonfinite_percent_rejected(self):
        for label, percent in (("nan", float("nan")), ("infinity", float("inf")),
                               ("negative_infinity", float("-inf")),
                               ("huge_integer", 10 ** 10000)):
            with self.subTest(percent=label):
                self.assertIsNone(shared.extract_fable_weekly(_fable_doc(percent=percent)))

    def test_malformed_or_nonfinite_fetched_at_rejected(self):
        for label, fetched in (("none", None), ("string", "soon"), ("bool", True),
                               ("nan", float("nan")), ("infinity", float("inf")),
                               ("huge_integer", 10 ** 10000)):
            with self.subTest(fetched=label):
                doc = _fable_doc()
                doc["cachedUsageUtilization"]["fetchedAtMs"] = fetched
                self.assertIsNone(shared.extract_fable_weekly(doc))

    def test_percent_clamped(self):
        self.assertEqual(shared.extract_fable_weekly(_fable_doc(percent=140))["used_percentage"], 100)
        self.assertEqual(shared.extract_fable_weekly(_fable_doc(percent=-3))["used_percentage"], 0)

    def test_bad_reset_yields_zero(self):
        self.assertEqual(shared.extract_fable_weekly(_fable_doc(resets=None))["resets_at"], 0.0)


class TestFableDisplayState(unittest.TestCase):

    def _entry(self, age_s, resets_in=86400.0):
        now = 2_000_000_000.0
        return now, {"used_percentage": 7, "resets_at": now + resets_in, "age_s": age_s}

    def test_none_hidden(self):
        self.assertEqual(shared.fable_display_state(None), "hidden")

    def test_fresh(self):
        now, e = self._entry(30)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "fresh")

    def test_stale_after_stale_dim_threshold(self):
        # Default TTL: 2×TTL (600 s) is below STALE_DIM_SEC, so 30 min governs.
        self.assertEqual(shared.STALE_DIM_SEC, 1800)
        now, e = self._entry(1800)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "fresh")
        now, e = self._entry(1801)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "stale")

    def test_long_ttl_keeps_two_ttl_threshold(self):
        # A refresh that is not due yet must not dim: 2×TTL wins above 30 min.
        now, e = self._entry(7000)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=3600), "fresh")
        now, e = self._entry(7201)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=3600), "stale")

    def test_read_only_uses_default_ttl_for_staleness(self):
        now, e = self._entry(1800)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=0), "fresh")
        now, e = self._entry(1801)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=0), "stale")

    def test_hidden_after_a_day(self):
        now, e = self._entry(86401)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "hidden")

    def test_hidden_past_reset(self):
        now, e = self._entry(30, resets_in=-1)
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "hidden")

    def test_unknown_reset_not_hidden(self):
        now, e = self._entry(30)
        e["resets_at"] = 0.0
        self.assertEqual(shared.fable_display_state(e, now=now, ttl=300), "fresh")

    def test_malformed_entry_is_hidden(self):
        self.assertEqual(shared.fable_display_state(["not an entry"]), "hidden")


class TestReadFableWeekly(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.path = self.dir / ".claude.json"
        shared._fable_cache.clear()

    def tearDown(self):
        shared._fable_cache.clear()
        self.tmp.cleanup()

    def _write(self, doc):
        self.path.write_text(json.dumps(doc), encoding="utf-8")

    def test_reads_and_computes_age(self):
        self._write(_fable_doc())
        e = shared.read_fable_weekly(self.path, now=_FABLE_FETCHED + 42)
        self.assertEqual(e["used_percentage"], 7)
        self.assertAlmostEqual(e["age_s"], 42, places=1)

    def test_missing_file(self):
        self.assertIsNone(shared.read_fable_weekly(self.dir / "nope.json"))
        self.assertIsNone(shared.read_account_limits(self.dir / "nope.json"))

    def _account_doc(self, **util):
        doc = _fable_doc()
        doc["cachedUsageUtilization"]["utilization"].update(util)
        return doc

    def test_account_limits(self):
        self._write(self._account_doc(
            five_hour=None, seven_day={"utilization": 12, "resets_at": "2027-01-01T00:00:00+00:00"}))
        got = shared.read_account_limits(self.path, now=_FABLE_FETCHED + 42)
        # A window the account does not report has no row; the shape is the statusline's.
        self.assertEqual(got["rate_limits"], {"seven_day": {"used_percentage": 12, "resets_at": 1798761600.0}})
        self.assertAlmostEqual(got["age_s"], 42, places=1)

    def test_account_limits_reject_bad_values_and_other_account(self):
        self._write(self._account_doc(five_hour={"utilization": "x"}, seven_day={"utilization": 250}))
        got = shared.read_account_limits(self.path, now=_FABLE_FETCHED)
        self.assertEqual(got["rate_limits"], {"seven_day": {"used_percentage": 100, "resets_at": 0.0}})
        doc = self._account_doc(seven_day={"utilization": 12})
        doc["cachedUsageUtilization"]["accountUuid"] = "a"
        doc["oauthAccount"] = {"accountUuid": "b"}
        self.assertIsNone(shared.extract_account_limits(doc))
        doc = self._account_doc(seven_day={"utilization": 12})
        doc["cachedUsageUtilization"]["fetchedAtMs"] = None
        self.assertIsNone(shared.extract_account_limits(doc))

    def test_invalid_path_never_raises(self):
        self.assertIsNone(shared.read_fable_weekly(object()))
        self.assertIsNone(shared.read_fable_weekly("\0"))

    def test_invalid_json(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(shared.read_fable_weekly(self.path))

    def test_oversized_file_rejected(self):
        self._write(_fable_doc())
        with patch.object(shared, "CLAUDE_JSON_MAX", 10):
            self.assertIsNone(shared.read_fable_weekly(self.path))

    def test_mtime_gated_cache_skips_reparse(self):
        self._write(_fable_doc())
        shared.read_fable_weekly(self.path, now=_FABLE_FETCHED)
        with patch.object(shared.json, "loads", side_effect=AssertionError("re-parsed")):
            e = shared.read_fable_weekly(self.path, now=_FABLE_FETCHED + 5)
        self.assertEqual(e["used_percentage"], 7)

    def test_rewrite_invalidates_cache(self):
        self._write(_fable_doc(percent=7))
        shared.read_fable_weekly(self.path, now=_FABLE_FETCHED)
        self._write(_fable_doc(percent=9, fetched=_FABLE_FETCHED + 1))
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
        self.assertEqual(shared.read_fable_weekly(self.path, now=_FABLE_FETCHED + 2)["used_percentage"], 9)

    def test_default_path_honours_claude_config_dir(self):
        self._write(_fable_doc())
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir)}):
            self.assertEqual(shared.claude_json_path(), self.path)
            self.assertIsNotNone(shared.read_fable_weekly(now=_FABLE_FETCHED))

    def test_default_path_without_env_is_home(self):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(shared.claude_json_path(), pathlib.Path.home() / ".claude.json")


class TestFableRefreshSecEnv(unittest.TestCase):

    def test_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CC_AIO_MON_FABLE_REFRESH_SEC", None)
            self.assertEqual(shared._env_refresh_sec(), 300)

    def test_zero_is_read_only(self):
        with patch.dict(os.environ, {"CC_AIO_MON_FABLE_REFRESH_SEC": "0"}):
            self.assertEqual(shared._env_refresh_sec(), 0)

    def test_invalid_and_negative_fall_back(self):
        for v in ("abc", "-5", ""):
            with patch.dict(os.environ, {"CC_AIO_MON_FABLE_REFRESH_SEC": v}):
                self.assertEqual(shared._env_refresh_sec(), 300)

    def test_floor_prevents_hammering(self):
        with patch.dict(os.environ, {"CC_AIO_MON_FABLE_REFRESH_SEC": "5"}):
            self.assertEqual(shared._env_refresh_sec(), 60)


class TestJsonObjectBoundaries(unittest.TestCase):
    def test_history_skips_bad_rows_and_keeps_later_object(self):
        import json
        bad = ['[]', '1', '"text"', 'null', '{', '[' * 20000 + ']' * 20000]
        valid = {"t": 1700000060, "cost": {"total_cost_usd": 2}}
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "session.jsonl"
            raw = "\n".join(bad + [json.dumps(valid)]) + "\n"
            path.write_text(raw, encoding="utf-8")
            self.assertEqual(shared.load_history("session", data_dir=path.parent), [valid])
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_wrong_nested_objects_have_missing_field_semantics(self):
        for value in ([1], "wrong", 3, None):
            with self.subTest(value=value):
                hist = [{"t": 1700000000, "cost": value, "context_window": value},
                        {"t": 1700000060, "cost": value, "context_window": value}]
                self.assertEqual(shared.calc_rates(hist), (0.0, 0.0))


class TestPrePushHistory(unittest.TestCase):
    def setUp(self):
        import shutil
        import subprocess
        self.git_bin = shutil.which("git")
        # On Windows prefer Git for Windows Bash over the WindowsApps WSL shim.
        self.bash = shutil.which("bash")
        if sys.platform == "win32" and self.git_bin:
            candidate = pathlib.Path(self.git_bin).parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                self.bash = str(candidate)
        if not self.git_bin or not self.bash:
            self.skipTest("git and bash required")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.hook = pathlib.Path(__file__).resolve().parent.parent / ".githooks" / "pre-push"
        self.env = dict(os.environ)
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
                        GIT_TERMINAL_PROMPT="0")
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args):
        import subprocess
        return subprocess.run([self.git_bin] + list(args), cwd=self.root, env=self.env,
                              capture_output=True, text=True, check=True, timeout=30).stdout.strip()

    def commit(self, name, content="harmless fixture\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        self.git("-c", "core.hooksPath=", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def run_hook(self, refs, remote="origin"):
        import subprocess
        stdin = "".join("refs/heads/local %s %s %s\n" % (tip, ref, base)
                        for tip, base, ref in refs)
        return subprocess.run([self.bash, str(self.hook), remote, "unused"],
                              cwd=self.root, env=self.env, input=stdin.encode("utf-8"),
                              capture_output=True, timeout=30)

    def test_root_and_earlier_deleted_file_are_blocked(self):
        zero = "0" * 40
        bad = self.commit("fixture.log")
        self.assertEqual(self.run_hook([(bad, zero, "refs/heads/new")]).returncode, 1)
        self.git("rm", "fixture.log")
        self.git("-c", "core.hooksPath=", "commit", "-qm", "remove fixture")
        tip = self.git("rev-parse", "HEAD")
        self.assertEqual(self.run_hook([(tip, zero, "refs/heads/new")]).returncode, 1)

    def test_existing_branch_checks_each_commit_and_deduplicates_refs(self):
        base = self.commit("readme.txt")
        self.commit("fixture.log")
        self.git("rm", "fixture.log")
        self.git("-c", "core.hooksPath=", "commit", "-qm", "remove")
        tip = self.git("rev-parse", "HEAD")
        one = self.run_hook([(tip, base, "refs/heads/a")])
        two = self.run_hook([(tip, base, "refs/heads/a"), (tip, base, "refs/heads/b")])
        self.assertEqual(one.returncode, 1)
        self.assertEqual(two.stderr, one.stderr)

    def test_new_branch_excludes_only_the_named_remotes_history(self):
        base = self.commit("fixture.log")
        self.git("update-ref", "refs/remotes/origin/main", base)
        tip = self.commit("readme.txt")
        self.assertEqual(self.run_hook([(tip, "0" * 40, "refs/heads/new")]).returncode, 0)
        self.assertEqual(self.run_hook([(tip, "0" * 40, "refs/heads/new")],
                                       remote="elsewhere").returncode, 1)

    def test_merge_resolution_is_checked(self):
        base = self.commit("readme.txt")
        self.git("checkout", "-qb", "side")
        self.commit("side.txt")
        self.git("checkout", "-qb", "target", base)
        self.commit("target.txt")
        self.git("merge", "--no-ff", "--no-commit", "side")
        (self.root / "merge.log").write_text("harmless", encoding="utf-8")
        self.git("add", "merge.log")
        self.git("-c", "core.hooksPath=", "commit", "-qm", "merge")
        self.assertEqual(self.run_hook([(self.git("rev-parse", "HEAD"), base,
                                       "refs/heads/main")]).returncode, 1)

    def test_rename_and_spaces_in_filename(self):
        base = self.commit("safe.txt")
        self.git("mv", "safe.txt", "has spaces.log")
        self.git("-c", "core.hooksPath=", "commit", "-qm", "rename")
        self.assertEqual(self.run_hook([(self.git("rev-parse", "HEAD"), base,
                                       "refs/heads/main")]).returncode, 1)

    @unittest.skipIf(sys.platform == "win32", "Windows forbids newline filenames")
    def test_newline_filename(self):
        base = self.commit("readme.txt")
        tip = self.commit("prefix\n.envrc")
        # This filename is not .envrc: its newline must not become another path.
        self.assertEqual(self.run_hook([(tip, base, "refs/heads/main")]).returncode, 0)
        tip = self.commit("prefix\nfile.log")
        self.assertEqual(self.run_hook([(tip, base, "refs/heads/main")]).returncode, 1)

    def test_clean_push_and_remote_deletion(self):
        tip = self.commit("readme.txt")
        self.assertEqual(self.run_hook([(tip, "0" * 40, "refs/heads/main")]).returncode, 0)
        self.assertEqual(self.run_hook([("0" * 40, tip, "refs/heads/main")]).returncode, 0)

    def test_git_failure_blocks(self):
        tip = self.commit("readme.txt")
        self.assertEqual(self.run_hook([(tip, "f" * 40, "refs/heads/main")]).returncode, 1)

    def test_content_pattern_is_blocked_without_echoing_value(self):
        base = self.commit("readme.txt")
        fake = "sk-ant-" + "X" * 24  # Synthetic, never a working credential.
        self.commit("config.py", 'value = "' + fake + '"\n')
        tip = self.commit("config.py", 'value = "removed"\n')
        result = self.run_hook([(tip, base, "refs/heads/main")])
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(fake.encode("ascii"), result.stdout + result.stderr)


    def _blocked(self, name, content="harmless fixture\n"):
        base = self.git("rev-parse", "HEAD")
        tip = self.commit(name, content)
        result = self.run_hook([(tip, base, "refs/heads/main")])
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.returncode == 1

    def test_sensitive_names_are_blocked_in_any_folder(self):
        self.commit("readme.txt")
        for name in ("app/.env", "app/config/credentials.json", "app/secrets/note.txt", "app/.env.local",
                     "prod.env", "app/Server.KEY"):
            self.assertTrue(self._blocked(name), name)
        for name in ("app/environment.txt", "docs/credentials.md", "secretsauce/a.txt"):
            self.assertFalse(self._blocked(name), name)

    def test_content_of_every_text_file_is_checked(self):
        self.commit("readme.txt")
        fake = "ghp_" + "X" * 36  # Synthetic, never a working credential.
        pgp = "-----BEGIN PGP PRIVATE " + "KEY BLOCK-----\n"
        for name, content in (("config.toml", fake), ("Dockerfile", "ENV T=" + fake), ("notes.txt", pgp),
                              ("a.pub", "-----BEGIN PGP PUBLIC KEY BLOCK-----\n")):
            self.assertEqual(self._blocked(name, content), name != "a.pub", name)

    def test_git_diff_failure_blocks_after_successful_enumeration(self):
        wrapper = self.root / "git-failure.sh"
        wrapper.write_text('git() { if [ "$1" = "diff-tree" ]; then return 42; fi; '
                           'command git "$@"; }\n', encoding="utf-8")
        tip = self.commit("readme.txt")
        self.env["BASH_ENV"] = wrapper.as_posix()
        result = self.run_hook([(tip, "0" * 40, "refs/heads/main")])
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"unable to inspect", result.stderr)

    def test_second_ref_is_not_lost_after_clean_first_ref(self):
        base = self.commit("readme.txt")
        clean = self.commit("clean.txt")
        self.git("checkout", "-qb", "other", base)
        bad = self.commit("fixture.log")
        result = self.run_hook([(clean, base, "refs/heads/clean"),
                                (bad, base, "refs/heads/other")])
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"sensitive filename", result.stderr)


class TestReleaseSteps(unittest.TestCase):
    """The blocks docs/RELEASE.md Section 5 tells the maintainer to paste."""

    ROOT = pathlib.Path(shared.__file__).resolve().parent
    SHA = "a1" * 20
    # git and gh only note how they were called.
    STUBS = ('''
git() { echo "git $*" >> "$LOG"; case "$1" in show) echo 'VERSION = "9.8.7"';; esac; }
gh() { echo "gh $*" >> "$LOG"
  case "$1 $2" in
    "pr checks") return "$CHECKS";;
    "pr view") echo "$SHA";;
    "run list") echo 77;;
    "run watch") return "$SMOKE";;
  esac; }
python3() { case "$*" in *VERSION*) echo 9.8.7;; esac; }
grep() { case "$*" in *CHANGELOG.md) return 0;; esac; command grep "$@"; }
''')

    def setUp(self):
        import shutil
        self.bash = shutil.which("bash")
        git = shutil.which("git")
        if sys.platform == "win32" and git:
            candidate = pathlib.Path(git).parent.parent / "bin" / "bash.exe"
            if candidate.is_file():
                self.bash = str(candidate)
        if not self.bash:
            self.skipTest("bash required")
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = pathlib.Path(td.name)
        (self.tmp / "stubs.sh").write_bytes(self.STUBS.encode("utf-8"))

    def run_bash(self, *args, stdin="", checks=0, smoke=0):
        log = self.tmp / "log"
        log.write_text("", encoding="utf-8")
        env = {**os.environ, "BASH_ENV": (self.tmp / "stubs.sh").as_posix(), "LOG": log.as_posix(),
               "SHA": self.SHA, "CHECKS": str(checks), "SMOKE": str(smoke)}
        out = subprocess.run([self.bash, *args], input=stdin.encode("utf-8"), env=env, cwd=str(self.ROOT),
                             capture_output=True, timeout=60)
        return out, log.read_text(encoding="utf-8")

    def printed(self):
        out, _ = self.run_bash("scripts/release.sh", "9.8.7")
        self.assertEqual(out.returncode, 0, out.stderr)
        text = out.stdout.decode("utf-8")
        blocks = re.findall(r"^\(\n.*?^\)$", text, re.M | re.S)
        self.assertEqual(len(blocks), 2, text)
        self.assertNotIn("X.Y.Z", text)
        return blocks

    def test_script_prints_the_documented_blocks(self):
        doc = (self.ROOT / "docs" / "RELEASE.md").read_text(encoding="utf-8")
        for block in self.printed():
            self.assertIn(block.replace("V=9.8.7", "V=X.Y.Z"), doc)

    def test_a_failed_step_stops_the_tag(self):
        block = self.printed()[1]
        ready = block.replace('SUMMARY=""', 'SUMMARY="line"')
        self.assertNotEqual(block, ready)
        for script, kw in ((block, {}), (ready, {"checks": 1}), (ready, {"smoke": 1}),
                           (ready.replace("V=9.8.7", "V=9.8.6"), {})):
            # What follows the pasted block still runs, as in a terminal.
            out, log = self.run_bash("-s", stdin=script + "\necho after\n", **kw)
            self.assertIn(b"after", out.stdout)
            self.assertNotIn("git tag", log)
            self.assertNotIn("git push", log)

    def test_the_tag_points_at_the_checked_commit(self):
        ready = self.printed()[1].replace('SUMMARY=""', 'SUMMARY="line"')
        out, log = self.run_bash("-s", stdin=ready + "\n")
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = log.splitlines()
        tag = [i for i, ln in enumerate(lines) if ln.startswith("git tag -s v9.8.7 ")]
        self.assertEqual(len(tag), 1, log)
        self.assertTrue(lines[tag[0]].endswith(" " + self.SHA), log)
        self.assertGreater(tag[0], next(i for i, ln in enumerate(lines) if ln.startswith("gh run watch 77")))
        self.assertIn(f"git merge-base --is-ancestor {self.SHA} origin/main", lines)
        self.assertEqual(lines[-1], "git push origin v9.8.7")


class TestFCdExplicitNow(unittest.TestCase):
    """f_cd(epoch, now=...) counts down from the given instant (v1.17.0)."""

    def test_explicit_now_overrides_wall_clock(self):
        base = 2_000_000_000.0  # years away from the real clock
        self.assertEqual(shared.f_cd(base + 34 * 60 + 20, now=base), "34m")
        self.assertEqual(shared.f_cd(base + 2 * 3600 + 15 * 60, now=base), "2h 15m")
        self.assertEqual(shared.f_cd(base - 1, now=base), "now")

    def test_default_still_uses_wall_clock(self):
        with patch("shared.time.time", return_value=1_900_000_000.0):
            self.assertEqual(shared.f_cd(1_900_000_000.0 + 600), "10m")


class TestClaudeProjectsDir(unittest.TestCase):

    def test_default_under_home(self):
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}):
            self.assertEqual(shared.claude_projects_dir(),
                             pathlib.Path.home() / ".claude" / "projects")

    def test_config_dir_override(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": td}):
                self.assertEqual(shared.claude_projects_dir(), pathlib.Path(td) / "projects")


class TestStatusColors(unittest.TestCase):
    """level_color / brn_color — the only source of status colors."""

    def test_level_color_thresholds(self):
        self.assertEqual(shared.level_color(shared.WARN_PCT - 0.1), C_GRN)
        self.assertEqual(shared.level_color(shared.WARN_PCT), C_YEL)
        self.assertEqual(shared.level_color(shared.CRIT_PCT), C_RED)

    def test_level_color_custom_thresholds(self):
        self.assertEqual(shared.level_color(30, warn=20, crit=40), C_YEL)

    def test_brn_color_threshold(self):
        self.assertEqual(shared.brn_color(shared.WARN_BRN), C_GRN)
        self.assertEqual(shared.brn_color(shared.WARN_BRN + 0.01), C_YEL)
        self.assertEqual(shared.brn_color(None), C_GRN)

    def test_palette_is_nord(self):
        nord = {(191, 97, 106), (208, 135, 112), (235, 203, 139), (163, 190, 140),
                (180, 142, 173), (143, 188, 187), (136, 192, 208), (129, 161, 193),
                (94, 129, 172), (236, 239, 244), (216, 222, 233), (97, 110, 136),
                (76, 86, 106)}
        for name in ("C_RED", "C_ORN", "C_YEL", "C_GRN", "C_PUR", "C_TEAL", "C_CYN",
                     "C_BLU", "C_NAV", "C_WHT", "C_TXT", "C_MUT", "C_DIM"):
            rgb = tuple(int(x) for x in getattr(shared, name)[len("\033[38;2;"):-1].split(";"))
            self.assertIn(rgb, nord, name)


class TestSelfUpdateGitQueries(unittest.TestCase):
    """shared.git_*: the one copy of the self-update git queries that update.py
    and monitor.py both run. A scripted runner stands in for git."""

    SHA = "b" * 40

    def _git(self, stdout="", rc=0):
        import subprocess
        calls = []

        def git(args):
            calls.append(list(args))
            return subprocess.CompletedProcess(list(args), rc, stdout, "err")
        git.calls = calls
        return git

    def test_each_query_runs_its_command(self):
        cases = [
            (shared.git_current_branch, (), ["rev-parse", "--abbrev-ref", "HEAD"], "main\n"),
            (shared.git_tracked_changes, (), ["status", "--porcelain", "-uno"], ""),
            (shared.git_ahead_behind, (), ["rev-list", "--left-right", "--count", "HEAD...origin/main"], "0\t0\n"),
            (shared.git_remote_version, (), ["show", "origin/main:shared.py"], 'VERSION = "1.2.3"\n'),
            (shared.git_new_commits, (), ["log", "--oneline", "HEAD..origin/main"], ""),
            (shared.git_new_commits, (5,), ["log", "--oneline", "--max-count=5", "HEAD..origin/main"], ""),
            (shared.git_remote_changelog_entry, ("1.2.3",), ["show", "origin/main:CHANGELOG.md"], ""),
            (shared.git_head_commit, (), ["rev-parse", "--verify", "HEAD"], self.SHA + "\n"),
            (shared.git_remote_commit, (), ["rev-parse", "--verify", "origin/main^{commit}"], self.SHA + "\n"),
            (shared.git_fast_forward, (self.SHA,), ["merge", "--ff-only", self.SHA], ""),
        ]
        for fn, extra, command, stdout in cases:
            with self.subTest(fn=fn.__name__, extra=extra):
                git = self._git(stdout)
                fn(git, *extra)
                self.assertEqual(git.calls, [command])

    def test_git_failure_raises_runtime_error_with_the_cli_message(self):
        cases = [
            (shared.git_current_branch, (), "Could not verify current branch"),
            (shared.git_tracked_changes, (), "Could not verify working tree"),
            (shared.git_ahead_behind, (), "Failed to compare commits"),
            (shared.git_remote_version, (), "Failed to read remote shared.py"),
            (shared.git_new_commits, (), "Failed to read new commits"),
            (shared.git_remote_changelog_entry, ("1.2.3",), "Failed to read remote changelog"),
            (shared.git_head_commit, (), "Could not read recovery commit"),
            (shared.git_remote_commit, (), "Could not read origin/main"),
            (shared.git_fast_forward, (self.SHA,), "git fast-forward failed"),
        ]
        for fn, extra, message in cases:
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(RuntimeError) as raised:
                    fn(self._git("main", rc=1), *extra)
                self.assertEqual(str(raised.exception), message)

    def test_parsed_results(self):
        self.assertEqual(shared.git_current_branch(self._git("main\n")), "main")
        self.assertEqual(shared.git_tracked_changes(self._git(" M a.py\n")), " M a.py\n")
        self.assertEqual(shared.git_ahead_behind(self._git("2\t5\n")), (2, 5))
        self.assertEqual(shared.git_remote_version(self._git('x = 1\nVERSION = "1.2.3"\n')), "1.2.3")
        self.assertEqual(shared.git_new_commits(self._git("abc one\ndef two\n")), ["abc one", "def two"])
        self.assertEqual(shared.git_new_commits(self._git("")), [])
        self.assertEqual(shared.git_head_commit(self._git(self.SHA + "\n")), self.SHA)
        changelog = "# Changelog\n\n## v1.2.3 — x\n\n- a\n- b\n\n## v1.2.2 — y\n\n- old\n"
        entry = shared.git_remote_changelog_entry(self._git(changelog), "1.2.3")
        self.assertTrue(entry.startswith("## v1.2.3"))
        self.assertNotIn("old", entry)
        self.assertEqual(shared.git_remote_changelog_entry(self._git(changelog), "1.2.3", max_lines=2),
                         "## v1.2.3 — x\n")
        self.assertEqual(shared.git_remote_changelog_entry(self._git(changelog), "9.9.9"), "")

    def test_reads_everything_from_one_commit(self):
        for fn, extra, command in (
            (shared.git_ahead_behind, (), f"HEAD...{self.SHA}"),
            (shared.git_remote_version, (), f"{self.SHA}:shared.py"),
            (shared.git_new_commits, (None,), f"HEAD..{self.SHA}"),
            (shared.git_remote_changelog_entry, ("1.2.3", None), f"{self.SHA}:CHANGELOG.md"),
        ):
            with self.subTest(fn=fn.__name__):
                git = self._git('VERSION = "1.2.3"' if fn is shared.git_remote_version else "0 0")
                fn(git, *extra, self.SHA)
                self.assertEqual(git.calls[0][-1], command)

    def test_downgrade(self):
        for current, offered, expected in (
            ("1.2.3", "1.2.2", True), ("1.10.0", "1.9.9", True), ("2.0", "1.99", True),
            ("1.2.3", "1.2.3", False), ("1.2", "1.2.0", False), ("1.2.0", "1.2", False),
            ("1.9.0", "1.10.0", False), ("1.2.3", "1.2.3-beta", False),
        ):
            self.assertIs(shared.is_downgrade(current, offered), expected, (current, offered))

    def test_fast_forward_takes_only_a_full_object_id(self):
        for commit in ("origin/main", "", "--help", self.SHA[:12]):
            git = self._git()
            with self.assertRaises(ValueError):
                shared.git_fast_forward(git, commit)
            self.assertEqual(git.calls, [])

    def test_bad_output_is_rejected(self):
        with self.assertRaises(ValueError):
            shared.git_ahead_behind(self._git("nonsense"))
        with self.assertRaises(ValueError):
            shared.git_head_commit(self._git("bad-sha"))
        with self.assertRaises(RuntimeError) as raised:
            shared.git_remote_version(self._git("no version here"))
        self.assertEqual(str(raised.exception), "VERSION constant not found in remote shared.py")


class TestProjectsConfig(unittest.TestCase):
    """PRJ segment config: the file is the on-switch, a broken file is reported."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._tmp.name)
        self.path = self.dir / shared.PROJECTS_FILE_NAME

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_file_is_off(self):
        self.assertEqual(shared.load_projects_config(self.path), ("off", None))

    def test_empty_object_is_on(self):
        self.path.write_bytes(b"{}")
        self.assertEqual(shared.load_projects_config(self.path), ("on", {}))

    def test_utf8_bom_is_accepted(self):
        # Windows PowerShell 5.1 `Set-Content -Encoding utf8` writes a BOM
        self.path.write_bytes(b"\xef\xbb\xbf" + b'{"color": "green"}')
        self.assertEqual(shared.load_projects_config(self.path), ("on", {"color": "green"}))

    def test_malformed_json_is_error(self):
        self.path.write_bytes(b"{not json")
        self.assertEqual(shared.load_projects_config(self.path), ("error", None))

    def test_non_object_is_error(self):
        self.path.write_bytes(b"[1, 2]")
        self.assertEqual(shared.load_projects_config(self.path), ("error", None))

    def test_oversized_file_is_error(self):
        self.path.write_bytes(b"{" + b" " * shared.PROJECTS_FILE_MAX + b"}")
        self.assertEqual(shared.load_projects_config(self.path), ("error", None))

    def test_directory_is_error(self):
        self.path.mkdir()
        self.assertEqual(shared.load_projects_config(self.path), ("error", None))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs exist on POSIX only")
    def test_fifo_is_not_opened(self):
        os.mkfifo(str(self.path))   # opening it would block the statusline
        self.assertEqual(shared.load_projects_config(self.path), ("error", None))

    def test_default_path_follows_claude_config_dir(self):
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.dir)}):
            self.assertEqual(shared.projects_config_path(), self.path)

    def test_default_path_without_config_dir(self):
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(shared.projects_config_path(),
                             pathlib.Path.home() / ".claude" / shared.PROJECTS_FILE_NAME)


class TestResolveProject(unittest.TestCase):
    """Order: longest path match in `projects` > folder name."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.shop = str(self.root / "work" / "shop")
        self.shop_api = str(self.root / "work" / "shop" / "api")

    def tearDown(self):
        self._tmp.cleanup()

    def _data(self, project_dir=None, current_dir=None, sid="sess-1"):
        ws = {}
        if project_dir is not None:
            ws["project_dir"] = project_dir
        if current_dir is not None:
            ws["current_dir"] = current_dir
        return {"session_id": sid, "workspace": ws}

    def test_folder_name_by_default(self):
        p = shared.resolve_project(self._data(project_dir=self.shop), {})
        self.assertEqual(p["label"], "shop")
        self.assertEqual(p["color"], shared.PROJECT_COLORS[shared.PROJECT_DEFAULT_COLOR])

    def test_folder_name_prefers_project_dir_over_current_dir(self):
        p = shared.resolve_project(self._data(project_dir=self.shop, current_dir=self.shop_api), {})
        self.assertEqual(p["label"], "shop")

    def test_folder_name_falls_back_to_cwd(self):
        p = shared.resolve_project({"cwd": self.shop}, {})
        self.assertEqual(p["label"], "shop")

    def test_folder_name_current_prefers_current_dir(self):
        p = shared.resolve_project(self._data(project_dir=self.shop, current_dir=self.shop_api),
                                   {"folder_name": " Current "})
        self.assertEqual(p["label"], "api")

    def test_folder_name_current_falls_back_to_cwd_then_project_dir(self):
        cfg = {"folder_name": "current"}
        data = {"cwd": self.shop_api, "workspace": {"project_dir": self.shop}}
        self.assertEqual(shared.resolve_project(data, cfg)["label"], "api")
        self.assertEqual(shared.resolve_project(self._data(project_dir=self.shop), cfg)["label"], "shop")

    def test_folder_name_current_keeps_mapped_paths_first(self):
        cfg = {"folder_name": "current", "projects": [{"path": self.shop, "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop, current_dir=self.shop_api), cfg)
        self.assertEqual(p["label"], "Shop")

    def test_folder_name_unknown_value_means_default(self):
        for value in ("launch", "", 1, None, [], True):
            p = shared.resolve_project(self._data(project_dir=self.shop, current_dir=self.shop_api),
                                       {"folder_name": value})
            self.assertEqual(p["label"], "shop", value)

    def test_folder_name_can_be_switched_off(self):
        self.assertIsNone(shared.resolve_project(self._data(project_dir=self.shop),
                                                 {"folder_name": False}))

    def test_no_directory_no_project(self):
        self.assertIsNone(shared.resolve_project({"session_id": "s"}, {}))

    def test_config_default_color(self):
        p = shared.resolve_project(self._data(project_dir=self.shop), {"color": "green"})
        self.assertEqual(p["color"], shared.C_GRN)

    def test_mapped_path_gives_label_and_color(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop", "color": "orange"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual((p["label"], p["color"]), ("Shop", shared.C_ORN))

    def test_mapped_path_matches_a_subdirectory(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop"}]}
        p = shared.resolve_project(self._data(current_dir=self.shop_api), cfg)
        self.assertEqual(p["label"], "Shop")

    def test_longest_mapped_path_wins(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop"},
                            {"path": self.shop_api, "label": "Shop API"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop, current_dir=self.shop_api), cfg)
        self.assertEqual(p["label"], "Shop API")

    def test_prefix_respects_directory_boundary(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop"}]}
        other = str(self.root / "work" / "shopping")
        p = shared.resolve_project(self._data(project_dir=other), cfg)
        self.assertEqual(p["label"], "shopping")

    def test_trailing_separator_in_mapped_path(self):
        cfg = {"projects": [{"path": self.shop + os.sep, "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "Shop")

    @unittest.skipUnless(os.name == "nt", "path case folding applies on Windows only")
    def test_windows_path_case_and_slashes_ignored(self):
        cfg = {"projects": [{"path": self.shop.upper().replace("\\", "/"), "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "Shop")

    def test_malformed_entries_are_skipped(self):
        cfg = {"projects": ["x", {"path": 5, "label": "A"}, {"path": self.shop},
                            {"path": self.shop, "label": "  "},
                            {"path": self.shop, "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "Shop")

    def test_projects_not_a_list_is_ignored(self):
        p = shared.resolve_project(self._data(project_dir=self.shop), {"projects": {"a": 1}})
        self.assertEqual(p["label"], "shop")

    def test_unknown_color_falls_back_to_default(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop", "color": "\x1b[31m"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["color"], shared.PROJECT_COLORS[shared.PROJECT_DEFAULT_COLOR])

    def test_label_is_sanitized(self):
        cfg = {"projects": [{"path": self.shop, "label": "Sh\x1b[2Jop\u202e"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "Sh[2Jop")

    def test_lone_surrogate_is_replaced(self):
        # a JS tool cutting an emoji by UTF-16 units writes this; printing it
        # raised UnicodeEncodeError in main() and killed the whole line
        cfg = {"projects": [{"path": self.shop, "label": "ab\ud83d"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "ab\ufffd")
        p["label"].encode("utf-8")

    def test_invisible_only_label_is_empty(self):
        cfg = {"projects": [{"path": self.shop, "label": "\u200b\u2060\ufeff"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(p["label"], "shop")

    def test_current_dir_beats_a_longer_project_dir_match(self):
        billing = str(self.root / "b")
        shop_long = str(self.root / "work" / "shop-frontend-long")
        cfg = {"projects": [{"path": billing, "label": "Billing"},
                            {"path": shop_long, "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=shop_long, current_dir=billing), cfg)
        self.assertEqual(p["label"], "Billing")

    def test_project_dir_match_when_current_dir_unmapped(self):
        cfg = {"projects": [{"path": self.shop, "label": "Shop"}]}
        p = shared.resolve_project(self._data(project_dir=self.shop,
                                              current_dir=str(self.root / "elsewhere")), cfg)
        self.assertEqual(p["label"], "Shop")

    def test_long_label_is_cut_with_ellipsis(self):
        cfg = {"projects": [{"path": self.shop, "label": "x" * 60}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        self.assertEqual(len(p["label"]), shared.PROJECT_LABEL_MAX)
        self.assertTrue(p["label"].endswith("…"))

    def test_wide_label_is_cut_by_display_width(self):
        cfg = {"projects": [{"path": self.shop, "label": "漢" * 30}]}
        p = shared.resolve_project(self._data(project_dir=self.shop), cfg)
        width = sum(shared.char_width(c) for c in p["label"])
        self.assertLessEqual(width, shared.PROJECT_LABEL_MAX)


class TestContextTokens(unittest.TestCase):

    # Issue #140: Claude Code v2.1.336+ on a 1M model, auto-compact window 400k.
    ISSUE_140 = {"total_input_tokens": 60256, "total_output_tokens": 16,
                 "context_window_size": 1000000, "used_percentage": 15,
                 "remaining_percentage": 85,
                 "current_usage": {"input_tokens": 2, "output_tokens": 16,
                                   "cache_creation_input_tokens": 510,
                                   "cache_read_input_tokens": 59744}}

    def test_input_side_of_current_usage_not_percentage(self):
        self.assertEqual(shared.context_tokens(self.ISSUE_140), 60256)

    def test_output_tokens_not_counted(self):
        cw = {"current_usage": {"input_tokens": 100, "output_tokens": 5000}}
        self.assertEqual(shared.context_tokens(cw), 100)

    def test_total_input_tokens_when_usage_missing_or_zero(self):
        for usage in (None, {}, {"input_tokens": 0, "cache_read_input_tokens": 0}):
            with self.subTest(usage=usage):
                cw = {"total_input_tokens": 60256, "context_window_size": 1000000,
                      "used_percentage": 15, "current_usage": usage}
                self.assertEqual(shared.context_tokens(cw), 60256)

    def test_percentage_fallback_for_older_claude_code(self):
        cw = {"used_percentage": 42, "context_window_size": 200000}
        self.assertEqual(shared.context_tokens(cw), 84000)

    def test_fallback_clamps_percentage(self):
        self.assertEqual(shared.context_tokens({"used_percentage": 150, "context_window_size": 200000}), 200000)
        self.assertEqual(shared.context_tokens({"used_percentage": -5, "context_window_size": 200000}), 0)

    def test_malformed_values_count_as_missing(self):
        for cw in (None, [], "x", {}, {"current_usage": "x"},
                   {"current_usage": {"input_tokens": -5, "cache_read_input_tokens": True}},
                   {"current_usage": {"input_tokens": float("nan")}, "total_input_tokens": "abc"},
                   {"total_input_tokens": float("inf"), "context_window_size": None}):
            with self.subTest(cw=cw):
                self.assertEqual(shared.context_tokens(cw), 0)


class TestEffortLevel(unittest.TestCase):

    def test_reads_level(self):
        self.assertEqual(shared.effort_level({"effort": {"level": "high"}}), "high")

    def test_empty_when_missing_or_malformed(self):
        for data in (None, [], {}, {"effort": None}, {"effort": "high"}, {"effort": []},
                     {"effort": {}}, {"effort": {"level": None}}, {"effort": {"level": 2}},
                     {"effort": {"level": "   "}}):
            with self.subTest(data=data):
                self.assertEqual(shared.effort_level(data), "")

    def test_strips_controls_bidi_zero_width_and_replaces_lone_surrogates(self):
        level = "\x1b[2Jh\u202ei\u200bg\ufeffh\ud83d"
        self.assertEqual(shared.effort_level({"effort": {"level": level}}), "[2Jhigh\ufffd")

    def test_cut_to_max(self):
        level = shared.effort_level({"effort": {"level": "x" * 40}})
        self.assertEqual(len(level), shared.EFFORT_LEVEL_MAX)


class TestPowerShellScripts(unittest.TestCase):
    def test_scripts_are_ascii(self):
        # Windows PowerShell 5.1 reads a script without a BOM as ANSI. The last
        # byte of a UTF-8 em dash is then a curly quote, which ends the string.
        scripts = sorted(pathlib.Path(shared.__file__).parent.glob("*.ps1"))
        self.assertTrue(scripts)
        for path in scripts:
            with self.subTest(script=path.name):
                self.assertTrue(path.read_bytes().isascii())


class TestSurrogates(unittest.TestCase):

    def test_half_of_an_emoji_can_be_printed(self):
        text = shared._sanitize("Fix \ud83d bug \udca9 \U0001f600")
        self.assertEqual(text, "Fix \ufffd bug \ufffd \U0001f600")
        text.encode("utf-8")


class TestLightTheme(unittest.TestCase):

    CODE = ("import json, shared; v = vars(shared); print(json.dumps({"
            "'FILL': {k: shared.fill(v[k]) for k in v if k.startswith('C_')}, "
            "**{k: v[k] for k in v if k == 'THEME' or k.startswith(('C_', 'BG_', 'BREATH_'))}}))")
    NORD = {tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) for h in (
        "2E3440 3B4252 434C5E 4C566A D8DEE9 E5E9F0 ECEFF4 8FBCBB 88C0D0 81A1C1 5E81AC "
        "BF616A D08770 EBCB8B A3BE8C B48EAD").split()}

    def _palette(self, value):
        env = dict(os.environ)
        env.pop("CC_AIO_MON_THEME", None)
        if value is not None:
            env["CC_AIO_MON_THEME"] = value
        out = subprocess.run([sys.executable, "-B", "-c", self.CODE], env=env, capture_output=True,
                             cwd=str(pathlib.Path(shared.__file__).parent), check=True)
        return json.loads(out.stdout)

    @staticmethod
    def _lum(rgb):
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in rgb)]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    def _contrast(self, a, b):
        hi, lo = sorted((self._lum(a), self._lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    @staticmethod
    def _rgb(sgr, kind="38"):
        found = re.search(kind + r";2;(\d+);(\d+);(\d+)", sgr)
        return tuple(int(v) for v in found.groups()) if found else None

    def test_light_theme_is_nord_only(self):
        p = self._palette(" Light ")
        self.assertEqual(p["THEME"], "light")
        colors = {k: v for k, v in p.items() if k.startswith("C_")}
        self.assertGreaterEqual(len(colors), 13)
        used = [self._rgb(v, kind) for v in [*colors.values(), *p["FILL"].values(), p["BG_BAR"]]
                for kind in ("38", "48")]
        used += [tuple(p["BREATH_LO"]), tuple(p["BREATH_HI"])]
        self.assertEqual({rgb for rgb in used if rgb} - self.NORD, set())

    def test_light_text_is_readable(self):
        p = self._palette("light")
        white, bar = (255, 255, 255), self._rgb(p["BG_BAR"], "48")
        for name in (k for k in p if k.startswith("C_")):
            # Nord's own red and orange allow no more with any Nord text color.
            least = {"C_RED": 3.5, "C_ORN": 4.3}.get(name, 4.5)
            under = self._rgb(p[name], "48") or white
            self.assertGreaterEqual(self._contrast(self._rgb(p[name]), under), least, name)
        self.assertGreaterEqual(self._contrast(self._rgb(p["C_WHT"]), bar), 4.5)

    def test_light_bars_keep_the_dark_hues(self):
        dark, light = self._palette(None), self._palette("light")
        for name in ("C_RED", "C_ORN", "C_YEL", "C_GRN", "C_PUR", "C_TEAL", "C_CYN", "C_BLU", "C_NAV"):
            self.assertEqual(dark["FILL"][name], dark[name])
            self.assertEqual(light["FILL"][name], dark[name])

    def test_every_other_value_is_the_dark_theme(self):
        dark = self._palette(None)
        self.assertEqual(dark["THEME"], "dark")
        self.assertEqual(self._palette("solarized"), dark)
        light = self._palette("light")
        same = [k for k in dark if dark[k] == light[k]]
        self.assertEqual(same, ["C_DIM", "BREATH_HI"])  # nord3 and nord14 serve both

    def test_no_color_bypasses_the_palette(self):
        root = pathlib.Path(shared.__file__).parent
        for name in ("statusline.py", "pulse.py", "update.py", "transcripts.py", "monitor.py"):
            src = (root / name).read_text(encoding="utf-8")
            fixed = re.findall(r"[34]8;[25];\d", src)
            self.assertEqual(fixed, [], name)


class TestForeignDataDir(unittest.TestCase):
    """A data folder of another account (shared temp folder on Unix) is not read."""

    def test_only_the_owner_is_trusted(self):
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            uid = d.stat().st_uid
            with patch.object(shared.sys, "platform", "linux"), patch("shared.is_safe_dir", return_value=True):
                with patch.object(os, "geteuid", return_value=uid, create=True):
                    self.assertTrue(shared.is_own_dir(d))
                with patch.object(os, "geteuid", return_value=uid + 1, create=True):
                    self.assertFalse(shared.is_own_dir(d))
        self.assertFalse(shared.is_own_dir(d))

    def test_no_reader_uses_a_foreign_folder(self):
        import monitor
        import statusline
        limits = {"five_hour": {"used_percentage": 99}}
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "s1.json").write_text(json.dumps(
                {"session_id": "s1", "model": {"display_name": "X"}, "rate_limits": limits,
                 "_limits_seen": {"five_hour": {"at": now}}}),
                encoding="utf-8")
            (d / "s1.jsonl").write_text("".join(json.dumps(
                {"t": now - 60 + i, "cost": {"total_cost_usd": i}}) + "\n" for i in (1, 2)), encoding="utf-8")

            def read():
                shared._limits_memo.clear()
                return (monitor.list_sessions(), monitor.load_state("s1"), monitor.load_history("s1"),
                        monitor.calc_cross_session_costs()[1], shared.account_rate_limits(d, now)[0],
                        statusline._limits_seen("s1"))

            with patch.object(monitor, "DATA_DIR", d), patch.object(statusline, "DATA_DIR", d):
                self.assertTrue(all(read()), read())
                foreign = MagicMock(return_value=False)
                with patch.object(shared, "is_own_dir", foreign), patch.object(monitor, "is_own_dir", foreign), \
                     patch.object(statusline, "is_own_dir", foreign):
                    self.assertFalse(any(read()), read())
                    old = now - 400 * 86400
                    os.utime(d / "s1.json", (old, old))
                    shared.purge_data_dir(d, now)
            self.assertTrue((d / "s1.json").exists())


class TestTokenFormat(unittest.TestCase):

    def test_no_rounding_over_the_unit(self):
        for n, text in ((0, "--"), (999, "999"), (1000, "1.0k"), (99_949, "99.9k"),
                        (100_000, "100k"), (999_499, "999k"), (999_500, "1M"), (1_000_000, "1M"),
                        (1_250_000, "1.2M"), (9_949_999, "9.9M"), (9_950_000, "10M"), (123_400_000, "123M")):
            self.assertEqual(shared.f_tok(n), text, n)


class TestHistoryLock(unittest.TestCase):
    """The lock beside <sid>.jsonl really keeps writers and readers apart."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = pathlib.Path(td.name)
        self.holder = open(self.dir / "s1.jsonl.lock", "a", encoding="utf-8")
        self.addCleanup(self.holder.close)
        self.assertTrue(shared.lock_file_handle(self.holder))

    def _release_later(self, delay, before=lambda: None):
        def run():
            time.sleep(delay)
            before()
            shared.unlock_file_handle(self.holder)
        t = threading.Thread(target=run)
        t.start()
        self.addCleanup(t.join)

    def test_waits_for_the_holder_and_not_longer_than_told(self):
        with open(self.dir / "s1.jsonl.lock", "a", encoding="utf-8") as other:
            t0 = time.monotonic()
            self.assertFalse(shared.lock_file_handle(other, 0.1))
            self.assertLess(time.monotonic() - t0, 1.0)
            self._release_later(0.1)
            self.assertTrue(shared.lock_file_handle(other, 5))
            shared.unlock_file_handle(other)

    def test_reader_waits_for_a_writer(self):
        hist = self.dir / "s1.jsonl"
        hist.write_text('{"t": 1}\n{"t": ', encoding="utf-8")
        self._release_later(0.1, lambda: hist.write_text('{"t": 1}\n{"t": 2}\n', encoding="utf-8"))
        with patch.object(shared, "LOCK_READ_WAIT", 5):
            self.assertEqual([e["t"] for e in shared.load_history("s1", data_dir=self.dir)], [1, 2])

    def test_reader_does_without_the_lock_soon(self):
        (self.dir / "s1.jsonl").write_text('{"t": 1}\n', encoding="utf-8")
        t0 = time.monotonic()
        self.assertEqual(len(shared.load_history("s1", data_dir=self.dir)), 1)
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_statusline_appends_only_with_the_lock(self):
        import statusline
        hist = self.dir / "s1.jsonl"
        early = []
        self._release_later(0.2, lambda: early.append(hist.exists()))
        with patch.object(statusline, "DATA_DIR", self.dir):
            statusline.write_shared_state({"session_id": "s1"})
        self.assertEqual(early, [False])
        self.assertTrue(hist.exists())


@unittest.skipUnless(sys.platform == "win32", "Windows refuses to replace an open file")
class TestReplaceOpenFile(unittest.TestCase):

    def test_snapshot_survives_a_reader(self):
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "s1.json"
            target.write_text("old", encoding="utf-8")
            reader = open(target, encoding="utf-8")
            t = threading.Timer(0.05, reader.close)
            t.start()
            try:
                self.assertTrue(shared.atomic_write_text(target, "new"))
            finally:
                t.join()
            self.assertEqual(target.read_text(encoding="utf-8"), "new")
            with open(target, encoding="utf-8"):
                t0 = time.monotonic()
                self.assertFalse(shared.atomic_write_text(target, "x"))
                self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual([p.name for p in pathlib.Path(td).iterdir()], ["s1.json"])


class TestAccountLimits(unittest.TestCase):

    NOW = 1_790_000_000.0

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = pathlib.Path(td.name)
        shared._limits_memo.clear()
        self.addCleanup(shared._limits_memo.clear)

    @staticmethod
    def _rl(pct, key="five_hour"):
        return {key: {"used_percentage": pct, "resets_at": 1_790_009_000}}

    def _snap(self, sid, rl, written, at=None):
        seen = {k: {"at": at} for k in rl} if at else {}
        path = self.dir / f"{sid}.json"
        path.write_text(json.dumps({"rate_limits": rl, "_limits_seen": seen}), encoding="utf-8")
        os.utime(path, (written, written))

    def _get(self, **kw):
        return shared.account_rate_limits(self.dir, self.NOW, **kw)

    def test_unchanged_numbers_keep_their_time(self):
        first = shared.stamp_limits(self._rl(10), {}, 100)
        self.assertEqual(first["five_hour"]["at"], 100)
        again = shared.stamp_limits(self._rl(10), first, 200)
        self.assertEqual(again["five_hour"]["at"], 100)
        self.assertEqual(shared.stamp_limits(self._rl(11), again, 300)["five_hour"]["at"], 300)
        self.assertEqual(shared.stamp_limits({}, again, 300), again)
        # A time from a clock that ran ahead, or junk, does not stay.
        self.assertEqual(shared.stamp_limits(self._rl(10), first, 50)["five_hour"]["at"], 50)
        self.assertEqual(shared.stamp_limits(self._rl(10), "x", 50)["five_hour"]["at"], 50)

    def test_redrawn_idle_session_does_not_beat_a_working_one(self):
        self._snap("idle", self._rl(10), self.NOW - 1, at=self.NOW - 7200)
        self._snap("busy", self._rl(60), self.NOW - 30, at=self.NOW - 30)
        rl, at = self._get()
        self.assertEqual(rl["five_hour"]["used_percentage"], 60)
        self.assertAlmostEqual(at["five_hour"], self.NOW - 30, delta=1)

    def test_each_window_comes_from_its_newest_source(self):
        self._snap("a", self._rl(1), self.NOW - 10, at=self.NOW - 10)
        self._snap("b", self._rl(2, "seven_day"), self.NOW - 500, at=self.NOW - 500)
        rl, at = self._get()
        self.assertEqual({k: v["used_percentage"] for k, v in rl.items()}, {"five_hour": 1, "seven_day": 2})
        self.assertAlmostEqual(at["five_hour"], self.NOW - 10, delta=1)
        self.assertAlmostEqual(at["seven_day"], self.NOW - 500, delta=1)

    def test_window_the_newest_source_lacks_goes_when_old(self):
        self._snap("left", self._rl(80, "spend_limit"), self.NOW - 36000, at=self.NOW - 36000)
        self.assertIn("spend_limit", self._get()[0])  # nobody knows better
        own = {**self._rl(20), **self._rl(40, "seven_day")}
        rl, at = self._get(own=(own, shared.stamp_limits(own, {}, self.NOW)))
        self.assertEqual(rl, own)
        self.assertEqual(at, {"five_hour": self.NOW, "seven_day": self.NOW})

    def test_window_time(self):
        self.assertEqual(shared.window_time({"a": 5.0, "b": None}, "a"), 5.0)
        self.assertIsNone(shared.window_time({"a": 5.0, "b": None}, "b"))
        self.assertIsNone(shared.window_time({"a": 5.0}, "c"))
        self.assertEqual(shared.window_time(7.0, "c"), 7.0)
        self.assertIsNone(shared.window_time(None, "c"))

    def test_same_numbers_seen_again_are_fresh(self):
        self._snap("a", self._rl(5), self.NOW - 5000, at=self.NOW - 5000)
        self._snap("b", self._rl(5), self.NOW - 5, at=self.NOW - 5)
        self.assertAlmostEqual(self._get()[1]["five_hour"], self.NOW - 5, delta=1)

    def test_file_from_the_future_loses(self):
        self._snap("future", self._rl(10), self.NOW + 86400)
        self._snap("now", self._rl(60), self.NOW - 30)
        self.assertEqual(self._get()[0]["five_hour"]["used_percentage"], 60)
        self.assertEqual(shared.snapshot_time(self.NOW + 5, self.NOW), self.NOW + 5)
        self.assertEqual(shared.snapshot_time(self.NOW + shared.FUTURE_SLACK + 1, self.NOW), 0.0)

    def test_own_event_and_skipped_files(self):
        self._snap("s1", self._rl(99), self.NOW - 1, at=self.NOW - 1)
        self._snap("stats", self._rl(98), self.NOW, at=self.NOW)
        self.assertEqual(self._get(skip_sid="s1"), (None, None))
        own = self._rl(20)
        rl, at = self._get(own=(own, shared.stamp_limits(own, {}, self.NOW)), skip_sid="s1")
        self.assertEqual((rl, at), (own, {"five_hour": self.NOW}))


class TestPurgeDataDir(unittest.TestCase):

    NOW = 1_790_000_000.0
    DAY = 86400

    def _run(self, files, **kw):
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            for name, age in files.items():
                (d / name).write_text("{}", encoding="utf-8")
                os.utime(d / name, (self.NOW - age,) * 2)
            shared.purge_data_dir(d, self.NOW, **kw)
            return {p.name for p in d.iterdir()}

    def test_what_goes_and_what_stays(self):
        stay = {"live.json": 60, "live.jsonl": 60, "live.jsonl.lock": 30 * self.DAY,
                "week.jsonl": 8 * self.DAY - 60, "week.jsonl.lock": 30 * self.DAY, "two.json": 2 * self.DAY - 60,
                "new.tmp": 30, "fresh.jsonl.lock": 60,
                "stats.json": 90 * self.DAY, "pulse.jsonl": 90 * self.DAY, "rls.json": 90 * self.DAY,
                "monitor.lock": 90 * self.DAY, "monitor-crash.log": 90 * self.DAY}
        go = {"dead.json": 2 * self.DAY + 60, "dead.jsonl": 8 * self.DAY + 60,
              "dead.jsonl.lock": self.DAY, "gone.jsonl.lock": 2 * 3600, "old.tmp": 120}
        self.assertEqual(self._run({**stay, **go}), set(stay))

    def test_once_per_interval(self):
        dead = {"dead.json": 3 * self.DAY}
        self.assertEqual(self._run({**dead, "purge.stamp": 3600}, every=self.DAY), {"dead.json", "purge.stamp"})
        self.assertEqual(self._run({**dead, "purge.stamp": 2 * self.DAY}, every=self.DAY), {"purge.stamp"})
        self.assertEqual(self._run(dead, every=self.DAY), {"purge.stamp"})


class TestWarnBrnEnv(unittest.TestCase):

    def test_unusable_values_fall_back(self):
        code = "import shared; print(shared.WARN_BRN)"
        for given, used in (("nan", "3.0"), ("inf", "3.0"), ("-1", "3.0"), ("abc", "3.0"), ("", "3.0"),
                            ("0", "0.0"), ("1.5", "1.5")):
            out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True,
                                 env={**os.environ, "CLAUDE_WARN_BRN": given},
                                 cwd=str(pathlib.Path(shared.__file__).parent))
            self.assertEqual(out.stdout.strip(), used, given)


class TestWholeStringPatterns(unittest.TestCase):

    def test_trailing_newline_is_not_part_of_an_id(self):
        import transcripts
        self.assertTrue(shared._SID_RE.match("abc"))
        self.assertIsNone(shared._SID_RE.match("abc\n"))
        self.assertIsNone(shared._SID_RE.match("nul"))
        self.assertNotEqual(transcripts._model_label("claude-opus-5-5\n"), "Opus 5.5")


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    sys.exit(0 if result.result.wasSuccessful() else 1)
