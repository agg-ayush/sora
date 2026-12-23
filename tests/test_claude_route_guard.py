"""Focused Claude Code provider routing and generic Codex route tests."""

import importlib.util
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# Import the repo's plugin directly (not the installed ~/.hermes copy).
_plugin_path = Path(__file__).resolve().parent.parent / "plugin" / "__init__.py"
_spec = importlib.util.spec_from_file_location("claude_orchestrate", _plugin_path)
assert _spec and _spec.loader
claude_orchestrate = importlib.util.module_from_spec(_spec)
sys.modules["claude_orchestrate"] = claude_orchestrate
_spec.loader.exec_module(claude_orchestrate)

class ClaudeRouteGuardTest(unittest.TestCase):
    """Claude defaults to direct Anthropic routing; Fireworks requires explicit opt-in."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.artifact_dir = Path(self._tmpdir.name)
        self.workdir = self.artifact_dir / "repo"
        self.workdir.mkdir()
        self.captured = []
        self.direct_probe_error = False

    def _fake_run(self, cmd, timeout=None):
        self.captured.append(cmd)
        if "claude" in cmd and "-p" in cmd and cmd[:1] != ["tmux"]:
            if self.direct_probe_error:
                return subprocess.CompletedProcess(cmd, 1, "", "direct route unavailable")
            stdout = json.dumps({"type": "result", "is_error": False, "result": "PONG"})
            return subprocess.CompletedProcess(cmd, 0, stdout, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _start(self, env=None, **overrides):
        args = {
            "task_id": "t2-test-route-guard",
            "prompt": "reply PONG",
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

    def _launch_cmds(self):
        return [c for c in self.captured if c[:3] == ["tmux", "new-session", "-d"]]

    def _composed_launch_env(self, ambient):
        capture = self.artifact_dir / "launch-env.json"
        fake_bin = self.artifact_dir / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        fake_claude = fake_bin / "claude"
        fake_claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os\n"
            f"from pathlib import Path\nPath({str(capture)!r}).write_text(json.dumps(dict(os.environ)))\n"
        )
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
        command = self._launch_cmds()[0][-1]
        result = subprocess.run(
            ["bash", "-c", command],
            env={"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}", "HOME": str(self.workdir), **ambient},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(capture.read_text())

    def _try_lock_file(self, path):
        fh = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            fh.close()
            return None

    def test_unsupported_fireworks_model_pins_are_refused_before_launch(self):
        for model in ("opus", "claude-group/claude-opus-5-6", "gemini-group/gemini-4-argon"):
            with self.subTest(model=model):
                res = self._start(model_provider="fireworks", model=model)
                self.assertFalse(res.get("ok"), res)
                self.assertIn("not supported", res["error"])
                self.assertEqual(self._launch_cmds(), [])
                self.assertFalse((self.artifact_dir / "status.md").exists())

    def test_fireworks_full_id_and_alias_share_the_effective_model(self):
        for model in (claude_orchestrate.FIREWORKS_MODEL, "k3p1"):
            with self.subTest(model=model):
                self.captured.clear()
                res = self._start(model_provider="fireworks", model=model)
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(len(self._launch_cmds()), 1)
                self.assertIn(f"ANTHROPIC_MODEL={claude_orchestrate.FIREWORKS_MODEL}", self._launch_cmds()[0][-1])
                meta = json.loads((self.artifact_dir / "meta.json").read_text())
                self.assertEqual(meta["model"], claude_orchestrate.FIREWORKS_MODEL)

    def test_unknown_provider_still_rejected(self):
        for provider in ("nonsense", "seatbelt"):
            with self.subTest(provider=provider):
                res = self._start(model_provider=provider)
                self.assertFalse(res.get("ok"))
                self.assertEqual(self._launch_cmds(), [])

    def test_removed_gateway_provider_is_invalid_for_every_executor(self):
        for executor in ("claude", "codex"):
            with self.subTest(executor=executor):
                self.captured.clear()
                res = self._start(executor=executor, model_provider="truefoundry")
                self.assertFalse(res.get("ok"), res)
                self.assertIn("invalid model_provider", res.get("error", ""))
                self.assertEqual(self._launch_cmds(), [])

    def test_codex_default_does_not_export_gateway_credentials(self):
        res = self._start(executor="codex", env={"TFY_API_KEY": "SECRET"})
        self.assertTrue(res.get("ok"), res)
        cmd = self._launch_cmds()[0][-1]
        self.assertNotIn("TFY_API_KEY", cmd)
        self.assertNotIn("SECRET", cmd)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertIsNone(meta["model_provider"])

    def test_brief_text_naming_legacy_gateway_does_not_change_route(self):
        res = self._start(prompt="document https://gateway.example.com/api/llm billing", model_provider="fireworks")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self._launch_cmds()), 1)

    def test_default_provider_is_anthropic_without_fireworks_key(self):
        res = self._start(env={"FIREWORKS_API_KEY": ""})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self._launch_cmds()), 1)
        cmd = self._launch_cmds()[0][-1]
        self.assertNotIn("export CLAUDE_CONFIG_DIR=", cmd)
        self.assertNotIn(f"ANTHROPIC_BASE_URL={claude_orchestrate.FIREWORKS_BASE_URL}", cmd)
        self.assertNotIn(f"ANTHROPIC_MODEL={claude_orchestrate.FIREWORKS_MODEL}", cmd)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "anthropic")
        self.assertIsNone(meta["requested_model_provider"])
        self.assertFalse(meta["route_fallback"])
        self.assertFalse((self.artifact_dir / "claude-code-fireworks").exists())

    def test_default_direct_failure_never_falls_back_to_fireworks(self):
        self.direct_probe_error = True
        res = self._start()
        self.assertFalse(res.get("ok"), res)
        self.assertIn("direct", res.get("error", "").lower())
        self.assertEqual(self._launch_cmds(), [])
        self.assertFalse((self.artifact_dir / "meta.json").exists())
        self.assertFalse((self.artifact_dir / "claude-code-fireworks").exists())

    def test_anthropic_route_uses_normal_login_without_fireworks_key(self):
        res = self._start(model_provider="anthropic", env={"FIREWORKS_API_KEY": ""})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(self._launch_cmds()), 1)
        cmd = self._launch_cmds()[0][-1]
        self.assertNotIn("export CLAUDE_CONFIG_DIR=", cmd)
        self.assertNotIn(f"ANTHROPIC_BASE_URL={claude_orchestrate.FIREWORKS_BASE_URL}", cmd)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "anthropic")
        env = self._composed_launch_env({
            "ANTHROPIC_BASE_URL": "https://gateway.example.com",
            "ANTHROPIC_AUTH_TOKEN": "ambient-token",
            "ANTHROPIC_API_KEY": "ambient-key",
            "ANTHROPIC_CUSTOM_HEADERS": "x-route: ambient",
            "CLAUDE_CODE_OAUTH_TOKEN": "ambient-oauth",
            "CLAUDE_CONFIG_DIR": "/tmp/other-claude-config",
        })
        for name in (
            "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
            "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
        ):
            self.assertNotIn(name, env, name)

    def test_auto_direct_first_without_fireworks_key(self):
        res = self._start(model_provider="auto", env={"FIREWORKS_API_KEY": ""})
        self.assertTrue(res.get("ok"), res)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "anthropic")
        self.assertEqual(meta["requested_model_provider"], "auto")
        self.assertFalse(meta["route_fallback"])
        probe = next(c for c in self.captured if c[:1] == ["env"] and "claude" in c)
        self.assertIn("CLAUDE_CONFIG_DIR", probe)
        self.assertNotIn("export CLAUDE_CONFIG_DIR=", self._launch_cmds()[0][-1])

    def test_auto_falls_back_to_fireworks_after_direct_failure(self):
        self.direct_probe_error = True
        res = self._start(model_provider="auto", env={"FIREWORKS_API_KEY": "DUMMY_FW"})
        self.assertTrue(res.get("ok"), res)
        meta = json.loads((self.artifact_dir / "meta.json").read_text())
        self.assertEqual(meta["model_provider"], "fireworks")
        self.assertEqual(meta["requested_model_provider"], "auto")
        self.assertTrue(meta["route_fallback"])
        cmd = self._launch_cmds()[0][-1]
        self.assertIn(f"ANTHROPIC_BASE_URL={claude_orchestrate.FIREWORKS_BASE_URL}", cmd)
        self.assertIn(f"ANTHROPIC_MODEL={claude_orchestrate.FIREWORKS_MODEL}", cmd)

    def test_fireworks_preseeds_isolated_session_dialog_state(self):
        res = self._start(model_provider="fireworks")
        self.assertTrue(res.get("ok"), res)
        state = json.loads((self.artifact_dir / "claude-code-fireworks" / ".claude.json").read_text())
        self.assertTrue(state["hasCompletedOnboarding"])
        self.assertTrue(state["bypassPermissionsModeAccepted"])
        self.assertTrue(state["projects"][str(self.workdir.resolve())]["hasTrustDialogAccepted"])

    def test_fireworks_allowed(self):
        res = self._start(model_provider="fireworks")
        self.assertTrue(res.get("ok"), res)
        cmd = self._launch_cmds()[0][-1]
        self.assertIn("ANTHROPIC_BASE_URL=https://api.fireworks.ai/inference", cmd)
        self.assertIn("ANTHROPIC_MODEL=accounts/fireworks/models/kimi-k3p1-pro", cmd)
        self.assertIn("CLAUDE_CODE_SUBAGENT_MODEL=accounts/fireworks/models/kimi-k3p1-pro", cmd)
        self.assertIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW=1048576", cmd)
        self.assertNotIn("glm-5p3", cmd)
        self.assertNotIn("truefoundry.cloud", cmd)

    def test_fireworks_scrubs_ambient_backup_keys_and_gateway_headers(self):
        res = self._start(env={
            "ANTHROPIC_API_KEY_BACKUP": "OLD_BACKUP",
            "BACKUP_ANTHROPIC_API_KEY": "OLDER_BACKUP",
            "ANTHROPIC_CUSTOM_HEADERS": "x-legacy-api-key: SECRET",
        }, model_provider="fireworks")
        self.assertTrue(res.get("ok"), res)
        cmd = self._launch_cmds()[0][-1]
        self.assertIn("unset ANTHROPIC_API_KEY_BACKUP BACKUP_ANTHROPIC_API_KEY ANTHROPIC_CUSTOM_HEADERS", cmd)
        self.assertNotIn("x-legacy-api-key: SECRET", cmd)
        self.assertNotIn("OLD_BACKUP", cmd)
        self.assertNotIn("OLDER_BACKUP", cmd)

    def test_fireworks_composed_environment_scrubs_legacy_provider_keys(self):
        res = self._start(env={
            "TFY_API_KEY": "legacy-secret",
            "TRUEFOUNDRY_API_KEY": "legacy-secret-2",
        }, model_provider="fireworks")
        self.assertTrue(res.get("ok"), res)
        env = self._composed_launch_env({
            "TFY_API_KEY": "legacy-secret",
            "TRUEFOUNDRY_API_KEY": "legacy-secret-2",
        })
        self.assertNotIn("TFY_API_KEY", env)
        self.assertNotIn("TRUEFOUNDRY_API_KEY", env)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "DUMMY_FW")

    def test_codex_fireworks_is_rejected_without_artifacts(self):
        res = self._start(executor="codex", model="gpt-5", model_provider="fireworks")
        self.assertFalse(res.get("ok"), res)
        self.assertIn("not supported", res["error"])
        self.assertEqual(self._launch_cmds(), [])
        self.assertFalse((self.artifact_dir / "status.md").exists())

    def test_missing_key_precedes_artifacts_and_worktree_then_retry_succeeds(self):
        subprocess.run(["git", "init", "-q"], cwd=self.workdir, check=True)
        missing = self._start(env={"FIREWORKS_API_KEY": ""}, worktree="retry-wt", model_provider="fireworks")
        self.assertFalse(missing.get("ok"), missing)
        self.assertIn("FIREWORKS_API_KEY", missing["error"])
        self.assertEqual(self.captured, [])
        self.assertFalse((self.artifact_dir / "status.md").exists())
        self.assertFalse((self.artifact_dir / "outcome.md").exists())
        self.assertFalse((self.artifact_dir.parent / claude_orchestrate.WORKTREES_DIRNAME).exists())

        with_key = self._start(env={"FIREWORKS_API_KEY": "DUMMY_FW"}, worktree="retry-wt", model_provider="fireworks")
        self.assertTrue(with_key.get("ok"), with_key)
        self.assertEqual(len(self._launch_cmds()), 1)
        self.assertEqual(json.loads((self.artifact_dir / "meta.json").read_text())["model"], claude_orchestrate.FIREWORKS_MODEL)

    def test_state_failure_precedes_worktree_then_retry_trusts_execution_dir(self):
        subprocess.run(["git", "init", "-q"], cwd=self.workdir, check=True)
        real_update = claude_orchestrate._update_fireworks_state
        attempted_paths = []

        def fail_once(k3_config, rundir, fireworks_key):
            attempted_paths.append(Path(rundir))
            if len(attempted_paths) == 1:
                return "K3 state is locked by another launch"
            return real_update(k3_config, rundir, fireworks_key)

        with patch.object(claude_orchestrate, "_update_fireworks_state", side_effect=fail_once):
            failed = self._start(worktree="retry-state-wt", model_provider="fireworks")
            self.assertFalse(failed.get("ok"), failed)
            self.assertIn("locked", failed["error"])
            self.assertEqual(self.captured, [])
            self.assertFalse((self.artifact_dir / "status.md").exists())
            self.assertFalse((self.artifact_dir / "outcome.md").exists())
            self.assertFalse((self.artifact_dir.parent / claude_orchestrate.WORKTREES_DIRNAME).exists())

            retried = self._start(worktree="retry-state-wt", model_provider="fireworks")
            self.assertTrue(retried.get("ok"), retried)

        expected = (self.workdir.parent / claude_orchestrate.WORKTREES_DIRNAME / "retry-state-wt").resolve()
        self.assertEqual(attempted_paths, [expected, expected])
        state = json.loads((self.artifact_dir / "claude-code-fireworks" / ".claude.json").read_text())
        self.assertEqual(set(state["projects"]), {str(expected)})
        self.assertTrue(state["projects"][str(expected)]["hasTrustDialogAccepted"])
        self.assertIn(f"cd {shlex.quote(str(expected))}", self._launch_cmds()[0][-1])

    def test_stale_k3_lock_file_is_reused_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            k3 = Path(tmp) / "claude-code-fireworks"
            k3.mkdir()
            lock_path = k3 / ".state-update.lock"
            lock_path.write_bytes(b"stale owner\n")
            with patch("time.sleep", side_effect=AssertionError("waited on a stale lock file")):
                self.assertIsNone(claude_orchestrate._update_fireworks_state(k3, "/repo/one", "DUMMY_FW"))
                first = json.loads((k3 / ".claude.json").read_text())
                self.assertIsNone(claude_orchestrate._update_fireworks_state(k3, "/repo/one", "DUMMY_FW"))
                self.assertEqual(json.loads((k3 / ".claude.json").read_text()), first)
            self.assertTrue(lock_path.exists())
            self.assertEqual(set(first["projects"]), {"/repo/one"})

    def test_k3_state_lock_is_held_through_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            k3 = Path(tmp) / "claude-code-fireworks"
            k3.mkdir()
            lock_path = k3 / ".state-update.lock"
            real_replace = os.replace

            def checked_replace(src, dst):
                probe = self._try_lock_file(lock_path)
                if probe is not None:
                    probe.close()
                self.assertIsNone(probe, "state lock was not held during os.replace")
                return real_replace(src, dst)

            with patch.object(claude_orchestrate.os, "replace", side_effect=checked_replace):
                self.assertIsNone(claude_orchestrate._update_fireworks_state(k3, "/repo", "DUMMY_FW"))
            probe = self._try_lock_file(lock_path)
            self.assertIsNotNone(probe, "state lock was not released after update")
            probe.close()

    def test_invalid_k3_state_is_refused_before_artifacts(self):
        for raw in ("{broken", json.dumps({"projects": None}), json.dumps({"customApiKeyResponses": {"approved": None}})):
            with self.subTest(state=raw):
                k3 = self.artifact_dir / "claude-code-fireworks"
                k3.mkdir(exist_ok=True)
                (k3 / ".claude.json").write_text(raw)
                res = self._start(model_provider="fireworks")
                self.assertFalse(res.get("ok"), res)
                self.assertIn("invalid Fireworks state", res["error"])
                self.assertFalse((self.artifact_dir / "status.md").exists())
                self.assertFalse((self.artifact_dir / "outcome.md").exists())

    def test_k3_updates_merge_distinct_project_trust_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            k3 = Path(tmp) / "claude-code-fireworks"
            self.assertIsNone(claude_orchestrate._update_fireworks_state(k3, "/repo/one", "DUMMY_FW"))
            self.assertIsNone(claude_orchestrate._update_fireworks_state(k3, "/repo/two", "DUMMY_FW"))
            state = json.loads((k3 / ".claude.json").read_text())
            self.assertEqual(set(state["projects"]), {"/repo/one", "/repo/two"})
            self.assertTrue(all(project["hasTrustDialogAccepted"] for project in state["projects"].values()))

class NativeClaudeStatusTest(unittest.TestCase):
    def test_active_k3_status_precedes_legacy_status_for_reused_task_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "claude-seatbelt-config" / "sessions"
            active = Path(tmp) / "claude-code-fireworks" / "sessions"
            legacy.mkdir(parents=True)
            active.mkdir(parents=True)
            (legacy / "legacy.json").write_text(json.dumps({"tmux": "t2-reused:1.0", "status": "idle"}))
            (active / "active.json").write_text(json.dumps({"tmux": "t2-reused:1.0", "status": "working"}))
            (legacy / "legacy-only.json").write_text(json.dumps({"tmux": "t2-legacy:1.0", "status": "idle"}))
            with patch.object(claude_orchestrate, "get_hermes_home", return_value=Path(tmp)):
                self.assertEqual(claude_orchestrate._native_claude_status("t2-reused"), "working")
                self.assertEqual(claude_orchestrate._native_claude_status("t2-legacy"), "idle")


if __name__ == "__main__":
    unittest.main()
