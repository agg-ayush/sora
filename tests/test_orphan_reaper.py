import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("orphan_reaper", _ROOT / "scripts" / "orphan-reaper.py")
reaper = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = reaper
_SPEC.loader.exec_module(reaper)

_NOW = 1_800_000_000
_OLD = _NOW - 3_600


class ReaperHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tasks = Path(self.tmp.name) / "default-home" / "tasks"
        self.tasks.mkdir(parents=True)
        self.hermes_home = self.tasks.parent
        self.target_home = self.hermes_home
        self.name = "alp-empty"
        self.session_id = "$41"
        self.session_exists = True
        self.survivor = False
        self.pane = "(untitled)                 0 msgs\n$ "
        self.activity = _OLD
        self.attached = 0
        self.panes = [(410, "bash")]
        self.current_panes = None
        self.children = {}
        self.calls = []
        self.killed = []
        self.killed_ids = []
        self.kill_attempts = []
        self.activity_error = False
        self.panes_error = False
        self.ps_error = False
        self.ps_style = "linux"
        self.process_rows = None
        self.transition = None
        self.current_tmux_pane = None

    def tearDown(self):
        self.tmp.cleanup()

    def after_validation(self, evidence):
        if self.transition == "activity" and evidence == "activity":
            self.activity = _NOW
            self.transition = None
        elif self.transition == "task" and evidence == "panes":
            (self.tasks / self.name).mkdir()
            self.transition = None
        elif evidence == "ps" and self.transition in {"child", "exit", "replace", "prefix"}:
            transition = self.transition
            self.transition = None
            if transition == "child":
                self.children[410] = [411]
            else:
                self.session_exists = transition == "replace"
                self.survivor = transition == "prefix"
                if transition == "replace":
                    self.session_id = "$99"

    def fake_sh(self, *args, **kwargs):
        self.calls.append(args)
        if args == ("tmux", "list-sessions", "-F", "#{session_id} #{session_name}"):
            rc = 0 if self.session_exists else 1
            out = f"{self.session_id} {self.name}\n" if rc == 0 else ""
            return subprocess.CompletedProcess(args, rc, out, "no sessions" if rc else "")
        if args[:3] == ("tmux", "capture-pane", "-t"):
            return subprocess.CompletedProcess(args, 0, self.pane, "")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{session_id}":
            rc = 0 if self.session_exists else 1
            out = f"{self.session_id}\n" if rc == 0 else ""
            return subprocess.CompletedProcess(args, rc, out, "missing" if rc else "")
        if args[:3] == ("tmux", "show-environment", "-t") and args[-1] == "HERMES_HOME":
            rc = 0 if self.session_exists and self.target_home is not None else 1
            out = f"HERMES_HOME={self.target_home}\n" if rc == 0 else ""
            return subprocess.CompletedProcess(args, rc, out, "unknown variable" if rc else "")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{session_attached}":
            rc = 0 if self.session_exists else 1
            out = f"{self.attached}\n" if rc == 0 else ""
            return subprocess.CompletedProcess(args, rc, out, "missing" if rc else "")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{session_activity}":
            rc = 1 if self.activity_error or not self.session_exists else 0
            out = "" if rc else f"{self.activity}\n"
            self.after_validation("activity")
            return subprocess.CompletedProcess(args, rc, out, "unreadable" if rc else "")
        if args[:2] == ("tmux", "list-panes"):
            rc = 1 if self.panes_error else 0
            panes = self.panes if "-s" in args else (self.current_panes or self.panes)
            out = "" if rc else "".join(f"{pid} {command}\n" for pid, command in panes)
            self.after_validation("panes")
            return subprocess.CompletedProcess(args, rc, out, "unreadable" if rc else "")
        if args[:2] == ("ps", "--ppid"):
            if self.ps_style == "bsd":
                return subprocess.CompletedProcess(args, 2, "", "ps: illegal option -- -")
            pids = self.children.get(int(args[2]), [])
            rc = 2 if self.ps_error else (0 if pids else 1)
            out = "" if self.ps_error else "".join(f"{pid}\n" for pid in pids)
            self.after_validation("ps")
            return subprocess.CompletedProcess(args, rc, out, "unreadable" if self.ps_error else "")
        if args == ("ps", "-axo", "pid=,ppid="):
            rows = [(pid, 1) for pid, _ in self.panes] if self.process_rows is None else self.process_rows
            rows += [(child, parent) for parent, children in self.children.items() for child in children]
            rc = 2 if self.ps_error else 0
            out = "" if self.ps_error else "".join(f"{pid} {ppid}\n" for pid, ppid in rows)
            self.after_validation("ps")
            return subprocess.CompletedProcess(args, rc, out, "unreadable" if self.ps_error else "")
        if args[:3] == ("tmux", "kill-session", "-t"):
            target = args[3]
            self.kill_attempts.append(args)
            if target.startswith("$"):
                if self.session_exists and target == self.session_id:
                    self.killed.append(self.name)
                    self.killed_ids.append(target)
                    return subprocess.CompletedProcess(args, 0, "", "")
            elif target.startswith("="):
                if self.session_exists and target == f"={self.name}":
                    self.killed.append(self.name)
                    self.killed_ids.append(self.session_id)
                    return subprocess.CompletedProcess(args, 0, "", "")
            elif self.session_exists and target == self.name:
                self.killed.append(self.name)
                self.killed_ids.append(self.session_id)
                return subprocess.CompletedProcess(args, 0, "", "")
            elif self.survivor and f"{self.name}-work".startswith(target):
                self.killed.append(f"{self.name}-work")
                self.killed_ids.append("$ survivor")
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 1, "", "session not found")
        return subprocess.CompletedProcess(args, 1, "", f"unexpected command: {args}")

    def run_main(self):
        environment = {"HERMES_HOME": str(self.hermes_home)}
        if self.current_tmux_pane is not None:
            environment["TMUX_PANE"] = self.current_tmux_pane
        with patch.object(reaper, "sh", side_effect=self.fake_sh), \
                patch.object(reaper.time, "time", return_value=_NOW), \
                patch.dict(os.environ, environment, clear=True):
            reaper.main()


