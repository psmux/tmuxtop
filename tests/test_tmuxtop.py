"""Tests against a private tmux server.

Run with: python3 -m unittest discover -s tests
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import tmuxtop  # noqa: E402


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class TmuxTopTest(unittest.TestCase):
    def setUp(self):
        # A short path: tmux sockets have a small length limit.
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tt", dir="/tmp"))
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.pop("TMUX", None)
        os.environ.update(HOME=self.tmp, TMUX_TMPDIR=self.tmp)
        with open(os.path.join(self.tmp, ".tmux.conf"), "w") as conf:
            conf.write("set -g default-shell /bin/bash\n"
                       "set -g base-index 1\n"
                       "setw -g pane-base-index 1\n")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], capture_output=True)

    def test_window_name_with_colon(self):
        tmux("new-session", "-d", "-s", "work", "-n", "api:dev")
        self.assertEqual(list(tmuxtop.get_tmux_info()["work"]), ["1:api:dev"])


if __name__ == "__main__":
    unittest.main()
