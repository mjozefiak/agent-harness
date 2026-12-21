"""Amendments 2: daily pace allowance, stale Codex readings, release races and peak routes."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ah import account, budget, config, pace, state, usage
from ah.meters.common import Meter, Window, format_iso_us
from support import IsolatedTest
from test_budget import NOW, _meter

QA = ("anthropic-private", "claude-sonnet-5-5", "qa")


def week_meter(used, resets="2026-12-26T20:00:00Z", five_h=10.0, now=NOW):
    return _meter("anthropic_oauth", read_at=format_iso_us(now - timedelta(seconds=1)),
                  windows={"5h": Window(five_h, "2026-12-27T23:00:00Z"), "week": Window(used, resets)})


class DailyPaceTests(IsolatedTest):
    def check(self, meter, week_points, now=NOW, cfg=None, five_h=1.0):
        return budget.check(*QA, {"5h": five_h, "week": week_points}, now=now, meter=meter, cfg=cfg)

    def test_allowance_is_what_is_left_under_the_cap_per_day_with_a_burst(self):
        # 6 days left, 40% used at the start of the day: (85 - 40) / 6 = 7.5 points/day, x1.5 = 11.25.
        self.assertTrue(self.check(week_meter(40.0), 11.0).allowed)
        denied = self.check(week_meter(40.0), 12.0)
        self.assertFalse(denied.allowed)
        self.assertIn("daily pace", denied.reason)
        # Next local midnight in Warsaw (CET, +1) is 23:00Z.
        self.assertEqual(denied.resume_at, "2026-12-20T23:00:00Z")

    def test_snapshot_is_the_first_reading_of_the_local_day(self):
        self.assertTrue(self.check(week_meter(40.0), 1.0).allowed)  # records 40 for 2026-12-20
        # Later the same day usage is 48: 8 points are gone from today's allowance of 11.25.
        later = NOW + timedelta(hours=2)
        self.assertFalse(self.check(week_meter(48.0, now=later), 4.0, later).allowed)
        self.assertTrue(self.check(week_meter(48.0, now=later), 3.0, later).allowed)
        # The snapshot did not move.
        with state.transaction() as db:
            row = db.execute("SELECT used, day FROM pace_snapshots WHERE window='week'").fetchone()
        self.assertEqual((row["used"], row["day"]), (40.0, "2026-12-20"))

    def test_a_new_local_day_gets_a_new_allowance(self):
        self.check(week_meter(40.0), 1.0)
        # 00:30 Warsaw on the 21st is 23:30Z on the 20th: already a new day.
        midnight = datetime(2026, 12, 20, 23, 30, tzinfo=timezone.utc)
        # (85 - 48) / 5.85 days = 6.3 points/day, x1.5 = 9.5
        self.assertTrue(self.check(week_meter(48.0, now=midnight), 9.0, midnight).allowed)
        self.assertFalse(self.check(week_meter(48.0, now=midnight), 10.0, midnight).allowed)
        with state.transaction() as db:
            days = [r["day"] for r in db.execute("SELECT day FROM pace_snapshots ORDER BY day")]
        self.assertEqual(days, ["2026-12-20", "2026-12-21"])

    def test_the_cap_always_applies_and_five_hour_windows_are_not_paced(self):
        # 80% used with 2.5 days left: the cap (85) is the limit; allowance is large enough here.
        near = week_meter(80.0, "2026-12-23T08:00:00Z")
        self.assertFalse(self.check(near, 6.0).allowed)
        # A 5h jump is never a pace problem: only the cap counts.
        self.assertTrue(self.check(week_meter(10.0), 1.0, five_h=70.0).allowed)

    def test_pace_ends_in_the_last_relax_hours_before_reset(self):
        endgame = week_meter(60.0, "2026-12-21T04:00:00Z")  # 8 h to reset, 25 points of room
        self.assertTrue(self.check(endgame, 20.0).allowed)
        self.assertFalse(self.check(endgame, 26.0).allowed)  # but never above the cap

    def test_burst_and_relax_hours_are_policy(self):
        cfg = config.load()
        cfg["policy"]["pace_burst"] = 1.0
        self.assertFalse(self.check(week_meter(40.0), 8.0, cfg=cfg).allowed)  # 7.5 x 1.0
        self.assertTrue(self.check(week_meter(40.0), 7.0, cfg=cfg).allowed)
        cfg["policy"]["pace_relax_hours"] = 200  # more than the whole window: pace never applies
        self.assertTrue(self.check(week_meter(40.0), 40.0, cfg=cfg).allowed)

    def test_a_window_that_reset_starts_a_fresh_snapshot(self):
        self.check(week_meter(70.0), 1.0)
        reset = week_meter(2.0, "2027-01-02T20:00:00Z")
        self.assertTrue(self.check(reset, 1.0).allowed)
        with state.transaction() as db:
            self.assertEqual(db.execute("SELECT used FROM pace_snapshots WHERE window='week'").fetchone()[0], 2.0)

    def test_go_month_is_paced_too(self):
        account.confirm("go", "use-balance-off", True)
        month = _meter("go_usage", windows={"5h": Window(0.0, "2026-12-20T23:00:00Z"),
                                            "week": Window(10.0, "2026-12-26T20:00:00Z"),
                                            "month": Window(90.0, "2026-12-25T20:00:00Z")})
        # (98 - 90) / 5 days = 1.6, x1.5 = 2.4 points of month today.
        ok = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1, "week": 1, "month": 2.0},
                          now=NOW, meter=month)
        self.assertTrue(ok.allowed, ok.reason)
        bad = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1, "week": 1, "month": 2.5},
                           now=NOW, meter=month)
        self.assertFalse(bad.allowed)
        self.assertIn("go/month: daily pace", bad.reason)

    def test_two_prior_decisions_cannot_overbook_the_daily_allowance(self):
        first, second = [self.check(week_meter(40), 6) for _ in range(2)]
        args = dict(task_id="T", repo="lintel", role="qa", profile="qa", provider="anthropic",
                    account="anthropic-private", client="claude", model=QA[1], cwd="/tmp")
        state.record_intent(**args, name="first", reservation=first.reservation)
        with self.assertRaises(state.CapacityError):
            state.record_intent(**args, name="second", reservation=second.reservation)
        self.assertEqual(len(state.attempts()), 1)

    def test_reservations_count_against_the_days_allowance(self):
        meter = week_meter(40.0)
        first = self.check(meter, 6.0)
        state.record_intent(task_id="T", repo="lintel", name="held", role="qa", profile="qa",
                            provider="anthropic", account="anthropic-private", client="claude",
                            model="claude-sonnet-5-5", cwd="/tmp", reservation=first.reservation)
        self.assertFalse(self.check(meter, 6.0).allowed)  # 6 held + 6 > 11.25
        self.assertTrue(self.check(meter, 5.0).allowed)


class CodexStaleTests(IsolatedTest):
    def meter(self, five_h, week, *, read_at, five_reset, week_reset):
        return Meter(windows={"5h": Window(five_h, five_reset), "week": Window(week, week_reset)},
                     source="codex_rollout", read_at=read_at, ok=True, error=None,
                     meta={"has_credits": False, "unlimited": False, "balance": "0",
                           "rate_limit_reached_type": None})

    def check(self, meter):
        return budget.check("codex-plus", "gpt-6.2-sol", "worker-web", {"5h": 5.0, "week": 2.0},
                            now=NOW, meter=meter)

    def test_an_old_reading_is_not_refused_but_adjusted(self):
        # Read 2 days ago, no window reset since: week keeps its value plus 5 points per 24 h.
        old = self.meter(30.0, 40.0, read_at="2026-12-18T20:00:00Z",
                         five_reset="2026-12-21T01:00:00Z", week_reset="2026-12-24T00:00:00Z")
        decision = self.check(old)
        self.assertTrue(decision.allowed, decision.reason)
        before = decision.meter_before
        self.assertEqual(before["windows"]["5h"]["used_percent"], 30.0)
        self.assertEqual(before["windows"]["week"]["used_percent"], 50.0)
        self.assertEqual(before["meta"]["stale_reset"], [])

    def test_first_usage_and_first_check_take_the_same_snapshot_of_raw_reading_and_margin(self):
        sample = self.meter(20, 55, read_at="2026-12-17T20:00:00Z",
                            five_reset="2026-12-21T01:00:00Z", week_reset="2026-12-24T20:00:00Z")
        for usage_first in (True, False):
            if usage_first:
                pace.record_day_start({"codex-plus": sample}, config.load()["policy"], NOW)
            self.assertTrue(self.check(sample).allowed)
            with state.transaction() as db:
                row = db.execute("SELECT used, stale_margin FROM pace_snapshots WHERE window='week'").fetchone()
                self.assertEqual((row["used"], row["stale_margin"]), (55, 15))  # raw 55 + 3 days x 5
                db.execute("DELETE FROM pace_snapshots")

    def test_the_stale_margin_can_still_close_the_week(self):
        old = self.meter(30.0, 82.0, read_at="2026-12-18T20:00:00Z",
                         five_reset="2026-12-21T01:00:00Z", week_reset="2026-12-24T00:00:00Z")
        est = {"5h": 5.0, "week": 4.0}
        # 82 + 2 days x 5 margin = 92; 4 more points pass the 95 cap only if the margin is ignored.
        decision = budget.check("codex-plus", "gpt-6.2-sol", "worker-web", est, now=NOW, meter=old)
        self.assertFalse(decision.allowed)
        self.assertIn("codex-plus/week: projected 96.00%", decision.reason)
        fresh = self.meter(30.0, 82.0, read_at=format_iso_us(NOW - timedelta(seconds=1)),
                           five_reset="2026-12-21T01:00:00Z", week_reset="2026-12-24T00:00:00Z")
        self.assertTrue(budget.check("codex-plus", "gpt-6.2-sol", "worker-web", est, now=NOW, meter=fresh).allowed)

    def stale_then_fresh(self, week_after, est_week, hours_later=1):
        """A 72 h old rollout (week 40%, 6.5 days to reset) opens the day; agents then use points
        and a fresh rollout shows `week_after` for the same window."""
        reset = format_iso_us(NOW + timedelta(days=6.5))
        stale = self.meter(30.0, 40.0, read_at=format_iso_us(NOW - timedelta(hours=72)),
                           five_reset=format_iso_us(NOW + timedelta(hours=2)), week_reset=reset)
        first = budget.check("codex-plus", "gpt-6.2-sol", "worker-web", {"5h": 1.0, "week": 1.0}, now=NOW, meter=stale)
        self.assertTrue(first.allowed, first.reason)
        later = NOW + timedelta(hours=hours_later)
        fresh = self.meter(35.0, week_after, read_at=format_iso_us(later - timedelta(seconds=1)),
                           five_reset=format_iso_us(NOW + timedelta(hours=2)), week_reset=reset)
        return budget.check("codex-plus", "gpt-6.2-sol", "worker-web", {"5h": 1.0, "week": est_week},
                            now=later, meter=fresh)

    def test_a_fresh_rollout_after_a_stale_one_does_not_reset_the_days_spending(self):
        # Day limit: (95 - 40) / 6.5 days x 1.5 = 12.69 points. The first agent used 14 (40% -> 54%).
        # Dropping the 15-point margin must not look like a reset: 14 + 9 = 23 points today.
        decision = self.stale_then_fresh(54.0, 9.0)
        self.assertFalse(decision.allowed)
        self.assertIn("daily pace: 23.00 points today (since 40.0%", decision.reason)
        self.assertIn("allowance 8.5", decision.reason)
        with state.transaction() as db:
            row = db.execute("SELECT used, stale_margin FROM pace_snapshots WHERE window='week'").fetchone()
        self.assertEqual((row["used"], row["stale_margin"]), (40.0, 15.0))  # the baseline did not move

    def test_the_margin_narrows_the_cap_but_not_the_days_allowance(self):
        # Stale morning: raw 40%, effective 55%. 12 points fit the day (limit 12.69), as raw readings say.
        ok = self.stale_then_fresh(40.0, 12.0, hours_later=0)
        self.assertTrue(ok.allowed, ok.reason)
        self.assertEqual(ok.reservation[1].points, 12.0)
        self.assertLessEqual(ok.reservation[1].capacity, 95 - 40.0)

    def test_the_first_stale_reading_cannot_spend_more_than_the_days_limit(self):
        denied = self.stale_then_fresh(40.0, 13.0, hours_later=0)
        self.assertFalse(denied.allowed)
        self.assertIn("daily pace: 13.00 points today", denied.reason)
        self.assertIn("+15.0 stale margin, cap only", denied.reason)

    def test_a_reading_from_before_a_reset_is_refused_until_refreshed(self):
        old = self.meter(60.0, 90.0, read_at="2026-12-05T20:00:00Z",
                         five_reset="2026-12-06T01:00:00Z", week_reset="2026-12-12T00:00:00Z")
        decision = self.check(old)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.meter_before["meta"]["stale_reset"], ["5h", "week"])
        self.assertIn("predates the reset of window 5h, week", decision.reason)
        self.assertIn(budget.CODEX_REFRESH_COMMAND, decision.reason)
        self.assertIn("refresh", decision.reason)
        # Nothing is guessed: the reading is shown as sampled.
        self.assertEqual(decision.meter_before["windows"]["week"]["used_percent"], 90.0)

    def test_a_fresh_reading_gets_no_margin(self):
        fresh = self.meter(20.0, 40.0, read_at="2026-12-20T19:59:00Z",
                           five_reset="2026-12-21T00:00:00Z", week_reset="2026-12-24T00:00:00Z")
        decision = self.check(fresh)
        self.assertEqual(decision.meter_before["windows"]["week"]["used_percent"], 40.0 + 5 * (60 / 86400))

    def test_a_reading_must_postdate_the_last_release_when_no_window_reset(self):
        aid = state.record_intent(task_id="T", repo="lintel", name="cx", role="impl", profile="worker-web",
                                  provider="codex", account="codex-plus", client="codex",
                                  model="gpt-6.2-sol", cwd="/tmp",
                                  reservation=(state.Reservation("5h", 1.0, 50.0),))
        with state.transaction() as db:
            db.execute("UPDATE reservations SET released=? WHERE attempt_id=?", ("2026-12-20T19:40:00Z", aid))
        sample = self.meter(30.0, 30.0, read_at="2026-12-20T18:00:00Z",
                            five_reset="2026-12-21T00:00:00Z", week_reset="2026-12-24T00:00:00Z")
        self.assertIn("not newer", self.check(sample).reason)
        fresh = self.meter(31.0, 31.0, read_at="2026-12-20T19:45:00Z",
                           five_reset="2026-12-21T00:00:00Z", week_reset="2026-12-24T00:00:00Z")
        self.assertTrue(self.check(fresh).allowed)

    def test_rollout_must_postdate_release_even_after_the_retry_time(self):
        created, released = "2026-12-20T19:00:00Z", "2026-12-20T19:59:50Z"
        aid = state.record_intent(task_id="T", repo="lintel", name="cx", role="impl", profile="worker-web",
                                  provider="codex", account="codex-plus", client="codex",
                                  model="gpt-6.2-sol", cwd="/tmp",
                                  reservation=(state.Reservation("5h", 1.0, 50.0),))
        with state.transaction() as db:
            db.execute("UPDATE reservations SET created=?, released=? WHERE attempt_id=?",
                       (created, released, aid))
        sample = self.meter(20.0, 40.0, read_at="2026-12-20T18:00:00Z",
                            five_reset="2026-12-21T00:00:00Z", week_reset="2026-12-24T00:00:00Z")
        soon = self.check(sample)
        self.assertFalse(soon.allowed)
        self.assertEqual(soon.resume_at, "2026-12-20T20:01:50Z")
        for timestamp in ("2026-12-20T19:45:00Z", released):
            sample.read_at = timestamp
            self.assertFalse(self.check(sample).allowed)
        sample.read_at = created
        with state.transaction() as db:
            db.execute("UPDATE reservations SET released=? WHERE attempt_id=?", ("2026-12-20T19:30:00Z", aid))
        self.assertFalse(self.check(sample).allowed)
        sample.read_at = "2026-12-20T19:30:00.000001Z"
        self.assertTrue(self.check(sample).allowed)


def at(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class CodexResetRefusalTests(IsolatedTest):
    """PR #7 review: a reading from before a window reset is refused, never estimated."""
    EST = {"5h": 5.0, "week": 2.0}

    def meter(self, five_h, week, *, read_at, five_reset, week_reset):
        return Meter(windows={"5h": Window(five_h, five_reset), "week": Window(week, week_reset)},
                     source="codex_rollout", read_at=read_at, ok=True, error=None,
                     meta={"has_credits": False, "unlimited": False, "balance": "0",
                           "rate_limit_reached_type": None})

    def release(self, when, five_h, week, created):
        aid = state.record_intent(task_id="T", repo="lintel", name=f"cx{when}", role="impl", profile="worker-web",
                                  provider="codex", account="codex-plus", client="codex", model="gpt-6.2-sol",
                                  cwd="/tmp", reservation=(state.Reservation("5h", five_h, 100.0),
                                                           state.Reservation("week", week, 100.0)))
        with state.transaction() as db:
            db.execute("UPDATE reservations SET created=?, released=? WHERE attempt_id=?", (created, when, aid))

    def check(self, meter, now, est=None):
        return budget.check("codex-plus", "gpt-6.2-sol", "worker-web", est or self.EST, now=at(now), meter=meter)

    def snapshots(self):
        with state.transaction() as db:
            return [tuple(r) for r in db.execute(
                "SELECT window, used, resets_at FROM pace_snapshots ORDER BY window")]

    def assertRefreshRefusal(self, decision, windows):
        self.assertFalse(decision.allowed)
        self.assertIn(f"predates the reset of window {windows}", decision.reason)
        self.assertIn("refresh the counter", decision.reason)
        self.assertIn(budget.CODEX_REFRESH_COMMAND, decision.reason)
        self.assertIn("codex exec --skip-git-repo-check -s read-only -m gpt-6.2-sol", decision.reason)

    def test_a_work_released_in_the_new_five_hour_window_is_refused_after_each_reset(self):
        sample = self.meter(90.0, 80.0, read_at="2026-12-20T16:30:00Z",
                            five_reset="2026-12-20T17:00:00Z", week_reset="2026-12-20T18:00:00Z")
        self.release("2026-12-20T17:40:00Z", 10.0, 2.0, "2026-12-20T17:05:00Z")
        for now, windows in (("2026-12-20T17:50:00Z", "5h"), ("2026-12-20T18:01:00Z", "5h, week")):
            with self.subTest(now=now):
                self.assertRefreshRefusal(self.check(sample, now), windows)

    def test_b_a_five_hour_reset_with_unmeasured_week_usage_is_refused(self):
        sample = self.meter(20.0, 91.5, read_at="2026-12-20T12:00:00Z",
                            five_reset="2026-12-20T17:00:00Z", week_reset="2026-12-21T02:00:00Z")
        self.release("2026-12-20T13:00:00Z", 10.0, 4.0, "2026-12-20T12:30:00Z")
        # Before the reset nothing changed: the release is newer than the reading.
        self.assertIn("not newer than last reservation release", self.check(sample, "2026-12-20T16:50:00Z").reason)
        for est in (self.EST, {"5h": 1.0, "week": 1.0}):
            self.assertRefreshRefusal(self.check(sample, "2026-12-20T17:01:00Z", est), "5h")

    def test_a_five_hour_reset_after_a_release_is_refused_even_with_room_in_the_week(self):
        sample = self.meter(100.0, 30.0, read_at="2026-12-20T18:00:00Z",
                            five_reset="2026-12-20T19:30:00Z", week_reset="2026-12-24T00:00:00Z")
        self.release("2026-12-20T19:00:00Z", 10.0, 3.0, "2026-12-20T18:10:00Z")
        self.assertRefreshRefusal(self.check(sample, "2026-12-20T20:00:00Z"), "5h")
        self.assertEqual(self.snapshots(), [])

    def test_c1_a_week_that_reset_is_refused_not_paced(self):
        sample = self.meter(10.0, 80.0, read_at="2026-12-20T09:00:00Z",
                            five_reset="2026-12-20T13:00:00Z", week_reset="2026-12-20T10:00:00Z")
        decision = self.check(sample, "2026-12-20T10:05:00Z", {"5h": 10.0, "week": 50.0})
        self.assertRefreshRefusal(decision, "week")
        week = decision.meter_before["windows"]["week"]
        self.assertEqual((week["used_percent"], week["resets_at"]), (80.0, "2026-12-20T10:00:00Z"))
        self.assertEqual(self.snapshots(), [])

    def test_c2_a_week_that_reset_is_refused_even_for_a_tiny_start(self):
        stale = self.meter(10.0, 80.0, read_at="2026-12-20T09:00:00Z",
                           five_reset="2026-12-20T13:00:00Z", week_reset="2026-12-20T10:00:00Z")
        self.assertRefreshRefusal(self.check(stale, "2026-12-20T10:05:00Z", {"5h": 10.0, "week": 1.0}), "week")
        self.assertEqual(self.snapshots(), [])

    def test_a_fresh_reading_after_the_reset_passes_and_sets_the_baseline(self):
        stale = self.meter(10.0, 80.0, read_at="2026-12-20T09:00:00Z",
                           five_reset="2026-12-20T13:00:00Z", week_reset="2026-12-20T10:00:00Z")
        self.assertFalse(self.check(stale, "2026-12-20T10:05:00Z").allowed)
        fresh = self.meter(10.0, 25.0, read_at="2026-12-20T10:29:59Z",
                           five_reset="2026-12-20T15:00:00Z", week_reset="2026-12-27T10:00:00Z")
        decision = self.check(fresh, "2026-12-20T10:35:00Z", {"5h": 10.0, "week": 10.0})
        self.assertTrue(decision.allowed, decision.reason)
        self.assertEqual(self.snapshots(), [("week", 25.0, "2026-12-27T10:00:00Z")])
        # The baseline is the first fresh reading: 25% gone later in the day is spending, not a reset.
        later = self.meter(10.0, 45.0, read_at="2026-12-20T12:59:59Z",
                           five_reset="2026-12-20T15:00:00Z", week_reset="2026-12-27T10:00:00Z")
        denied = self.check(later, "2026-12-20T13:00:00Z", {"5h": 10.0, "week": 10.0})
        self.assertFalse(denied.allowed)
        self.assertIn("daily pace", denied.reason)
        self.assertEqual(self.snapshots(), [("week", 25.0, "2026-12-27T10:00:00Z")])

    def test_record_day_start_skips_a_window_that_reset_after_the_reading(self):
        policy = config.load()["policy"]
        both = self.meter(10.0, 80.0, read_at="2026-12-20T09:00:00Z",
                          five_reset="2026-12-20T13:00:00Z", week_reset="2026-12-20T10:00:00Z")
        readings = pace.record_day_start({"codex-plus": both}, policy, at("2026-12-20T10:05:00Z"))
        self.assertEqual(self.snapshots(), [])
        self.assertEqual(readings["codex-plus"].meta["stale_reset"], ["week"])
        self.assertEqual(readings["codex-plus"].windows["week"].used_percent, 80.0)
        # A week that did not reset keeps its baseline even when the five-hour window did.
        five = self.meter(100.0, 30.0, read_at="2026-12-20T09:00:00Z",
                          five_reset="2026-12-20T10:00:00Z", week_reset="2026-12-24T00:00:00Z")
        pace.record_day_start({"codex-plus": five}, policy, at("2026-12-20T10:05:00Z"))
        self.assertEqual([row[:2] for row in self.snapshots()], [("week", 30.0)])

    def test_a_reading_taken_after_the_reset_time_is_not_stale(self):
        sample = self.meter(10.0, 30.0, read_at="2026-12-20T10:30:00Z",
                            five_reset="2026-12-20T10:00:00Z", week_reset="2026-12-24T00:00:00Z")
        decision = self.check(sample, "2026-12-20T11:00:00Z")
        self.assertTrue(decision.allowed, decision.reason)
        self.assertEqual(decision.meter_before["meta"]["stale_reset"], [])


