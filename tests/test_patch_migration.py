"""One-time migration from the removed provider patch to the neutral replacements."""

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "devbox" / "setup-hermes.sh"
LEGACY_REL = "patches/seatbelt-claude-teams.patch"

BASE_FILES = {
    "agent/anthropic_credentials.py": '''\
    return not text or base_url_hostname(text) == "api.anthropic.com"


def anthropic_route_is_oauth(base_url: Any, credential: Any, *, provider: Optional[str] = None) -> bool:
    """Claude Code OAuth identity for one Anthropic Messages route (#114967).

    materialized once for the shape test (``CommandTokenSource`` caches, so this never double-mints)
    and a mint failure classifies as non-OAuth — the wire client surfaces the real error.
    """
    if not (is_native_anthropic_host(base_url) or (provider or "").strip().lower() == "anthropic"):
        return False
    if callable(credential) and not isinstance(credential, str):
        try:
            credential = credential()
        except Exception:
            return False
    return isinstance(credential, str) and _is_oauth_token(credential)


class CredentialPersistError(RuntimeError):
''',
    "agent/anthropic_endpoints.py": '''\
    """Any non-anthropic.com endpoint (own x-api-key keys; skip OAuth detection). No base_url =
    direct Anthropic API."""
    normalized = _normalized_lower(base_url)
    return bool(normalized) and "anthropic.com" not in normalized


def _is_kimi_coding_endpoint(base_url: str | None) -> bool:
''',
    "agent/anthropic_message_convert.py": '''\
imports the adapter (no cycle)."""

import copy
import json
import logging
import re


def _sanitize_tool_id(tool_id: str) -> str:
    """Anthropic requires ids matching [a-zA-Z0-9_-]; replace the rest, never empty."""
    return (re.sub(r"[^a-zA-Z0-9_-]", "_", tool_id) if tool_id else "") or "tool_0"


def _tool_use_block(tool_id: Any, name: Any, tool_input: Any) -> dict[str, Any]:
''',
    "agent/auxiliary_client.py": '''\
    return hostname == "api.anthropic.com" or bool(hostname == "api.kimi.com" and "/coding" in normalized)


def _maybe_wrap_anthropic(
    client_obj: Any, model: str, api_key: str, base_url: str, api_mode: Optional[str] = None, header_route: Optional[str] = None
) -> Any:
    """Rewrap a plain OpenAI client in ``AnthropicAuxiliaryClient`` when the endpoint speaks Anthropic Messages.

    Single transport-correction chokepoint at the end of every ``resolve_provider_client`` branch; returns
        "(model=%s, base_url=%s, api_mode=%s)",
        model, base_url[:60] if base_url else "", api_mode or "auto-detected",
    )
    return AnthropicAuxiliaryClient(real_client, model, api_key, base_url, is_oauth=False)


def _read_nous_auth() -> Optional[dict]:
        if merged:
            extra["default_headers"] = merged
        client = _create_openai_client(api_key=api_key, base_url=base_url, **extra)
        return _tag_backend(_maybe_wrap_anthropic(client, model, api_key, raw_base_url), provider_id), model
    return None, None


    # A profile that declares the Messages wire (commandcode-anthropic) is on it whatever the URL
    # looks like; the same declaration gates ``_reasoning_config`` in _build_call_kwargs.
    api_mode = req.api_mode or _profile_declared_messages_wire(req.provider)
    return _maybe_wrap_anthropic(client_obj, final_model_str, api_key_str, base_url_str, api_mode, header_route)


def _profile_declared_messages_wire(provider: str) -> Optional[str]:
            return _route_client(req, _named_custom_openai_wire_client(custom_base, custom_key, entry_headers), final_model)
        return _route_client(
            req, AnthropicAuxiliaryClient(real_client, final_model, custom_key, custom_base,
                                          is_oauth=anthropic_route_is_oauth(custom_base, custom_key)), final_model)
    client = _named_custom_openai_wire_client(custom_base, custom_key, entry_headers)
    # codex_responses, or auto-detect via _wrap_transport (which reads the task-level api_mode).
    if entry_api_mode == "codex_responses":
''',
    "tests/agent/test_anthropic_route_oauth_identity.py": '''\
    assert anthropic_route_is_oauth("", OAUTH) is True  # empty = native default route
    # provider=anthropic behind a proxy keeps today's behaviour (identity travels with the provider).
    assert anthropic_route_is_oauth("https://proxy.example.com", OAUTH, provider="anthropic") is True
    # Third-party hosts and Console keys never qualify; a callable that cannot mint is non-OAuth.
    assert anthropic_route_is_oauth("https://api.minimax.io/anthropic", key_cmd) is False
    assert anthropic_route_is_oauth("https://api.anthropic.com", CONSOLE) is False
    # Neither do user-scoped sk-ant-usr* API keys: they pay per token, not via a Claude
    monkeypatch.setattr(aux, "_resolve_custom_runtime", lambda: ("https://api.minimax.io/anthropic", key_cmd, "anthropic_messages"))
    third_party_aux, _model = aux._try_custom_endpoint()
    assert isinstance(third_party_aux, AnthropicAuxiliaryClient) and third_party_aux.chat.completions._is_oauth is False
''',
}