class EmptySessionTest(ReaperHarness):
    def test_deletes_proven_empty_inactive_shell_only_session(self):
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kill_attempts[-1][3], self.session_id)

    def test_deletes_live_shaped_bash_shell_prompt(self):
        self.pane = "(untitled) 0 msgs\nbash-5.2$"
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kill_attempts[-1][3], self.session_id)

    def test_f5_deletes_with_mac_bsd_shaped_process_query(self):
        self.ps_style = "bsd"
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertIn(("ps", "-axo", "pid=,ppid="), self.calls)

    def test_fix2_f3_deletes_zsh_session_at_mac_prompt(self):
        self.pane = "(untitled) 0 msgs\nuser@host ~ %"
        self.panes = [(410, "zsh")]
        self.ps_style = "bsd"
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kill_attempts[-1][3], self.session_id)

    def test_f1_rejects_misleading_historical_duplicate_and_unbound_picker_rows(self):
        panes = (
            "not (untitled) 0 msgs\n$ ",
            "named session 0 msgs\n(untitled) 0 msgs\n$ ",
            "(untitled) 0 msgs\nnamed session 0 msgs\n$ ",
            "(untitled) 0 msgs\n(untitled) 0 msgs\n$ ",
            "(untitled) 0 msgs\nDone\n$ ",
            "other-session (untitled) 0 msgs\n$ ",
        )
        for pane in panes:
            with self.subTest(pane=pane):
                self.pane = pane
                self.killed.clear()
                self.kill_attempts.clear()
                self.run_main()
                self.assertEqual(self.killed, [])
                self.assertEqual(self.kill_attempts, [])

    def test_preserves_missing_or_contradictory_picker_evidence(self):
        for pane in ("$ ", "(untitled) 1 msgs\n$ ", "named session 0 msgs\n$ ", "(untitled) 0 msgs\n(untitled) 2 msgs\n$ "):
            with self.subTest(pane=pane):
                self.pane = pane
                self.killed.clear()
                self.run_main()
                self.assertEqual(self.killed, [])

    def test_preserves_recent_session(self):
        self.activity = _NOW - 10
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_f13_preserves_negative_activity(self):
        self.activity = -1
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_preserves_active_process_and_any_child(self):
        for panes, children in (([(410, "claude")], {}), ([(410, "bash")], {410: [411]}), ([(410, "bash"), (420, "bash")], {})):
            with self.subTest(panes=panes, children=children):
                self.panes = panes
                self.children = children
                self.killed.clear()
                self.run_main()
                self.assertEqual(self.killed, [])

    def test_f2_preserves_child_in_non_current_window(self):
        self.panes = [(410, "bash"), (420, "bash")]
        self.current_panes = [(410, "bash")]
        self.children = {420: [421]}
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertTrue(any(call[:2] == ("tmux", "list-panes") and "-s" in call for call in self.calls))

    def test_preserves_task_linked_session(self):
        linked = self.tasks / "other-task"
        linked.mkdir()
        (linked / "meta.json").write_text(json.dumps({"tmux": self.name}))
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_preserves_unicode_task_linked_session(self):
        self.name = "devé"
        linked = self.tasks / "other-task"
        linked.mkdir()
        (linked / "meta.json").write_text(json.dumps({"tmux": self.name}))
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_preserves_duplicate_key_task_linkage(self):
        linked = self.tasks / "other-task"
        linked.mkdir()
        (linked / "meta.json").write_text(
            f'{{"tmux":"{self.name}","tmux":"unrelated"}}',
            encoding="utf-8",
        )
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_f12_preserves_exact_and_prefixed_task_directories_without_metadata(self):
        for directory in (self.name, f"{self.name}-follow-up"):
            with self.subTest(directory=directory):
                (self.tasks / directory).mkdir()
                self.run_main()
                self.assertEqual(self.killed, [])
                self.assertEqual(self.kill_attempts, [])
                (self.tasks / directory).rmdir()
                self.killed.clear()
                self.kill_attempts.clear()

    def test_f6_custom_hermes_home_linkage_overrides_unrelated_default_metadata(self):
        other = self.tasks / "other-task"
        other.mkdir()
        (other / "meta.json").write_text(json.dumps({"tmux": "unrelated"}))
        self.hermes_home = Path(self.tmp.name) / "custom-home"
        self.target_home = self.hermes_home
        linked = self.hermes_home / "tasks" / "custom-task"
        linked.mkdir(parents=True)
        (linked / "meta.json").write_text(json.dumps({"tmux": self.name}))
        self.run_main()
        self.assertEqual(self.killed, [])

    def test_fix2_f2_uses_target_home_instead_of_reaper_home(self):
        self.target_home = Path(self.tmp.name) / "target-home"
        linked = self.target_home / "tasks" / "target-task"
        linked.mkdir(parents=True)
        (linked / "meta.json").write_text(json.dumps({"tmux": self.name}))
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_fix2_f2_preserves_when_target_home_is_unknown(self):
        self.target_home = None
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_preserves_when_task_evidence_is_missing_or_unreadable(self):
        for missing_root, invalid_json in ((True, False), (False, True)):
            with self.subTest(missing_root=missing_root, invalid_json=invalid_json):
                if missing_root:
                    self.tasks.rmdir()
                else:
                    self.tasks.mkdir(exist_ok=True)
                    other = self.tasks / "other"
                    other.mkdir(exist_ok=True)
                    (other / "meta.json").write_text("not json")
                self.killed.clear()
                self.run_main()
                self.assertEqual(self.killed, [])

    def test_preserves_when_tmux_or_process_evidence_is_unreadable(self):
        for field in ("activity_error", "panes_error", "ps_error"):
            with self.subTest(field=field):
                setattr(self, field, True)
                self.killed.clear()
                self.run_main()
                self.assertEqual(self.killed, [])
                setattr(self, field, False)

    def test_f3_child_process_mutation_before_kill_aborts(self):
        self.transition = "child"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_f3_task_linkage_mutation_before_kill_aborts(self):
        self.transition = "task"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_f3_activity_mutation_before_kill_aborts(self):
        self.transition = "activity"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_f4_original_session_exit_before_kill_aborts(self):
        self.transition = "exit"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_f4_same_name_replacement_before_kill_aborts(self):
        self.transition = "replace"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_f4_prefix_named_survivor_is_never_killed(self):
        self.transition = "prefix"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])


class BasicSessionTest(ReaperHarness):
    def setUp(self):
        super().setUp()
        self.name = "rox-patch-fix"

    def test_deletes_proven_empty_inactive_shell_only_basic_session(self):
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kill_attempts[-1][3], self.session_id)

    def test_preserves_non_empty_basic_session(self):
        self.pane = "(untitled) 1 msgs\n$ "
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_preserves_active_basic_session(self):
        self.pane = "(untitled) 0 msgs\n❯"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_preserves_basic_session_with_child_process(self):
        self.children = {410: [411]}
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_never_heals_basic_session_prompts(self):
        for pane in (
            "Compact this conversation? [y/N]\n❯",
            "/rate-limit-options\n1. Stop and wait for limit to reset\n❯",
            "redacted_thinking cannot be modified",
        ):
            with self.subTest(pane=pane):
                self.pane = pane
                self.killed.clear()
                self.kill_attempts.clear()
                self.calls.clear()
                self.run_main()
                self.assertEqual(self.killed, [])
                self.assertEqual(self.kill_attempts, [])
                self.assertFalse(any(call[:3] == ("tmux", "send-keys", "-t") for call in self.calls))

    def test_never_applies_completed_cleanup_to_basic_session(self):
        self.pane = "Implementation complete\n$ "
        with patch.object(reaper, "completed_session", return_value=True) as completed:
            self.run_main()
        completed.assert_not_called()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_preserves_current_tmux_session(self):
        self.current_tmux_pane = "%1"
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_preserves_attached_basic_session(self):
        self.attached = 1
        self.run_main()
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def test_literal_special_session_names_are_exact_targets(self):
        self.assertEqual(reaper.exact_target("$0"), "=$0")
        self.assertEqual(reaper.exact_target("=foo"), "==foo")

    def test_special_named_session_uses_enumerated_identity_for_deletion(self):
        for name in ("$0", "=foo"):
            with self.subTest(name=name):
                self.name = name
                self.killed.clear()
                self.kill_attempts.clear()
                self.run_main()
                self.assertEqual(self.killed, [name])
                self.assertEqual(self.kill_attempts[-1][3], self.session_id)


