import os
import sqlite3
from contextlib import closing

from ah import paths, state
from ah.state import Reservation
from tests.support import IsolatedTest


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


def compete_for_name(barrier, i):
    barrier.wait()
    try:
        intent(task_id=str(i))
    except state.StateError:
        pass


class StateTests(IsolatedTest):
    def test_private_database(self):
        previous = os.umask(0)
        try:
            state.init()
        finally:
            os.umask(previous)
        self.assertEqual(paths.database().stat().st_mode & 0o777, 0o600)

    def test_migration(self):
        state.init()
        attempt = intent()
        state.init()
        self.assertEqual(state.active_attempts()[0]["attempt_id"], attempt)
        with state.transaction() as con:
            self.assertTrue(con.in_transaction)
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertGreater(con.execute("PRAGMA busy_timeout").fetchone()[0], 0)
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], len(state._MIGRATIONS))
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"runs", "attempts", "reservations", "decisions", "worktrees",
                             "notifications", "pace_snapshots"} <= tables)
        with closing(sqlite3.connect(paths.database())) as con, con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("PRAGMA user_version = 999")
        with self.assertRaisesRegex(state.StateError, "999"):
            state.init()

    def test_a_v2_database_gets_pace_snapshots_and_notification_tries(self):
        with closing(sqlite3.connect(paths.database())) as con, con:
            for migration in state._MIGRATIONS[:2]:
                for statement in migration:
                    con.execute(statement)
            con.execute("PRAGMA user_version = 2")
        state.init()
        with state.transaction() as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], len(state._MIGRATIONS))
            columns = {r[1] for r in con.execute("PRAGMA table_info(notifications)")}
            self.assertTrue({"tries", "abandoned"} <= columns)
        state.day_start_snapshot("go", "month", "2026-12-20", 12.0, "2027-01-01T00:00:00Z")
        self.assertEqual(state.day_start_snapshot("go", "month", "2026-12-20", 30.0, "2027-01-01T00:00:00Z"),
                         (12.0, 0.0))

    def test_a_v3_database_discards_todays_snapshot_and_rebuilds_it_from_a_fresh_reading(self):
        with closing(sqlite3.connect(paths.database())) as con, con:
            for migration in state._MIGRATIONS[:3]:
                for statement in migration:
                    con.execute(statement)
            con.execute("""INSERT INTO pace_snapshots VALUES ('codex-plus', 'week', '2026-12-20', 55.0,
                           '2026-12-26T00:00:00Z', '2026-12-20T07:00:00Z')""")
            con.execute("PRAGMA user_version = 3")
        state.init()
        # 55 was a raw 40 plus a margin of 15 that nobody recorded: it is not a baseline any more.
        # The first fresh reading becomes one, with the margin kept apart from the raw value.
        args = ("codex-plus", "week", "2026-12-20")
        self.assertEqual(state.day_start_snapshot(*args, 54.0, "2026-12-26T00:00:00Z", 15.0), (54.0, 15.0))
        self.assertEqual(state.day_start_snapshot(*args, 60.0, "2026-12-26T00:00:00Z", 0.0), (54.0, 15.0))

    def test_the_snapshot_keeps_the_raw_reading_and_margin_apart(self):
        args = ("codex-plus", "week", "2026-12-20")
        self.assertEqual(state.day_start_snapshot(*args, 40.0, "2026-12-26T00:00:00Z", 15.0), (40.0, 15.0))
        # A fresh reading above the raw baseline, margin gone: the baseline stays.
        self.assertEqual(state.day_start_snapshot(*args, 54.0, "2026-12-26T00:00:00Z", 0.0), (40.0, 15.0))
        # A lower raw reading is a real reset and starts over.
        self.assertEqual(state.day_start_snapshot(*args, 3.0, "2026-12-26T00:00:00Z", 0.0), (3.0, 0.0))

    def test_intent_can_be_reported_by_the_agent_itself(self):
        attempt = intent()
        state.mark_status(attempt, "reported")
        self.assertEqual(state.find_attempt(attempt)["status"], "reported")

    def test_recreate_worktree_after_v1_migration(self):
        insert = "INSERT INTO worktrees VALUES ('/tmp/w', 'app', ?, 'r', ?, NULL)"
        with closing(sqlite3.connect(paths.database())) as con, con:
            for statement in state._MIGRATIONS[0]:
                con.execute(statement)
            con.execute("PRAGMA user_version = 1")
            con.execute("INSERT INTO runs VALUES ('r', 'T1', 'app', '', ?, 'active')", (state.now(),))
            con.execute(insert, ("first", state.now()))
        with state.transaction() as con:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute(insert, ("duplicate", state.now()))
            con.execute("UPDATE worktrees SET removed=?", (state.now(),))
            con.execute(insert, ("second", state.now()))
            rows = con.execute("SELECT branch, removed IS NULL FROM worktrees ORDER BY branch")
            self.assertEqual(list(map(tuple, rows)), [("first", 0), ("second", 1)])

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

    def test_repeated_status_updates_only_supplied_metadata(self):
        aid = intent()
        state.mark_launched(aid, "t1")
        state.mark_status(aid, "reported", report_path="/tmp/report")
        end = state.find_attempt(aid)["t_end"]
        state.mark_status(aid, "reported", meter_after={"week": 1}, review_rounds=2)
        state.mark_status(aid, "reported", outcome="blocked")
        row = state.find_attempt(aid)
        self.assertEqual((row["report_path"], row["t_end"]), ("/tmp/report", end))
        self.assertEqual((row["meter_after"], row["review_rounds"], row["outcome"]),
                         ({"week": 1}, 2, "blocked"))
        state.mark_status(aid, "failed")
        state.mark_status(aid, "failed", review_rounds=3)
        self.assertEqual(state.find_attempt(aid)["review_rounds"], 3)

    def test_concurrent_name(self):
        self.race(compete_for_name)
        self.assertEqual(len(state.active_attempts()), 1)
        with state.transaction() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM runs").fetchone()[0], 1)

    def test_name_reuse_and_run(self):
        run = state.create_run("T1", "app")
        first = intent(run_id=run)
        with self.assertRaises(state.StateError):
            intent(task_id="other")
        state.mark_launched(first, "t1")
        state.mark_status(first, "reported")
        with self.assertRaises(state.StateError):
            intent(run_id=run)
        state.mark_status(first, "accepted")
        second = intent(run_id=run)
        self.assertNotEqual(first, second)
        self.assertEqual(state.find_attempt("work")["attempt_id"], second)
        self.assertEqual(len(state.attempts(run_id=run)), 2)
        self.assertIsNone(state.find_attempt("missing"))
        with self.assertRaises(state.StateError):
            intent(run_id=run, task_id="other", name="other")

    def test_active_name_beats_newer_historical_failure(self):
        first = intent()
        newer = intent(name="other")
        state.mark_status(newer, "failed")
        with state.transaction() as con:
            con.execute("UPDATE attempts SET name='work' WHERE attempt_id=?", (newer,))
        self.assertEqual(state.find_attempt("work")["attempt_id"], first)
        self.assertEqual(state.find_attempt(newer)["status"], "failed")
        state.mark_status(first, "abandoned")
        self.assertEqual(state.find_attempt("work")["attempt_id"], newer)

    def test_single_reservation(self):
        a, b = intent(), intent(name="other")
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
            intent(name=str(points), reservation=[Reservation("week", points, 0.3)])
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