def _deleted_patch(rel: str) -> str | None:
    deleting = subprocess.run(
        ["git", "-C", str(ROOT), "log", "--diff-filter=D", "-1", "--format=%H", "--", rel],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    revision = f"{deleting}^:{rel}" if deleting else f"HEAD:{rel}"
    result = subprocess.run(["git", "-C", str(ROOT), "show", revision], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def _legacy_patch() -> str | None:
    return _deleted_patch(LEGACY_REL)


def _base_oauth_patch() -> str:
    rel = "patches/anthropic-oauth-identity.patch"
    change = subprocess.run(
        ["git", "-C", str(ROOT), "log", "-1", "-S_CLAUDE_TEAMS_PROVIDERS", "--format=%H", "--", rel],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert change
    return subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{change}^:{rel}"], capture_output=True, text=True, check=True,
    ).stdout


class ProviderPatchMigrationTest(unittest.TestCase):
    def _checkout(self, root: Path):
        agent = root / "agent"
        home = root / "home"
        home.mkdir()
        for rel, content in BASE_FILES.items():
            path = agent / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        subprocess.run(["git", "init", "-q"], cwd=agent, check=True)
        return agent, home

    def _apply(self, root: Path, agent: Path, patch_text: str, include: str | None = None):
        patch = root / "seed.patch"
        patch.write_text(patch_text)
        command = ["git", "-C", str(agent), "apply"]
        if include:
            command.append(f"--include={include}")
        command.append(str(patch))
        subprocess.run(command, check=True)

    def _run_apply(self, root: Path, agent: Path, home: Path, marked=False, repo_dir: Path = ROOT):
        if marked:
            (home / "migration.done").write_text("done\n")
        text = SETUP.read_text()
        start = text.index("_removed_provider_patch() {")
        end = text.index("\napply_hermes_patches ||", start)
        functions = root / "functions.sh"
        functions.write_text(text[start:end])
        env = {
            **os.environ,
            "REPO_DIR": str(repo_dir),
            "HERMES_AGENT_DIR": str(agent),
            "HERMES_HOME": str(home),
            "HERMES_SKIP_PATCHES": "false",
        }
        command = f'PROVIDER_PATCH_MIGRATION="{home}/migration.done"; log() {{ printf "%s\\n" "$*"; }}; . "{functions}"; apply_hermes_patches'
        return subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, timeout=60)

    def _shallow_repo(self, root: Path) -> Path:
        repo = root / "shallow-repo"
        patches = repo / "patches"
        patches.mkdir(parents=True)
        (patches / "anthropic-oauth-identity.patch").write_text(
            (ROOT / "patches" / "anthropic-oauth-identity.patch").read_text()
        )
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "patches/anthropic-oauth-identity.patch"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "shallow snapshot"],
            cwd=repo, check=True,
        )
        return repo

    def _deletion_without_parent_repo(self, root: Path) -> Path:
        rel = "patches/truefoundry-tool-id.patch"
        deleting = subprocess.run(
            ["git", "-C", str(ROOT), "log", "--diff-filter=D", "-1", "--format=%H", "--", rel],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertTrue(deleting)
        repo = root / "deletion-without-parent"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", f"file://{ROOT}"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "fetch", "-q", "--upload-pack=git -c uploadpack.allowFilter=true upload-pack",
             "--depth=2", "--filter=blob:none", "origin", deleting],
            check=True,
        )
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "FETCH_HEAD"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], check=True)
        detected = subprocess.run(
            ["git", "-C", str(repo), "log", "--diff-filter=D", "-1", "--format=%H", "--", rel],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(detected, deleting, "git log must detect the deletion above the shallow boundary")
        parent = subprocess.run(
            ["git", "-C", str(repo), "show", f"{deleting}^:{rel}"], capture_output=True, text=True,
        )
        self.assertNotEqual(parent.returncode, 0, "the deleted patch blob must be unavailable")
        return repo

    def test_oauth_patch_is_generic_direct_anthropic_only(self):
        text = (ROOT / "patches" / "anthropic-oauth-identity.patch").read_text()
        for token in ("truefoundry", "promptlens", "trilogy", "_CLAUDE_TEAMS_PROVIDERS"):
            self.assertNotIn(token, text.lower())
        self.assertIn("api.anthropic.com", text)
        self.assertIn("anthropic_route_is_oauth", text)
        self.assertFalse((ROOT / "patches" / "truefoundry-tool-id.patch").exists())

    def test_oauth_patch_applies_after_available_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent, home = self._checkout(root)
            legacy_text = _legacy_patch()
            if legacy_text is not None:
                self._apply(root, agent, legacy_text)

            first = self._run_apply(root, agent, home)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            if legacy_text is None:
                self.assertNotIn("reversed superseded provider patch", first.stdout)
            else:
                self.assertIn("reversed superseded provider patch", first.stdout)
            self.assertTrue((home / "migration.done").exists())
            credentials = (agent / "agent/anthropic_credentials.py").read_text()
            endpoints = (agent / "agent/anthropic_endpoints.py").read_text()
            auxiliary = (agent / "agent/auxiliary_client.py").read_text()
            convert = (agent / "agent/anthropic_message_convert.py").read_text()
            self.assertIn("_OAUTH_PROVIDERS", credentials)
            self.assertIn("is_native_anthropic_host(base_url)", credentials)
            self.assertNotIn("promptlens", credentials)
            self.assertNotIn("seatbelt", endpoints)
            self.assertIn('base_url_hostname(base_url or "") != "api.anthropic.com"', endpoints)
            self.assertIn("provider=provider", auxiliary)
            self.assertEqual(convert, BASE_FILES["agent/anthropic_message_convert.py"])
            subprocess.run(
                ["git", "-C", str(agent), "apply", "--reverse", "--check", str(ROOT / "patches" / "anthropic-oauth-identity.patch")],
                capture_output=True, check=True,
            )

            second = self._run_apply(root, agent, home)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertNotIn("reversed superseded provider patch", second.stdout)

    def test_base_oauth_patch_upgrades_to_generic_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent, home = self._checkout(root)
            self._apply(root, agent, _base_oauth_patch(), include="agent/anthropic_credentials.py")
            result = self._run_apply(root, agent, home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            subprocess.run(
                ["git", "-C", str(agent), "apply", "--reverse", "--check", str(ROOT / "patches" / "anthropic-oauth-identity.patch")],
                capture_output=True, check=True,
            )
            credentials = (agent / "agent/anthropic_credentials.py").read_text()
            self.assertIn("_OAUTH_PROVIDERS", credentials)
            self.assertNotIn("_CLAUDE_TEAMS_PROVIDERS", credentials)
            self.assertNotIn("promptlens", credentials)

    def test_audited_base_oauth_shape_upgrades_with_header_route_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent, home = self._checkout(root)
            auxiliary = agent / "agent/auxiliary_client.py"
            old_base = BASE_FILES["agent/auxiliary_client.py"]
            old_base = old_base.replace(
                "client_obj: Any, model: str, api_key: str, base_url: str, api_mode: Optional[str] = None, header_route: Optional[str] = None\n",
                "client_obj: Any, model: str, api_key: str, base_url: str, api_mode: Optional[str] = None\n",
            )
            old_base = old_base.replace(
                "return _maybe_wrap_anthropic(client_obj, final_model_str, api_key_str, base_url_str, api_mode, header_route)\n",
                "return _maybe_wrap_anthropic(client_obj, final_model_str, api_key_str, base_url_str, api_mode)\n",
            )
            auxiliary.write_text(old_base)
            self._apply(root, agent, _base_oauth_patch())
            migrated_shape = auxiliary.read_text().replace(
                "def _maybe_wrap_anthropic(client_obj: Any, model: str, api_key: str, base_url: str,\n"
                "                          api_mode: Optional[str] = None, *, provider: Optional[str] = None) -> Any:\n",
                "def _maybe_wrap_anthropic(\n"
                "    client_obj: Any, model: str, api_key: str, base_url: str, api_mode: Optional[str] = None, header_route: Optional[str] = None,\n"
                "    *, provider: Optional[str] = None,\n"
                ") -> Any:\n",
            ).replace(
                "return _maybe_wrap_anthropic(client_obj, final_model_str, api_key_str, base_url_str, api_mode, provider=req.provider)\n",
                "return _maybe_wrap_anthropic(client_obj, final_model_str, api_key_str, base_url_str, api_mode, header_route,\n"
                "                             provider=req.provider)\n",
            )
            auxiliary.write_text(migrated_shape)
            result = self._run_apply(root, agent, home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            credentials = (agent / "agent/anthropic_credentials.py").read_text()
            endpoints = (agent / "agent/anthropic_endpoints.py").read_text()
            self.assertIn("_OAUTH_PROVIDERS", credentials)
            self.assertNotIn("_CLAUDE_TEAMS_PROVIDERS", credentials)
            self.assertNotIn("promptlens", endpoints)
            auxiliary_text = auxiliary.read_text()
            self.assertIn("header_route: Optional[str] = None", auxiliary_text)
            self.assertIn("provider=req.provider", auxiliary_text)
            self.assertIn("is_oauth=anthropic_route_is_oauth(base_url, api_key, provider=provider)", auxiliary_text)

    def test_removed_tool_id_patch_is_reversed_with_either_marker_state(self):
        legacy = _deleted_patch("patches/truefoundry-tool-id.patch")
        self.assertIsNotNone(legacy)
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                agent, home = self._checkout(root)
                self._apply(root, agent, legacy)
                result = self._run_apply(root, agent, home, marked=marked)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                convert = (agent / "agent/anthropic_message_convert.py").read_text()
                self.assertEqual(convert, BASE_FILES["agent/anthropic_message_convert.py"])
                function_source = convert[convert.index("def _sanitize_tool_id"):convert.index("\ndef _tool_use_block")]
                namespace = {"re": re}
                exec(function_source, namespace)
                sanitize = namespace["_sanitize_tool_id"]
                self.assertEqual(sanitize("call__thought__legacy"), "call__thought__legacy")
                self.assertEqual(sanitize("tool id"), "tool_id")

    def test_shallow_history_rejects_legacy_tool_id_rewrite_with_either_marker_state(self):
        legacy = _deleted_patch("patches/truefoundry-tool-id.patch")
        self.assertIsNotNone(legacy)
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                agent, home = self._checkout(root)
                self._apply(root, agent, legacy)
                repo = self._shallow_repo(root)

                result = self._run_apply(root, agent, home, marked=marked, repo_dir=repo)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                convert = (agent / "agent/anthropic_message_convert.py").read_text()
                self.assertIn('tool_id.split("__thought__", 1)[0]', convert)
                self.assertEqual(marked, (home / "migration.done").exists())

    @unittest.skipIf(os.geteuid() == 0, "unreadable-file coverage requires an unprivileged user")
    def test_shallow_history_rejects_unreadable_tool_id_file_with_either_marker_state(self):
        legacy = _deleted_patch("patches/truefoundry-tool-id.patch")
        self.assertIsNotNone(legacy)
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                agent, home = self._checkout(root)
                self._apply(root, agent, legacy)
                (agent / "agent/anthropic_message_convert.py").chmod(0)
                repo = self._shallow_repo(root)

                result = self._run_apply(root, agent, home, marked=marked, repo_dir=repo)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(marked, (home / "migration.done").exists())

    def test_deletion_without_parent_rejects_legacy_tool_id_rewrite_with_either_marker_state(self):
        legacy = _deleted_patch("patches/truefoundry-tool-id.patch")
        self.assertIsNotNone(legacy)
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                agent, home = self._checkout(root)
                self._apply(root, agent, legacy)
                convert = agent / "agent/anthropic_message_convert.py"
                repo = self._deletion_without_parent_repo(root)

                result = self._run_apply(root, agent, home, marked=marked, repo_dir=repo)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(marked, (home / "migration.done").exists())
                self.assertIn('tool_id.split("__thought__", 1)[0]', convert.read_text())

    @unittest.skipIf(os.geteuid() == 0, "unreadable-file coverage requires an unprivileged user")
    def test_deletion_without_parent_rejects_unreadable_tool_id_file_with_either_marker_state(self):
        legacy = _deleted_patch("patches/truefoundry-tool-id.patch")
        self.assertIsNotNone(legacy)
        for marked in (False, True):
            with self.subTest(marked=marked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                agent, home = self._checkout(root)
                self._apply(root, agent, legacy)
                convert = agent / "agent/anthropic_message_convert.py"
                convert.chmod(0)
                repo = self._deletion_without_parent_repo(root)

                result = self._run_apply(root, agent, home, marked=marked, repo_dir=repo)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(marked, (home / "migration.done").exists())

    def test_shallow_history_allows_generic_tool_id_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agent, home = self._checkout(root)
            repo = self._shallow_repo(root)
            result = self._run_apply(root, agent, home, repo_dir=repo)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                (agent / "agent/anthropic_message_convert.py").read_text(),
                BASE_FILES["agent/anthropic_message_convert.py"],
            )


if __name__ == "__main__":
    unittest.main()
