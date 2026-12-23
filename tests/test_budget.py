import copy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from functools import partial
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from ah import account, budget, cli, config, ledger, paths, state, usage
from ah.meters.common import Meter, Window, format_iso, utc_now
from support import IsolatedTest

# Default reference time: Sunday 2026-12-20T20:00:00Z (outside Go weekday peak).
NOW = datetime(2026, 12, 20, 20, 0, 0, tzinfo=timezone.utc)
NOW_ISO = "2026-12-20T20:00:00Z"


def _meter(
    source="anthropic_oauth",
    windows=None,
    *,
    read_at=NOW_ISO,
    ok=True,
    error=None,
    meta=None,
):
    if windows is None:
        # 5h resets in 3h; week resets in 10h (inside endgame < 12h so default tests focus on caps).
        windows = {
            "5h": Window(20.0, "2026-12-20T23:00:00Z"),
            "week": Window(30.0, "2026-12-21T06:00:00Z"),
        }
    if meta is None:
        if source == "anthropic_oauth":
            meta = {"extra_usage_is_enabled": False, "spend_enabled": False}
        elif source == "codex_rollout":
            meta = {"has_credits": False, "unlimited": False, "balance": "0", "rate_limit_reached_type": None}
        elif source == "go_usage":
            meta = {"statuses": {"5h": "ok", "week": "ok", "month": "ok"}, "rate_limited": False}
        else:
            meta = {}
    return Meter(windows=windows, source=source, read_at=read_at, ok=ok, error=error, meta=meta)


def _race_worker_claude(root_str, barrier, idx):
    os.environ["AH_STATE_DIR"] = root_str
    from ah import budget as b, state as s, usage as u
    from ah.meters.common import Meter as M, Window as W

    m = M(
        windows={
            "5h": W(84.0, "2026-12-20T23:00:00Z"),
            "week": W(40.0, "2026-12-21T06:00:00Z"),
        },
        source="anthropic_oauth",
        read_at="2026-12-20T20:00:00Z",
        ok=True,
        error=None,
        meta={"extra_usage_is_enabled": False, "spend_enabled": False},
    )
    dec = b.check(
        "anthropic-private",
        "claude-sonnet-5-5",
        "qa",
        {"5h": 1.0, "week": 1.0},
        now=datetime(2026, 12, 20, 20, 0, 0, tzinfo=timezone.utc),
        meter=m,
    )
    assert dec.allowed, dec.reason
    barrier.wait()
    try:
        s.record_intent(
            task_id=f"T-{idx}",
            repo="lintel",
            name=f"race-{idx}",
            role="qa",
            profile="qa",
            provider="anthropic",
            account="anthropic-private",
            client="claude",
            model="claude-sonnet-5-5",
            cwd="/tmp",
            meter_before=dec.meter_before,
            reservation=dec.reservation,
        )
    except s.CapacityError:
        pass


def _race_worker_go_month(root_str, barrier, idx):
    os.environ["AH_STATE_DIR"] = root_str
    from ah import budget as b, state as s
    from ah.meters.common import Meter as M, Window as W

    m = M(
        windows={
            "5h": W(10.0, "2026-12-20T23:00:00Z"),
            "week": W(20.0, "2026-12-21T06:00:00Z"),
            "month": W(96.0, "2026-12-21T06:00:00Z"),
        },
        source="go_usage",
        read_at="2026-12-20T20:00:00Z",
        ok=True,
        error=None,
        meta={"statuses": {"5h": "ok", "week": "ok", "month": "ok"}, "rate_limited": False},
    )
    dec = b.check(
        "go",
        "deepseek-v4.1-flash",
        "worker-app",
        {"5h": 2.0, "week": 1.0, "month": 1.0},
        now=datetime(2026, 12, 20, 20, 0, 0, tzinfo=timezone.utc),
        meter=m,
    )
    assert dec.allowed, dec.reason
    barrier.wait()
    try:
        s.record_intent(
            task_id=f"G-{idx}",
            repo="lintel",
            name=f"go-race-{idx}",
            role="impl",
            profile="worker-app",
            provider="go",
            account="go",
            client="claude-go",
            model="deepseek-v4.1-flash",
            cwd="/tmp",
            meter_before=dec.meter_before,
            reservation=dec.reservation,
        )
    except s.CapacityError:
        pass


