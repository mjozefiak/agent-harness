import contextlib
import io
import json

from ah import config, models
from tests.support import IsolatedTest


class ConfigTests(IsolatedTest):
    def test_registry(self):
        cfg = config.load()
        config.validate(cfg)
        self.assertFalse(cfg["accounts"]["anthropic-company"]["enabled"])
        self.assertNotIn("claude_config_dir", cfg["accounts"]["anthropic-private"])
        self.assertEqual(cfg["accounts"]["go"]["windows"], ["5h", "week", "month"])
        self.assertEqual([r["model"] for r in models.routes(cfg, "impl")], [
            "deepseek-v4.1-flash", "gemini-4-neon", "gemini-helium", "glm-5.3", "claude-sonnet-5-6"])
        for role in cfg["policy"]["anthropic_only"]:
            choices = models.routes(cfg, role)
            self.assertTrue(choices)
            for route in choices:
                self.assertEqual(cfg["models"][route["model"]]["provider"], "anthropic")
        self.assertEqual(models.normalize("haiku"), "claude-haiku-5-5")
        self.assertEqual(models.normalize("fable"), "claude-fable-5-2")

    def test_no_profile_routes_to_fable_for_spec_or_sensitive_work(self):
        cfg = config.load()
        for profile in ("spec", "sensitive", "l0", "review"):
            routes = cfg["profiles"].get(profile, [])
            self.assertFalse([r for r in routes if "fable" in r["model"]], profile)

    def test_fable_guard_cannot_be_removed_by_an_override(self):
        self.local_toml.write_text(
            '[models."claude-fable-5-2"]\nrequired_window="week"\nrequires_included_plan=false\n')
        with self.assertRaisesRegex(config.ConfigError, "fable sublimit"):
            config.load()

    def test_override(self):
        self.local_toml.write_text(
            '[accounts.go]\nenabled=false\n[policy]\nretries_per_ticket=1\n'
            '[profiles]\nworker-web=[{model="gpt-6.3-astra"}]\n')
        cfg = config.load()
        self.assertFalse(cfg["accounts"]["go"]["enabled"])
        # opencode stays off for Go until the owner decides (Amendments 2 #11).
        self.assertEqual(cfg["accounts"]["go"]["clients"], ["claude-go"])
        self.assertEqual(len(cfg["profiles"]["worker-web"]), 1)
        self.assertEqual(cfg["policy"]["retry_budget_per_ticket"], 1)

    def test_account_overlay_is_read_only_and_takes_precedence(self):
        path = self.root / "accounts.json"
        local = self.local_toml
        local.write_text("[accounts.go]\nenabled=false\n")
        self.assertFalse(config.load()["accounts"]["go"]["enabled"])
        self.assertFalse(path.exists())
        stamp = "2026-12-20T13:00:00Z"
        payload = json.dumps({
            "go": {"enabled": True, "use_balance_confirmed_off": stamp,
                   "use_balance_confirmed_off_note": "checked"},
            "anthropic-company": {"enabled": True, "updated_at": stamp,
                                  "verified_extra_usage_disabled": True},
            "anthropic-private": {"fable_included_confirmed": stamp},
        })
        path.write_text(payload)
        cfg = config.load()
        config.validate(cfg)
        go = cfg["accounts"]["go"]
        self.assertTrue(go["enabled"])
        self.assertEqual(go["use_balance_confirmed_off"], stamp)
        self.assertNotIn("use_balance_confirmed_off_note", go)
        self.assertEqual(cfg["accounts"]["anthropic-private"]["fable_included_confirmed"], stamp)
        self.assertEqual(go["clients"], ["claude-go"])
        self.assertTrue(cfg["accounts"]["anthropic-company"]["enabled"])
        self.assertEqual(path.read_text(), payload)
        self.assertEqual(local.read_text(), "[accounts.go]\nenabled=false\n")
        path.write_text('{"codex-plus":{"enabled":false}}')
        reloaded = config.load()["accounts"]
        self.assertFalse(reloaded["codex-plus"]["enabled"])
        self.assertNotIn("use_balance_confirmed_off", reloaded["go"])
        self.assertFalse(reloaded["anthropic-company"]["enabled"])

    def test_missing_accounts_table(self):
        for name in ("providers", "models", "policy"):
            (self.root / f"{name}.toml").write_text("")
        with self.assertRaises(config.ConfigError):
            config.load(self.root)

    def test_invalid_account_overlay(self):
        for data in ("{", "[]", '{"unknown":{"enabled":true}}',
                     '{"go":{"enabled":1}}', '{"go":{"billing":{}}}',
                     '{"go":{"use_balance_confirmed_off":true}}',
                     '{"go":{"use_balance_confirmed_off":"yesterdayZ"}}',
                     '{"codex-plus":{"use_balance_confirmed_off":"2026-12-20T13:00:00Z"}}'):
            with self.subTest(data=data), self.assertRaises(config.ConfigError):
                (self.root / "accounts.json").write_text(data)
                config.load()

    def test_billing_and_routes(self):
        cfg = config.load()
        go = cfg["accounts"]["go"]
        self.assertEqual(go["billing"], {"opencode_require_model": True,
                                         "requires_owner_confirmation": "use_balance_off"})
        self.assertNotIn("use_balance_confirmed_off", go)
        for role in ("spec", "sensitive"):
            self.assertEqual(models.routes(cfg, role), [{"model": "claude-opus-5-6", "effort": "high"}])

    def test_policy_and_budget(self):
        cfg = config.load()
        for key, value in dict(pace_burst=1.5, pace_relax_hours=12, codex_stale_margin=5,
                               confirmation_valid_days=30, pace_timezone="Europe/Warsaw",
                               disk_min_free_gb=25, notify_blocking_per_day=3, review_rounds_max=3,
                               retry_budget_per_ticket=3).items():
            self.assertEqual(cfg["policy"].get(key), value)
        self.assertNotIn("pace_margin", cfg["policy"])  # replaced by the daily allowance
        self.assertTrue(all(p.startswith("/") for p in cfg["policy"]["agent_path"]))
        self.assertEqual(set(cfg["clients"]), {"ah", "hc", "claude", "codex", "agy", "opencode", "gh"})
        self.assertEqual(cfg["budget"]["default_reservation"], {
            "anthropic": {"5h": 5, "week": 1}, "codex": {"5h": 10, "week": 2},
            "google": {"5h": 15, "week": 4}, "go": {"5h": 5, "week": 2, "month": 1}})
        self.assertEqual(cfg["budget"]["profile_factor"].get("review", 1), 1)
        self.local_toml.write_text(
            "[policy]\npace_burst=2.5\npace_relax_hours=0\nretry_budget_per_ticket=0\n"
            "[budget.profile_factor]\nreview=1.5\n[budget.default_reservation.go]\nweek=0.5")
        cfg = config.load()
        self.assertEqual(cfg["budget"]["profile_factor"]["review"], 1.5)
        self.assertEqual(cfg["budget"]["default_reservation"]["go"], {"5h": 5, "week": 0.5, "month": 1})
        del cfg["budget"]["default_reservation"]["go"]["month"]
        with self.assertRaises(config.ConfigError):
            config.validate(cfg)

    def test_broken_config(self):
        for patch in (
            '[roles]\nimpl="typo"', '[profiles]\nqa=[{model="missing"}]',
            '[profiles]\nqa=[{model="opus"}]', '[aliases]\nopus="typo"',
            '[accounts.go]\nclients=["agy"]', '[accounts.go]\nwindows=["5h","week"]',
            '[accounts.go.billing]\nopencode_require_model=false',
            '[accounts.go.billing]\nuse_balance=false',
            '[accounts.go]\nuse_balance_confirmed_off="2026-12-20T12:00:00Z"',
            '[policy]\nreview_rounds_max=0', '[policy]\nretry_budget_per_ticket=-1',
            '[policy]\nnotify_blocking_per_day=false', '[policy]\ndisk_min_free_gb=-1',
            '[policy]\npace_relax_hours=inf', '[policy]\npace_burst=0.5', '[policy]\npace_margin=15',
            '[policy]\npace_timezone="Nowhere/Land"', '[policy]\ncodex_stale_margin=-1',
            '[policy]\nagent_path=["relative/bin"]', '[clients]\nclaude="claude"',
            '[accounts.go]\nclaude_config_dir=""',
            '[budget.default_reservation.go]\nweek=0', '[budget.default_reservation.go]\nmonth=true',
            '[budget.default_reservation.google]\nmonth=1', '[budget.default_reservation.typo]\nweek=1',
            '[budget.profile_factor]\nreview=nan', '[budget.profile_factor]\ntypo=1',
            '[budget.model_reservation.typo]\nweek=1', '[budget.model_reservation."gemini-4-carbon"]\nmonth=1',
            '[budget.model_reservation."gemini-4-carbon"]\nweek=0', '[budget.model_reservation."gemini-4-carbon"]\nweek=true',
            '[models]\n"gemini-4-carbon" = false', '[models]\n"gemini-4-carbon" = "x"',
            '[profiles]\nroutine=[{model="hy4-flash",effort="low"}]',
            '[profiles]\nresearch=[{model="gemini-4-neon-high",effort="low"}]',
            '[profiles]\nworker-web=[{model="gpt-6-astra"}]',
            '[models."gemini-helium"]\nprovider="go"', '[policy]\nmax_review_rounds=true',
            '[policy]\nretries_per_tiket=3', '[models."glm-5.3".cost]\nvalue=nan',
            '[accounts.codex-plus.billing]\nhas_credits=0', '[invalid',
        ):
            with self.subTest(patch=patch), self.assertRaises(config.ConfigError):
                self.local_toml.write_text(patch)
                config.load()


