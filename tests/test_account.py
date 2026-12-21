import io
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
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
        st = account.status("stage24", guard=False)
        self.assertEqual(st["source"], "legacy_marker")
        self.assertEqual(st["legacy_markers"], ["DISABLE-anthropic-company.off-2026-12-09"])
        self.assertTrue(marker.exists())

        # Enabling via live verified set_enabled overrides into accounts.json without removing marker.
        with patch.object(meters, "read_meter", return_value=_ok_anthropic_meter(extra_enabled=False)):
            account.set_enabled("stage24", True)
        self.assertTrue(account.is_enabled("anthropic-company"))
        self.assertTrue(marker.exists())
        self.assertEqual(account.status("stage24", guard=False)["source"], "accounts.json")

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

    @patch("ah.meters.read_meter", return_value=_ok_anthropic_meter())
    def test_account_cli(self, _meter):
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


class MarkersConfirmationsAndIdentityTests(IsolatedTest):
    def test_disable_marker_of_one_account_never_disables_another_with_the_same_prefix(self):
        (self.root / "DISABLE-google-ai-pro").write_text("")
        self.assertTrue(account.is_enabled("go"))  # `go` is a prefix of `google-ai-pro`
        self.assertFalse(account.is_enabled("google-ai-pro"))
        (self.root / "DISABLE-go-experiment").write_text("")
        self.assertTrue(account.is_enabled("go"))
        (self.root / "DISABLE-go.off-2026-12-09").write_text("")
        self.assertFalse(account.is_enabled("go"))
        self.assertEqual(account.status("go", guard=False)["legacy_markers"], ["DISABLE-go.off-2026-12-09"])

    def test_a_confirmation_is_valid_for_30_days_and_then_expires(self):
        account.confirm("go", "use-balance-off", True)
        self.assertTrue(account.is_confirmed("go", "use-balance-off"))
        entry = account.confirmations("go")["use_balance_confirmed_off"]
        self.assertTrue(entry["valid"])
        old = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.root / "accounts.json").write_text(json.dumps({"go": {"use_balance_confirmed_off": old}}))
        self.assertFalse(account.is_confirmed("go", "use-balance-off"))
        self.assertFalse(account.confirmations("go")["use_balance_confirmed_off"]["valid"])
        recent = (datetime.now(timezone.utc) - timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.root / "accounts.json").write_text(json.dumps({"go": {"use_balance_confirmed_off": recent}}))
        self.assertTrue(account.is_confirmed("go", "use-balance-off"))
        future = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (self.root / "accounts.json").write_text(json.dumps({"go": {"use_balance_confirmed_off": future}}))
        self.assertFalse(account.is_confirmed("go", "use-balance-off"))  # a confirmation from the future is forged

    def test_status_says_whether_the_guard_lets_a_start_through_and_why(self):
        meter = Meter({"month": Window(20, "2026-12-26T05:00:00Z")}, "go_usage",
                      "2026-12-20T20:00:00Z", True, None)
        self.enterContext(patch("ah.usage.read_account", return_value=meter))
        status = account.status("go")
        self.assertFalse(status["would_start"])
        self.assertFalse(status["guard_allows"])
        self.assertIn("not confirmed", status["guard_reason"])
        account.confirm("go", "use-balance-off", True)
        status = account.status("go")
        self.assertTrue(status["would_start"], status["guard_reason"])
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(cli.main(["account", "go", "status"]), 0)
        self.assertIn("guard", out.getvalue().lower())

    def test_a_corrupt_accounts_file_is_an_error_message_not_a_stack_trace(self):
        (self.root / "accounts.json").write_text("{not json")
        err = io.StringIO()
        with patch("sys.stderr", err):
            rc = cli.main(["account", "go", "status"])
        self.assertEqual(rc, 1)
        self.assertIn("accounts.json is unreadable", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        from ah import budget
        with self.assertRaisesRegex(ValueError, "accounts.json is unreadable"):
            budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1})

    def test_identity_ignores_environment_other_providers_and_inactive_keys(self):
        self.enterContext(patch.dict(os.environ, AH_OPENCODE_DATA_DIR=str(self.root), OPENCODE_API_KEY="sample"))
        self.enterContext(patch("ah.meters.common.read_keychain", return_value="sample"))
        self.assertEqual(account.opencode_go_identity(), "unknown")
        api = json.dumps({"type": "api", "key": "sample"})
        with closing(sqlite3.connect(self.root / "opencode.db", isolation_level=None)) as db:
            db.execute("CREATE TABLE credential(integration_id, active, value)")
            db.executemany("INSERT INTO credential VALUES (?,?,?)", [
                ("other", 1, api), ("opencode-go", 0, api)])
            self.assertEqual(account.opencode_go_identity(), "unknown")
            db.execute("UPDATE credential SET active=1")
            self.assertEqual(account.opencode_go_identity(), "same")
            db.execute("INSERT INTO credential VALUES ('opencode-go',1,?)",
                       (json.dumps({"type": "api", "key": "conflict"}),))
            self.assertEqual(account.opencode_go_identity(), "unknown")
        (self.root / "auth.json").write_text(json.dumps({"opencode-go": {"type": "oauth", "key": "sample"}}))
        (self.root / "opencode.db").unlink()
        self.assertEqual(account.opencode_go_identity(), "unknown")

    def test_opencode_identity_is_compared_in_memory_and_only_a_verdict_is_printed(self):
        data = self.root / "opencode-data"
        data.mkdir()
        secret = "sk-test-identity-0123456789"
        (data / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": secret}}))
        out = io.StringIO()
        with patch.dict(os.environ, AH_OPENCODE_DATA_DIR=str(data)), \
                patch("ah.meters.common.read_keychain", return_value=secret):
            self.assertEqual(account.opencode_go_identity(), "same")
            with patch("sys.stdout", out):
                self.assertEqual(cli.main(["account", "go", "identity"]), 0)
        with patch.dict(os.environ, AH_OPENCODE_DATA_DIR=str(data)), \
                patch("ah.meters.common.read_keychain", return_value="a-different-key"):
            self.assertEqual(account.opencode_go_identity(), "different")
        self.assertEqual(out.getvalue().strip(), "same")
        self.assertNotIn(secret, out.getvalue())
        empty = self.root / "empty-data"
        empty.mkdir()
        with patch.dict(os.environ, AH_OPENCODE_DATA_DIR=str(empty)), \
                patch("ah.meters.common.read_keychain", return_value=secret):
            self.assertEqual(account.opencode_go_identity(), "unknown")
