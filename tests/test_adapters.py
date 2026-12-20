import json
import os
import tomllib
from pathlib import Path
from unittest.mock import patch

from ah import adapters
from ah.adapters import trust
from support import IsolatedTest


class AdapterTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        env = patch.dict(os.environ, HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def build(self, client, account, model, effort=None, **options):
        spec = adapters.Spec(model, effort, "Start me", self.root, options.pop("sandbox", None),
                             options.pop("permission", None), account, "test-agent", **options)
        command = adapters.get(client).build(spec)
        self.assertTrue(command.interactive)
        self.assertEqual(command.cwd, self.root)
        self.assertEqual(command.argv[-1], "Start me")
        self.assertNotIn("-p", command.argv)
        return command

    def test_claude_accounts_and_orchestrator(self):
        private = self.build("claude", "anthropic-private", "haiku", "low", advisor="opus", orchestrator=True)
        self.assertEqual(private.env, {})
        self.assertIn("CLAUDE_CONFIG_DIR", private.unset_env)
        self.assertIn("--advisor", private.argv)
        self.assertIn("Edit Write NotebookEdit", private.argv)
        self.assertIn("bypassPermissions", private.argv)
        company = self.build("claude", "anthropic-company", "claude-sonnet-5-5")
        self.assertEqual(company.env["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-accounts/stage24"))
        self.assertNotIn("CLAUDE_CONFIG_DIR", company.unset_env)
        go = self.build("claude-go", "go", "deepseek-v4.1-flash")
        self.assertEqual(go.env["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-accounts/opencode-go"))
        self.assertNotIn("--effort", go.argv)
        self.assertNotIn("--advisor", go.argv)
        for model in ("claude-opus-5-5", "opus-latest", "sonnet", "haiku", "fable"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "Anthropic"):
                self.build("claude-go", "go", model)
        with self.assertRaises(ValueError):
            self.build("claude-go", "go", "deepseek-v4.1-flash", "low")

    def test_codex_sandbox_effort_and_add_dir(self):
        cmd = self.build("codex", "codex-plus", "gpt-6.3-astra", "high", sandbox="read-only",
                         add_dirs=(self.root,))
        self.assertEqual(cmd.argv[:2], ["codex", "--no-daemon"])
        self.assertIn('model_reasoning_effort="high"', cmd.argv)
        self.assertIn("never", cmd.argv)
        self.assertIn("--add-dir", cmd.argv)
        with self.assertRaises(ValueError):
            self.build("codex", "codex-plus", "gpt-6.3-astra", sandbox="danger-full-access")

    def test_gemini_effort_and_permissions(self):
        cmd = self.build("agy", "google-ai-pro", "gemini-helium-low")
        self.assertEqual(cmd.argv, ["agy", "--model", "gemini-helium-low",
                                    "--dangerously-skip-permissions", "-i", "Start me"])
        self.assertIn("GEMINI_API_KEY", cmd.unset_env)
        self.assertIn("--effort", self.build("agy", "google-ai-pro", "gemini-helium", "high").argv)
        self.assertNotIn("--effort", self.build("agy", "google-ai-pro", "gemini-pro-orchestrator-neon").argv)
        for model in ("gemini-helium-low", "gemini-pro-orchestrator-neon", "claude-opus-5-5"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.build("agy", "google-ai-pro", model, "low")

    def test_opencode_explicit_registered_go_model(self):
        cmd = self.build("opencode", "go", "deepseek-v4.1-flash")
        self.assertEqual(cmd.argv, ["opencode", "mini", "-m", "opencode-go/deepseek-v4.1-flash",
                                    "--prompt", "Start me"])
        for model in ("", "unknown", "opencode/free", "haiku"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.build("opencode", "go", model)

    def test_trust_updates_preserve_other_entries_and_backup(self):
        private = self.home / ".claude.json"
        company = self.home / "company/.claude.json"
        company.parent.mkdir()
        codex = self.home / ".codex/config.toml"
        codex.parent.mkdir()
        gemini = self.home / ".gemini/antigravity-cli/settings.json"
        gemini.parent.mkdir(parents=True)
        private.write_text('{"projects":{"/old":{"hasTrustDialogAccepted":true}},"untouched":10}')
        company.write_text('{"projects":{}}')
        codex.write_text('# settings\n[projects."/old"]\ntrust_level="untrusted"\n')
        gemini.write_text('{"trustedWorkspaces":["/old"],"untouched":10}')
        cwd = self.root / 'a "quoted" path'
        cases = [
            ("claude", private, {}),
            ("claude", company, {"CLAUDE_CONFIG_DIR": str(company.parent)}),
            ("codex", codex, {}),
            ("agy", gemini, {}),
        ]
        for client, settings, env in cases:
            with self.subTest(client=client, settings=settings.name):
                original = settings.read_bytes()
                self.assertTrue(trust.prepare(client, cwd, env))
                backup = settings.with_name(settings.name + ".ah-trust.bak")
                self.assertEqual(backup.read_bytes(), original)
                self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
                updated = settings.read_bytes()
                self.assertTrue(trust.prepare(client, cwd, env))
                self.assertEqual(settings.read_bytes(), updated)
                self.assertEqual(backup.read_bytes(), original)
        self.assertTrue(json.loads(private.read_bytes())["projects"][str(cwd)]["hasTrustDialogAccepted"])
        self.assertEqual(tomllib.loads(codex.read_text())["projects"][str(cwd)]["trust_level"], "trusted")
        self.assertEqual(json.loads(gemini.read_text())["trustedWorkspaces"], ["/old", str(cwd)])
        self.assertFalse(trust.prepare("opencode", cwd, {}))

    def test_trust_never_overwrites_invalid_or_explicitly_untrusted_settings(self):
        cwd = self.root / "new"
        file = Path.home() / ".claude.json"
        file.write_text('{"projects":[]}')
        self.assertFalse(trust.prepare("claude", cwd, {}))
        self.assertEqual(file.read_text(), '{"projects":[]}')
        original = json.dumps({"projects": {str(cwd): {"hasTrustDialogAccepted": False}}})
        file.write_text(original)
        with self.assertRaises(trust.TrustError):
            trust.prepare("claude", cwd, {})
        self.assertEqual(file.read_text(), original)

    def test_codex_can_add_trust_to_existing_project_table(self):
        codex = self.home / ".codex/config.toml"
        codex.parent.mkdir()
        cwd = self.root / "project"
        original = f'[projects.{json.dumps(str(cwd))}] # keep this\nsource = "ws"\n'
        codex.write_text(original)
        self.assertTrue(trust.prepare("codex", cwd, {}))
        self.assertIn("# keep this", codex.read_text())
        self.assertEqual(tomllib.loads(codex.read_text())["projects"][str(cwd)],
                         {"source": "ws", "trust_level": "trusted"})
