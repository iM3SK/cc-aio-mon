#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""update.py — self-update checker for CC AIO MON.

Usage: python3 update.py           (read-only check)
       python3 update.py --apply   (fetch + fast-forward + verify)

Fast-forwards to the commit the check showed, with guard rails: verifies the
origin remote, the main branch and a clean working tree, refuses diverged
history and a lower version, and syntax-checks the runtime files afterwards.
Cross-platform (Windows: py, macOS/Linux: python3). Stdlib only.
"""

import argparse
import datetime
import signal
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple
from shared import (
    VERSION_RE, MAX_FILE_SIZE, _sanitize, run_git as _shared_run_git,
    ensure_utf8_stdout, PY_FILES, safe_read,
    check_syntax_after_pull, verify_origin_remote,
    DATA_DIR, ensure_data_dir, acquire_singleton_lock,
    git_current_branch, git_tracked_changes, git_ahead_behind, git_remote_version,
    git_new_commits, git_remote_changelog_entry, git_head_commit, git_remote_commit,
    git_fast_forward, is_downgrade, redact_urls,
)

if sys.platform == "win32":
    import ctypes


# ---------- ANSI colors (Windows VT enable) ----------
def _enable_vt_on_windows():
    """Best-effort VT enable. Returns True when ANSI escapes are safe to emit."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        # HANDLE is pointer-sized — without restype, ctypes truncates the
        # return value to c_int on 64-bit Windows and SetConsoleMode gets a
        # corrupted handle (same class of fix as statusline's CONOUT$ branch).
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        h = kernel32.GetStdHandle(-11)
        if h is None or h == ctypes.c_void_p(-1).value:
            return False
        return bool(kernel32.SetConsoleMode(h, 7))
    except Exception:
        return False


def _init_terminal():
    """Set up UTF-8 stdout and VT processing. Called from main() only.
    Returns True when ANSI escapes are safe to emit (gates the color palette
    so a failed VT enable doesn't spray raw escapes into the console)."""
    ensure_utf8_stdout()
    return _enable_vt_on_windows()


# Colors are set lazily after _init_terminal() — defaults for import safety.
# Intentional SSoT exception vs shared.C_* Nord truecolor palette:
# update.py runs before any TUI setup and must remain readable on minimal
# terminals without 24-bit truecolor (e.g. legacy Windows console, error
# recovery scenarios where _enable_vt_on_windows() has not been called yet).
# Basic 16-color ANSI degrades gracefully; shared.C_* would render as garbled
# escape sequences on those terminals. See CONTRIBUTING.md "What to keep in sync".
GRN = YEL = RED = CYN = DIM = R = ""


def ok(msg):   print(f"{GRN}[OK]{R}  {msg}")
def warn(msg): print(f"{YEL}[??]{R}  {msg}")
def err(msg):  print(f"{RED}[!!]{R}  {msg}", file=sys.stderr)
def hdr(msg):  print(f"\n{CYN}== {msg} =={R}")
def note(msg): print(f"     {DIM}{msg}{R}")


def _print_lines(text, indent=""):
    """Print git or origin/main text line by line with control sequences stripped."""
    for line in str(text).splitlines():
        print(f"{indent}{_sanitize(line)}")


REPO_ROOT = Path(__file__).parent.resolve()
MIN_PYTHON = (3, 8)


def run_git(args, timeout=30):
    """Run git command in repo root. Returns CompletedProcess."""
    return _shared_run_git(args, cwd=REPO_ROOT, timeout=timeout)


def check_python_version():
    if sys.version_info < MIN_PYTHON:
        err(f"Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ required "
            f"(found {sys.version_info.major}.{sys.version_info.minor})")
        sys.exit(1)


def check_repo():
    r = run_git(["rev-parse", "--is-inside-work-tree"])
    if r.returncode != 0 or r.stdout.strip() != "true":
        err(f"Not a git repository: {REPO_ROOT}")
        sys.exit(1)
    ok(f"Repo: {REPO_ROOT}")


def check_branch():
    branch = git_current_branch(run_git)
    if branch == "HEAD":
        err("Detached HEAD — not on any branch")
        sys.exit(1)
    if branch != "main":
        err(f"Not on main branch (current: {branch}) — switch manually first")
        sys.exit(1)
    ok(f"Branch: {branch}")


