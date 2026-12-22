"""hosts/<profile>/ must stay secret-free, portable, and installable by setup-hermes.sh."""

import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

_ROOT = Path(__file__).resolve().parent.parent
_HOSTS = _ROOT / "hosts"
sys.path.insert(0, str(_ROOT / "devbox"))
import host_profile  # noqa: E402

_PROFILES = sorted(p for p in _HOSTS.iterdir() if p.is_dir())
_TEXT_SUFFIXES = {".py", ".sh", ".json", ".yaml", ".yml", ".txt", ".service", ".timer", ".plist", ".template", ""}

_SECRET_PATTERNS = [
    r"\bsk-[A-Za-z0-9_-]{8,}",
    r"\btfy[-_][A-Za-z0-9_-]{8,}",
    r"\bmaat[-_][A-Za-z0-9_-]{8,}",
    r"\bghp_|github_pat_|xox[bpas]-|eyJ[A-Za-z0-9]",
    r"\bAKIA[0-9A-Z]{12,}",
    r"\b[0-9a-f]{32,}\b",
    r"(?<![A-Za-z0-9/+_.-])(?=[A-Za-z0-9+]*\d)(?=[A-Za-z0-9+]*[a-z])(?=[A-Za-z0-9+]*[A-Z])[A-Za-z0-9+]{40,}={0,2}(?![A-Za-z0-9/+])",  # long base64-ish blob (no path separators)
]
_CHAT_ID = re.compile(r"(?<![\w.-])-?\d{9,}\b")