class LocalConfigLocationTests(IsolatedTest):
    """Overrides are read only from the owner's config directory, never from the state directory."""

    def legacy(self, text='[policy]\nreview_rounds_max = 2\n'):
        path = self.root / "ah-local.toml"
        path.write_text(text)
        return path

    def test_a_legacy_file_in_the_state_directory_is_migrated_once_with_a_warning(self):
        self.local_toml.unlink(missing_ok=True)
        legacy = self.legacy()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(config.load()["policy"]["review_rounds_max"], 2)
        self.assertIn("moved", err.getvalue())
        self.assertEqual(self.local_toml.read_text(), '[policy]\nreview_rounds_max = 2\n')
        self.assertEqual(oct(self.local_toml.stat().st_mode & 0o777), "0o600")
        self.assertFalse(legacy.exists())
        self.assertTrue(legacy.with_name("ah-local.toml.migrated").is_file())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(config.load()["policy"]["review_rounds_max"], 2)
        self.assertEqual(err.getvalue(), "")

    def test_a_legacy_file_never_overrides_the_owners_file(self):
        self.local_toml.write_text("[policy]\nreview_rounds_max = 1\n")
        self.legacy('[policy]\nreview_rounds_max = 3\n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(config.load()["policy"]["review_rounds_max"], 1)
        self.assertIn("ignoring", err.getvalue())
        self.assertEqual(self.local_toml.read_text(), "[policy]\nreview_rounds_max = 1\n")

    def test_an_earlier_migrated_copy_is_never_overwritten(self):
        taken = self.root / "ah-local.toml.migrated"
        taken.write_text("# the first copy\n")
        self.local_toml.unlink(missing_ok=True)
        legacy = self.legacy('[policy]\nreview_rounds_max = 3\n')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(config.load()["policy"]["review_rounds_max"], 3)
        self.assertEqual(taken.read_text(), "# the first copy\n")
        self.assertFalse(legacy.exists())
        extra = sorted(self.root.glob("ah-local.toml.migrated.*"))
        self.assertEqual(len(extra), 1)
        self.assertRegex(extra[0].name, r"^ah-local\.toml\.migrated\.\d{8}T\d{6}Z$")
        self.assertEqual(extra[0].read_text(), '[policy]\nreview_rounds_max = 3\n')

        # A second restore in the same second gets yet another name; nothing is lost.
        self.local_toml.unlink()
        self.legacy('[policy]\nreview_rounds_max = 2\n')
        with contextlib.redirect_stderr(io.StringIO()):
            config.load()
        copies = {path.read_text() for path in self.root.glob("ah-local.toml.migrated*")}
        self.assertEqual(copies, {"# the first copy\n", '[policy]\nreview_rounds_max = 3\n',
                                  '[policy]\nreview_rounds_max = 2\n'})

    def test_the_trash_retention_must_be_a_positive_number_of_days(self):
        self.assertEqual(config.load()["policy"]["trash_retention_days"], 7)
        self.local_toml.write_text("[policy]\ntrash_retention_days = 0\n")
        with self.assertRaisesRegex(config.ConfigError, "trash_retention_days"):
            config.load()
