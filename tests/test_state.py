import sqlite3
from contextlib import closing

from ah import paths, state
from ah.state import Reservation
from support import IsolatedTest


def intent(**overrides):
    args = dict(task_id="T1", repo="app", name="work", role="fix", profile="worker-app",
                provider="go", account="go", client="claude-go", model="glm-5.3", cwd="/tmp")
    return state.record_intent(**{**args, **overrides})


def compete(barrier, i):
    barrier.wait()
    try:
        intent(name=str(i), reservation=[Reservation("5h", 1, 10), Reservation("month", 3, 5)])
    except state.CapacityError:
        pass


class StateTests(IsolatedTest):
    def test_migration(self):
        state.init()
        attempt = intent()
        state.init()
        self.assertEqual(state.active_attempts()[0]["attempt_id"], attempt)
        with state.transaction() as con:
            self.assertTrue(con.in_transaction)
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertGreater(con.execute("PRAGMA busy_timeout").fetchone()[0], 0)
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 1)
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"runs", "attempts", "reservations", "decisions", "worktrees",
                             "notifications"} <= tables)
        with closing(sqlite3.connect(paths.database())) as con, con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("PRAGMA user_version = 999")
        with self.assertRaisesRegex(state.StateError, "999"):
            state.init()

    def test_flow_and_meters(self):
        before = {"5h": {"used_percent": 20}}
        aid = intent(meter_before=before, reservation=[Reservation("5h", 5, 5)])
        row = state.find_attempt(aid)
        self.assertEqual(row["status"], "intent")
        self.assertEqual(row["meter_before"], before)
        self.assertEqual(len(state.active_reservations("go", "go")), 1)
        with self.assertRaises(state.StateError):
            state.mark_status(aid, "launched")
        state.mark_launched(aid, "t1")
        state.mark_launched(aid, "t1")
        launched = state.find_attempt("work")
        self.assertEqual(launched["status"], "launched")
        self.assertTrue(launched["t_launch"])
        self.assertEqual(launched["terminal"], "t1")
        state.mark_status(aid, "running")
        state.mark_status(aid, "reported", meter_after={"5h": 24}, report_path="file")
        self.assertFalse(state.active_reservations("go", "go"))
        ended = state.active_attempts()[0]["t_end"]
        self.assertTrue(ended)
        state.mark_status(aid, "accepted", outcome="accepted", review_rounds=2)
        self.assertFalse(state.active_attempts())
        final = state.find_attempt(aid)
        self.assertEqual(final["meter_after"], {"5h": 24})
        self.assertEqual(final["review_rounds"], 2)
        self.assertEqual(final["t_end"], ended)
        with self.assertRaises(state.StateError):
            state.mark_status(aid, "rejected")

    def test_name_reuse_and_run(self):
        run = state.create_run("T1", "app")
        first = intent(run_id=run)
        second = intent(run_id=run)
        self.assertNotEqual(first, second)
        self.assertEqual(state.find_attempt("work")["attempt_id"], second)
        self.assertEqual(len(state.attempts(run_id=run)), 2)
        self.assertIsNone(state.find_attempt("missing"))
        with self.assertRaises(state.StateError):
            intent(run_id=run, task_id="other")

    def test_single_reservation(self):
        a, b = intent(), intent()
        request = Reservation("5h", 5, 5)
        state.reserve(a, request)
        with self.assertRaises(state.CapacityError):
            state.reserve(b, request)
        self.assertEqual(state.release(a), 1)
        self.assertEqual(state.release(a), 0)
        state.reserve(b, request)
        state.mark_status(b, "failed")
        self.assertFalse(state.active_reservations("go", "go"))
        with self.assertRaises(state.StateError):
            state.reserve(b, request)

    def test_fractional_points(self):
        for points in (0.1, 0.2):
            intent(reservation=[Reservation("week", points, 0.3)])
        with self.assertRaises(state.CapacityError):
            intent(reservation=[Reservation("week", 0.0001, 0.3)])

    def test_invalid_quota_rolls_back(self):
        for points in (-1, 0, float("nan"), float("inf"), True):
            with self.assertRaises(state.StateError):
                intent(reservation=[Reservation("5h", points, 20)])
        self.assertFalse(state.attempts())

    def test_competing_processes_atomic_across_windows(self):
        self.race(compete)
        self.assertEqual(len(state.attempts()), 1)
        with state.transaction() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
        held = state.active_reservations("go", "go")
        self.assertEqual(sorted((r["window"], r["points"]) for r in held), [("5h", 1), ("month", 3)])
