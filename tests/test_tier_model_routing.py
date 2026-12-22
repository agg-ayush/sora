"""Native Anthropic model routing stays aligned across tier prompts and docs."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIER2 = (ROOT / "skills" / "tier2-orchestration" / "SKILL.md").read_text("utf-8")
TIER1 = (ROOT / "skills" / "tier1-suborchestration" / "SKILL.md").read_text("utf-8")
TOOLKIT = (ROOT / "skills" / "pr-review-toolkit" / "SKILL.md").read_text("utf-8")
ARCHITECTURE = (ROOT / "docs" / "hermes-tiers-reference.md").read_text("utf-8")


def _section(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


class TierModelRoutingTest(unittest.TestCase):
    def test_tier2_supervisor_launch_uses_opus(self):
        self.assertIn("tier2-orchestration -m opus --tui", TIER2)
        self.assertNotIn("tier2-orchestration -m k3p1", TIER2)

    def test_tier2_design_sessions_use_native_anthropic_opus(self):
        for start, end in (
            ("**1b.1 Author", "**1b.2 Pre-check"),
            ("**1b.3 Review", "**1b.4 Close"),
            ("**Amendment route**", "### Phase 3"),
        ):
            with self.subTest(start=start):
                section = _section(TIER2, start, end)
                self.assertIn("model_provider=anthropic", section)
                self.assertIn("model=opus", section)
                self.assertNotIn("model_provider=fireworks", section)

    def test_tier2_implementation_uses_native_anthropic_sonnet(self):
        section = _section(TIER2, "4. `claude_orchestrate start`", "- **Model route is prescribed")
        self.assertIn("model_provider=anthropic", section)
        self.assertIn("model=sonnet", section)
        self.assertNotIn("model_provider=fireworks", section)

    def test_tier2_code_review_uses_native_anthropic_opus(self):
        section = _section(TIER2, "**3.3 Code review", "- **Plugin gate")
        self.assertIn("model_provider=anthropic", section)
        self.assertIn("model=opus", section)
        self.assertNotIn("model_provider=fireworks", section)

    def test_tier2_fix_rounds_use_sonnet_then_opus(self):
        section = _section(TIER2, "**3.4 Fix loop", "**Gate verdict")
        self.assertIn("model_provider=anthropic", section)
        self.assertIn("model=sonnet", section)
        self.assertIn("model=opus", section)
        self.assertIn("round 1", section)
        self.assertIn("Later rounds", section)

    def test_tier1_launch_uses_sonnet(self):
        self.assertIn("hermes -s tier1-suborchestration -m sonnet", TIER1)
        self.assertNotIn("tier1-suborchestration -m argon", TIER1)

    def test_pr_review_toolkit_uses_native_anthropic_opus(self):
        self.assertIn("model_provider=anthropic", TOOLKIT)
        self.assertIn("model=opus", TOOLKIT)
        self.assertNotIn("model_provider=fireworks,   # kimi-k3 via Fireworks", TOOLKIT)

    def test_architecture_and_launch_references_match_role_routing(self):
        self.assertIn("`hermes -s tier1-suborchestration -m sonnet`", ARCHITECTURE)
        self.assertIn("`hermes -s tier2-orchestration -m opus`", ARCHITECTURE)
        self.assertIn("design author/review and code review", ARCHITECTURE)
        self.assertIn("implementation and fix round 1", ARCHITECTURE)
        self.assertIn("fix rounds 2-3", ARCHITECTURE)

        zshrc = (ROOT / "config" / "zshrc-snippet.sh").read_text("utf-8")
        self.assertIn("1) shift; hermes -s tier1-suborchestration -m sonnet", zshrc)
        self.assertIn("2) shift; hermes -s tier2-orchestration -m opus", zshrc)
        self.assertIn("*) hermes -s tier1-suborchestration -m sonnet", zshrc)

        review_readme = (ROOT / "plugins" / "hermes-dev-process" / "README.md").read_text("utf-8")
        self.assertIn("model_provider=anthropic", review_readme)
        self.assertIn("model=opus", review_readme)

    def test_stale_kimi_tier_routes_are_removed(self):
        for name, text in (
            ("tier1", TIER1),
            ("tier2", TIER2),
            ("toolkit", TOOLKIT),
            ("architecture", ARCHITECTURE),
        ):
            with self.subTest(name=name):
                self.assertNotIn("Kimi K3.1 Pro", text)
                self.assertNotIn("-m k3p1", text)
                self.assertNotIn("-m argon", text)

    def test_t2_fix_prompt_in_verification_references_uses_role_route(self):
        for relative in (
            "skills/software-development/pr-verification-audits/references/ci-signal-triage-and-deploy-verification.md",
            "skills/shared/software-development/pr-verification-audits/references/ci-signal-triage-and-deploy-verification.md",
        ):
            with self.subTest(relative=relative):
                text = (ROOT / relative).read_text("utf-8")
                section = _section(text, "**Rule:** if you're driving as T2", "## 6.")
                self.assertIn("model_provider=anthropic", section)
                self.assertIn("model=sonnet", section)
                self.assertIn("model=opus", section)
                self.assertNotIn("model_provider=fireworks", section)


if __name__ == "__main__":
    unittest.main()