class ReleaseRaceTests(IsolatedTest):
    def release(self, when, created="2026-12-20T19:00:00Z"):
        aid = state.record_intent(task_id="T", repo="lintel", name=f"r{when}", role="qa", profile="qa",
                                  provider="anthropic", account="anthropic-private", client="claude",
                                  model="claude-sonnet-5-5", cwd="/tmp",
                                  reservation=(state.Reservation("5h", 1.0, 50.0),))
        with state.transaction() as db:
            db.execute("UPDATE reservations SET created=?, released=? WHERE attempt_id=?", (created, when, aid))

    def test_mixed_timestamp_precision_preserves_the_latest_release(self):
        self.release("2026-12-20T20:00:00Z")
        self.release("2026-12-20T20:00:00.500000Z")
        sample = _meter(read_at="2026-12-20T20:00:00.100000Z")
        self.assertFalse(budget.check(*QA, now=NOW, meter=sample).allowed)

    def test_microsecond_reading_after_a_release_in_the_same_second_is_accepted(self):
        self.release("2026-12-20T20:00:10.500000Z")
        newer = _meter("anthropic_oauth", read_at="2026-12-20T20:00:10.600000Z")
        decision = budget.check(*QA, {"5h": 1.0, "week": 1.0}, now=NOW + timedelta(seconds=11), meter=newer)
        self.assertTrue(decision.allowed, decision.reason)
        older = _meter("anthropic_oauth", read_at="2026-12-20T20:00:10.400000Z")
        self.assertFalse(budget.check(*QA, {"5h": 1.0, "week": 1.0}, now=NOW + timedelta(seconds=11),
                                      meter=older).allowed)

    def test_release_during_estimation_forces_a_new_sample_with_updated_spend(self):
        real = budget.estimate_points
        def estimate(*args):
            if read.call_count == 1:
                self.release("2026-12-20T19:59:59.900000Z")
            return real(*args)

        with patch.object(usage, "read_account", side_effect=[week_meter(40, five_h=78),
                                                              week_meter(40, five_h=83, now=NOW + timedelta(seconds=1))]) as read, \
                patch.object(budget, "estimate_points", side_effect=estimate):
            denied = budget.check(*QA, now=NOW)
        self.assertEqual(read.call_count, 2)
        self.assertFalse(denied.allowed)
        self.assertIn("88.00%", denied.reason)

    def test_a_release_during_the_reading_forces_a_second_reading(self):
        calls = []

        def read_account(name, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:  # the release lands while the first reading is under way
                self.release("2026-12-20T19:59:59.900000Z")
            return _meter("anthropic_oauth", read_at="2026-12-20T20:00:00.100000Z")

        with patch.object(usage, "read_account", side_effect=read_account):
            decision = budget.check(*QA, {"5h": 1.0, "week": 1.0}, now=NOW + timedelta(seconds=1))
        self.assertTrue(decision.allowed, decision.reason)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1]["fresh"])

    def test_a_release_during_both_readings_is_refused(self):
        counter = []

        def read_account(name, **kwargs):
            counter.append(1)
            self.release(f"2026-12-20T19:59:5{len(counter)}.000000Z")
            return _meter("anthropic_oauth", read_at="2026-12-20T20:00:00.100000Z")

        with patch.object(usage, "read_account", side_effect=read_account):
            decision = budget.check(*QA, {"5h": 1.0, "week": 1.0}, now=NOW + timedelta(seconds=1))
        self.assertFalse(decision.allowed)
        self.assertIn("released while reading", decision.reason)


