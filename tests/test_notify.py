import subprocess
from unittest.mock import patch

from ah import notify, state
from support import IsolatedTest


class NotifyTests(IsolatedTest):
    @patch("ah.notify._desktop", return_value=True)
    def test_policy_cap_dedupe_and_digest(self, desktop):
        (self.root / "ah-local.toml").write_text("[policy]\nnotify_blocking_per_day=1\n")
        self.assertTrue(notify.send("QA", "Review needed", "qa-1", True))
        self.assertFalse(notify.send("QA", "Duplicate", "qa-1", True))
        self.assertFalse(notify.send("QA", "Second blocker", "qa-2", True))
        self.assertFalse(notify.send("Info", "Work completed", "note", False))
        self.assertEqual([row["body"] for row in notify.pending()], ["Second blocker", "Work completed"])
        self.assertEqual(notify.retry(), 0)
        desktop.assert_called_once_with("QA", "Review needed")

    @patch("ah.notify._desktop", side_effect=[False, True])
    def test_transport_failure_can_be_retried(self, desktop):
        self.assertFalse(notify.send("QA", "Review needed", "qa-1", True))
        self.assertEqual(notify.retry(), 1)
        self.assertEqual(notify.pending(), [])
        self.assertEqual(desktop.call_count, 2)

    @patch("ah.notify._desktop", side_effect=[None, True])
    def test_uncertain_delivery_retries_only_after_daily_window(self, desktop):
        self.assertFalse(notify.send("QA", "Review needed", "qa-1", True))
        self.assertEqual(notify.retry(), 0)
        with state.transaction() as db:
            db.execute("UPDATE notifications SET key='desktop:attempted:2020-01-01'")
        self.assertEqual(notify.retry(), 1)
        self.assertEqual(desktop.call_count, 2)

    @patch("ah.notify.shutil.which", return_value=None)
    @patch("ah.notify.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
    def test_applescript_fallback_quotes_strings(self, run, _):
        self.assertTrue(notify.send('QA "A"', 'a\\b\n"c"', "qa", True))
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["osascript", "-e"])
        self.assertEqual(command[2], 'display notification "a\\\\b \\"c\\"" with title "⏸ QA \\"A\\""')
