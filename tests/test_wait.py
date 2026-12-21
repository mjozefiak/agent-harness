from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ah import state, wait
from support import HcTest
from test_done import attempt


class WaitTests(HcTest):
    def test_any_returns_all_rows_including_other_workers(self):
        first = attempt(self.root, terminal="t12")
        run_id = state.find_attempt(first)["run_id"]
        second = attempt(self.root, run_id=run_id, terminal="t13")
        state.mark_status(first, "reported")
        self.hc.add("t12", attempt=first, status="done")
        self.hc.add("t13", attempt=second, status="working")
        result = wait.wait(run_id, "any", 0)
        self.assertEqual([(r["status"], r["hc_status"]) for r in result],
                         [("reported", "done"), ("launched", "working")])

    def test_blocked_is_seen_through_hc_get_and_returns_at_once_with_the_screen(self):
        # `hc ls` shows no labels and a flat status; only `hc get` has the label and the
        # structured status. The recorded address is where we look.
        one = attempt(self.root, terminal="t12")
        two = attempt(self.root, terminal="t13")
        self.hc.add("t12", attempt=one, status="working")
        self.hc.add("t13", attempt=two, status="blocked", screen="\n".join(map(str, range(25))))
        rows = wait.wait([one, f"ah.attempt={two}"], "all", 0)
        self.assertEqual([r["hc_status"] for r in rows], ["working", "blocked"])
        self.assertEqual(rows[1]["screen"].splitlines(), list(map(str, range(5, 25))))
        self.assertEqual(self.hc.called("read"), [["read", "--lines", "20", "t13"]])

    def test_a_terminal_that_died_without_a_report_ends_the_wait(self):
        identifier = attempt(self.root, terminal="t12")
        self.hc.add("t12", attempt=identifier, state="finished", status=None)
        row, = wait.wait(identifier, "all", 0)
        self.assertEqual((row["status"], row["hc_status"]), ("launched", "finished"))

    def test_an_address_owned_by_someone_else_is_not_ours(self):
        identifier = attempt(self.root, terminal="t12")
        self.hc.add("t12", attempt="someone-else", status="blocked")
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)

    def test_intent_is_reconciled_from_the_label_without_a_recorded_address(self):
        identifier = attempt(self.root, launched=False)
        self.hc.add("t73", attempt=identifier, status="working")
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)
        row = state.find_attempt(identifier)
        self.assertEqual((row["status"], row["terminal"]), ("launched", "t73"))
        self.assertEqual(self.hc.called("ls")[-1][-2:], ["--label", f"ah.attempt={identifier}"])

    def test_a_wait_wakes_on_a_report_written_between_checkpoints(self):
        identifier = attempt(self.root, terminal="t12")
        self.hc.add("t12", attempt=identifier, status="working")
        wakes = []

        def wake(self, seconds):
            wakes.append(seconds)
            state.mark_status(identifier, "reported")
            return True

        with patch.object(wait._Events, "wake", wake):
            row, = wait.wait(identifier, "all", 5)
        self.assertEqual(len(wakes), 1)
        self.assertEqual(row["status"], "reported")

    def test_hung_hc_reads_share_one_deadline(self):
        ids = [attempt(self.root, terminal=f"t{i}") for i in range(3)]
        clock = [10.0]

        def hung(*args, timeout):
            clock[0] += timeout
            raise wait.HcError("timeout")

        with patch.object(wait.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(wait, "hc_json", side_effect=hung) as get:
            with self.assertRaises(TimeoutError):
                wait.wait(ids, "all", 1)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(clock[0], 11.0)

    def test_timeout_unknown_and_absence_is_not_completion(self):
        identifier = attempt(self.root)
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)
        for target in ("r_missing", ["worker"], []):
            with self.assertRaises(ValueError):
                wait.wait(target, "any", 0)

    def test_durable_report_is_available_when_hc_is_down(self):
        identifier = attempt(self.root)
        state.mark_status(identifier, "reported")
        self.hc.set(down=True)
        row, = wait.wait(identifier, "all", 0)
        self.assertEqual(row["status"], "reported")
        self.assertIsNone(row["hc_status"])

    def test_hc_restart_during_the_wait_is_ridden_out_until_the_timeout(self):
        identifier = attempt(self.root, terminal="t12")
        self.hc.set(down=True)
        started = datetime.now(timezone.utc)
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 1.2)
        self.assertGreaterEqual((datetime.now(timezone.utc) - started).total_seconds(), 1.0)
        # ...and it is picked up again once hc is back and the agent reported.
        self.hc.set(down=False)
        state.mark_status(identifier, "reported")
        self.assertEqual(wait.wait(identifier, "all", 1)[0]["status"], "reported")

    def test_streams_are_per_attempt_label_and_dropped_streams_are_reopened(self):
        identifiers = [attempt(self.root, terminal=f"t{i}") for i in (21, 22)]
        events = wait._Events(identifiers)
        try:
            events._open()
            self.assertEqual(sorted(events.processes), sorted(identifiers))
            for process in events.processes.values():
                self.assertIn("--label", process.args)
                self.assertTrue(any(a.startswith("ah.attempt=") for a in process.args))
            victim = identifiers[0]
            events.processes[victim].kill()
            events.processes[victim].wait()
            self.assertFalse(events.wake(0.5))  # the dead stream is noticed and dropped
            self.assertNotIn(victim, events.processes)
            events.retry_at = 0
            events.wake(0.05)
            self.assertIn(victim, events.processes)  # and reopened later
        finally:
            events.close()

    def test_only_initial_gemini_auth_block_is_deferred(self):
        identifier = attempt(self.root, client="agy", terminal="t12")
        self.hc.add("t12", attempt=identifier, status="blocked", kind="auth", screen="login required")
        with self.assertRaises(TimeoutError):
            wait.wait(identifier, "all", 0)
        self.assertEqual(self.hc.called("read"), [])
        with state.transaction() as db:
            launched = (datetime.now(timezone.utc) - timedelta(seconds=16)).isoformat()
            db.execute("UPDATE attempts SET t_launch=? WHERE attempt_id=?", (launched, identifier))
        observed, = wait.wait(identifier, "all", 0)
        self.assertEqual(observed["screen"], "login required")