def _files(*roots: Path):
    for root in roots:
        for p in sorted(root.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts and p.suffix in _TEXT_SUFFIXES:
                yield p


class HostProfileTest(unittest.TestCase):
    def test_profiles_exist(self):
        self.assertEqual({p.name for p in _PROFILES} >= {"mac", "sora"}, True)

    def test_cron_jobs_parse_and_are_complete(self):
        for prof in _PROFILES:
            data = json.loads((prof / "cron-jobs.json").read_text())
            names = [j["name"] for j in data["jobs"]]
            self.assertEqual(len(names), len(set(names)), f"duplicate job name in {prof.name}")
            for j in data["jobs"]:
                self.assertTrue(j.get("name") and j.get("schedule"), j)
                self.assertTrue(j.get("script") or j.get("prompt"), f"{j['name']}: needs script or prompt")
                self.assertIsInstance(j.get("enabled"), bool, j["name"])
                self.assertFalse({"id", "last_run_at", "next_run_at", "last_status", "repeat"} & set(j), j["name"])
                if j.get("no_agent"):
                    self.assertTrue(j.get("script"), f"{j['name']}: no_agent needs a script")
                if j.get("script"):
                    shared = _ROOT / "scripts" / j["script"]
                    own = prof / "scripts" / j["script"]
                    self.assertTrue(shared.is_file() or own.is_file(), f"{prof.name}/{j['name']}: script {j['script']} not in repo")

    def test_merged_completion_is_scheduled_and_watched(self):
        for prof in _PROFILES:
            with self.subTest(profile=prof.name):
                jobs = json.loads((prof / "cron-jobs.json").read_text())["jobs"]
                matching = [j for j in jobs if j.get("script") == "auto_complete_merged.py"]
                self.assertEqual(len(matching), 1)
                job = matching[0]
                self.assertEqual(job["schedule"], "every 5m")
                self.assertIs(job["no_agent"], True)
                self.assertEqual(job["deliver"], "local")
                self.assertIs(job["enabled"], True)
                expected = json.loads((prof / "watchdog.json").read_text())["expect"]
                self.assertEqual(expected.count(job["name"]), 1)

    def test_mac_never_delivers_to_telegram(self):
        data = json.loads((_HOSTS / "mac" / "cron-jobs.json").read_text())
        for j in data["jobs"]:
            self.assertNotIn("telegram", j["deliver"], j["name"])
        over = yaml.safe_load((_HOSTS / "mac" / "config-overrides.yaml").read_text())
        self.assertNotIn("telegram", over.get("platforms") or {})
        self.assertIn("platforms/telegram", over["plugins"]["disabled"])
        wd = json.loads((_HOSTS / "mac" / "watchdog.json").read_text())
        self.assertTrue(wd["channel"].startswith("ssh:"))

    def test_config_overrides_and_watchdog_parse(self):
        for prof in _PROFILES:
            self.assertIsInstance(yaml.safe_load((prof / "config-overrides.yaml").read_text()), dict)
            self.assertIn("expect", json.loads((prof / "watchdog.json").read_text()))
            self.assertTrue((prof / "plugins.txt").is_file())

    def test_sora_gemini_stt_merge_preserves_local_and_openai(self):
        base = yaml.safe_load((_ROOT / "config" / "config.yaml.template").read_text())
        overrides = yaml.safe_load((_HOSTS / "sora" / "config-overrides.yaml").read_text())
        merged = host_profile.deep_merge(base, overrides)
        self.assertEqual(merged["stt"], {
            "enabled": True,
            "local": {"model": "large-v3"},
            "openai": {"model": "whisper-1"},
            "providers": {
                "gemini": {
                    "type": "command",
                    "command": "PYTHONPATH=/home/ubuntu/.hermes/hermes-agent /home/ubuntu/.hermes/hermes-agent/venv/bin/python /home/ubuntu/.hermes/scripts/stt-gemini.py {input_path} {model}",
                    "model": "gemini-3.5-transcribe",
                },
            },
            "provider": "gemini",
        })

    def test_no_secret_patterns(self):
        for p in _files(_HOSTS, _ROOT / "config"):
            for lineno, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                for pat in _SECRET_PATTERNS:
                    m = re.search(pat, line)
                    if m and "${" not in m.group(0):
                        self.fail(f"{p.relative_to(_ROOT)}:{lineno} matches {pat}: {line.strip()[:80]}")

    def test_no_numeric_chat_ids(self):
        for p in _files(_HOSTS, _ROOT / "config", _ROOT / "scripts" / "watchdog.json.example"):
            for lineno, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                self.assertIsNone(_CHAT_ID.search(line), f"{p.relative_to(_ROOT)}:{lineno}: {line.strip()[:80]}")

    def test_no_machine_specific_home_paths(self):
        for p in _files(_HOSTS):
            ref = "reference" in p.parts
            text = p.read_text(errors="replace")
            if p == _HOSTS / "sora" / "config-overrides.yaml":
                text = text.replace("PYTHONPATH=/home/ubuntu/.hermes/hermes-agent /home/ubuntu/.hermes/hermes-agent/venv/bin/python /home/ubuntu/.hermes/scripts/stt-gemini.py {input_path} {model}", "")
            self.assertNotRegex(text, r"/home/ubuntu|/Users/ayush", str(p.relative_to(_ROOT)) + (" (reference)" if ref else ""))

    def test_env_template_has_names_only_and_covers_host_vars(self):
        env = (_ROOT / "config" / "env.template").read_text()
        declared = set(re.findall(r"^([A-Z0-9_]+)=", env, re.M))
        for line in env.splitlines():
            if re.match(r"^\w*(KEY|TOKEN|AUTHORIZATION|SECRET|PASSWORD|CHAT|CHANNEL)\w*=.+", line):
                self.fail(f"env.template must hold names only: {line.split('=')[0]}")
        for name in ("TELEGRAM_HOME_CHANNEL", "GOG_KEYRING_PASSWORD", "FIREWORKS_API_KEY",
                     "GITHUB_TOKEN", "NOTION_API_KEY", "PARALLEL_API_KEY", "RECALL_API_KEY", "GEMINI_API_KEY"):
            self.assertIn(name, declared)
        for prof in _PROFILES:
            for ref in re.findall(r"\$\{([A-Z0-9_]+)\}", (prof / "config-overrides.yaml").read_text()):
                self.assertIn(ref, declared, f"{prof.name} override references undeclared ${{{ref}}}")

    def test_units_use_portable_paths(self):
        for p in (_HOSTS / "sora" / "systemd").rglob("*.service"):
            text = p.read_text()
            self.assertNotRegex(text, r"/home/|/Users/", p.name)
        for p in (_HOSTS / "mac" / "launchd").rglob("*.plist"):
            self.assertNotRegex(p.read_text(), r"/Users/", p.name)

    def test_shell_scripts_parse(self):
        for p in list(_HOSTS.rglob("*.sh")) + [_ROOT / "devbox" / "host-profile.sh", _ROOT / "devbox" / "setup-hermes.sh"]:
            r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{p}: {r.stderr}")

    def test_python_scripts_compile(self):
        for p in _HOSTS.rglob("*.py"):
            compile(p.read_text(), str(p), "exec")


class HelperTest(unittest.TestCase):
    def test_create_args_paused_job(self):
        a = host_profile.build_create_args(
            {"name": "x", "schedule": "every 5m", "script": "s.py", "no_agent": True, "prompt": "p", "deliver": "origin", "enabled": False}
        )
        self.assertEqual(a[:4], ["cron", "create", "every 5m", "p"])
        self.assertIn("--paused", a)
        self.assertIn("--no-agent", a)

    def test_create_args_agent_job_with_skills_and_workdir(self):
        a = host_profile.build_create_args(
            {"name": "y", "schedule": "0 * * * *", "prompt": "do it", "deliver": "local", "enabled": True,
             "skills": ["gog-cli"], "workdir": "$HOME/project"}
        )
        self.assertNotIn("--paused", a)
        self.assertEqual(a[a.index("--skill") + 1], "gog-cli")
        self.assertNotIn("$HOME", a[a.index("--workdir") + 1])

    def test_deep_merge_replaces_lists_and_merges_dicts(self):
        out = host_profile.deep_merge({"a": {"b": 1, "c": [1]}, "k": 1}, {"a": {"c": [2]}, "n": 3})
        self.assertEqual(out, {"a": {"b": 1, "c": [2]}, "k": 1, "n": 3})

    @staticmethod
    def cron_row(name="auto-complete-merged", script="auto_complete_merged.py", identity="abcdefgh"):
        lines = [f"  {identity} [active]"]
        if name is not None:
            lines.append(f"    Name:      {name}")
        lines += [
            "    Schedule:  every 5m",
            "    Repeat:    ∞",
            "    Deliver:   local",
        ]
        if script is not None:
            lines.append(f"    Script:    {script}")
        lines.append("    Mode:      no-agent (script stdout delivered directly)")
        return "\n".join(lines) + "\n"

    @staticmethod
    def empty_cron_listing():
        return (
            "No scheduled jobs in profile 'default'.\n"
            "Create one with 'hermes cron create ...' or the /cron command in chat.\n"
        )

    @staticmethod
    def no_gateway_footer():
        return (
            "  ⚠  Scheduler is not ready for profile 'default': no gateway serves it and no fresh ticker heartbeat.\n"
            "     If no gateway is running: hermes gateway install\n"
            "                    sudo hermes gateway install --system  # Linux servers\n"
            "     Check status:  hermes cron status\n"
        )

    def install_auto_complete(self, listing):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[1:4] == ["cron", "list", "--all"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=listing, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as d:
            jobs_file = Path(d) / "cron-jobs.json"
            jobs_file.write_text(json.dumps({"jobs": [{
                "name": "auto-complete-merged",
                "schedule": "every 5m",
                "script": "auto_complete_merged.py",
                "no_agent": True,
                "deliver": "local",
                "enabled": True,
            }]}))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = host_profile.install_cron_jobs(jobs_file, False, run=run)
        return result, calls, output.getvalue()

    def test_fix2_f4_rejects_incomplete_and_unnamed_cron_rows_without_create(self):
        listings = (
            self.cron_row(name=None),
            self.cron_row() + self.cron_row(name=None, identity="ijklmnop"),
        )
        for listing in listings:
            with self.subTest(listing=listing):
                result, calls, _ = self.install_auto_complete(listing)
                self.assertEqual(result, 1)
                self.assertFalse(any("create" in cmd for cmd in calls))

    def test_fix3_f2_rejects_unnamed_sentinel_cron_rows_without_create(self):
        listings = (
            self.cron_row(name="(unnamed)"),
            self.cron_row() + self.cron_row(name="(unnamed)", identity="ijklmnop"),
        )
        for listing in listings:
            with self.subTest(listing=listing):
                result, calls, _ = self.install_auto_complete(listing)
                self.assertEqual(result, 1)
                self.assertFalse(any("create" in cmd for cmd in calls))

    def test_fix3_f3_creates_auto_complete_from_empty_profile_listing(self):
        result, calls, _ = self.install_auto_complete(self.empty_cron_listing())
        self.assertEqual(result, 0)
        creates = [cmd for cmd in calls if cmd[1:3] == ["cron", "create"]]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0][creates[0].index("--name") + 1], "auto-complete-merged")

    def test_fix3_f3_accepts_no_gateway_footer_without_duplicate_create(self):
        listing = self.cron_row() + "\n" + self.no_gateway_footer()
        result, calls, output = self.install_auto_complete(listing)
        self.assertEqual(result, 0)
        self.assertIn("1 already present", output)
        self.assertFalse(any("create" in cmd for cmd in calls))

    def test_fix3_f3_rejects_malformed_rows_and_nonexact_listing_text(self):
        listings = (
            "",
            self.empty_cron_listing().replace("or the /cron", "or /cron"),
            self.empty_cron_listing() + "  malformed\n",
            "  malformed\n" + self.empty_cron_listing(),
            self.cron_row() + "\n" + self.no_gateway_footer().replace("no fresh ticker heartbeat", "no ticker heartbeat"),
            self.cron_row() + "  malformed\n\n" + self.no_gateway_footer(),
        )
        for listing in listings:
            with self.subTest(listing=listing):
                result, calls, _ = self.install_auto_complete(listing)
                self.assertEqual(result, 1)
                self.assertFalse(any("create" in cmd for cmd in calls))

    def test_fix2_f5_rejects_wrong_or_missing_merged_completion_payload(self):
        for script in ("wrong_payload.py", None):
            with self.subTest(script=script):
                result, calls, output = self.install_auto_complete(self.cron_row(script=script))
                self.assertEqual(result, 1)
                self.assertIn("auto-complete-merged", output)
                self.assertFalse(any("create" in cmd for cmd in calls))

    def test_fix2_f6_watchdog_upgrade_adds_only_merged_completion(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "profile-watchdog.json"
            dest = Path(d) / "watchdog.json"
            src.write_text(json.dumps({"expect": [
                "orphan-reaper", "hermes-hygiene", "auth-canary", "auto-complete-merged",
            ]}))
            original = {
                "expect": ["orphan-reaper"],
                "channel": "custom-channel",
                "notify": False,
                "nested": {"keep": [1, 2]},
            }
            dest.write_text(json.dumps(original))
            expected = dict(original, expect=["orphan-reaper", "auto-complete-merged"])
            self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
            self.assertEqual(json.loads(dest.read_text()), expected)
            self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
            self.assertEqual(json.loads(dest.read_text()), expected)

    def test_watchdog_repo_cutover_handles_missing_legacy_custom_and_rerun(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "profile-watchdog.json"
            src.write_text(json.dumps({
                "expect": ["auto-complete-merged"],
                "repo": "__REPO_DIR__",
            }))
            cases = (
                ("missing", {}, "/repo"),
                ("legacy", {"repo": str(Path.home() / "hermes-setup")}, "/repo"),
                ("legacy-env", {"repo": "$HOME/hermes-setup"}, "/repo"),
                ("legacy-trailing", {"repo": "$HOME/hermes-setup/"}, "/repo"),
                ("legacy-tilde-trailing", {"repo": "~/hermes-setup/"}, "/repo"),
                ("legacy-dot", {"repo": f"{Path.home()}/hermes-setup/."}, "/repo"),
                ("empty", {"repo": ""}, "/repo"),
                ("custom", {"repo": "/custom/repo"}, "/custom/repo"),
            )
            for name, repo_value, expected_repo in cases:
                with self.subTest(case=name):
                    dest = Path(d) / f"{name}.json"
                    original = {
                        "expect": ["orphan-reaper"],
                        "channel": "custom-channel",
                        "nested": {"keep": True},
                        **repo_value,
                    }
                    dest.write_text(json.dumps(original))
                    self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
                    expected = dict(original, expect=["orphan-reaper", "auto-complete-merged"], repo=expected_repo)
                    self.assertEqual(json.loads(dest.read_text()), expected)
                    first = dest.read_bytes()
                    self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
                    self.assertEqual(dest.read_bytes(), first)

    def test_watchdog_repo_comparison_does_not_follow_legacy_alias(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            canonical = home / "sora"
            worktree = home / "worktree"
            canonical.mkdir(parents=True)
            worktree.mkdir()
            (home / "hermes-setup").symlink_to(canonical, target_is_directory=True)
            src = Path(d) / "profile-watchdog.json"
            src.write_text(json.dumps({"expect": ["auto-complete-merged"], "repo": "__REPO_DIR__"}))

            with patch.object(host_profile.Path, "home", return_value=home):
                canonical_dest = Path(d) / "canonical.json"
                canonical_dest.write_text(json.dumps({"expect": [], "repo": str(canonical)}))
                self.assertEqual(host_profile.install_watchdog(src, canonical_dest, str(worktree)), 0)
                self.assertEqual(json.loads(canonical_dest.read_text())["repo"], str(canonical))

                alias_dest = Path(d) / "alias.json"
                alias_dest.write_text(json.dumps({"expect": [], "repo": str(home / "hermes-setup")}))
                self.assertEqual(host_profile.install_watchdog(src, alias_dest, str(worktree)), 0)
                self.assertEqual(json.loads(alias_dest.read_text())["repo"], str(worktree))
                self.assertEqual(host_profile.install_watchdog(src, alias_dest, str(canonical)), 0)
                self.assertEqual(json.loads(alias_dest.read_text())["repo"], str(worktree))

    def test_watchdog_repo_rejects_malformed_values_then_retries(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "profile-watchdog.json"
            src.write_text(json.dumps({"expect": ["auto-complete-merged"], "repo": "__REPO_DIR__"}))
            for invalid in ({"path": "/home/ubuntu/sora"}, "  \t"):
                with self.subTest(invalid=invalid):
                    dest = Path(d) / "watchdog.json"
                    original = {"expect": ["orphan-reaper"], "repo": invalid, "channel": "custom"}
                    dest.write_text(json.dumps(original))
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 1)
                    self.assertEqual(json.loads(dest.read_text()), original)
                    self.assertIn("repo", output.getvalue())

                    dest.write_text(json.dumps(dict(original, repo="")))
                    self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
                    self.assertEqual(json.loads(dest.read_text())["repo"], "/repo")

    def test_watchdog_repo_preserves_unresolvable_custom_path(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            loop = home / "loop"
            loop.symlink_to("loop")
            src = Path(d) / "profile-watchdog.json"
            src.write_text(json.dumps({"expect": ["auto-complete-merged"], "repo": "__REPO_DIR__"}))
            dest = Path(d) / "watchdog.json"
            dest.write_text(json.dumps({"expect": ["orphan-reaper"], "repo": str(loop), "channel": "custom"}))
            output = io.StringIO()
            with patch.object(host_profile.Path, "home", return_value=home), contextlib.redirect_stdout(output):
                try:
                    result = host_profile.install_watchdog(src, dest, "/repo")
                except (OSError, RuntimeError) as exc:
                    self.fail(f"unresolvable custom repo aborted migration: {exc}")
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(dest.read_text()), {
                "expect": ["orphan-reaper", "auto-complete-merged"],
                "repo": str(loop),
                "channel": "custom",
            })
            self.assertIn("WARNING", output.getvalue())
            self.assertIn("preserv", output.getvalue())

    def test_fix2_f9_failed_atomic_watchdog_write_preserves_settings_and_retries(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "profile-watchdog.json"
            dest = Path(d) / "watchdog.json"
            src.write_text(json.dumps({"expect": ["auto-complete-merged"]}))
            original = {"expect": ["orphan-reaper"], "channel": "custom", "nested": {"keep": True}}
            original_bytes = (json.dumps(original) + "\n").encode()
            dest.write_bytes(original_bytes)
            replacements = []

            def fail_replace(source, target):
                replacements.append((Path(source), Path(target)))
                raise OSError("disk full")

            output = io.StringIO()
            with patch.object(host_profile.os, "replace", side_effect=fail_replace), contextlib.redirect_stdout(output):
                self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 1)
            self.assertEqual(dest.read_bytes(), original_bytes)
            self.assertEqual(len(replacements), 1)
            self.assertEqual(replacements[0][0].parent, dest.parent)
            self.assertEqual(replacements[0][1], dest)

            self.assertEqual(host_profile.install_watchdog(src, dest, "/repo"), 0)
            self.assertEqual(json.loads(dest.read_text()), dict(
                original, expect=["orphan-reaper", "auto-complete-merged"],
            ))

    def test_existing_jobs_are_never_recreated(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            listing = self.cron_row(name="orphan-reaper", script="orphan-reaper.py")
            listing += self.cron_row(name="auth-canary", script="auth-canary.py", identity="ijklmnop")
            return subprocess.CompletedProcess(cmd, 0, stdout=listing, stderr="")

        jobs = _HOSTS / "mac" / "cron-jobs.json"
        host_profile.install_cron_jobs(jobs, True, run=run)
        creates = [c for c in calls if "create" in c]
        created_names = {c[c.index("--name") + 1] for c in creates}
        self.assertFalse({"orphan-reaper", "auth-canary"} & created_names)

    def test_mac_refuses_telegram_override(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.yaml"
            cfg.write_text("agent: {max_turns: 1}\n")
            ov = Path(d) / "config-overrides.yaml"
            ov.write_text("platforms:\n  telegram:\n    enabled: true\n")
            self.assertEqual(host_profile.apply_overrides(cfg, ov, True), 1)
            self.assertEqual(cfg.read_text(), "agent: {max_turns: 1}\n")


if __name__ == "__main__":
    unittest.main()
