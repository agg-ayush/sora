import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_PATH = ROOT / "plugin" / "__init__.py"
SPEC = importlib.util.spec_from_file_location("claude_orchestrate_direct_first", PLUGIN_PATH)
assert SPEC and SPEC.loader
claude_orchestrate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = claude_orchestrate
SPEC.loader.exec_module(claude_orchestrate)


class DirectFirstRoutingTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.artifact_dir = Path(self._tmpdir.name)
        self.workdir = self.artifact_dir / "repo"
        self.workdir.mkdir()
        self.captured = []
        self.probe_returncode = 0
        self.probe_is_error = False
        self.fail_launch = False

    def _fake_run(self, cmd, timeout=None):
        self.captured.append(cmd)
        if self._is_probe(cmd):
            stdout = json.dumps({"type": "result", "is_error": self.probe_is_error, "result": "PONG"})
            return subprocess.CompletedProcess(cmd, self.probe_returncode, stdout, "direct unavailable")
        if self._is_launch(cmd) and self.fail_launch:
            return subprocess.CompletedProcess(cmd, 1, "", "launch failed")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    @staticmethod
    def _is_probe(cmd):
        return "claude" in cmd and "-p" in cmd and cmd[:1] != ["tmux"]

    @staticmethod
    def _is_launch(cmd):
        return cmd[:3] == ["tmux", "new-session", "-d"]

    def _launch_cmds(self):
        return [cmd for cmd in self.captured if self._is_launch(cmd)]

    def _probes(self):
        return [cmd for cmd in self.captured if self._is_probe(cmd)]

    def _start(self, env=None, **overrides):
        args = {
            "task_id": "t2-test-direct-first",
            "prompt": "implement the requested task",
            "workdir": str(self.workdir),
            "executor": "claude",
        }
        args.update(overrides)
        env = {"FIREWORKS_API_KEY": "DUMMY_FW", **(env or {})}
        with patch.object(claude_orchestrate, "_session_exists", return_value=False), \
             patch.object(claude_orchestrate, "_artifact_dir", return_value=self.artifact_dir), \
             patch.object(claude_orchestrate, "get_hermes_home", return_value=self.artifact_dir), \
             patch.object(claude_orchestrate, "_session_state", return_value={"state": "working"}), \
             patch.object(claude_orchestrate, "_run", side_effect=self._fake_run), \
             patch("time.sleep"), \
             patch.dict(os.environ, env, clear=True):
            return claude_orchestrate._start(args)

    def test_auto_direct_success_never_touches_fireworks(self):
        result = self._start(model_provider="auto", env={"FIREWORKS_API_KEY": ""})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(self._probes()), 1)
        self.assertNotIn("implement the requested task", " ".join(self._probes()[0]))
        self.assertEqual(len(self._launch_cmds()), 1)
        command = self._launch_cmds()[0][-1]
        self.assertNotIn(claude_orchestrate.FIREWORKS_BASE_URL, command)
        self.assertNotIn("export CLAUDE_CONFIG_DIR=", command)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "anthropic")
        self.assertFalse((self.artifact_dir / "claude-code-fireworks").exists())

    def test_auto_direct_failure_falls_back_to_fireworks_once(self):
        self.probe_returncode = 1
        result = self._start(model_provider="auto")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(self._probes()), 1)
        self.assertEqual(len(self._launch_cmds()), 1)
        command = self._launch_cmds()[0][-1]
        self.assertIn(f"ANTHROPIC_BASE_URL={claude_orchestrate.FIREWORKS_BASE_URL}", command)
        self.assertIn("CLAUDE_CONFIG_DIR=", command)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "fireworks")

    def test_explicit_anthropic_failure_never_falls_back(self):
        self.probe_returncode = 1
        result = self._start(model_provider="anthropic", env={"FIREWORKS_API_KEY": ""})
        self.assertFalse(result.get("ok"), result)
        self.assertIn("direct", result.get("error", "").lower())
        self.assertEqual(len(self._probes()), 1)
        self.assertEqual(self._launch_cmds(), [])
        self.assertFalse((self.artifact_dir / "claude-code-fireworks").exists())

    def test_zero_exit_error_probe_falls_back_to_fireworks(self):
        self.probe_is_error = True
        result = self._start(model_provider="auto")
        self.assertTrue(result.get("ok"), result)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "fireworks")
        self.assertTrue(meta["route_fallback"])
        self.assertEqual(len(self._launch_cmds()), 1)

    def test_zero_exit_error_probe_explicit_anthropic_does_not_launch(self):
        self.probe_is_error = True
        result = self._start(model_provider="anthropic", env={"FIREWORKS_API_KEY": ""})
        self.assertFalse(result.get("ok"), result)
        self.assertIn("unsuccessful probe", result.get("error", ""))
        self.assertEqual(self._launch_cmds(), [])

    def test_explicit_fireworks_never_probes_or_switches(self):
        self.fail_launch = True
        result = self._start(model_provider="fireworks")
        self.assertFalse(result.get("ok"), result)
        self.assertEqual(self._probes(), [])
        self.assertEqual(len(self._launch_cmds()), 1)
        self.assertIn(claude_orchestrate.FIREWORKS_BASE_URL, self._launch_cmds()[0][-1])

    def test_fireworks_launch_migrates_legacy_state(self):
        legacy = self.artifact_dir / "claude-k3-config"
        legacy.mkdir()
        (legacy / ".claude.json").write_text('{"keep": true}')
        result = self._start(model_provider="fireworks")
        self.assertTrue(result.get("ok"), result)
        target = self.artifact_dir / "claude-code-fireworks"
        self.assertTrue(target.is_dir() and not target.is_symlink())
        self.assertTrue(legacy.is_symlink())
        self.assertEqual(os.readlink(legacy), "claude-code-fireworks")
        self.assertEqual(json.loads((target / ".claude.json").read_text())["keep"], True)
        second = self._start(model_provider="fireworks")
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(legacy.is_symlink())
        self.assertEqual(os.readlink(legacy), "claude-code-fireworks")
        self.assertEqual(json.loads((target / ".claude.json").read_text())["keep"], True)
        self.assertEqual(len(self._launch_cmds()), 2)

    def test_fireworks_launch_refuses_two_real_configs(self):
        legacy = self.artifact_dir / "claude-k3-config"
        target = self.artifact_dir / "claude-code-fireworks"
        legacy.mkdir()
        target.mkdir()
        (legacy / ".claude.json").write_text("{}")
        (target / ".claude.json").write_text("{}")
        result = self._start(model_provider="fireworks")
        self.assertFalse(result.get("ok"), result)
        self.assertIn("both", result.get("error", ""))
        self.assertEqual(self._launch_cmds(), [])
        self.assertFalse(legacy.is_symlink())


class FireworksMigrationTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.home = Path(self._tmpdir.name)
        self.hermes = self.home / ".hermes"
        self.hermes.mkdir()
        (self.hermes / ".env").write_text("FIREWORKS_API_KEY=DUMMY\n")
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        claude = bin_dir / "claude"
        claude.write_text("#!/bin/sh\nexit 0\n")
        claude.chmod(0o755)
        self.env = {**os.environ, "HERMES_HOME": str(self.hermes), "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
        self.legacy = self.hermes / "claude-k3-config"
        self.target = self.hermes / "claude-code-fireworks"

    def run_setup(self):
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "setup-claude-k3.sh")],
            check=False,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_fresh_setup_uses_fireworks_directory(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.legacy.exists() or self.legacy.is_symlink())

    def test_real_legacy_directory_moves_preserves_state_and_is_idempotent(self):
        self.legacy.mkdir()
        (self.legacy / ".claude.json").write_text('{"keep": true}')
        first = self.run_setup()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(self.target.is_dir() and not self.target.is_symlink())
        self.assertTrue(self.legacy.is_symlink())
        self.assertEqual(os.readlink(self.legacy), "claude-code-fireworks")
        self.assertEqual(json.loads((self.target / ".claude.json").read_text())["keep"], True)
        second = self.run_setup()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(os.readlink(self.legacy), "claude-code-fireworks")
        self.assertEqual(json.loads((self.target / ".claude.json").read_text())["keep"], True)

    def test_two_real_directories_conflict_without_changes(self):
        self.legacy.mkdir()
        self.target.mkdir()
        (self.legacy / ".claude.json").write_text("legacy")
        (self.target / ".claude.json").write_text("target")
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("both", result.stderr)
        self.assertFalse(self.legacy.is_symlink())
        self.assertEqual((self.legacy / ".claude.json").read_text(), "legacy")
        self.assertEqual((self.target / ".claude.json").read_text(), "target")

    def test_non_directory_legacy_path_conflicts(self):
        self.legacy.write_text("keep")
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a directory", result.stderr)
        self.assertEqual(self.legacy.read_text(), "keep")
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