class PeakRouteTests(IsolatedTest):
    GO = {"5h": 1.0, "week": 1.0, "month": 1.0}

    def meter(self, read_at):
        return _meter("go_usage", read_at=read_at, windows={
            "5h": Window(10.0, "2026-12-21T06:00:00Z"), "week": Window(10.0, "2026-12-21T08:00:00Z"),
            "month": Window(50.0, "2026-12-26T08:00:00Z")})

    def test_a_skip_peak_route_hands_over_to_the_next_route(self):
        account.confirm("go", "use-balance-off", True)
        peak = datetime(2026, 12, 21, 2, 30, tzinfo=timezone.utc)
        decision = budget.check("go", "deepseek-v4.1-flash", "worker-app", self.GO, batch=False,
                                now=peak, meter=self.meter("2026-12-21T02:29:00Z"))
        self.assertFalse(decision.allowed)
        self.assertIn("skipped (next route)", decision.reason)
        # glm-5.3 is the next worker-app route and has no peak.
        other = budget.check("go", "glm-5.3", "worker-app", self.GO, batch=False, now=peak,
                             meter=self.meter("2026-12-21T02:29:00Z"))
        self.assertTrue(other.allowed, other.reason)

    def test_skip_peak_still_records_the_first_reading(self):
        account.confirm("go", "use-balance-off", True)
        peak = datetime(2026, 12, 21, 2, 30, tzinfo=timezone.utc)
        for when, used, reason in ((peak, 40, "skipped"), (peak + timedelta(hours=1.5), 55, "daily pace")):
            meter = self.meter(format_iso_us(when))
            meter.windows["week"] = Window(used, "2026-12-27T04:00:00Z")
            decision = budget.check("go", "deepseek-v4.1-flash", "worker-app",
                                    dict(self.GO, week=2), now=when, meter=meter)
            self.assertFalse(decision.allowed)
            self.assertIn(reason, decision.reason)

    def test_a_peak_starting_soon_already_counts_for_batch_work(self):
        account.confirm("go", "use-balance-off", True)
        early = datetime(2026, 12, 21, 0, 40, tzinfo=timezone.utc)  # peak starts at 01:00
        decision = budget.check("go", "deepseek-v4.1-flash", "routine", self.GO, now=early,
                                meter=self.meter("2026-12-21T00:39:00Z"))
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.resume_at, "2026-12-21T04:00:00Z")
        free = datetime(2026, 12, 21, 0, 20, tzinfo=timezone.utc)
        self.assertTrue(budget.check("go", "deepseek-v4.1-flash", "routine", self.GO, now=free,
                                     meter=self.meter("2026-12-21T00:19:00Z")).allowed)


class PaceModuleTests(IsolatedTest):
    def test_local_day_follows_warsaw_not_utc(self):
        policy = config.load()["policy"]
        self.assertEqual(pace.local_day(datetime(2026, 12, 20, 22, 59, tzinfo=timezone.utc), policy), "2026-12-20")
        self.assertEqual(pace.local_day(datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc), policy), "2026-12-21")
        # Summer time: midnight is 22:00Z.
        summer = datetime(2027, 7, 1, 12, tzinfo=timezone.utc)
        self.assertEqual(pace.next_day_start(summer, policy), datetime(2027, 7, 1, 22, tzinfo=timezone.utc))
