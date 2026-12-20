from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ah import state, wait
from support import IsolatedTest
from test_done import attempt


def terminal(identifier, address="t12", status="working"):
    return {"address": address, "state": "live", "labels": {"ah.attempt": identifier},
            "status": {"state": status}}


class WaitTests(IsolatedTest):
    @patch("ah.wait.terminals")
    def test_any_returns_all_rows_including_other_workers(self, inventory):
        first = attempt(self.root)
        run_id = state.find_attempt(first)["run_id"]
        second = attempt(self.root, run_id=run_id)
        state.mark_status(first, "reported")
        inventory.return_value = [terminal(first, status="done"), terminal(second, "t13")]
        result = wait.wait(run_id, "any", 0)
        self.assertEqual([(r["status"], r["hc_status"]) for r in result],
                         [("reported", "done"), ("launched", "working")])

    @patch("ah.wait.hc", return_value="\n".join(str(i) for i in range(25)))
    @patch("ah.wait.terminals")
    def test_blocker_returns_at_once_with_screen_even_in_all_mode(self, inventory, hc):
        one = attempt(self.root)
        two = attempt(self.root)
        inventory.return_value = [terminal(one), terminal(two, "t13", "blocked")]
        rows = wait.wait([one, f"ah.attempt={two}"], "all", 0)
        hc.assert_called_once_with("read", "--lines", "20", "t13", timeout=3)
        self.assertEqual(rows[1]["screen"].splitlines(), list(map(str, range(5, 25))))

    @patch("ah.wait.terminals")
    def test_reconcile_labeled_terminal_from_previous_parent_and_wait_event(self, inventory):
        identifier = attempt(self.root, launched=False)
        inventory.return_value = [terminal(identifier, "t73")]
        wakes = []

        @contextmanager
        def events(ids):
            self.assertEqual(ids, [identifier])
            def wake(seconds):
                wakes.append(seconds)
                self.assertEqual(state.find_attempt(identifier)["terminal"], "t73")
                state.mark_status(identifier, "reported")

            yield wake

        with patch("ah.wait._events", events):
            row, = wait.wait(identifier, "all", 1)
        self.assertEqual(len(wakes), 1)
        self.assertEqual((row["terminal"], row["status"]), ("t73", "reported"))

    @patch("ah.wait.terminals", return_value=[])
    def test_timeout_unknown_and_absence_is_not_completion(self, _):
        identifier = attempt(self.root)
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)
        for target in ("r_missing", ["worker"], []):
            with self.assertRaises(ValueError):
                wait.wait(target, "any", 0)

    @patch("ah.wait.terminals", side_effect=wait.HcError("session unavailable"))
    def test_durable_report_is_available_when_hc_is_down(self, _):
        identifier = attempt(self.root)
        state.mark_status(identifier, "reported")
        row, = wait.wait(identifier, "all", 0)
        self.assertEqual(row["status"], "reported")
        self.assertIsNone(row["hc_status"])

    @patch("ah.wait.hc", return_value="login required")
    @patch("ah.wait.terminals")
    def test_only_initial_gemini_auth_block_is_deferred(self, inventory, hc):
        identifier = attempt(self.root, client="agy")
        row = terminal(identifier, status="blocked")
        row["status"]["kind"] = "auth"
        inventory.return_value = [row]
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)
        hc.assert_not_called()
        with state.transaction() as db:
            launched = (datetime.now(timezone.utc) - timedelta(seconds=16)).isoformat()
            db.execute("UPDATE attempts SET t_launch=? WHERE attempt_id=?", (launched, identifier))
        observed, = wait.wait(identifier, "all", 0)
        self.assertEqual(observed["screen"], "login required")