def check_clean():
    changes = git_tracked_changes(run_git)
    if changes.strip():
        err("Working tree has uncommitted changes:")
        _print_lines(changes)
        note("Commit or stash your changes before updating:")
        note("  git stash   # (or 'git status' to inspect)")
        sys.exit(1)
    ok("Working tree: clean (tracked files)")


def fetch_remote():
    r = run_git(["fetch", "origin", "main"])
    if r.returncode != 0:
        err("Failed to fetch from origin:")
        _print_lines(redact_urls(r.stderr))
        sys.exit(1)
    ok("Fetched from origin")


def get_local_version() -> str:
    source = REPO_ROOT / "shared.py"
    if not source.exists():
        raise RuntimeError("shared.py not found")
    raw = safe_read(source, MAX_FILE_SIZE)
    if raw is None:
        raise RuntimeError(f"shared.py: unreadable or too large (>{MAX_FILE_SIZE} bytes)")
    content = raw.decode("utf-8", errors="replace")
    m = VERSION_RE.search(content)
    if not m:
        raise RuntimeError("VERSION constant not found in shared.py")
    return m.group(1)


def get_remote_version(commit: str = "origin/main") -> str:
    return git_remote_version(run_git, commit)


def get_ahead_behind(commit: str = "origin/main") -> Tuple[int, int]:
    """Return (behind, ahead) relative to `commit`."""
    try:
        ahead, behind = git_ahead_behind(run_git, commit)
    except ValueError as e:
        raise RuntimeError(str(e)) from e
    return behind, ahead


def get_new_commits(commit: str = "origin/main") -> List[str]:
    return git_new_commits(run_git, ref=commit)


def get_remote_changelog_entry(version: str, commit: str = "origin/main") -> Optional[str]:
    return git_remote_changelog_entry(run_git, version, ref=commit) or None


# Mutual exclusion with monitor.py: the interactive monitor holds a singleton
# OS-level lock at ``DATA_DIR / "monitor.lock"`` for its entire TUI lifetime
# (see monitor.main() and shared.acquire_singleton_lock). `update.py --apply`
# rewrites the same .py files monitor imports — if both ran concurrently, git
# could replace a module on disk while monitor's threads still hold open
# references, producing partial reads or stale imports. apply_update() must
# therefore acquire the SAME lock before any tag/merge operation; if monitor is
# running it bails out with a friendly message instead of racing it.
def apply_update(commit: str):
    """Install exactly `commit`, the one the check has just shown."""
    hdr("Applying update")

    # Singleton lock — fail fast if monitor.py is running. Lock handle stays in
    # function scope; finally closes it on success and every failure.
    if ensure_data_dir(DATA_DIR):
        _lock_handle = acquire_singleton_lock(DATA_DIR / "monitor.lock")
        if _lock_handle is None:
            err("The monitor (or another update) is still running")
            note("Quit the monitor with q, or close its window, and run this again.")
            sys.exit(1)
    else:
        # FILE-IPC contract: --apply replaces the runtime files and must hold
        # the singleton lock — racing a live monitor.py on file replacement
        # can leave a half-updated install. Fail fast instead of best-effort.
        err("Data directory unusable — cannot take the singleton lock.")
        note(f"Data dir: {DATA_DIR} (check permissions/ownership)")
        sys.exit(1)

    recovery = None
    try:
        recovery = git_head_commit(run_git)
        note(f"Recovery commit: {recovery}")
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        rollback_tag = f"pre-update-{ts}"
        tr = run_git(["tag", rollback_tag, recovery])
        if tr.returncode != 0:
            raise RuntimeError("Could not create recovery tag")
        ok(f"Rollback tag: {rollback_tag}")

        git_fast_forward(run_git, commit)
        ok(f"Updated to commit {commit[:12]}")
        new_ver = get_local_version()
        ok(f"New VERSION: {_sanitize(new_ver)}")
        bad = check_syntax_after_pull(REPO_ROOT)
        if bad:
            raise RuntimeError(f"Runtime verification failed: {', '.join(bad)}")
        ok(f"Syntax check passed ({len(PY_FILES)} files)")
        print()
        print(f"{GRN}Update complete.{R}")
        note("The status line uses the new version from its next redraw.")
        note("Start the monitor again: python3 monitor.py  (or 'py monitor.py' on Windows)")
        note("Recommended: re-run check-requirements to verify dependencies:")
        note("  macOS/Linux: bash check-requirements.sh")
        note("  Windows:     .\\check-requirements.ps1")
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as e:
        err(f"Update failed: {_sanitize(str(e))}")
        if recovery:
            note(f"Recovery commit: {recovery} (no automatic reset performed)")
        sys.exit(1)
    finally:
        _lock_handle.close()


