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

    @patch("ah.notify.subprocess.run", side_effect=subprocess.TimeoutExpired("desktop", 10))
    def test_uncertain_delivery_stops_after_the_try_limit(self, desktop):
        self.assertFalse(notify.send("QA", "Review needed", "qa-1", True))
        for _ in range(notify.MAX_TRIES + 1):
            with state.transaction() as db:
                db.execute("UPDATE notifications SET key='desktop:attempted:2020-01-01'")
            self.assertEqual(notify.retry(), 0)
        self.assertEqual(desktop.call_count, notify.MAX_TRIES)
        self.assertEqual(notify.undelivered(), [])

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


class DigestAndRetryTests(IsolatedTest):
    def queue(self, count=1, parent="t7"):
        for i in range(count):
            with state.transaction() as db:
                db.execute("INSERT INTO notifications (key, kind, body, created, dedupe_key) VALUES (?,?,?,?,?)",
                           (f"parent:{parent}", "report", f"DONE {i}", state.now(), f"d{i}"))

    @patch("ah.notify._desktop", return_value=True)
    def test_digest_is_read_without_acknowledging_until_asked(self, _):
        self.assertFalse(notify.send("Info", "Work completed", "note", False))
        first = notify.pending()
        self.assertEqual([row["body"] for row in first], ["Work completed"])
        self.assertEqual(notify.pending(), first)  # reading is not acknowledging
        notify.acknowledge([row["dedupe_key"] for row in first])
        self.assertEqual(notify.pending(), [])

    def test_ack_flag_acknowledges_only_what_was_printed(self):
        import contextlib
        import io
        from ah import cli
        with patch("ah.notify._desktop", return_value=True):
            notify.send("Info", "one", "n1", False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["notify", "digest", "--ack"]), 0)
        self.assertIn("one", out.getvalue())
        with patch("ah.notify._desktop", return_value=True):
            notify.send("Info", "two", "n2", False)
        self.assertEqual([row["body"] for row in notify.pending()], ["two"])

    @patch("ah.notify.hc_json", side_effect=notify.HcError("down"))
    def test_retry_gives_up_after_the_try_limit(self, send):
        self.queue()
        for _ in range(notify.MAX_TRIES + 3):
            notify.retry()
        self.assertEqual(send.call_count, notify.MAX_TRIES)
        self.assertEqual(notify.undelivered(), [])
        report = notify.retry_report()
        self.assertEqual(report["abandoned_total"], 1)

    @patch("ah.notify.hc_json", side_effect=notify.NotFound("gone"))
    def test_a_parent_address_that_no_longer_exists_is_abandoned_at_once(self, send):
        self.queue(2)
        self.assertEqual(notify.retry(), 0)
        self.assertEqual(send.call_count, 2)  # each is tried once, then given up on, never retried
        self.assertEqual(notify.retry(), 0)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(notify.undelivered(), [])
