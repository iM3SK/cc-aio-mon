# SPDX-License-Identifier: MIT
"""cc-aio-mon test suite.

Every test module imports this package first, also when run as a script.
"""

import atexit
import os
import shutil
import tempfile

# The data folder is derived from the temp folder when shared.py loads. A
# private one keeps the suite away from the data of a running monitor.
TEST_TMP = tempfile.mkdtemp(prefix="cc-aio-mon-tests-")
atexit.register(shutil.rmtree, TEST_TMP, ignore_errors=True)
for _name in ("TEMP", "TMP", "TMPDIR"):
    os.environ[_name] = TEST_TMP
tempfile.tempdir = TEST_TMP

# Hermetic Fable reader: statusline.main() reads Claude Code's `.claude.json`
# and may spawn a detached `claude -p` usage refresh. Point every test at a
# config dir that does not exist and switch the refresher to read-only, so the suite never
# reads the developer's real account data or starts a real `claude` process.
# Tests that exercise the reader/refresher pass explicit paths and TTLs.
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(TEST_TMP, "no-claude-config")
os.environ["CC_AIO_MON_FABLE_REFRESH_SEC"] = "0"
# Settings of the developer that would change what the tests see.
for _name in ("CC_AIO_MON_THEME", "CC_AIO_MON_REMOTE", "CC_AIO_MON_NO_UPDATE_CHECK"):
    os.environ.pop(_name, None)
