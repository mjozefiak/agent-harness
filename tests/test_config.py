from ah import config, models
from support import IsolatedTest


class ConfigTests(IsolatedTest):
    def test_registry(self):
        cfg = config.load()
        config.validate(cfg)
        self.assertFalse(cfg["accounts"]["anthropic-company"]["enabled"])
        self.assertNotIn("claude_config_dir", cfg["accounts"]["anthropic-private"])
        self.assertEqual(cfg["accounts"]["go"]["windows"], ["5h", "week", "month"])
        self.assertEqual([r["model"] for r in models.routes(cfg, "impl")], [
            "deepseek-v4.1-flash", "gemini-4-neon", "gemini-helium", "glm-5.3", "claude-sonnet-5-5"])
        for role in cfg["policy"]["anthropic_only"]:
            choices = models.routes(cfg, role)
            self.assertTrue(choices)
            for route in choices:
                self.assertEqual(cfg["models"][route["model"]]["provider"], "anthropic")
        self.assertEqual(models.normalize("haiku"), "claude-haiku-5-5")
        self.assertEqual(models.normalize("fable"), "claude-fable-5-2")

    def test_override(self):
        (self.root / "ah-local.toml").write_text(
            '[accounts.go]\nenabled=false\n[policy]\nretries_per_ticket=1\n'
            '[profiles]\nworker-web=[{model="gpt-6.3-astra"}]\n')
        cfg = config.load()
        self.assertFalse(cfg["accounts"]["go"]["enabled"])
        self.assertEqual(cfg["accounts"]["go"]["clients"], ["claude-go", "opencode"])
        self.assertEqual(len(cfg["profiles"]["worker-web"]), 1)
        self.assertEqual(cfg["policy"]["retries_per_ticket"], 1)

    def test_broken_config(self):
        for patch in (
            '[roles]\nimpl="typo"', '[profiles]\nqa=[{model="missing"}]',
            '[profiles]\nqa=[{model="opus"}]', '[aliases]\nopus="typo"',
            '[accounts.go]\nclients=["agy"]', '[accounts.go]\nwindows=["5h","week"]',
            '[accounts.go.billing]\nopencode_require_model=false',
            '[profiles]\nroutine=[{model="hy4-flash",effort="low"}]',
            '[profiles]\nresearch=[{model="gemini-4-neon-high",effort="low"}]',
            '[profiles]\nworker-web=[{model="gpt-6-astra"}]',
            '[models."gemini-helium"]\nprovider="go"', '[policy]\nmax_review_rounds=true',
            '[policy]\nretries_per_tiket=3', '[models."glm-5.3".cost]\nvalue=nan',
            '[accounts.codex-plus.billing]\nhas_credits=0', '[invalid',
        ):
            with self.subTest(patch=patch), self.assertRaises(config.ConfigError):
                (self.root / "ah-local.toml").write_text(patch)
                config.load()
