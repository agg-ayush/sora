import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("orphan_reaper", _ROOT / "scripts" / "orphan-reaper.py")
reaper = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = reaper
_SPEC.loader.exec_module(reaper)

_NOW = 1_800_000_000
_OLD = _NOW - 3_600


class EmptySessionCleanupTest(unittest.TestCase):
    def setUp(self):
        self.name = "alp-empty"
        self.pane = "(untitled)                 0 msgs\n$ "
        self.activity = _OLD
        self.panes = [(410, "bash")]
        self.processes = [(410, 1)]
        self.kill_attempts = []

    def fake_sh(self, *args, **kwargs):
        if args == ("tmux", "ls"):
            return subprocess.CompletedProcess(args, 0, f"{self.name}: 1 windows\n", "")
        if args[:3] == ("tmux", "capture-pane", "-t"):
            return subprocess.CompletedProcess(args, 0, self.pane, "")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{session_activity}":
            return subprocess.CompletedProcess(args, 0, f"{self.activity}\n", "")
        if args[:3] == ("tmux", "list-panes", "-s"):
            out = "".join(f"{pid}\t{command}\n" for pid, command in self.panes)
            return subprocess.CompletedProcess(args, 0, out, "")
        if args == ("ps", "-axo", "pid=,ppid="):
            out = "".join(f"{pid} {ppid}\n" for pid, ppid in self.processes)
            return subprocess.CompletedProcess(args, 0, out, "")
        if args[:3] == ("tmux", "kill-session", "-t"):
            self.kill_attempts.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")
        self.fail(f"unexpected command: {args}")

    def run_main(self):
        with patch.object(reaper, "sh", side_effect=self.fake_sh), \
                patch.object(reaper.time, "time", return_value=_NOW):
            reaper.main()

    def assert_preserved(self):
        self.run_main()
        self.assertEqual(self.kill_attempts, [])

    def test_deletes_untitled_zero_message_inactive_session_without_children(self):
        self.run_main()
        self.assertEqual(self.kill_attempts, [("tmux", "kill-session", "-t", self.name)])

    def test_preserves_titled_session(self):
        self.pane = "named session             0 msgs\n$ "
        self.assert_preserved()

    def test_preserves_session_with_messages(self):
        for count in (1, 12):
            with self.subTest(count=count):
                self.pane = f"(untitled)                 {count} msgs\n$ "
                self.kill_attempts.clear()
                self.assert_preserved()

    def test_preserves_recently_active_session(self):
        self.activity = _NOW - 10
        self.assert_preserved()

    def test_preserves_working_session(self):
        self.pane = "(untitled)                 0 msgs\nworking — esc to interrupt"
        self.assert_preserved()

    def test_preserves_session_with_child_process(self):
        self.processes.append((411, 410))
        self.assert_preserved()

    def test_preserves_redacted_thinking_non_empty_session(self):
        self.pane = "(untitled)                 1 msgs\nredacted_thinking cannot be modified"
        self.assert_preserved()

    def test_preserves_redacted_thinking_active_session(self):
        self.pane = "(untitled)                 0 msgs\nredacted_thinking cannot be modified\nworking — esc to interrupt"
        self.assert_preserved()


if __name__ == "__main__":
    unittest.main()