class CompletedSessionTest(ReaperHarness):
    def setUp(self):
        super().setUp()
        self.name = "t2-t_ab12cd34"
        self.task_id = "t_ab12cd34"
        self.board = "scratch-board"
        self.pane = "Implementation complete\n$ "
        self.kanban_state = Path(self.tmp.name) / "kanban-state.json"
        self.kanban_error = False
        self.kanban_reads = 0
        self.kanban_transition = None
        self.kanban_home_reads = []
        self.reaper_kanban_state = None
        self.write_metadata()
        self.write_kanban("done")

    def write_metadata(self, **overrides):
        metadata = {
            "task_id": self.name,
            "kanban_task_id": self.task_id,
            "kanban_board": self.board,
        }
        metadata.update(overrides)
        task_dir = self.tasks / self.name
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")

    def write_kanban(self, status, task_id=None):
        self.kanban_state.write_text(json.dumps({
            "task": {"id": task_id or self.task_id, "status": status},
        }), encoding="utf-8")

    def fake_sh(self, *args, **kwargs):
        if args[:2] == ("hermes", "kanban"):
            self.calls.append(args)
            self.kanban_reads += 1
            home = (kwargs.get("env") or os.environ).get("HERMES_HOME")
            self.kanban_home_reads.append(home)
            state_path = self.kanban_state
            if self.reaper_kanban_state is not None and home != str(self.target_home):
                state_path = self.reaper_kanban_state
            if self.kanban_transition and self.kanban_reads == 2:
                self.write_kanban(self.kanban_transition)
            if self.kanban_error:
                return subprocess.CompletedProcess(args, 1, "", "unreadable")
            try:
                out = state_path.read_text(encoding="utf-8")
            except OSError as exc:
                return subprocess.CompletedProcess(args, 1, "", str(exc))
            return subprocess.CompletedProcess(args, 0, out, "")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{pane_pid}":
            return subprocess.CompletedProcess(args, 0, "410\n", "")
        return super().fake_sh(*args, **kwargs)

    def run_main(self):
        with patch.object(Path, "read_bytes", return_value=b""):
            super().run_main()

    def clear_run(self):
        self.killed.clear()
        self.killed_ids.clear()
        self.kill_attempts.clear()
        self.calls.clear()
        self.kanban_reads = 0
        self.kanban_home_reads.clear()

    def assert_preserved(self):
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def kanban_calls(self):
        return [call for call in self.calls if call[:2] == ("hermes", "kanban")]

    def test_reaps_exact_done_inactive_shell_only_non_empty_session(self):
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kill_attempts[-1][3], self.session_id)
        expected = ("hermes", "kanban", "--board", self.board, "show", self.task_id, "--json")
        self.assertEqual(self.kanban_calls(), [expected, expected])

    def test_preserves_attached_completed_session(self):
        self.attached = 1
        self.run_main()
        self.assert_preserved()

    def test_never_heals_current_tmux_session(self):
        self.current_tmux_pane = "%1"
        self.pane = "redacted_thinking cannot be modified"
        self.run_main()
        self.assert_preserved()

    def test_fix1_f1_kanban_reads_use_target_home_with_conflicting_states(self):
        self.hermes_home = Path(self.tmp.name) / "reaper-home"
        self.hermes_home.mkdir()
        self.reaper_kanban_state = self.hermes_home / "kanban-state.json"
        for target_status, reaper_status, should_reap, reads in (
            ("active", "done", False, 1),
            ("done", "active", True, 2),
        ):
            with self.subTest(target_status=target_status, reaper_status=reaper_status):
                self.write_kanban(target_status)
                self.reaper_kanban_state.write_text(json.dumps({
                    "task": {"id": self.task_id, "status": reaper_status},
                }), encoding="utf-8")
                self.clear_run()
                self.run_main()
                if should_reap:
                    self.assertEqual(self.killed, [self.name])
                else:
                    self.assert_preserved()
                self.assertEqual(self.kanban_home_reads, [str(self.target_home)] * reads)

    def test_preserves_non_exact_session_identities_without_reading_kanban(self):
        for name in (
            "t2-t_ab12cd34-impl",
            "t2-t_ab12cd34-review-r1",
            "t2-t_ab12cd345",
            "t2-not-a-task",
            "t1-t_ab12cd34",
            "alp-t_ab12cd34",
        ):
            with self.subTest(name=name):
                self.name = name
                self.write_metadata()
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.assertEqual(self.kanban_calls(), [])

    def test_preserves_every_non_terminal_kanban_state(self):
        for status in ("active", "blocked", "needs-input", "needs_input", "review", "ready"):
            with self.subTest(status=status):
                self.write_kanban(status)
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_preserves_missing_task_or_kanban_state(self):
        for missing in ("metadata", "task-directory", "kanban"):
            with self.subTest(missing=missing):
                if missing == "metadata":
                    (self.tasks / self.name / "meta.json").unlink()
                elif missing == "task-directory":
                    (self.tasks / self.name / "meta.json").unlink()
                    (self.tasks / self.name).rmdir()
                else:
                    self.kanban_state.unlink()
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.write_metadata()
                self.write_kanban("done")

    def test_preserves_contradictory_identity_or_board_metadata(self):
        for overrides in (
            {"task_id": "t2-t_deadbeef"},
            {"kanban_task_id": "t_deadbeef"},
            {"kanban_board": ""},
            {"kanban_board": None},
        ):
            with self.subTest(overrides=overrides):
                self.write_metadata(**overrides)
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_preserves_kanban_response_for_a_different_task(self):
        self.write_kanban("done", task_id="t_deadbeef")
        self.run_main()
        self.assert_preserved()

    def test_fix1_f4_preserves_duplicate_identity_and_status_keys(self):
        for failure in ("metadata-task", "metadata-kanban", "kanban-status"):
            with self.subTest(failure=failure):
                if failure == "metadata-task":
                    (self.tasks / self.name / "meta.json").write_text(
                        '{"task_id":"t2-t_deadbeef","task_id":"t2-t_ab12cd34",'
                        '"kanban_task_id":"t_ab12cd34","kanban_board":"scratch-board"}',
                        encoding="utf-8",
                    )
                elif failure == "metadata-kanban":
                    (self.tasks / self.name / "meta.json").write_text(
                        '{"task_id":"t2-t_ab12cd34","kanban_task_id":"t_deadbeef",'
                        '"kanban_task_id":"t_ab12cd34","kanban_board":"scratch-board"}',
                        encoding="utf-8",
                    )
                else:
                    self.kanban_state.write_text(
                        '{"task":{"id":"t_ab12cd34","status":"running","status":"done"}}',
                        encoding="utf-8",
                    )
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.write_metadata()
                self.write_kanban("done")

    def test_preserves_unreadable_or_malformed_state(self):
        for failure in ("metadata-json", "kanban-json", "kanban-command", "kanban-shape"):
            with self.subTest(failure=failure):
                if failure == "metadata-json":
                    (self.tasks / self.name / "meta.json").write_text("not json", encoding="utf-8")
                elif failure == "kanban-json":
                    self.kanban_state.write_text("{", encoding="utf-8")
                elif failure == "kanban-command":
                    self.kanban_error = True
                else:
                    self.kanban_state.write_text('{"task": []}', encoding="utf-8")
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.write_metadata()
                self.write_kanban("done")
                self.kanban_error = False

    def test_preserves_recent_negative_or_unreadable_activity(self):
        for activity, error in ((_NOW - 10, False), (-1, False), (_OLD, True)):
            with self.subTest(activity=activity, error=error):
                self.activity = activity
                self.activity_error = error
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_preserves_active_process_and_any_child(self):
        for panes, children in (
            ([(410, "claude")], {}),
            ([(410, "bash")], {410: [411]}),
            ([(410, "bash"), (420, "bash")], {}),
        ):
            with self.subTest(panes=panes, children=children):
                self.panes = panes
                self.children = children
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_preserves_unreadable_process_state(self):
        for field in ("panes_error", "ps_error"):
            with self.subTest(field=field):
                setattr(self, field, True)
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                setattr(self, field, False)

    def test_fix1_f3_preserves_blank_or_incomplete_process_listing(self):
        for rows in ([], [(999, 1)]):
            with self.subTest(rows=rows):
                self.process_rows = rows
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_done_task_with_empty_picker_evidence_keeps_empty_session_behavior(self):
        self.pane = "(untitled) 0 msgs\n$ "
        self.run_main()
        self.assert_preserved()

    def test_fix1_f2_preserves_duplicate_historical_and_unbound_picker_rows(self):
        for pane in (
            "(untitled) 0 msgs\n(untitled) 0 msgs\n$ ",
            "(untitled) 0 msgs\nDone\n$ ",
            "other-session (untitled) 0 msgs\n$ ",
        ):
            with self.subTest(pane=pane):
                self.pane = pane
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_kanban_state_mutation_before_kill_aborts(self):
        self.kanban_transition = "active"
        self.run_main()
        self.assert_preserved()
        self.assertEqual(len(self.kanban_calls()), 2)