def _main():
    global GRN, YEL, RED, CYN, DIM, R
    # SIGPIPE: silent exit when piped to head/less on Unix (no BrokenPipeError traceback)
    if hasattr(signal, "SIGPIPE"):
        try:
            signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        except (AttributeError, ValueError):
            pass
    vt_ok = _init_terminal()
    if sys.stdout.isatty() and vt_ok:
        GRN = "\033[32m"; YEL = "\033[33m"; RED = "\033[31m"
        CYN = "\033[36m"; DIM = "\033[2m"; R = "\033[0m"

    parser = argparse.ArgumentParser(
        description="CC AIO MON self-update. Without --apply it only fetches origin/main and leaves the working tree unchanged.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the update (fast-forward to the commit shown). Without this flag, shows status only.",
    )
    args = parser.parse_args()

    hdr("CC AIO MON — Update Check")
    note("Apply mode: will fast-forward to the commit shown below" if args.apply
         else "Read-only until confirmed.")

    check_python_version()

    hdr("Repository check")
    check_repo()
    check_branch()
    check_clean()

    hdr("Remote check")
    # SEC: pin self-update to the canonical repo — a rewritten origin must not
    # be able to feed the updater foreign code.
    remote_problem = verify_origin_remote(REPO_ROOT)
    if remote_problem:
        err(f"Origin check failed: {remote_problem}")
        note("Self-update pulls only from the canonical repo. "
             "Forks: set CC_AIO_MON_REMOTE to your remote URL.")
        sys.exit(1)
    ok("Origin: canonical remote verified")
    fetch_remote()

    hdr("Version comparison")
    local_ver = get_local_version()
    commit = git_remote_commit(run_git)
    remote_ver = get_remote_version(commit)
    behind, ahead = get_ahead_behind(commit)

    print(f"     Current:  {_sanitize(local_ver)}")
    print(f"     Latest:   {_sanitize(remote_ver)}  (commit {commit[:12]})")

    if ahead > 0 and behind == 0:
        warn(f"Local is {ahead} commit(s) ahead of origin/main — cannot downgrade")
        sys.exit(1)
    if behind == 0 and ahead == 0:
        print()
        ok("Already up to date.")
        sys.exit(0)
    if behind > 0 and ahead > 0:
        err(f"Local has diverged from origin/main ({ahead} ahead, {behind} behind) "
            f"— manual merge required")
        sys.exit(1)

    # SEC: an older version offered as an update could bring back fixed holes.
    if is_downgrade(local_ver, remote_ver):
        err(f"origin/main has version {_sanitize(remote_ver)}, lower than the installed "
            f"{_sanitize(local_ver)} — refusing to downgrade")
        sys.exit(1)

    print(f"     Behind:   {behind} commit(s)")

    # SEC: commit subjects and the CHANGELOG come from origin/main, i.e. from
    # whoever got a commit merged; strip control sequences before printing.
    hdr("New commits")
    _print_lines("\n".join(get_new_commits(commit)), indent="     ")

    cl_entry = get_remote_changelog_entry(remote_ver, commit)
    if cl_entry:
        hdr(f"CHANGELOG preview (v{_sanitize(remote_ver)})")
        _print_lines("\n".join(cl_entry.split("\n")[:20]), indent="     ")
        note("(see CHANGELOG.md for full details)")

    if not args.apply:
        print()
        note("To apply: quit the monitor, then run python3 update.py --apply")
        note("          (or 'py update.py --apply' on Windows)")
        sys.exit(0)

    apply_update(commit)


def main():
    try:
        _main()
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError) as e:
        err(f"Update failed: {_sanitize(str(e))}")
        sys.exit(1)


if __name__ == "__main__":
    main()
