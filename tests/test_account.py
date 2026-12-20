import io
import json
from unittest.mock import patch

from ah import account, cli, meters
from ah.meters.common import Meter, Window
from support import IsolatedTest


def _ok_anthropic_meter(extra_enabled=False, spend_enabled=False):
    return Meter(
        windows={
            "5h": Window(10.0, "2026-12-21T01:00:00Z"),
            "week": Window(20.0, "2026-12-26T05:00:00Z"),
        },
        source="anthropic_oauth",
        read_at="2026-12-20T20:00:00Z",
        ok=True,
        error=None,
        meta={"extra_usage_is_enabled": extra_enabled, "spend_enabled": spend_enabled},
    )


class AccountTests(IsolatedTest):
    def test_defaults_and_stage24_alias(self):
        self.assertFalse(account.is_enabled("anthropic-company"))
        self.assertFalse(account.is_enabled("stage24"))
        self.assertTrue(account.is_enabled("anthropic-private"))
        self.assertTrue(account.is_enabled("go"))
        self.assertEqual(account.resolve_name("stage24"), "anthropic-company")
        with self.assertRaises(ValueError):
            account.set_enabled("nonexistent", True)

    def test_legacy_disable_marker_treated_as_off_and_never_removed(self):
        marker = self.root / "DISABLE-anthropic-company.off-2026-12-09"
        marker.write_text("legacy marker\n")
        # Even if ah-local.toml tried to enable it, legacy marker keeps it off until explicit accounts.json toggle.
        (self.root / "ah-local.toml").write_text("[accounts.anthropic-company]\nenabled = true\n")
        self.assertFalse(account.is_enabled("anthropic-company"))
        st = account.status("stage24")
        self.assertEqual(st["source"], "legacy_marker")
        self.assertEqual(st["legacy_markers"], ["DISABLE-anthropic-company.off-2026-12-09"])
        self.assertTrue(marker.exists())

        # Enabling via live verified set_enabled overrides into accounts.json without removing marker.
        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=False)):
            account.set_enabled("stage24", True)
        self.assertTrue(account.is_enabled("anthropic-company"))
        self.assertTrue(marker.exists())
        self.assertEqual(account.status("stage24")["source"], "accounts.json")

    def test_company_enable_requires_live_extra_usage_false(self):
        # HTTP 401 gives clear login instructions.
        err_401 = Meter({}, "anthropic_oauth", "2026-12-20T20:00:00Z", False, "HTTP 401", {"http_status": 401})
        with patch.object(meters, "read_meter", return_value=err_401):
            with self.assertRaises(ValueError) as ctx:
                account.set_enabled("stage24", True)
        self.assertIn("zaloguj konto:", str(ctx.exception))
        self.assertIn("stage24", str(ctx.exception))
        self.assertFalse(account.is_enabled("anthropic-company"))

        # Empty/missing OAuth token also gives clear login instructions.
        err_tok = Meter({}, "anthropic_oauth", "2026-12-20T20:00:00Z", False, "missing OAuth accessToken", {})
        with patch.object(meters, "read_meter", return_value=err_tok):
            with self.assertRaises(ValueError) as ctx:
                account.set_enabled("stage24", True)
        self.assertIn("zaloguj konto:", str(ctx.exception))
        self.assertFalse(account.is_enabled("anthropic-company"))

        # extra_usage.is_enabled == True refused.
        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=True)):
            with self.assertRaises(ValueError):
                account.set_enabled("anthropic-company", True)
        self.assertFalse(account.is_enabled("anthropic-company"))

        # extra_usage.is_enabled == None (uncertain) refused.
        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=None)):
            with self.assertRaises(ValueError):
                account.set_enabled("anthropic-company", True)
        self.assertFalse(account.is_enabled("anthropic-company"))

        # spend_enabled == True refused.
        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=False, spend_enabled=True)):
            with self.assertRaises(ValueError):
                account.set_enabled("anthropic-company", True)
        self.assertFalse(account.is_enabled("anthropic-company"))

    def test_atomic_override_preserves_other_accounts_and_confirmations(self):
        account.confirm_no_balance("go", confirmed=True, note="verified in console")
        self.assertTrue(account.is_confirmed("go", "use_balance_confirmed_off"))
        # Verify flat JSON schema and accounts.json.lock per contract-amendments-1 #1 & #6.
        self.assertTrue((self.root / "accounts.json.lock").exists())
        raw = json.loads((self.root / "accounts.json").read_text())
        self.assertIn("go", raw)
        self.assertIsInstance(raw["go"]["use_balance_confirmed_off"], str)

        account.set_enabled("go", False)
        self.assertFalse(account.is_enabled("go"))
        self.assertTrue(account.is_confirmed("go", "use_balance_confirmed_off"))

        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=False)):
            account.set_enabled("stage24", True)
        # Go remains disabled and confirmed.
        self.assertFalse(account.is_enabled("go"))
        self.assertTrue(account.is_confirmed("go", "use_balance_confirmed_off"))
        self.assertTrue(account.is_enabled("anthropic-company"))

        account.confirm_no_balance("go", confirmed=False)
        self.assertFalse(account.is_confirmed("go", "use_balance_confirmed_off"))

        with self.assertRaises(ValueError):
            account.confirm("codex-plus", "use_balance_confirmed_off", True)

    def test_account_cli(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli.main(["account", "anthropic-company", "status", "--json"])
        self.assertEqual(rc, 0)
        info = json.loads(buf.getvalue())
        self.assertEqual(info["account"], "anthropic-company")
        self.assertFalse(info["enabled"])

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli.main(["account", "go", "off"])
        self.assertEqual(rc, 0)
        self.assertFalse(account.is_enabled("go"))

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli.main(["account", "go", "confirm-no-balance", "--note", "checked"])
        self.assertEqual(rc, 0)
        self.assertTrue(account.is_confirmed("go", "use_balance_confirmed_off"))
        raw = json.loads((self.root / "accounts.json").read_text())
        self.assertIn("use_balance_confirmed_off", raw["go"])
