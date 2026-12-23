import importlib.util
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
_REAPER_PATH = Path(os.environ.get("REAPER_PATH", _ROOT / "scripts" / "orphan-reaper.py"))
_SPEC = importlib.util.spec_from_file_location("orphan_reaper_integration", _REAPER_PATH)
reaper = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = reaper
_SPEC.loader.exec_module(reaper)

_TMUX = shutil.which("tmux")
_HERMES = shutil.which("hermes")
_HERMES_RUNTIME = Path(_HERMES).resolve().parents[2] / "venv" / "bin" / "hermes" if _HERMES else None
if _HERMES_RUNTIME and not _HERMES_RUNTIME.is_file():
    _HERMES_RUNTIME = Path(_HERMES)


class OrphanReaperIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _TMUX or not _HERMES:
            raise unittest.SkipTest("tmux and hermes are required")
        cls._tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="sora-reaper-integration-")
        cls.root = Path(cls._tmp.name)
        cls.home = cls.root / "home"
        cls.hermes_home = cls.home / ".hermes"
        cls.reaper_home = cls.root / "reaper-hermes"
        cls.socket = cls.root / "tmux.sock"
        cls.home.mkdir()
        cls.hermes_home.mkdir()
        cls.reaper_home.mkdir()
        cls.env = os.environ.copy()
        for key in (
            "TMUX",
            "HERMES_PROFILE",
            "HERMES_KANBAN_WORKSPACES_ROOT",
            "HERMES_KANBAN_ATTACHMENTS_ROOT",
        ):
            cls.env.pop(key, None)
        cls.env.update({
            "HOME": str(cls.home),
            "HERMES_HOME": str(cls.hermes_home),
            "HERMES_KANBAN_DB": str(cls.root / "kanban.db"),
            "HERMES_KANBAN_BOARD": "default",
        })
        shim_dir = cls.root / "bin"
        shim_dir.mkdir()
        shim = shim_dir / "tmux"
        shim.write_text(
            f"#!/bin/sh\nexec {shlex.quote(_TMUX)} -S {shlex.quote(str(cls.socket))} \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        hermes_shim = shim_dir / "hermes"
        hermes_shim.write_text(
            f"#!/bin/sh\nexec {shlex.quote(str(_HERMES_RUNTIME))} \"$@\"\n",
            encoding="utf-8",
        )
        hermes_shim.chmod(0o700)
        cls.env["PATH"] = f"{shim_dir}{os.pathsep}{cls.env['PATH']}"

    @classmethod
    def tearDownClass(cls):
        subprocess.run(
            [_TMUX, "-S", str(cls.socket), "kill-server"],
            env=cls.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        for attempt in range(20):
            try:
                cls._tmp.cleanup()
                break
            except OSError:
                if attempt == 19:
                    raise
                time.sleep(0.1)

    def setUp(self):
        self.sessions = []

    def tearDown(self):
        for name in self.sessions:
            self.tmux("kill-session", "-t", f"={name}", check=False)

    def tmux(self, *args, check=True):
        result = subprocess.run(
            [_TMUX, "-S", str(self.socket), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if check:
            self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result

    def kanban(self, *args, board="default"):
        result = subprocess.run(
            [_HERMES_RUNTIME, "kanban", "--board", board, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result

    def copy_default_db(self, target_db):
        source = sqlite3.connect(self.hermes_home / "kanban.db")
        target = sqlite3.connect(target_db)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()

    def create_task(self, done=False, board="default"):
        result = self.kanban("create", "synthetic orphan reaper integration", "--json", board=board)
        task_id = json.loads(result.stdout)["id"]
        if done:
            self.kanban("complete", task_id, "--force", "--result", "synthetic completion", board=board)
        shown = json.loads(self.kanban("show", task_id, "--json", board=board).stdout)
        self.assertEqual(shown["task"]["status"], "done" if done else "ready")
        self.copy_default_db(self.env["HERMES_KANBAN_DB"])
        return task_id

    def duplicate_task(self, task_id, board):
        source = self.hermes_home / "kanban.db"
        target = self.hermes_home / "kanban" / "boards" / board / "kanban.db"
        connection = sqlite3.connect(target)
        try:
            connection.execute("ATTACH DATABASE ? AS source", (str(source),))
            connection.execute("INSERT INTO tasks SELECT * FROM source.tasks WHERE id = ?", (task_id,))
            connection.commit()
        finally:
            connection.close()
        shown = json.loads(self.kanban("show", task_id, "--json", board=board).stdout)
        self.assertEqual(shown["task"]["status"], "done")

    def send(self, name, text):
        self.tmux("send-keys", "-t", f"={name}:", "-l", text)
        self.tmux("send-keys", "-t", f"={name}:", "Enter")

    def wait_for_output(self, name, marker):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.tmux("capture-pane", "-t", f"={name}:", "-p")
            if marker in result.stdout:
                return result.stdout
            time.sleep(0.05)
        self.fail(f"marker {marker!r} not visible in synthetic session {name}")

    def start_session(self, task_id, picker=False, child=False, metadata=True, tmux_home=True):
        name = f"t2-{task_id}"
        task_dir = self.hermes_home / "tasks" / name
        task_dir.mkdir(parents=True)
        if metadata:
            (task_dir / "meta.json").write_text(json.dumps({
                "task_id": name,
                "kanban_task_id": task_id,
                "kanban_board": "default",
            }), encoding="utf-8")
        self.tmux(
            "new-session", "-d", "-s", name, "-x", "120", "-y", "40",
            "/bin/bash --noprofile --norc -i",
        )
        self.sessions.append(name)
        if tmux_home:
            self.tmux("set-environment", "-t", f"={name}", "HERMES_HOME", str(self.hermes_home))
        else:
            self.tmux("set-environment", "-u", "-t", f"={name}", "HERMES_HOME")
        if picker:
            self.send(name, "printf '(untitled) 0 msgs\\n(untitled) 0 msgs\\n'")
            self.wait_for_output(name, "(untitled) 0 msgs")
        else:
            self.send(name, "echo SYNTHETIC_COMPLETE")
            self.wait_for_output(name, "SYNTHETIC_COMPLETE")
        if child:
            self.send(name, "sleep 30 &")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                pane = self.tmux(
                    "display-message", "-p", "-t", f"={name}:", "#{pane_pid}"
                ).stdout.strip()
                processes = subprocess.run(
                    ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=False
                )
                if any(
                    len(line.split()) == 2 and int(line.split()[1]) == int(pane)
                    for line in processes.stdout.splitlines()
                ):
                    break
                time.sleep(0.05)
            else:
                self.fail("synthetic child process did not start")
        return name

    def run_reaper(self):
        env = dict(self.env, HERMES_HOME=str(self.reaper_home))
        with patch.dict(os.environ, env, clear=True), \
                patch.object(reaper.time, "time", return_value=time.time() + 3600):
            reaper.main()

    def session_exists(self, name):
        result = self.tmux(
            "display-message", "-p", "-t", f"={name}:", "#{session_id}\t#{session_name}", check=False
        )
        fields = result.stdout.strip().split("\t")
        return (
            result.returncode == 0
            and len(fields) == 2
            and fields[0].startswith("$")
            and fields[1] == name
        )

    def wait_for_session_exit(self, name):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not self.session_exists(name):
                return
            time.sleep(0.05)
        self.fail(f"synthetic session {name} still exists: {self.diagnostics(name)}")

    def assert_session_preserved(self, name):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            self.assertTrue(self.session_exists(name), f"synthetic session {name} was killed")
            time.sleep(0.05)

    def diagnostics(self, name):
        pane = self.tmux("capture-pane", "-t", f"={name}:", "-p").stdout
        panes = self.tmux(
            "list-panes", "-s", "-t", f"={name}", "-F", "#{pane_pid}\t#{pane_current_command}"
        ).stdout
        activity = self.tmux(
            "display-message", "-p", "-t", f"={name}:", "#{session_activity}"
        ).stdout
        home = self.tmux("show-environment", "-t", f"={name}", "HERMES_HOME", check=False).stdout
        processes = subprocess.run(
            ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=False
        ).stdout
        return {"pane": pane, "panes": panes, "activity": activity, "home": home, "ps": processes}

    def test_done_kill_and_representative_preserved_states(self):
        with self.subTest(state="done-inactive-no-child"):
            name = self.start_session(self.create_task(done=True))
            self.run_reaper()
            self.wait_for_session_exit(name)

        with self.subTest(state="ready"):
            name = self.start_session(self.create_task())
            self.run_reaper()
            self.assert_session_preserved(name)

        with self.subTest(state="ambiguous-picker"):
            name = self.start_session(self.create_task(done=True), picker=True)
            self.run_reaper()
            self.assert_session_preserved(name)

        with self.subTest(state="active-child"):
            name = self.start_session(self.create_task(done=True), child=True)
            self.run_reaper()
            self.assert_session_preserved(name)

        with self.subTest(state="missing-kanban-task"):
            name = self.start_session("t_ffffffff")
            self.run_reaper()
            self.assert_session_preserved(name)

    def test_standard_t2_without_tmux_home_or_metadata(self):
        with self.subTest(state="unique-done"):
            name = self.start_session(
                self.create_task(done=True), metadata=False, tmux_home=False
            )
            self.run_reaper()
            self.wait_for_session_exit(name)

        with self.subTest(state="ambiguous-boards"):
            self.kanban("boards", "create", "alpha")
            task_id = self.create_task(done=True)
            self.duplicate_task(task_id, "alpha")
            name = self.start_session(task_id, metadata=False, tmux_home=False)
            self.run_reaper()
            self.assert_session_preserved(name)

    def test_c_locale_tmux_formats_remain_readable(self):
        name = self.start_session("t_fffffffe")
        identity = self.tmux(
            "display-message", "-p", "-t", f"={name}:", "#{session_id}"
        ).stdout.strip()
        with patch.dict(os.environ, dict(self.env, LANG="C", LC_ALL="C"), clear=True):
            self.assertIn((name, identity), reaper.tmux_sessions())
            self.assertTrue(reaper.shell_only(identity))

    def test_fix3_f1_target_kanban_db_pin_overrides_done_hermes_home(self):
        task_id = self.create_task()
        target_db = self.root / "target-kanban" / "kanban.db"
        target_db.parent.mkdir()
        self.copy_default_db(target_db)
        self.kanban("complete", task_id, "--force", "--result", "synthetic completion")

        target_env = dict(
            self.env,
            HERMES_KANBAN_DB=str(target_db),
            HERMES_KANBAN_TASK=task_id,
        )
        shown = subprocess.run(
            [_HERMES_RUNTIME, "kanban", "--board", "default", "show", task_id, "--json"],
            env=target_env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        self.assertEqual(shown.returncode, 0, (shown.stdout, shown.stderr))
        self.assertEqual(json.loads(shown.stdout)["task"]["status"], "ready")

        original_db = self.env["HERMES_KANBAN_DB"]
        try:
            self.env["HERMES_KANBAN_DB"] = str(target_db)
            name = self.start_session(task_id)
        finally:
            self.env["HERMES_KANBAN_DB"] = original_db
        self.run_reaper()
        self.assert_session_preserved(name)


if __name__ == "__main__":
    unittest.main()