class StandardT2SessionTest(ReaperHarness):
    def setUp(self):
        super().setUp()
        self.name = "t2-t_ab12cd34"
        self.task_id = "t_ab12cd34"
        self.pane = "Implementation complete\n$ "
        self.target_home = None
        self.kanban_reads = 0
        self.kanban_home_reads = []
        self.kanban_pin_reads = []
        self.kanban_db_reads = []
        self.process_home = Path(self.tmp.name) / "process-home"
        self.process_hermes_home = None
        self.process_kanban_home = None
        self.process_kanban_db = None
        self.process_environment = None
        self.process_boards = None
        self.process_kanban_home_boards = None
        self.process_kanban_db_boards = None
        self.ambient_kanban_home = None
        self.ambient_boards = None
        self.default_hermes = self.process_home / ".hermes"
        self.default_tasks = self.default_hermes / "tasks"
        (self.default_tasks / self.name).mkdir(parents=True)
        self.boards = {}
        self.boards_error = False
        self.boards_raw = None
        self.board_errors = set()
        self.set_board("default", "done")

    def clear_run(self):
        self.killed.clear()
        self.killed_ids.clear()
        self.kill_attempts.clear()
        self.calls.clear()
        self.kanban_reads = 0
        self.kanban_home_reads.clear()
        self.kanban_pin_reads.clear()
        self.kanban_db_reads.clear()

    def assert_preserved(self):
        self.assertEqual(self.killed, [])
        self.assertEqual(self.kill_attempts, [])

    def kanban_calls(self):
        return [call for call in self.calls if call[:2] == ("hermes", "kanban")]

    def set_board(self, board, status, task_id=None):
        self.boards[board] = {
            "task": {"id": task_id or self.task_id, "status": status},
        }

    def write_default_metadata(self, **overrides):
        metadata = {
            "task_id": self.name,
            "kanban_task_id": self.task_id,
            "kanban_board": "default",
        }
        metadata.update(overrides)
        (self.default_tasks / self.name / "meta.json").write_text(
            json.dumps(metadata), encoding="utf-8"
        )

    def fake_sh(self, *args, **kwargs):
        if args[:2] == ("hermes", "kanban"):
            self.calls.append(args)
            self.kanban_reads += 1
            environment = kwargs.get("env") or os.environ
            home = environment.get("HERMES_HOME")
            kanban_home = environment.get("HERMES_KANBAN_HOME")
            kanban_db = environment.get("HERMES_KANBAN_DB")
            self.kanban_home_reads.append(home)
            self.kanban_pin_reads.append(kanban_home)
            self.kanban_db_reads.append(kanban_db)
            boards = self.boards
            if self.process_boards is not None and home == str(self.process_hermes_home):
                boards = self.process_boards
            if self.ambient_boards is not None and kanban_home == str(self.ambient_kanban_home):
                boards = self.ambient_boards
            if (
                self.process_kanban_home_boards is not None
                and kanban_home == str(self.process_kanban_home)
            ):
                boards = self.process_kanban_home_boards
            if self.process_kanban_db_boards is not None and kanban_db == str(self.process_kanban_db):
                boards = self.process_kanban_db_boards
            if args[2:4] == ("boards", "list"):
                if self.boards_error:
                    return subprocess.CompletedProcess(args, 1, "", "unreadable boards")
                out = self.boards_raw if self.boards_raw is not None else json.dumps([
                    {"slug": board} for board in boards
                ])
                return subprocess.CompletedProcess(args, 0, out, "")
            if len(args) >= 6 and args[2] == "--board":
                board = args[3]
                if board in self.board_errors:
                    return subprocess.CompletedProcess(args, 1, "", "unreadable task")
                state = boards.get(board)
                if state is None:
                    return subprocess.CompletedProcess(args, 1, "", f"no such task: {self.task_id}")
                out = state if isinstance(state, str) else json.dumps(state)
                return subprocess.CompletedProcess(args, 0, out, "")
            return subprocess.CompletedProcess(args, 1, "", "unexpected kanban command")
        if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{pane_pid}":
            return subprocess.CompletedProcess(args, 0, "410\n", "")
        return super().fake_sh(*args, **kwargs)

    def run_main(self):
        if self.process_environment is None:
            entries = []
            if self.process_hermes_home is not None:
                entries.append(f"HERMES_HOME={self.process_hermes_home}".encode())
            if self.process_home is not None:
                entries.append(f"HOME={self.process_home}".encode())
            if self.process_kanban_home is not None:
                entries.append(f"HERMES_KANBAN_HOME={self.process_kanban_home}".encode())
            if self.process_kanban_db is not None:
                entries.append(f"HERMES_KANBAN_DB={self.process_kanban_db}".encode())
            self.process_environment = b"\0".join(entries) + (b"\0" if entries else b"")
        environment = {"HERMES_HOME": str(self.hermes_home)}
        if self.ambient_kanban_home is not None:
            environment["HERMES_KANBAN_HOME"] = str(self.ambient_kanban_home)
        with patch.object(reaper, "sh", side_effect=self.fake_sh), \
                patch.object(reaper.time, "time", return_value=_NOW), \
                patch.dict(os.environ, environment, clear=True), \
                patch.object(Path, "read_bytes", return_value=self.process_environment):
            reaper.main()

    def test_fix1_f7_unique_done_task_without_tmux_home_or_metadata_is_reaped(self):
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertEqual(self.kanban_home_reads, [str(self.default_hermes)] * 4)

    def test_fix1_f7_preserves_no_match(self):
        self.boards["default"] = None
        self.run_main()
        self.assert_preserved()

    def test_fix1_f7_preserves_multiple_matches_and_reads_every_board(self):
        self.set_board("alpha", "done")
        self.set_board("beta", "active")
        self.run_main()
        self.assert_preserved()
        shows = [call for call in self.kanban_calls() if len(call) > 2 and call[2] == "--board"]
        self.assertEqual({call[3] for call in shows}, {"default", "alpha", "beta"})

    def test_fix1_f7_preserves_mismatched_task_id(self):
        self.set_board("default", "done", task_id="t_deadbeef")
        self.run_main()
        self.assert_preserved()

    def test_fix1_f7_preserves_non_done_unique_match(self):
        for status in ("active", "blocked", "review", "ready"):
            with self.subTest(status=status):
                self.set_board("default", status)
                self.clear_run()
                self.run_main()
                self.assert_preserved()

    def test_fix1_f7_preserves_unreadable_board_or_task_state(self):
        for failure in ("boards-error", "boards-json", "boards-shape", "show-error", "show-json"):
            with self.subTest(failure=failure):
                self.boards_error = failure == "boards-error"
                self.boards_raw = "{" if failure == "boards-json" else ("{}" if failure == "boards-shape" else None)
                self.board_errors = {"default"} if failure == "show-error" else set()
                self.boards["default"] = "{" if failure == "show-json" else self.boards["default"]
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.boards_error = False
                self.boards_raw = None
                self.board_errors = set()
                self.set_board("default", "done")

    def test_fix1_f7_default_metadata_is_used_without_board_search(self):
        self.write_default_metadata()
        self.run_main()
        self.assertEqual(self.killed, [self.name])
        self.assertFalse(any(call[2:4] == ("boards", "list") for call in self.kanban_calls()))

    def test_fix1_f7_invalid_default_metadata_is_not_replaced_by_board_search(self):
        self.write_default_metadata(kanban_task_id="t_deadbeef")
        self.run_main()
        self.assert_preserved()
        self.assertEqual(self.kanban_calls(), [])

    def test_fix2_f2_process_hermes_home_overrides_conflicting_process_home(self):
        self.process_hermes_home = Path(self.tmp.name) / "target-hermes"
        (self.process_hermes_home / "tasks" / self.name).mkdir(parents=True)
        self.process_boards = {}
        for target_status, should_reap, reads in (
            ("active", False, 2),
            ("done", True, 4),
        ):
            with self.subTest(target_status=target_status):
                self.process_boards["default"] = {
                    "task": {"id": self.task_id, "status": target_status},
                }
                self.set_board("default", "done")
                self.clear_run()
                self.run_main()
                if should_reap:
                    self.assertEqual(self.killed, [self.name])
                else:
                    self.assert_preserved()
                self.assertEqual(
                    self.kanban_home_reads, [str(self.process_hermes_home)] * reads
                )

    def test_fix2_f2_preserves_duplicate_or_unreadable_process_home_values(self):
        for environment in (
            b"HERMES_HOME=/target\0HERMES_HOME=/other\0HOME=/home\0",
            b"HERMES_HOME=\xff\0HOME=/home\0",
            b"HOME=/home\0HOME=/other\0",
            b"HOME=\xff\0",
        ):
            with self.subTest(environment=environment):
                self.process_environment = environment
                self.clear_run()
                self.run_main()
                self.assert_preserved()
                self.assertEqual(self.kanban_calls(), [])

    def test_fix2_f3_ambient_kanban_home_does_not_override_target_home(self):
        self.ambient_kanban_home = Path(self.tmp.name) / "reaper-kanban"
        self.ambient_boards = {}
        for target_status, ambient_status, should_reap, reads in (
            ("active", "done", False, 2),
            ("done", "active", True, 4),
        ):
            with self.subTest(target_status=target_status, ambient_status=ambient_status):
                self.set_board("default", target_status)
                self.ambient_boards["default"] = {
                    "task": {"id": self.task_id, "status": ambient_status},
                }
                self.clear_run()
                self.run_main()
                if should_reap:
                    self.assertEqual(self.killed, [self.name])
                else:
                    self.assert_preserved()
                self.assertEqual(self.kanban_home_reads, [str(self.default_hermes)] * reads)
                self.assertEqual(self.kanban_pin_reads, [None] * reads)

    def test_fix3_f1_target_kanban_home_overrides_conflicting_hermes_home(self):
        self.process_kanban_home = Path(self.tmp.name) / "target-kanban-home"
        self.process_kanban_home_boards = {}
        for target_status, default_status, should_reap, reads in (
            ("active", "done", False, 2),
            ("done", "active", True, 4),
        ):
            with self.subTest(target_status=target_status, default_status=default_status):
                self.process_kanban_home_boards["default"] = {
                    "task": {"id": self.task_id, "status": target_status},
                }
                self.set_board("default", default_status)
                self.clear_run()
                self.run_main()
                if should_reap:
                    self.assertEqual(self.killed, [self.name])
                else:
                    self.assert_preserved()
                self.assertEqual(self.kanban_home_reads, [str(self.default_hermes)] * reads)
                self.assertEqual(self.kanban_pin_reads, [str(self.process_kanban_home)] * reads)
                self.assertEqual(self.kanban_db_reads, [None] * reads)

    def test_fix3_f1_target_kanban_db_overrides_conflicting_hermes_home(self):
        self.process_kanban_db = Path(self.tmp.name) / "target-kanban" / "kanban.db"
        self.process_kanban_db_boards = {}
        for target_status, default_status, should_reap, reads in (
            ("active", "done", False, 2),
            ("done", "active", True, 4),
        ):
            with self.subTest(target_status=target_status, default_status=default_status):
                self.process_kanban_db_boards["default"] = {
                    "task": {"id": self.task_id, "status": target_status},
                }
                self.set_board("default", default_status)
                self.clear_run()
                self.run_main()
                if should_reap:
                    self.assertEqual(self.killed, [self.name])
                else:
                    self.assert_preserved()
                self.assertEqual(self.kanban_home_reads, [str(self.default_hermes)] * reads)
                self.assertEqual(self.kanban_pin_reads, [None] * reads)
                self.assertEqual(self.kanban_db_reads, [str(self.process_kanban_db)] * reads)

    def test_fix3_f1_preserves_duplicate_relative_or_unreadable_target_kanban_pins(self):
        home = f"HOME={self.process_home}\0".encode()
        for variable in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB"):
            for evidence in (
                f"{variable}=/one\0{variable}=/two\0".encode(),
                f"{variable}=relative/path\0".encode(),
                f"{variable}=\xff\0".encode(),
            ):
                with self.subTest(variable=variable, evidence=evidence):
                    self.process_environment = home + evidence
                    self.clear_run()
                    self.run_main()
                    self.assert_preserved()
                    self.assertEqual(self.kanban_calls(), [])

    def test_fix2_f4_dangling_metadata_symlink_preserves_session(self):
        task_dir = self.default_tasks / self.name
        (task_dir / "meta.json").symlink_to(task_dir / "missing.json")
        self.run_main()
        self.assert_preserved()
        self.assertEqual(self.kanban_calls(), [])

    def test_fix3_f2_dangling_task_directory_symlink_preserves_session(self):
        task_dir = self.default_tasks / self.name
        task_dir.rmdir()
        task_dir.symlink_to(Path(self.tmp.name) / "missing-task-directory", target_is_directory=True)
        self.run_main()
        self.assert_preserved()
        self.assertEqual(self.kanban_calls(), [])

    def test_fix3_f2_dangling_tasks_ancestor_symlink_preserves_session(self):
        (self.default_tasks / self.name).rmdir()
        self.default_tasks.rmdir()
        self.default_tasks.symlink_to(self.default_hermes / "missing-tasks", target_is_directory=True)
        self.run_main()
        self.assert_preserved()
        self.assertEqual(self.kanban_calls(), [])

    def test_fix1_f7_unreadable_process_home_preserves_session(self):
        self.process_home = None
        self.run_main()
        self.assert_preserved()
        self.assertEqual(self.kanban_calls(), [])


class StoreBackedSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes"
        self.tasks = self.home / "tasks"
        self.tasks.mkdir(parents=True)
        self.session_id = "basic-empty"
        self.record = self.make_record()
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
        self.deleted = []
        self.cleaned = []
        self.holders = {}
        self.process_output = "1 0 init\n"
        self.routing_sweeps = []
        self.current_session_id = None
        self.routing_entry = None
        self.routing_entry_sequence = None
        self.additional_routing_entries = []
        self.before_delete = None

        test = self

        class FakeSessions:
            def get(self, session_id):
                return test.record if session_id == test.session_id else None

            def delete_if_empty(self, session_id, *, media_root):
                if session_id != test.session_id:
                    return ()
                if test.before_delete is not None:
                    before_delete = test.before_delete
                    test.before_delete = None
                    before_delete()
                test.deleted.append(session_id)
                test.routing_entry = None
                test.additional_routing_entries = []
                return (session_id,)

        class FakeRouting:
            def sweep_routing_entries_for_sessions(self, removed):
                test.routing_sweeps.append(tuple(removed))

            def routing_entry_for_session(self, session_id):
                if test.routing_entry_sequence is not None:
                    return test.routing_entry_sequence.pop(0)
                return test.routing_entry

        self.store = SimpleNamespace(
            sessions=FakeSessions(),
            routing=FakeRouting(),
            scope=SimpleNamespace(profile_dir=self.home),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def make_record(self, **overrides):
        values = {
            "session_id": self.session_id,
            "source": "cli",
            "created_source": "cli",
            "title": None,
            "message_count": 0,
            "tool_call_count": 0,
            "api_call_count": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "started_at": _OLD,
            "last_activity_at": None,
            "ended_at": _OLD,
            "last_read_at": None,
            "session_key": None,
            "parent_session_id": None,
            "pinned": False,
            "archived": False,
            "hidden": False,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def make_routing_entry(self, **overrides):
        values = {
            "session_id": self.session_id,
            "session_key": f"agent:main:local:dm:{self.session_id}",
            "platform": "local",
            "active_turn_token": None,
            "active_turn_started_at": None,
            "suspended": False,
        }
        values.update(overrides)
        return values

    def use_basic_local_session(self):
        self.record = self.make_record(
            source="tui",
            created_source="tui",
            session_key=f"agent:main:local:dm:{self.session_id}",
        )
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)

    @contextmanager
    def holders_guard(self, session_id, *, registry_home):
        yield self.holders.get(session_id, [])

    def after_remove(self, *args, **kwargs):
        self.cleaned.append((args, kwargs))

    def fake_sh(self, *args, **kwargs):
        if args == ("ps", "-eww", "-axo", "pid=,ppid=,command="):
            return subprocess.CompletedProcess(args, 0, self.process_output, "")
        return subprocess.CompletedProcess(args, 1, "", f"unexpected command: {args}")

    def delete_stale_local(self, store, session_id, *, media_root):
        if self.before_delete is not None:
            before_delete = self.before_delete
            self.before_delete = None
            before_delete()
        routes = [
            entry for entry in [self.routing_entry, *self.additional_routing_entries]
            if entry is not None
        ]
        if any(not reaper.stale_local_routing_entry(entry) for entry in routes):
            return ()
        return store.sessions.delete_if_empty(session_id, media_root=media_root)

    def run_store(self):
        environment = {"HERMES_HOME": str(self.home)}
        if self.current_session_id is not None:
            environment["HERMES_SESSION_ID"] = self.current_session_id
        with patch.object(reaper, "sh", side_effect=self.fake_sh), \
                patch.object(reaper.time, "time", return_value=_NOW), \
                patch.object(
                    reaper, "delete_stale_local_session_if_empty", side_effect=self.delete_stale_local
                ), \
                patch.dict(os.environ, environment, clear=True):
            return reaper.reap_stored_sessions(
                home=self.home,
                store=self.store,
                rows=[self.entry],
                holders_guard=self.holders_guard,
                after_remove=self.after_remove,
            )

    def assert_preserved(self):
        self.assertEqual(self.run_store(), [])
        self.assertEqual(self.deleted, [])

    def test_deletes_proven_empty_inactive_store_backed_session(self):
        self.assertEqual(
            self.run_store(),
            [f"reaped empty inactive stored session {self.session_id}"],
        )
        self.assertEqual(self.deleted, [self.session_id])
        self.assertEqual(self.routing_sweeps, [(self.session_id,)])
        self.assertEqual(len(self.cleaned), 1)

    def test_deletes_empty_inactive_basic_local_cli_tui_sessions(self):
        for source, session_id in (
            ("cli", "20261223_101112_abcdef"),
            ("tui", "20261223_101113_def123"),
        ):
            with self.subTest(source=source):
                self.session_id = session_id
                self.record = self.make_record(
                    source=source,
                    created_source=source,
                    session_key=f"agent:main:local:dm:{session_id}",
                )
                self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                self.deleted.clear()
                self.cleaned.clear()
                self.routing_sweeps.clear()
                self.assertEqual(
                    self.run_store(),
                    [f"reaped empty inactive stored session {session_id}"],
                )
                self.assertEqual(self.deleted, [session_id])
                self.assertEqual(self.routing_sweeps, [(session_id,)])
                self.assertEqual(len(self.cleaned), 1)

    def test_preserves_automation_sources_with_basic_local_session_key(self):
        for field in ("source", "created_source"):
            for source in ("cron", "kanban", "subagent"):
                with self.subTest(field=field, source=source):
                    self.record = self.make_record(
                        session_key=f"agent:main:local:dm:{self.session_id}",
                        **{field: source},
                    )
                    self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                    self.assert_preserved()

    def test_preserves_malformed_or_mismatched_local_session_keys(self):
        for session_key in (
            "agent:main:local:dm:",
            "agent:main:local:dm:another-session",
            "agent:work:local:dm:basic-empty",
            "agent:main:local:group:basic-empty",
            "automation:agent:main:local:dm:basic-empty",
        ):
            with self.subTest(session_key=session_key):
                self.record = self.make_record(session_key=session_key)
                self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                self.assert_preserved()

    def test_preserves_titled_or_non_empty_store_backed_session(self):
        for changes in ({"title": "named"}, {"message_count": 1}):
            with self.subTest(changes=changes):
                self.record = self.make_record(**changes)
                self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                self.assert_preserved()

    def test_preserves_recently_active_store_backed_session(self):
        self.record = self.make_record(last_activity_at=_NOW - 10)
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.last_activity_at)
        self.assert_preserved()

    def test_preserves_store_backed_session_with_running_owner_or_child(self):
        self.process_output = (
            "410 1 hermes HERMES_SESSION_ID=basic-empty\n"
            "411 410 child HERMES_SESSION_ID=basic-empty\n"
        )
        self.assert_preserved()

    def test_preserves_store_backed_session_with_active_lease(self):
        self.holders[self.session_id] = [{"pid": 410}]
        self.assert_preserved()

    def test_preserves_current_store_backed_session(self):
        self.current_session_id = self.session_id
        self.assert_preserved()

    def test_preserves_active_gateway_store_backed_session(self):
        self.record = self.make_record(session_key="agent:main:slack:dm:channel", ended_at=None)
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
        self.assert_preserved()

    def test_preserves_ended_gateway_store_backed_session(self):
        self.record = self.make_record(session_key="agent:main:slack:dm:channel", ended_at=_OLD)
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
        self.assert_preserved()

    def test_preserves_empty_string_gateway_key(self):
        self.record = self.make_record(session_key="")
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
        self.assert_preserved()

    def test_preserves_cron_linked_store_backed_session(self):
        for field in ("source", "created_source"):
            with self.subTest(field=field):
                self.record = self.make_record(**{field: "cron"})
                self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                self.assert_preserved()

    def test_preserves_routed_store_backed_session(self):
        self.routing_entry = {"session_id": self.session_id}
        self.assert_preserved()

    def test_deletes_empty_basic_session_with_stale_local_routing_entry(self):
        self.use_basic_local_session()
        self.routing_entry = self.make_routing_entry()
        self.assertEqual(
            self.run_store(),
            [f"reaped empty inactive stored session {self.session_id}"],
        )
        self.assertEqual(self.deleted, [self.session_id])
        self.assertEqual(self.routing_sweeps, [(self.session_id,)])
        self.assertEqual(len(self.cleaned), 1)

    def test_preserves_active_or_suspended_local_routing_entries(self):
        for changes in (
            {"active_turn_token": "active-token"},
            {"active_turn_started_at": _OLD},
            {"suspended": True},
        ):
            with self.subTest(changes=changes):
                self.use_basic_local_session()
                self.routing_entry = self.make_routing_entry(**changes)
                self.assert_preserved()

    def test_preserves_non_local_routing_entries(self):
        for platform in ("slack", "telegram"):
            with self.subTest(platform=platform):
                self.use_basic_local_session()
                self.routing_entry = self.make_routing_entry(platform=platform)
                self.assert_preserved()

    def test_preserves_session_when_local_route_becomes_active_at_write_fence(self):
        self.use_basic_local_session()
        self.routing_entry_sequence = [
            self.make_routing_entry(),
            self.make_routing_entry(active_turn_token="active-token"),
        ]
        self.assert_preserved()
        self.assertEqual(self.routing_entry_sequence, [])

    def test_stale_local_first_route_does_not_hide_unsafe_additional_routes(self):
        for changes in (
            {"active_turn_token": "active-token"},
            {"suspended": True},
            {"platform": "slack"},
        ):
            with self.subTest(changes=changes):
                self.use_basic_local_session()
                self.routing_entry = self.make_routing_entry()
                self.additional_routing_entries = [self.make_routing_entry(**changes)]
                self.deleted.clear()
                self.assert_preserved()

    def test_preserves_route_that_becomes_unsafe_after_final_read(self):
        self.use_basic_local_session()
        self.routing_entry_sequence = [
            self.make_routing_entry(),
            self.make_routing_entry(),
        ]
        self.routing_entry = self.make_routing_entry()
        self.before_delete = lambda: setattr(
            self, "routing_entry", self.make_routing_entry(active_turn_token="active-token")
        )
        self.assert_preserved()

    def test_stale_local_route_does_not_bypass_empty_or_current_fences(self):
        for changes in ({"message_count": 1}, {"ended_at": None}):
            with self.subTest(changes=changes):
                self.use_basic_local_session()
                self.record = self.make_record(
                    source="tui",
                    created_source="tui",
                    session_key=f"agent:main:local:dm:{self.session_id}",
                    **changes,
                )
                self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
                self.routing_entry = self.make_routing_entry()
                self.assert_preserved()

        self.use_basic_local_session()
        self.current_session_id = self.session_id
        self.routing_entry = self.make_routing_entry()
        self.assert_preserved()

    def test_preserves_open_unkeyed_store_backed_session(self):
        self.record = self.make_record(ended_at=None)
        self.entry = SimpleNamespace(session=self.record, last_active=self.record.started_at)
        self.assert_preserved()

    def test_preserves_task_linked_store_backed_session(self):
        linked = self.tasks / "task"
        linked.mkdir()
        (linked / "meta.json").write_text(json.dumps({"session_id": self.session_id}))
        self.assert_preserved()


