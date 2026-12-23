import json
import os
import tomllib
from pathlib import Path
from unittest.mock import patch

from ah import adapters, config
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

    def test_fable_advisor_requires_an_unavailable_sublimit_reservation(self):
        for advisor in ("fable", "claude-fable-5-2"):
            with self.assertRaisesRegex(ValueError, "Fable advisor"):
                self.build("claude", "anthropic-private", "opus", advisor=advisor)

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

    def test_paid_usage_account_cannot_reach_fable(self):
        cfg = config.load()
        cfg["accounts"]["anthropic-company"]["paid_usage"] = {
            "max_used_minor": 1, "currency": "EUR", "until": "2026-12-31T23:00:00Z"}
        with patch.object(config, "load", return_value=cfg):
            company = self.build("claude", "anthropic-company", "opus", "high")
            private = self.build("claude", "anthropic-private", "opus", "high")
        allowed = json.loads(company.argv[company.argv.index("--settings") + 1])["availableModels"]
        self.assertEqual(allowed, ["opus", "sonnet", "haiku"])
        self.assertNotIn("--settings", private.argv)

    def test_codex_sandbox_effort_and_add_dir(self):
        cmd = self.build("codex", "codex-plus", "gpt-6.3-astra", "high", sandbox="read-only",
                         add_dirs=(self.root,))
        self.assertEqual(cmd.argv[:2], [str(self.home / ".local/bin/codex"), "--no-daemon"])
        self.assertIn('model_reasoning_effort="high"', cmd.argv)
        self.assertIn("never", cmd.argv)
        self.assertIn("--add-dir", cmd.argv)
        with self.assertRaises(ValueError):
            self.build("codex", "codex-plus", "gpt-6.3-astra", sandbox="danger-full-access")

    def test_gemini_effort_and_permissions(self):
        cmd = self.build("agy", "google-ai-pro", "gemini-helium-low")
        self.assertEqual(cmd.argv, [str(self.home / ".local/bin/agy"), "--model", "gemini-helium-low",
                                    "--dangerously-skip-permissions", "-i", "Start me"])
        self.assertIn("GEMINI_API_KEY", cmd.unset_env)
        self.assertIn("--effort", self.build("agy", "google-ai-pro", "gemini-helium", "high").argv)
        self.assertNotIn("--effort", self.build("agy", "google-ai-pro", "gemini-pro-orchestrator-neon").argv)
        for model in ("gemini-helium-low", "gemini-pro-orchestrator-neon", "claude-opus-5-5"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.build("agy", "google-ai-pro", model, "low")

    def test_opencode_is_disabled_for_go_until_the_identity_is_proven(self):
        # providers.toml: Go via opencode is off (`ah account go identity` said "different").
        with self.assertRaisesRegex(ValueError, "incompatible account"):
            self.build("opencode", "go", "deepseek-v4.1-flash")

    def test_opencode_explicit_registered_go_model(self):
        self.local_toml.write_text('[accounts.go]\nclients=["claude-go","opencode"]\n')
        cmd = self.build("opencode", "go", "deepseek-v4.1-flash")
        self.assertEqual(cmd.argv, ["/opt/homebrew/bin/opencode", "mini", "-m", "opencode-go/deepseek-v4.1-flash",
                                    "--prompt", "Start me"])
        for model in ("", "unknown", "opencode/free", "haiku"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                self.build("opencode", "go", model)

    def test_env_prefix_order_is_every_unset_then_assignments_then_the_program(self):
        from types import SimpleNamespace
        from ah import launch
        for client, account, model in (("claude", "anthropic-company", "claude-sonnet-5-5"),
                                       ("claude", "anthropic-private", "claude-sonnet-5-5"),
                                       ("agy", "google-ai-pro", "gemini-helium-low")):
            with self.subTest(client=client, account=account):
                command = self.build(client, account, model)
                route = SimpleNamespace(command=command, provider="p", account=account, model=model, effort=None)
                argv = launch._hc_argv(route, "impl", "n", None, "a_1")
                rest = argv[argv.index("/usr/bin/env") + 1:]
                position = 0
                while rest[position] == "-u":  # 1. every `-u NAME`
                    position += 2
                assigned = []
                while "=" in rest[position] and rest[position] != command.argv[0]:  # 2. every K=V
                    assigned.append(rest[position].partition("=")[0])
                    position += 1
                self.assertEqual(rest[position:], command.argv)  # 3. the program and its arguments
                self.assertGreater(position, 0)
                self.assertIn("AH_ATTEMPT_ID", assigned)
                self.assertNotIn("-u", rest[position:position + 1])

    def test_accounts_that_must_be_isolated_refuse_an_empty_config_dir(self):
        for account, client, model in (("anthropic-company", "claude", "claude-sonnet-5-5"),
                                       ("go", "claude-go", "deepseek-v4.1-flash")):
            self.local_toml.write_text(f'[accounts.{account}]\nclaude_config_dir=""\n')
            with self.subTest(account=account), self.assertRaisesRegex(ValueError, "claude_config_dir"):
                self.build(client, account, model)

    def test_claude_unsets_every_credential_variable_it_could_inherit(self):
        command = self.build("claude", "anthropic-private", "claude-sonnet-5-5")
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                     "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "ANTHROPIC_MODEL"):
            self.assertIn(name, command.unset_env)

    def test_research_modes_still_allow_writing_the_report(self):
        claude = self.build("claude", "anthropic-private", "claude-sonnet-5-5", permission="read-only")
        tools = claude.argv[claude.argv.index("--allowedTools") + 1] if "--allowedTools" in claude.argv else " ".join(claude.argv)
        self.assertIn("Bash", tools)
        self.assertIn("Write", tools)
        codex = self.build("codex", "codex-plus", "gpt-6.3-astra", sandbox="workspace-write",
                           add_dirs=(self.root / "state", self.root / "reports"))
        dirs = [codex.argv[i + 1] for i, a in enumerate(codex.argv) if a == "--add-dir"]
        self.assertEqual(dirs, [str(self.root / "state"), str(self.root / "reports")])
        agy = self.build("agy", "google-ai-pro", "gemini-helium-low")
        self.assertIn("--dangerously-skip-permissions", agy.argv)
        with self.assertRaises(ValueError):  # `plan` would stop the agent from reporting
            self.build("agy", "google-ai-pro", "gemini-helium-low", permission="plan")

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

    def test_trust_write_retries_when_the_client_rewrites_the_file_meanwhile(self):
        file = self.home / ".claude.json"
        file.write_text('{"projects":{},"n":1}')
        cwd = self.root / "p"
        real = trust._atomic_write
        calls = []

        def racing(path, data, **kwargs):
            if kwargs.get("check"):
                calls.append(1)
                if len(calls) == 1:  # the client saves its own settings between our read and our replace
                    Path(path).write_text('{"projects":{},"n":2}')
            return real(path, data, **kwargs)

        with patch.object(trust, "_atomic_write", racing):
            self.assertTrue(trust.prepare("claude", cwd, {}))
        self.assertEqual(len(calls), 2)
        saved = json.loads(file.read_text())
        self.assertEqual(saved["n"], 2)  # the client's write was not lost
        self.assertTrue(saved["projects"][str(cwd)]["hasTrustDialogAccepted"])

    def test_trust_gives_up_after_three_concurrent_changes(self):
        file = self.home / ".claude.json"
        file.write_text('{"projects":{},"n":0}')
        real = trust._atomic_write
        counter = []

        def racing(path, data, **kwargs):
            if kwargs.get("check"):
                counter.append(1)
                Path(path).write_text('{"projects":{},"n":%d}' % len(counter))
            return real(path, data, **kwargs)

        with patch.object(trust, "_atomic_write", racing):
            with self.assertRaisesRegex(trust.TrustError, "keep changing"):
                trust.prepare("claude", self.root / "p", {})
        self.assertEqual(len(counter), 3)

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
