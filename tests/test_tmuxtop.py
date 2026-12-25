"""End-to-end backup and restore tests against a private tmux server.

Run with: python3 -m unittest discover -s tests
"""
import glob
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "tmuxtop.py")
sys.path.insert(0, ROOT)

import psutil  # noqa: E402

import tmuxtop  # noqa: E402

# Run the suite with another pane shell, e.g. TMUXTOP_TEST_SHELL=/usr/bin/zsh.
PANE_SHELL = os.environ.get("TMUXTOP_TEST_SHELL", "/bin/bash")
PANES = "#{session_name}|#{window_index}|#{window_name}|#{pane_index}|#{pane_current_path}|#{pane_pid}"


def tmux(*args):
    return subprocess.run(["tmux", *args], capture_output=True, text=True, check=True).stdout


def snapshot():
    """Every pane with its place, folder and running command."""
    panes = []
    for line in tmux("list-panes", "-a", "-F", PANES).splitlines():
        place, pid = line.rsplit("|", 1)
        children = psutil.Process(int(pid)).children(recursive=True)
        panes.append((place, sorted(child.cmdline() for child in children)))
    return sorted(panes, key=lambda pane: pane[0])


def wait_for(expected):
    deadline = time.time() + 15
    while True:
        actual = snapshot()
        if actual == expected or time.time() > deadline:
            return actual
        time.sleep(0.2)