class BudgetTests(IsolatedTest):
    def _agy_settings(self, obj):
        p = self.root / "agy-settings.json"
        p.write_text(json.dumps(obj))
        return p

    def test_billing_guard_all_providers_fail_closed(self):
        # Anthropic: requires extra_usage_is_enabled is False and spend_enabled is not True.
        self.assertTrue(budget.billing_guard("anthropic-private", meter=_meter("anthropic_oauth"))[0])
        self.assertFalse(
            budget.billing_guard(
                "anthropic-private",
                meter=_meter("anthropic_oauth", meta={"extra_usage_is_enabled": True, "spend_enabled": False}),
            )[0]
        )
        self.assertFalse(
            budget.billing_guard(
                "anthropic-private",
                meter=_meter("anthropic_oauth", meta={"extra_usage_is_enabled": None}),
            )[0]
        )
        self.assertFalse(
            budget.billing_guard(
                "anthropic-private",
                meter=_meter("anthropic_oauth", meta={"extra_usage_is_enabled": False, "spend_enabled": True}),
            )[0]
        )
        # Company forces fresh=True when reading live.
        with patch.object(usage, "read_account", return_value=_meter("anthropic_oauth")) as read_mock:
            ok, _ = budget.billing_guard("anthropic-company")
            self.assertTrue(ok)
            self.assertTrue(read_mock.call_args.kwargs["fresh"])

        # Codex: requires has_credits == False and zero balance.
        self.assertTrue(budget.billing_guard("codex-plus", meter=_meter("codex_rollout"))[0])
        self.assertFalse(
            budget.billing_guard(
                "codex-plus",
                meter=_meter("codex_rollout", meta={"has_credits": True, "balance": "0"}),
            )[0]
        )
        self.assertFalse(
            budget.billing_guard(
                "codex-plus",
                meter=_meter("codex_rollout", meta={"has_credits": False, "balance": "5.00"}),
            )[0]
        )
        self.assertFalse(
            budget.billing_guard(
                "codex-plus",
                meter=_meter("codex_rollout", meta={"has_credits": None, "balance": "0"}),
            )[0]
        )

        # Google / agy: absent or false useG1Credits OK; true, missing file, or GEMINI_API_KEY forbidden.
        good_absent = self._agy_settings({"trustedWorkspaces": []})
        self.assertTrue(
            budget.billing_guard("google-ai-pro", env={}, agy_settings_path=good_absent)[0]
        )
        good_false = self._agy_settings({"useG1Credits": False})
        self.assertTrue(
            budget.billing_guard("google-ai-pro", env={}, agy_settings_path=good_false)[0]
        )
        bad_true = self._agy_settings({"useG1Credits": True})
        self.assertFalse(
            budget.billing_guard("google-ai-pro", env={}, agy_settings_path=bad_true)[0]
        )
        self.assertFalse(
            budget.billing_guard("google-ai-pro", env={"GEMINI_API_KEY": "AIza-test"}, agy_settings_path=good_absent)[0]
        )
        self.assertFalse(
            budget.billing_guard("google-ai-pro", env={}, agy_settings_path=self.root / "missing.json")[0]
        )

        # Go: requires month < 98 AND explicit use_balance_disabled confirmation.
        go_m = _meter(
            "go_usage",
            windows={
                "5h": Window(0.0, "2026-12-20T23:00:00Z"),
                "week": Window(10.0, "2026-12-21T06:00:00Z"),
                "month": Window(96.0, "2026-12-26T08:00:00Z"),
            },
        )
        self.assertFalse(budget.billing_guard("go", meter=go_m)[0])  # unconfirmed
        account.confirm("go", "use-balance-off", True)
        self.assertTrue(budget.billing_guard("go", meter=go_m)[0])

        go_98 = _meter(
            "go_usage",
            windows={
                "5h": Window(0.0, "2026-12-20T23:00:00Z"),
                "week": Window(10.0, "2026-12-21T06:00:00Z"),
                "month": Window(98.0, "2026-12-26T08:00:00Z"),
            },
        )
        self.assertFalse(budget.billing_guard("go", meter=go_98)[0])

    def test_claude_cap_85_and_only_the_pace_snapshot_is_written(self):
        m84 = _meter(
            "anthropic_oauth",
            windows={
                "5h": Window(84.0, "2026-12-20T23:00:00Z"),
                "week": Window(50.0, "2026-12-21T06:00:00Z"),
            },
        )
        dec_ok = budget.check("anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 1.0, "week": 2.0}, now=NOW, meter=m84)
        self.assertTrue(dec_ok.allowed, dec_ok.reason)
        self.assertEqual(len(dec_ok.reservation), 2)
        self.assertEqual(dec_ok.reservation[0], state.Reservation("5h", 1.0, 1.0))
        self.assertIsNotNone(dec_ok.meter_before)
        # budget.check creates no attempts or reservations; its only write is the day's
        # used_at_day_start snapshot (Amendments 2 #1).
        self.assertEqual(state.active_attempts(), [])
        with state.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT window FROM pace_snapshots").fetchall()[0][0], "week")

        dec_over = budget.check("anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 2.0, "week": 2.0}, now=NOW, meter=m84)
        self.assertFalse(dec_over.allowed)
        self.assertEqual(dec_over.reservation, ())
        self.assertEqual(dec_over.resume_at, "2026-12-20T23:00:00Z")

    def test_boost_lifts_cap_and_pace_for_one_account_until_it_lapses(self):
        base = config.load()
        boosted = copy.deepcopy(base)
        boosted["accounts"]["anthropic-private"]["boost"] = {"cap_percent": 98, "until": "2026-12-20T21:00:00Z"}

        def check(cfg, used, now=NOW, meta=None):
            # The week resets in 5 days, so without a boost the daily pace applies.
            m = _meter(meta=meta, windows={"5h": Window(used, "2026-12-20T23:00:00Z"),
                                           "week": Window(used, "2026-12-25T20:00:00Z")})
            return budget.check("anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 2.0, "week": 2.0},
                                now=now, meter=m, cfg=cfg)

        self.assertFalse(check(base, 90.0).allowed)
        self.assertTrue(check(boosted, 96.0).allowed, check(boosted, 96.0).reason)
        self.assertFalse(check(boosted, 96.5).allowed)
        self.assertFalse(check(boosted, 90.0, now=datetime(2026, 12, 20, 21, 0, tzinfo=timezone.utc)).allowed)
        # Paid usage still blocks a boosted account.
        paid = {"extra_usage_is_enabled": True, "spend_enabled": True}
        self.assertFalse(check(boosted, 10.0, meta=paid).allowed)
        # Pace: 30 -> 60 in one day is refused without a boost and allowed with one.
        self.assertTrue(check(base, 30.0).allowed)
        self.assertIn("daily pace", check(base, 60.0).reason)
        self.assertTrue(check(boosted, 60.0).allowed)
        for bad in ({"cap_percent": 100, "until": "2026-12-20T21:00:00Z"}, {"cap_percent": 98, "until": "soon"},
                    {"cap_percent": 98}):
            broken = copy.deepcopy(base)
            broken["accounts"]["anthropic-private"]["boost"] = bad
            with self.assertRaises(config.ConfigError):
                config.validate(broken)

    def test_paid_usage_ceiling_allows_only_what_was_already_spent(self):
        base = config.load()
        cfg = copy.deepcopy(base)
        cfg["accounts"]["anthropic-company"]["paid_usage"] = {
            "max_used_minor": 6230, "currency": "EUR",
            "until": format_iso(utc_now() + timedelta(days=5))}
        config.validate(cfg)

        def guard(use, **meta):
            on = {"extra_usage_is_enabled": True, "spend_enabled": True, "spend_currency": "EUR"}
            return budget.billing_guard("anthropic-company", cfg=use, meter=_meter(meta=on | meta))[0]

        self.assertTrue(guard(cfg, spend_used_minor=6230))
        self.assertFalse(guard(cfg, spend_used_minor=6231))
        self.assertFalse(guard(cfg, spend_used_minor=6230, spend_currency="USD"))
        self.assertFalse(guard(cfg))
        lapsed = copy.deepcopy(cfg)
        lapsed["accounts"]["anthropic-company"]["paid_usage"]["until"] = "2026-12-01T00:00:00Z"
        self.assertFalse(guard(lapsed, spend_used_minor=6230))
        lapsed["accounts"]["anthropic-company"]["paid_usage"]["until"] = "2099-01-01T00:00:00Z"
        self.assertFalse(guard(lapsed, spend_used_minor=6230))
        private = copy.deepcopy(base)
        private["accounts"]["anthropic-private"]["paid_usage"] = cfg["accounts"]["anthropic-company"]["paid_usage"]
        with self.assertRaises(config.ConfigError):
            config.validate(private)
        self.assertFalse(guard(base, spend_used_minor=0))
        self.assertFalse(budget.billing_guard("anthropic-private", cfg=cfg, meter=_meter(
            meta={"extra_usage_is_enabled": True, "spend_enabled": True, "spend_used_minor": 0,
                  "spend_currency": "EUR"}))[0])

    def test_go_month_strict_98_and_missing_window_fail_closed(self):
        account.confirm("go", "use-balance-off", True)
        go_96 = _meter(
            "go_usage",
            windows={
                "5h": Window(0.0, "2026-12-20T23:00:00Z"),
                "week": Window(10.0, "2026-12-21T06:00:00Z"),
                "month": Window(96.0, "2026-12-26T08:00:00Z"),
            },
        )
        # 96 + 2 == 98 -> MUST BE DENIED (strict < 98).
        dec_98 = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1.0, "week": 1.0, "month": 2.0}, now=NOW, meter=go_96)
        self.assertFalse(dec_98.allowed)
        self.assertEqual(dec_98.resume_at, "2026-12-26T08:00:00Z")

        # 96 + 1 == 97 < 98 -> ALLOWED, capacity < 2 so a second +1 cannot pass!
        # (reset within the relax window: only the cap counts, the daily pace is tested elsewhere)
        go_96_end = _meter("go_usage", windows={**go_96.windows, "month": Window(96.0, "2026-12-21T06:00:00Z")})
        dec_97 = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1.0, "week": 1.0, "month": 1.0}, now=NOW, meter=go_96_end)
        self.assertTrue(dec_97.allowed, dec_97.reason)
        month_res = next(r for r in dec_97.reservation if r.window == "month")
        self.assertLess(month_res.capacity, 2.0)
        self.assertGreater(month_res.capacity, 1.99)

        # Missing week window on Claude -> DENIED (fail closed).
        no_week = _meter("anthropic_oauth", windows={"5h": Window(10.0, "2026-12-20T23:00:00Z")})
        dec_missing = budget.check("anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 1.0, "week": 1.0}, now=NOW, meter=no_week)
        self.assertFalse(dec_missing.allowed)
        self.assertIn("missing required window week", dec_missing.reason)

    def test_fable_requires_window_and_plan_confirmation(self):
        m_no_fable = _meter("anthropic_oauth")
        dec = budget.check("anthropic-private", "claude-fable-5-2", "spec", {"5h": 5.0, "week": 2.0, "fable": 5.0}, now=NOW, meter=m_no_fable)
        self.assertFalse(dec.allowed)
        self.assertIn("missing required window fable", dec.reason)

        # Window present but no live credit proof (can_toggle not false) and not confirmed -> denied.
        m_unproved = _meter(
            "anthropic_oauth",
            windows={
                "5h": Window(10.0, "2026-12-20T23:00:00Z"),
                "week": Window(20.0, "2026-12-21T06:00:00Z"),
                "fable": Window(10.0, "2026-12-21T06:00:00Z"),
            },
            meta={"extra_usage_is_enabled": False, "spend_enabled": False, "spend_can_toggle": True},
        )
        dec2 = budget.check("anthropic-private", "claude-fable-5-2", "spec", {"5h": 5.0, "week": 2.0, "fable": 5.0}, now=NOW, meter=m_unproved)
        self.assertFalse(dec2.allowed)
        self.assertIn("plan inclusion", dec2.reason)

        # Amendment #7: live no-skip_spend proof (credits_can_pay=no, spend_enabled=false,
        # spend_can_toggle=false, fable_allowance_percent>0) allows without extra manual confirm.
        m_proved = _meter(
            "anthropic_oauth",
            windows=m_unproved.windows,
            meta={
                "extra_usage_is_enabled": False,
                "credits_can_pay": "no",
                "spend_enabled": False,
                "spend_can_toggle": False,
                "fable_allowance_percent": 50.0,
            },
        )
        dec3 = budget.check("anthropic-private", "claude-fable-5-2", "spec", {"5h": 5.0, "week": 2.0, "fable": 5.0}, now=NOW, meter=m_proved)
        self.assertTrue(dec3.allowed, dec3.reason)
        self.assertEqual([r.window for r in dec3.reservation], ["5h", "week", "fable"])

        # An owner confirmation cannot replace missing live proof.
        account.confirm("anthropic-private", "fable-included", True)
        dec4 = budget.check("anthropic-private", "claude-fable-5-2", "spec", {"5h": 5.0, "week": 2.0, "fable": 5.0}, now=NOW, meter=m_unproved)
        self.assertFalse(dec4.allowed, dec4.reason)

    def test_go_deepseek_peak_window_deferral_and_multiplier(self):
        account.confirm("go", "use-balance-off", True)
        # Monday 2026-12-21T02:30:00Z is inside weekday 01-04 UTC 2x peak window.
        peak_now = datetime(2026, 12, 21, 2, 30, 0, tzinfo=timezone.utc)
        go_m = _meter(
            "go_usage",
            read_at="2026-12-21T02:29:00Z",
            windows={
                "5h": Window(10.0, "2026-12-21T06:00:00Z"),
                "week": Window(10.0, "2026-12-21T08:00:00Z"),
                "month": Window(50.0, "2026-12-26T08:00:00Z"),
            },
        )
        # routine is batch -> deferred until 04:00Z.
        dec_routine = budget.check("go", "deepseek-v4.1-flash", "routine", {"5h": 1.0, "week": 1.0, "month": 1.0}, now=peak_now, meter=go_m)
        self.assertFalse(dec_routine.allowed)
        self.assertEqual(dec_routine.resume_at, "2026-12-21T04:00:00Z")

        # worker-app with batch=True -> deferred until 04:00Z.
        dec_batch = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 1.0, "week": 1.0, "month": 1.0}, batch=True, now=peak_now, meter=go_m)
        self.assertFalse(dec_batch.allowed)
        self.assertEqual(dec_batch.resume_at, "2026-12-21T04:00:00Z")

        # worker-app marks deepseek skip_peak: the route is skipped so the launcher moves on.
        dec_skip = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 2.0, "week": 1.0, "month": 1.0}, batch=False, now=peak_now, meter=go_m)
        self.assertFalse(dec_skip.allowed)
        self.assertIn("skipped (next route)", dec_skip.reason)
        self.assertEqual(dec_skip.resume_at, "2026-12-21T04:00:00Z")

        # A route without skip_peak, not batch -> allowed, 2x multiplier applied once!
        from ah import config
        no_skip = config.load()
        for route in no_skip["profiles"]["worker-app"]:
            route.pop("skip_peak", None)
        dec_nonbatch = budget.check("go", "deepseek-v4.1-flash", "worker-app", {"5h": 2.0, "week": 1.0, "month": 1.0}, batch=False, now=peak_now, meter=go_m, cfg=no_skip)
        self.assertTrue(dec_nonbatch.allowed, dec_nonbatch.reason)
        pts = {r.window: r.points for r in dec_nonbatch.reservation}
        self.assertEqual(pts, {"5h": 4.0, "week": 2.0, "month": 2.0})

        # Second peak window 06-10 UTC -> resume_at 10:00Z.
        peak2 = datetime(2026, 12, 21, 7, 15, 0, tzinfo=timezone.utc)
        go_m2 = _meter("go_usage", read_at="2026-12-21T07:14:00Z", windows=go_m.windows)
        dec_p2 = budget.check("go", "deepseek-v4.1-flash", "routine", {"5h": 1.0, "week": 1.0, "month": 1.0}, now=peak2, meter=go_m2)
        self.assertFalse(dec_p2.allowed)
        self.assertEqual(dec_p2.resume_at, "2026-12-21T10:00:00Z")

        # Outside peak (Monday 05:00Z) -> allowed with 1x points.
        off_peak = datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)
        go_m3 = _meter("go_usage", read_at="2026-12-21T04:59:00Z", windows=go_m.windows)
        dec_off = budget.check("go", "deepseek-v4.1-flash", "routine", {"5h": 1.0, "week": 1.0, "month": 1.0}, now=off_peak, meter=go_m3)
        self.assertTrue(dec_off.allowed, dec_off.reason)
        self.assertEqual({r.window: r.points for r in dec_off.reservation}, {"5h": 1.0, "week": 1.0, "month": 1.0})

    def test_stale_and_rate_limited_and_anthropic_only_denied(self):
        # Stale API reading (> 5 min).
        stale_m = _meter("anthropic_oauth", read_at="2026-12-20T19:50:00Z")
        dec = budget.check("anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 1.0, "week": 1.0}, now=NOW, meter=stale_m)
        self.assertFalse(dec.allowed)
        self.assertIn("stale", dec.reason)

        # Codex rate_limit_reached_type blocks launch.
        codex_rl = _meter(
            "codex_rollout",
            meta={"has_credits": False, "unlimited": False, "balance": "0", "rate_limit_reached_type": "primary"},
        )
        dec_rl = budget.check("codex-plus", "gpt-6.2-sol", "worker-web", {"5h": 2.0, "week": 1.0}, now=NOW, meter=codex_rl)
        self.assertFalse(dec_rl.allowed)
        self.assertIn("rate limit", dec_rl.reason)

        # anthropic_only role denied on Codex.
        dec_role = budget.check("codex-plus", "gpt-6.2-sol", "review", {"5h": 2.0, "week": 1.0}, now=NOW, meter=_meter("codex_rollout"))
        self.assertFalse(dec_role.allowed)
        self.assertIn("restricted to Anthropic", dec_role.reason)

    def test_atomic_race_two_parallel_starts_at_84_percent_only_one_passes(self):
        state.init()
        self.race(partial(_race_worker_claude, str(self.root)))
        attempts = state.active_attempts()
        self.assertEqual(len(attempts), 1)
        holds = state.active_reservations("anthropic", "anthropic-private")
        self.assertEqual(sum(h["points"] for h in holds if h["window"] == "5h"), 1.0)

    def test_atomic_race_go_month_96_strict_98_only_one_passes(self):
        state.init()
        account.confirm("go", "use-balance-off", True)
        self.race(partial(_race_worker_go_month, str(self.root)))
        attempts = state.active_attempts()
        self.assertEqual(len(attempts), 1)
        holds = state.active_reservations("go", "go")
        self.assertEqual(sum(h["points"] for h in holds if h["window"] == "month"), 1.0)

    def test_estimate_points_calibration_defaults_profile_factor_and_history(self):
        from ah import config
        cfg = config.load()
        # Amendment #2: 2026-12-20 calibration defaults (anthropic 5/1, codex 10/2, google 15/4, go 5/2/1).
        self.assertEqual(budget.estimate_points(cfg, "anthropic-private", "claude-opus-5-5", "review"), {"5h": 5.0, "week": 1.0})
        self.assertEqual(budget.estimate_points(cfg, "codex-plus", "gpt-6-luna", "routine"), {"5h": 10.0, "week": 2.0})
        self.assertEqual(budget.estimate_points(cfg, "google-ai-pro", "gemini-4-neon", "research"), {"5h": 15.0, "week": 4.0})
        self.assertEqual(budget.estimate_points(cfg, "go", "deepseek-v4.1-flash", "worker-app"), {"5h": 5.0, "week": 2.0, "month": 1.0})
        # gemini-4-carbon reviews were measured at 25-30% of the 5h window and 6-7% of the week.
        self.assertEqual(budget.estimate_points(cfg, "google-ai-pro", "gemini-4-carbon", "review-extra"), {"5h": 28.0, "week": 7.0})

        # Honor [budget.default_reservation.<provider>] and [budget.profile_factor] from policy.toml.
        custom_cfg = {
            **cfg,
            "budget": {
                "default_reservation": {"anthropic": {"5h": 6, "week": 2}},
                "profile_factor": {"review": 1.5},
            },
        }
        self.assertEqual(
            budget.estimate_points(custom_cfg, "anthropic-private", "claude-opus-5-5", "review"),
            {"5h": 9.0, "week": 3.0},
        )

        # Positional signature budget.check(account, model, profile, est_points=None, batch=False).
        account.confirm_no_balance("go", confirmed=True)
        peak_now = datetime(2026, 12, 21, 2, 30, 0, tzinfo=timezone.utc)
        go_m = _meter(
            "go_usage",
            read_at="2026-12-21T02:29:00Z",
            windows={
                "5h": Window(10.0, "2026-12-21T06:00:00Z"),
                "week": Window(10.0, "2026-12-21T08:00:00Z"),
                "month": Window(50.0, "2026-12-26T08:00:00Z"),
            },
        )
        # Positional batch=True defers during Go 2x peak.
        dec_pos = budget.check("go", "deepseek-v4.1-flash", "worker-app", None, True, now=peak_now, meter=go_m)
        self.assertFalse(dec_pos.allowed)
        self.assertEqual(dec_pos.resume_at, "2026-12-21T04:00:00Z")
        # Positional batch=False applies 2x multiplier to default 5/2/1 -> 10/4/2 (route without skip_peak).
        for route in cfg["profiles"]["worker-app"]:
            route.pop("skip_peak", None)
        dec_pos2 = budget.check("go", "deepseek-v4.1-flash", "worker-app", None, False, now=peak_now, meter=go_m, cfg=cfg)
        self.assertTrue(dec_pos2.allowed, dec_pos2.reason)
        self.assertEqual({r.window: r.points for r in dec_pos2.reservation}, {"5h": 10.0, "week": 4.0, "month": 2.0})

        # Ledger v2 history with >= 3 samples overrides the default with the median. Values differ
        # from the defaults (5h 5, week 1), so a test that ignored the history would fail.
        samples = ((10.0, 12.0, 14.0), (2.0, 3.0, 4.0))
        for idx in range(3):
            d5, dw = samples[0][idx], samples[1][idx]
            m_before = asdict(_meter("anthropic_oauth", windows={"5h": Window(10.0, "2026-12-20T23:00:00Z"), "week": Window(20.0, "2026-12-21T06:00:00Z")}))
            m_after = asdict(_meter("anthropic_oauth", windows={"5h": Window(10.0 + d5, "2026-12-20T23:00:00Z"), "week": Window(20.0 + dw, "2026-12-21T06:00:00Z")}))
            ledger.append("start", attempt_id=f"a_{idx}", run_id=f"r_{idx}", task_id=f"t_{idx}",
                          provider="anthropic", model="claude-opus-5-5", meter_before=m_before)
            ledger.append("end", attempt_id=f"a_{idx}", run_id=f"r_{idx}", task_id=f"t_{idx}",
                          status="reported", meter_after=m_after)
        est_opus = budget.estimate_points(cfg, "anthropic-private", "claude-opus-5-5", "review")
        self.assertEqual(est_opus, {"5h": 12.0, "week": 3.0})
        # Another model keeps the calibration default.
        self.assertEqual(budget.estimate_points(cfg, "anthropic-private", "claude-sonnet-5-5", "qa"),
                         {"5h": 5.0, "week": 1.0})

    def test_freshness_invalidates_cache_after_reservation_release(self):
        # Amendment #8: reading must be strictly fresher than last reservation release.
        from ah import meters
        aid = state.record_intent(
            task_id="T-rel",
            repo="lintel",
            name="rel-1",
            role="qa",
            profile="qa",
            provider="anthropic",
            account="anthropic-private",
            client="claude",
            model="claude-sonnet-5-5",
            cwd="/tmp",
            reservation=(state.Reservation("5h", 5.0, 50.0),),
        )
        # Seed cache BEFORE release with an old reading.
        old_m = _meter("anthropic_oauth", read_at="2026-12-20T20:00:00Z")
        usage._save_cache_entries({"anthropic-private": ("2026-12-20T20:00:00Z", old_m)})

        # Release reservation at 20:00:10Z (strictly newer than cached_at).
        with state.transaction() as db:
            db.execute("UPDATE reservations SET created=?, released=? WHERE attempt_id=?",
                       ("2026-12-20T19:55:00Z", "2026-12-20T20:00:10Z", aid))

        # Injecting stale meter <= last_released fails closed.
        dec_stale = budget.check(
            "anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 5.0, "week": 1.0},
            now=datetime(2026, 12, 20, 20, 0, 20, tzinfo=timezone.utc),
            meter=old_m,
        )
        self.assertFalse(dec_stale.allowed)
        self.assertIn("not newer than last reservation release", dec_stale.reason)

        # Without injected meter, budget.check bypasses cache and reads live!
        fresh_m = _meter("anthropic_oauth", read_at="2026-12-20T20:00:15Z")
        with patch.object(meters, "read_meter", return_value=fresh_m) as live_mock:
            dec_fresh = budget.check(
                "anthropic-private", "claude-sonnet-5-5", "qa", {"5h": 5.0, "week": 1.0},
                now=datetime(2026, 12, 20, 20, 0, 20, tzinfo=timezone.utc),
            )
        self.assertEqual(live_mock.call_count, 1)
        self.assertTrue(dec_fresh.allowed, dec_fresh.reason)

    def test_budget_check_cli(self):
        ok_m = _meter("anthropic_oauth")
        buf = io.StringIO()
        with patch.object(usage, "read_account", return_value=ok_m), \
             patch.object(budget, "utc_now", return_value=NOW), \
             patch("sys.stdout", buf):
            rc = cli.main(["budget", "check", "--profile", "qa", "--json"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["allowed"])
        self.assertEqual(out["account"], "anthropic-private")
        self.assertEqual(out["model"], "claude-sonnet-5-6")

        # Denied case returns exit code 1.
        full_m = _meter(
            "anthropic_oauth",
            windows={"5h": Window(84.5, "2026-12-20T23:00:00Z"), "week": Window(20.0, "2026-12-21T06:00:00Z")},
        )
        buf = io.StringIO()
        with patch.object(usage, "read_account", return_value=full_m), \
             patch.object(budget, "utc_now", return_value=NOW), \
             patch("sys.stdout", buf):
            rc = cli.main(["budget", "check", "--profile", "qa", "--est", "5h=2"])
        self.assertEqual(rc, 1)
        self.assertIn("DENIED", buf.getvalue())