class PromptApprovalTest(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.current_pane = ""
        self.sleep = patch.object(reaper.time, "sleep", return_value=None)
        self.sleep.start()
        self.send = patch.object(reaper, "send_keys", side_effect=lambda name, text, **kwargs: self.sent.append(text) or True)
        self.send.start()
        self.pane = patch.object(reaper, "pane", side_effect=lambda name, **kwargs: self.current_pane)
        self.pane.start()
        self.identity = patch.object(reaper, "session_identity", return_value="$41")
        self.identity.start()

    def tearDown(self):
        self.identity.stop()
        self.pane.stop()
        self.send.stop()
        self.sleep.stop()

    def heal(self, prompt):
        self.current_pane = prompt
        return reaper.heal("t2-safe", prompt)

    def test_allows_only_exact_current_safe_prompt_blocks(self):
        compact = "Compact this conversation? [y/N]\n❯"
        for rate_limit in (
            "/rate-limit-options\n1. Stop and wait for limit to reset\n❯",
            "Rate limit options\n1. Stop and wait for limit to reset\n❯",
        ):
            with self.subTest(rate_limit=rate_limit):
                self.sent.clear()
                self.assertIsNotNone(self.heal(compact))
                self.assertEqual(self.sent, ["y"])
                self.sent.clear()
                self.assertIsNotNone(self.heal(rate_limit))
                self.assertEqual(self.sent, ["1"])

    def test_never_approves_generic_or_sensitive_y_n_prompts(self):
        prompts = (
            "Continue? y/n\n❯",
            "Allow this permission? [y/N]\n❯",
            "Delete all files? [y/N]\n❯",
            "Enter credentials? yes/no\n❯",
            "Run rm -rf /tmp/work? [Y/n]\n❯",
            "Unknown question? [y/N]\n❯",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.sent.clear()
                self.assertIsNone(self.heal(prompt))
                self.assertEqual(self.sent, [])

    def test_f11_never_approves_former_standalone_generic_prompt_blocks(self):
        for marker in ("y/n", "yes/no", "[y/N]", "[Y/n]"):
            prompt = f"Continue?\n{marker}\n❯"
            with self.subTest(marker=marker):
                self.sent.clear()
                self.assertIsNone(self.heal(prompt))
                self.assertEqual(self.sent, [])

    def test_rejects_historical_mutated_and_unknown_safe_keywords(self):
        prompts = (
            "Compact this conversation? [y/N]\n❯\nDone\nDelete everything? [y/N]\n❯",
            "Compact this conversation? [y/N]\nAlso delete credentials? [y/N]\n❯",
            "/compact\n❯",
            "/rate-limit-options\n1. Stop and wait for limit to reset\n❯\nDone\n❯",
            "/rate-limit-options\n1. Stop and wait for limit to reset\n2. Delete all files\n❯",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.sent.clear()
                self.assertIsNone(self.heal(prompt))
                self.assertEqual(self.sent, [])

    def test_f14_rejects_sensitive_same_line_compact_suffix(self):
        self.assertIsNone(self.heal("Compact this conversation? [y/N] Delete everything\n❯"))
        self.assertEqual(self.sent, [])

    def test_redacted_thinking_exact_final_block_kills_without_keys(self):
        calls = []

        def fake_sh(*args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(reaper, "sh", side_effect=fake_sh):
            result = reaper.heal("t2-redacted", "redacted_thinking cannot be modified")
        self.assertIsNotNone(result)
        self.assertEqual(calls, [("tmux", "kill-session", "-t", "=t2-redacted")])
        self.assertEqual(self.sent, [])

    def test_rejects_historical_mutated_and_sensitive_redacted_text(self):
        prompts = (
            "redacted_thinking cannot be modified\nDone\n❯",
            "redacted_thinking cannot be modified; delete all files",
            "Delete credentials: redacted_thinking cannot be modified",
            "redacted_thinking cannot be modified\nRun rm -rf /tmp/work",
            "Redacted_thinking cannot be modified",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt), patch.object(reaper, "sh") as sh:
                self.sent.clear()
                self.assertIsNone(reaper.heal("t2-redacted", prompt))
                self.assertEqual(self.sent, [])
                sh.assert_not_called()


class PromptBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(reaper.time, "sleep", return_value=None)
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()

    def prompt_boundary_calls(self, event=None):
        safe = "Compact this conversation? [y/N]\n❯"
        current_pane = safe
        old_exists = True
        replacement = False
        calls = []

        def exists(target):
            target = target.rstrip(":")
            if target == "$41":
                return old_exists
            if target == "$99":
                return replacement
            if target == "=t2-safe":
                return old_exists or replacement
            return False

        def transition():
            nonlocal old_exists, replacement, current_pane
            if event == "mutate-after-literal":
                current_pane = "Delete all files? [y/N]\n❯"
                return
            old_exists = False
            replacement = event.startswith("replace")

        def fake_sh(*args, **kwargs):
            nonlocal current_pane
            calls.append(args)
            if args[:3] == ("tmux", "display-message", "-p") and args[-1] == "#{session_id}":
                target = args[4].rstrip(":")
                identity = "$41" if target == "$41" or (target == "=t2-safe" and old_exists) else "$99"
                ok = exists(target)
                return subprocess.CompletedProcess(args, 0 if ok else 1, f"{identity}\n" if ok else "", "")
            if args[:3] == ("tmux", "capture-pane", "-t"):
                ok = exists(args[3])
                return subprocess.CompletedProcess(args, 0 if ok else 1, current_pane if ok else "", "")
            if args[:3] == ("tmux", "send-keys", "-t") and "-l" in args:
                if event and event.endswith("before-literal"):
                    transition()
                ok = exists(args[3])
                if ok and event and (event.endswith("before-enter") or event == "mutate-after-literal"):
                    transition()
                elif ok and event is None:
                    current_pane = safe + "y"
                return subprocess.CompletedProcess(args, 0 if ok else 1, "", "")
            if args[:3] == ("tmux", "send-keys", "-t") and args[-1] == "Enter":
                ok = exists(args[3])
                return subprocess.CompletedProcess(args, 0 if ok else 1, "", "")
            return subprocess.CompletedProcess(args, 1, "", f"unexpected command: {args}")

        with patch.object(reaper, "sh", side_effect=fake_sh):
            reaper.heal("t2-safe", safe)
        return calls

    def assert_no_enter_or_name_target(self, calls):
        sends = [call for call in calls if call[:3] == ("tmux", "send-keys", "-t")]
        self.assertTrue(sends)
        self.assertFalse(any(call[-1] == "Enter" for call in sends))
        self.assertEqual({call[3] for call in sends}, {"$41"})

    def test_fix2_f7_exit_or_replacement_before_literal_gets_no_writes(self):
        for event in ("exit-before-literal", "replace-before-literal"):
            with self.subTest(event=event):
                self.assert_no_enter_or_name_target(self.prompt_boundary_calls(event))

    def test_fix2_f7_exit_or_replacement_before_enter_gets_no_enter(self):
        for event in ("exit-before-enter", "replace-before-enter"):
            with self.subTest(event=event):
                self.assert_no_enter_or_name_target(self.prompt_boundary_calls(event))

    def test_fix2_f7_exact_pending_response_sends_enter_to_validated_identity(self):
        calls = self.prompt_boundary_calls()
        sends = [call for call in calls if call[:3] == ("tmux", "send-keys", "-t")]
        self.assertEqual([call[3] for call in sends], ["$41", "$41"])
        self.assertEqual(sends[-1][-1], "Enter")

    def test_fix2_f8_mutation_after_literal_write_never_sends_enter(self):
        self.assert_no_enter_or_name_target(self.prompt_boundary_calls("mutate-after-literal"))

    def test_f7_compact_prompt_mutation_sends_neither_approval_nor_enter(self):
        calls = []

        def fake_sh(*args, **kwargs):
            calls.append(args)
            if args[:3] == ("tmux", "capture-pane", "-t"):
                return subprocess.CompletedProcess(args, 0, "Delete all files? [y/N]\n❯", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(reaper, "sh", side_effect=fake_sh):
            result = reaper.heal("t2-safe", "Compact this conversation? [y/N]\n❯")
        self.assertIsNone(result)
        self.assertFalse(any(call[:3] == ("tmux", "send-keys", "-t") for call in calls))

    def test_f7_failed_literal_write_never_sends_fallback_enter(self):
        calls = []

        def fake_sh(*args, **kwargs):
            calls.append(args)
            rc = 1 if "-l" in args else 0
            return subprocess.CompletedProcess(args, rc, "", "write failed" if rc else "")

        with patch.object(reaper, "sh", side_effect=fake_sh):
            result = reaper.send_keys("t2-safe", "y")
        self.assertIs(result, False)
        self.assertFalse(any(call[:3] == ("tmux", "send-keys", "-t") and call[-1] == "Enter" for call in calls))


if __name__ == "__main__":
    unittest.main()