def sleeper(*arguments):
    return [sys.executable, "-c", "import time; time.sleep(600)", *arguments]


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class BackupRestoreTest(unittest.TestCase):
    def setUp(self):
        # A short path: tmux sockets have a small length limit.
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tt", dir="/tmp"))
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.pop("TMUX", None)
        os.environ.update(HOME=self.tmp, TMUX_TMPDIR=self.tmp)
        with open(os.path.join(self.tmp, ".tmux.conf"), "w") as conf:
            conf.write(f"set -g default-shell {PANE_SHELL}\n"
                       "set -g base-index 1\n"
                       "setw -g pane-base-index 1\n")
        # Without a .zshrc, a new zsh asks setup questions.
        open(os.path.join(self.tmp, ".zshrc"), "w").close()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(subprocess.run, ["tmux", "kill-server"], capture_output=True)

    def folder(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(path, exist_ok=True)
        return path

    def run_script(self, flag):
        return subprocess.run([sys.executable, SCRIPT, flag], cwd=self.tmp,
                              capture_output=True, text=True, check=True).stdout

    def backup_text(self):
        with open(glob.glob(os.path.join(self.tmp, "tmux_backup_*.sh"))[0]) as backup:
            return backup.read()

    def start(self, target, command):
        tmux("send-keys", "-t", target, "-l", "--", shlex.join(command))
        tmux("send-keys", "-t", target, "Enter")

    def test_round_trip(self):
        spaced = self.folder("my project's #1;")
        tmux("new-session", "-d", "-s", "work", "-n", "api:dev", "-c", spaced.replace("#", "##")[:-1] + "\\;")
        # A first window that is not on base-index.
        tmux("move-window", "-s", "work:1", "-t", "work:3")
        tmux("new-window", "-d", "-t", "work:5", "-n", "c## notes\\;", "-c", self.tmp)
        self.start("work:5.1", sleeper("two words", "#{pid} $HOME 'x'"))
        tmux("new-session", "-d", "-s", "4", "-n", "many", "-c", self.tmp)
        for number in range(2, 6):
            tmux("split-window", "-d", "-t", "4:1", "-c", self.folder(f"pane{number}"))
            tmux("select-layout", "-t", "4:1", "tiled")
        self.start("4:1.3", sleeper("third"))
        time.sleep(1)
        before = snapshot()
        self.assertEqual(len(before), 7)
        places = "\n".join(place for place, _ in before)
        self.assertIn(f"work|3|api:dev|1|{spaced}", places)
        self.assertIn("work|5|c# notes;|1|", places)
        self.assertEqual(sum(1 for _, commands in before if commands), 2)

        self.run_script("--backup")
        tmux("kill-server")
        self.run_script("--restore")

        self.assertEqual(wait_for(before), before)

    def test_idle_shell_gets_no_command(self):
        tmux("new-session", "-d", "-s", "idle")
        time.sleep(0.5)
        self.run_script("--backup")
        self.assertIn("new-session", self.backup_text())
        self.assertNotIn("send-keys", self.backup_text())

    def test_restore_leaves_a_running_session_alone(self):
        tmux("new-session", "-d", "-s", "live", "-c", self.folder("a b"))
        time.sleep(0.5)
        self.run_script("--backup")
        tmux("send-keys", "-t", "live", "-l", "half-typed ")
        time.sleep(0.5)
        screen = tmux("capture-pane", "-p", "-t", "live")

        output = self.run_script("--restore")

        time.sleep(0.5)
        self.assertEqual(tmux("capture-pane", "-p", "-t", "live"), screen)
        self.assertIn("left alone", output)

    def typed_lines(self):
        """The commands the backup script would type."""
        return [shlex.split(line)[-1] for line in self.backup_text().splitlines()
                if line.startswith("tmux send-keys") and " -l " in line]

    def test_scripts_pipelines_and_nested_shells(self):
        work = self.folder("work")
        with open(os.path.join(work, "serve.sh"), "w") as script:
            script.write("#!/bin/bash\ncd /\nsleep 61\necho done\n")
        os.chmod(os.path.join(work, "serve.sh"), 0o755)
        for name, typed in [("script", "./serve.sh"), ("pipe", "sleep 62 | cat"),
                            ("nested", "bash --norc"), ("loop", "(cd /; sleep 63; echo)")]:
            tmux("new-session", "-d", "-s", name, "-c", work)
            time.sleep(0.5)
            tmux("send-keys", "-t", name, "-l", "--", typed)
            tmux("send-keys", "-t", name, "Enter")
        time.sleep(1)
        tmux("send-keys", "-t", "nested", "-l", "--", "sleep 64")
        tmux("send-keys", "-t", "nested", "Enter")
        time.sleep(1)
        before = dict(snapshot())

        self.run_script("--backup")
        self.assertEqual(sorted(self.typed_lines()),
                         ["/bin/bash ./serve.sh", "sleep 62 | cat", "sleep 64"])
        tmux("kill-server")
        self.run_script("--restore")
        time.sleep(1.5)

        after = dict(snapshot())
        for place in before:
            if place.startswith(("script|", "pipe|")):
                self.assertEqual(after.get(place), before[place])

    def test_background_job_is_not_brought_to_the_front(self):
        tmux("new-session", "-d", "-s", "back")
        time.sleep(0.5)
        tmux("send-keys", "-t", "back", "-l", "--", "sleep 65 &")
        tmux("send-keys", "-t", "back", "Enter")
        time.sleep(1)
        self.run_script("--backup")
        self.assertEqual(self.typed_lines(), [])

    def test_retitled_program_is_split_into_words(self):
        fake = mock.Mock()
        fake.return_value.cmdline.return_value = ["npm run dev", "", ""]
        with mock.patch.object(tmuxtop.psutil, "Process", fake):
            self.assertEqual(tmuxtop.read_command(1), ["npm", "run", "dev"])

    def test_tabs_and_leading_equals_sign(self):
        tmux("new-session", "-d", "-s", "q", "-c", self.tmp)
        time.sleep(0.5)
        command = sleeper("a\tb \\ 'c'", "=ls")
        typed = shlex.join(command).replace("\t", "\x16\t").replace("=ls", "'=ls'")
        tmux("send-keys", "-t", "q", "-l", "--", typed)
        tmux("send-keys", "-t", "q", "Enter")
        time.sleep(1)
        before = snapshot()
        self.assertIn(command, before[0][1])

        self.run_script("--backup")
        tmux("kill-server")
        self.run_script("--restore")

        self.assertEqual(wait_for(before), before)

    def test_session_names_tmux_treats_specially(self):
        for number, name in enumerate(["$1", "$HOME", "back\\slash"]):
            tmux("new-session", "-d", "-s", name, "-c", self.folder(f"odd{number}"))
            tmux("new-window", "-d", "-c", self.folder(f"odd{number}b"), "-t",
                 tmux("list-sessions", "-F", "#{session_id}").split()[-1] + ":")
        time.sleep(1)
        before = snapshot()
        self.assertEqual(len(before), 6)

        self.run_script("--backup")
        tmux("kill-server")
        time.sleep(0.5)
        # A session whose id is "$1" must not be mistaken for the one named "$1".
        tmux("new-session", "-d", "-s", "first")
        tmux("new-session", "-d", "-s", "bystander")
        tmux("kill-session", "-t", "first")
        self.run_script("--restore")
        time.sleep(1)

        restored = [pane for pane in snapshot() if not pane[0].startswith("bystander|")]
        self.assertEqual(restored, before)
        self.assertEqual(len(snapshot()), 7)
        self.assertIn("3 already running", self.run_script("--restore"))

    def test_layout_and_active_panes(self):
        geometry = ("#{window_index}|#{pane_index}|#{pane_left},#{pane_top},#{pane_width}x#{pane_height}"
                    "|#{window_active}|#{pane_active}")
        tmux("new-session", "-d", "-s", "dev", "-x", "200", "-y", "50")
        tmux("split-window", "-d", "-h", "-l", "60", "-t", "dev:1.1")
        tmux("split-window", "-d", "-v", "-l", "10", "-t", "dev:1.2")
        tmux("select-pane", "-t", "dev:1.2")
        tmux("new-window", "-d", "-t", "dev:2")
        for _ in range(2):
            tmux("split-window", "-d", "-v", "-t", "dev:2.1")
        tmux("select-layout", "-t", "dev:2", "main-horizontal")
        tmux("select-pane", "-t", "dev:2.3")
        tmux("new-window", "-d", "-t", "dev:3")
        tmux("select-window", "-t", "dev:2")
        time.sleep(0.5)
        before = tmux("list-panes", "-a", "-F", geometry)

        self.run_script("--backup")
        tmux("kill-server")
        self.run_script("--restore")

        self.assertEqual(tmux("list-panes", "-a", "-F", geometry), before)

    def test_window_name_with_colon(self):
        tmux("new-session", "-d", "-s", "work", "-n", "api:dev")
        self.assertEqual(list(tmuxtop.get_tmux_info()["work"]), ["1:api:dev"])

    def test_no_sessions(self):
        self.assertIn("No tmux sessions to backup", self.run_script("--backup"))
        self.assertEqual(glob.glob(os.path.join(self.tmp, "tmux_backup_*.sh")), [])


if __name__ == "__main__":
    unittest.main()
