from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import io
import json
import os
import subprocess
from unittest.mock import patch

from ah import cli, meters, pace, usage
from ah.meters import agy, anthropic, codex, go
from ah.meters.common import Meter, MeterError, Window
from support import IsolatedTest


def _anthropic_payload(*, include_week=True, extra_enabled=False, spend_enabled=False, include_fable=True):
    data = {
        "five_hour": {"utilization": 14.0, "utilization_precise": 13.4, "resets_at": "2026-12-20T22:00:00+00:00"},
        "extra_usage": {"is_enabled": extra_enabled, "credits_can_pay": "no"},
        "spend": {"enabled": spend_enabled},
        "limits": [],
        "weekly_scoped_shares": [],
    }
    if include_week:
        data["seven_day"] = {"utilization": 59.0, "resets_at": "2026-12-26T05:00:00+00:00"}
    if include_fable:
        data["limits"] = [
            {"kind": "session", "percent": 14, "resets_at": "2026-12-20T22:00:00+00:00"},
            {"kind": "weekly_all", "percent": 59, "resets_at": "2026-12-26T05:00:00+00:00"},
            {
                "kind": "weekly_scoped",
                "percent": 12,
                "resets_at": "2026-12-26T05:00:00+00:00",
                "scope_key": "fable",
                "scope": {"model": {"display_name": "Fable"}},
            },
        ]
        data["weekly_scoped_shares"] = [
            {"limit_index": 2, "used_percent_of_weekly": 6, "allowance_percent_of_weekly": 50}
        ]
    return data


class UsageTests(IsolatedTest):
    def test_anthropic_meter_success_and_fable(self):
        secret = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-secret-token"}})
        with patch.object(anthropic, "read_keychain", return_value=secret), \
             patch.object(anthropic, "http_get_json", return_value=_anthropic_payload()) as get_mock:
            m = anthropic.read(None)
        self.assertTrue(m.ok)
        self.assertEqual(m.source, "anthropic_oauth")
        self.assertEqual(m.windows["5h"], Window(14.0, "2026-12-20T22:00:00Z"))
        self.assertEqual(m.windows["week"], Window(59.0, "2026-12-26T05:00:00Z"))
        self.assertEqual(m.windows["fable"], Window(12.0, "2026-12-26T05:00:00Z"))
        self.assertIs(m.meta["extra_usage_is_enabled"], False)
        self.assertIs(m.meta["spend_enabled"], False)
        self.assertEqual(m.meta["fable_allowance_percent"], 50.0)
        # Ensure we call full endpoint without skip_spend=1 so extra_usage/limits are present.
        self.assertNotIn("skip_spend", get_mock.call_args.args[0])
        self.assertNotIn("sk-ant-secret-token", json.dumps(asdict(m)))

    def test_anthropic_missing_week_is_error_never_zero(self):
        # R1 bug: missing seven_day must fail closed, never become 0%.
        secret = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        with patch.object(anthropic, "read_keychain", return_value=secret), \
             patch.object(anthropic, "http_get_json", return_value=_anthropic_payload(include_week=False)):
            m = anthropic.read(None)
        self.assertFalse(m.ok)
        self.assertIn("seven_day", m.error or "")
        self.assertEqual(m.windows, {})

    def _read(self, payload):
        secret = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
        with patch.object(anthropic, "read_keychain", return_value=secret), \
             patch.object(anthropic, "http_get_json", return_value=payload):
            return anthropic.read(None)

    def test_anthropic_five_hour_window_not_started_reads_as_zero(self):
        for zero, precise in ((0, {}), (0.0, {"utilization_precise": 0}), (0.0, {"utilization_precise": None})):
            payload = _anthropic_payload()
            payload["five_hour"] = {"utilization": zero, "resets_at": None, **precise}
            m = self._read(payload)
            self.assertTrue(m.ok, m.error)
            self.assertEqual(m.windows["5h"], Window(0.0, None))
            self.assertEqual(m.windows["week"], Window(59.0, "2026-12-26T05:00:00Z"))
            self.assertEqual(m.windows["fable"], Window(12.0, "2026-12-26T05:00:00Z"))
            self.assertIs(m.meta["extra_usage_is_enabled"], False)

    def test_anthropic_any_other_missing_reset_is_still_an_error(self):
        cases = {
            "used above zero": ("five_hour", {"utilization": 0.5, "resets_at": None}),
            "rounds to zero": ("five_hour", {"utilization": 0.00001, "resets_at": None}),
            "clamped to zero": ("five_hour", {"utilization": -0.0000001, "resets_at": None}),
            "precise figure above zero": ("five_hour", {"utilization": 0, "utilization_precise": 0.4,
                                                        "resets_at": None}),
            "precise figure not a number": ("five_hour", {"utilization": 0, "utilization_precise": False,
                                                          "resets_at": None}),
            "only the precise figure": ("five_hour", {"utilization": None, "utilization_precise": 0,
                                                      "resets_at": None}),
            "utilization not a number": ("five_hour", {"utilization": False, "resets_at": None}),
            "no key": ("five_hour", {"utilization": 0.0}),
            "empty": ("five_hour", {"utilization": 0.0, "resets_at": ""}),
            "malformed": ("five_hour", {"utilization": 0.0, "resets_at": "soon"}),
            "wrong type": ("five_hour", {"utilization": 0.0, "resets_at": False}),
            "no window": ("five_hour", None),
            "week not started": ("seven_day", {"utilization": 0.0, "resets_at": None}),
        }
        for name, (key, window) in cases.items():
            with self.subTest(name):
                payload = _anthropic_payload()
                payload[key] = window
                m = self._read(payload)
                self.assertFalse(m.ok)
                self.assertIn(key, m.error)
                self.assertEqual(m.windows, {})

    def test_only_the_unstarted_anthropic_five_hour_window_is_cached_without_a_reset(self):
        week = Window(20.0, "2026-12-26T05:00:00Z")

        def meter(windows, source="anthropic_oauth"):
            return Meter(windows, source, "2026-12-20T20:00:00Z", True, None)

        unstarted = meter({"5h": Window(0.0, None), "week": week})
        with patch.object(meters, "read_meter", return_value=unstarted) as read:
            usage.read_account("anthropic-private", fresh=True)
            usage._save_cache_entries({"anthropic-private": (usage.format_iso_us(usage.utc_now()), unstarted)})
            self.assertEqual(usage.read_account("anthropic-private"), unstarted)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(usage.last_good("anthropic-private")[1], unstarted)

        for name, bad in (("used", meter({"5h": Window(1.0, None), "week": week})),
                          ("week", meter({"5h": Window(0.0, None), "week": Window(0.0, None)})),
                          ("other meter", meter({"5h": Window(0.0, None), "week": week}, "go_usage"))):
            with self.subTest(name):
                self.assertIsNone(usage._deserialize_meter(asdict(bad)))
        missing = asdict(unstarted)
        del missing["windows"]["5h"]["resets_at"]
        self.assertIsNone(usage._deserialize_meter(missing))

    def test_ah_usage_shows_an_unstarted_window_without_a_reset(self):
        unstarted = Meter({"5h": Window(0.0, None), "week": Window(30.0, "2026-12-26T05:00:00Z")},
                          "anthropic_oauth", "2026-12-20T20:00:00Z", True, None,
                          {"extra_usage_is_enabled": False})
        with patch.object(usage, "read_all", return_value={"anthropic-private": unstarted}), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["usage"]), 0)
        self.assertRegex(out.getvalue(), r"anthropic-private\t5h\t0\.0%\t\d+%\t0\.0%\t-\t-\t")

    def test_anthropic_http_401_and_service_hash(self):
        self.assertEqual(anthropic.credential_service(None), "Claude Code-credentials")
        svc = anthropic.credential_service("~/.claude-accounts/stage24")
        self.assertTrue(svc.startswith("Claude Code-credentials-"))
        self.assertEqual(len(svc.rsplit("-", 1)[1]), 8)

        secret = json.dumps({"claudeAiOauth": {"accessToken": "super-secret-xyz"}})
        with patch.object(anthropic, "read_keychain", return_value=secret), \
             patch.object(anthropic, "http_get_json", side_effect=MeterError("HTTP 401", http_status=401)):
            m = anthropic.read("~/.claude-accounts/stage24")
        self.assertFalse(m.ok)
        self.assertEqual(m.error, "HTTP 401")
        self.assertEqual(m.meta.get("http_status"), 401)
        self.assertNotIn("super-secret-xyz", str(m))

    def test_codex_picks_newest_event_across_all_files_not_newest_mtime(self):
        sessions = self.root / "codex-sessions"
        d1 = sessions / "2026" / "12" / "20"
        d2 = sessions / "2026" / "12" / "19"
        d1.mkdir(parents=True)
        d2.mkdir(parents=True)

        older_file = d2 / "rollout-older-name.jsonl"
        newer_file = d1 / "rollout-newer-mtime.jsonl"

        # Put the NEWER event timestamp inside the OLDER-mtime file!
        older_file.write_text(
            "not valid json\n"
            + json.dumps({
                "timestamp": "2026-12-20T20:10:00Z",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 42.0, "window_minutes": 300, "resets_at": 1797806764},
                        "secondary": {"used_percent": 31.0, "window_minutes": 10080, "resets_at": 1798325520},
                        "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                        "plan_type": "plus",
                        "rate_limit_reached_type": None,
                    },
                },
            }) + "\n"
        )
        newer_file.write_text(
            json.dumps({
                "timestamp": "2026-12-20T19:00:00Z",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": 1797806764},
                        "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": 1798325520},
                        "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                        "plan_type": "plus",
                        "rate_limit_reached_type": None,
                    },
                },
            }) + "\n"
        )
        os.utime(older_file, (1700000000, 1700000000))
        os.utime(newer_file, (1800000000, 1800000000))

        now_dt = datetime(2026, 12, 20, 20, 15, 0, tzinfo=timezone.utc)
        m = codex.read(sessions, now=now_dt)
        self.assertTrue(m.ok)
        self.assertEqual(m.read_at, "2026-12-20T20:10:00.000000Z")
        self.assertEqual(m.windows["5h"].used_percent, 42.0)
        self.assertEqual(m.windows["week"].used_percent, 31.0)
        self.assertEqual(m.meta["age_seconds"], 300)
        self.assertIs(m.meta["has_credits"], False)
        self.assertEqual(m.meta["balance"], "0")
        self.assertIsNone(m.meta["rate_limit_reached_type"])

    def test_agy_meter_reads_only_gemini_group_and_converts_remaining(self):
        payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": 0.0, "reset_time": "2026-12-21T00:00:00Z"},
                                {"window": "weekly", "remaining_fraction": 0.0, "reset_time": "2026-12-27T00:00:00Z"},
                            ],
                        },
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"window": "5h", "remaining_fraction": 0.75, "reset_time": "2026-12-21T00:45:32Z"},
                                {"window": "weekly", "remaining_fraction": 0.94, "reset_time": "2026-12-27T19:45:32Z"},
                            ],
                        },
                    ]
                },
            },
        }
        proc = subprocess.CompletedProcess(["agy", "usage", "--json"], 0, json.dumps(payload), "")
        with patch.object(agy.subprocess, "run", return_value=proc):
            m = agy.read()
        self.assertTrue(m.ok)
        self.assertEqual(m.windows["5h"], Window(25.0, "2026-12-21T00:45:32Z"))
        self.assertEqual(m.windows["week"], Window(6.0, "2026-12-27T19:45:32Z"))

    def test_go_meter_reads_5h_week_month_and_status(self):
        payload = {
            "usage": {
                "rolling": {"status": "ok", "percent": 5, "resetsAt": "2026-12-21T01:00:00.000Z"},
                "weekly": {"status": "ok", "percent": 12, "resetsAt": "2026-12-21T00:00:00.000Z"},
                "monthly": {"status": "ok", "percent": 96, "resetsAt": "2026-12-26T08:55:03.000Z"},
            }
        }
        with patch.object(go, "read_keychain", return_value="go-secret-key"), \
             patch.object(go, "http_get_json", return_value=payload) as get_mock:
            m = go.read()
        self.assertTrue(m.ok)
        self.assertEqual(m.windows["5h"], Window(5.0, "2026-12-21T01:00:00Z"))
        self.assertEqual(m.windows["week"], Window(12.0, "2026-12-21T00:00:00Z"))
        self.assertEqual(m.windows["month"], Window(96.0, "2026-12-26T08:55:03Z"))
        self.assertFalse(m.meta["rate_limited"])
        headers = get_mock.call_args.kwargs["headers"]
        self.assertIn("curl/", headers["User-Agent"])
        self.assertNotIn("go-secret-key", json.dumps(asdict(m)))

    def test_read_all_caches_and_reports_disabled_accounts(self):
        calls = []

        def fake_read(acct_cfg):
            calls.append(acct_cfg["meter"])
            if acct_cfg["meter"] == "go_usage":
                wins = {
                    "5h": Window(1.0, "2026-12-21T01:00:00Z"),
                    "week": Window(10.0, "2026-12-22T00:00:00Z"),
                    "month": Window(50.0, "2026-12-26T08:00:00Z"),
                }
            else:
                wins = {
                    "5h": Window(10.0, "2026-12-21T01:00:00Z"),
                    "week": Window(20.0, "2026-12-26T05:00:00Z"),
                }
            return Meter(windows=wins, source=acct_cfg["meter"], read_at="2026-12-20T20:00:00Z", ok=True, error=None)

        with patch.object(meters, "read_meter", side_effect=fake_read):
            first = usage.read_all(fresh=False)
            self.assertEqual(len(calls), 4)  # 4 enabled accounts; anthropic-company disabled
            self.assertFalse(first["anthropic-company"].ok)
            self.assertEqual(first["anthropic-company"].error, "account disabled")
            self.assertTrue(usage.cache_file().is_file())

            # Second call within TTL hits cache — zero new meter reads.
            second = usage.read_all(fresh=False)
            self.assertEqual(len(calls), 4)
            self.assertEqual(second["go"].windows["month"].used_percent, 50.0)

            # fresh=True bypasses cache.
            usage.read_all(fresh=True)
            self.assertEqual(len(calls), 8)

    def test_a_refused_meter_is_left_alone_for_a_while_even_when_fresh(self):
        week = {"5h": Window(1.0, "2026-12-21T01:00:00Z"), "week": Window(2.0, "2026-12-26T05:00:00Z")}
        answers = [Meter({}, "anthropic_oauth", "2026-12-20T20:00:00Z", False, "HTTP 429"),
                   Meter(week, "anthropic_oauth", "2026-12-20T20:06:00Z", True, None)]
        start = datetime(2026, 12, 20, 20, tzinfo=timezone.utc)
        with patch.object(meters, "read_meter", side_effect=answers) as read, \
                patch.object(usage, "utc_now", return_value=start) as clock:
            self.assertEqual(usage.read_account("anthropic-private", fresh=True).error, "HTTP 429")
            clock.return_value = start + timedelta(minutes=4, seconds=59)
            for again in (usage.read_account("anthropic-private", fresh=True),
                          usage.read_account("anthropic-private")):
                self.assertFalse(again.ok)
                self.assertIn("HTTP 429, not asked again before", again.error)
            self.assertEqual(read.call_count, 1)
            clock.return_value = start + timedelta(minutes=5)
            self.assertTrue(usage.read_account("anthropic-private", fresh=True).ok)
            self.assertEqual(read.call_count, 2)

    def test_an_older_answer_never_hides_a_newer_refusal(self):
        week = {"5h": Window(1.0, "2026-12-21T01:00:00Z"), "week": Window(2.0, "2026-12-26T05:00:00Z")}
        good = Meter(week, "anthropic_oauth", "2026-12-20T20:00:00Z", True, None)
        refused = Meter({}, "anthropic_oauth", "2026-12-20T20:00:01Z", False, "HTTP 429")
        asked = []

        def slow(acct_cfg):
            # While the first question is on its way, another process asks and is refused.
            asked.append(1)
            if len(asked) == 1:
                self.assertEqual(usage.read_account("anthropic-private", fresh=True).error, "HTTP 429")
                return good
            return refused

        with patch.object(meters, "read_meter", side_effect=slow):
            self.assertTrue(usage.read_account("anthropic-private", fresh=True).ok)
            self.assertFalse(usage.read_account("anthropic-private").ok)
        self.assertEqual(len(asked), 2)

    def test_a_refusal_keeps_the_last_good_reading_and_ah_usage_still_shows_the_refusal(self):
        def good(used, at):
            return Meter({"5h": Window(used, "2026-12-21T01:00:00Z")}, "anthropic_oauth", at, True, None)

        def save(at, meter):
            usage._save_cache_entries({"anthropic-private": (at, meter)})

        def kept():
            found = usage.last_good("anthropic-private")
            return found and found[1].windows["5h"].used_percent

        refused = Meter({}, "anthropic_oauth", "2026-12-20T20:02:00Z", False, "HTTP 429")
        self.assertIsNone(kept())
        save("2026-12-20T20:02:00Z", refused)
        self.assertIsNone(kept())
        # A slow answer to an earlier question is kept, but the newer refusal stays in front.
        save("2026-12-20T20:01:00Z", good(2.0, "2026-12-20T20:01:00Z"))
        self.assertEqual(kept(), 2.0)
        # An even older one does not replace it, and a second refusal does not erase it.
        save("2026-12-20T20:00:00Z", good(1.0, "2026-12-20T20:00:00Z"))
        save("2026-12-20T20:03:00Z", refused)
        self.assertEqual(kept(), 2.0)
        with patch.object(usage, "utc_now", return_value=datetime(2026, 12, 20, 20, 4, tzinfo=timezone.utc)), \
                patch.object(meters, "read_meter", return_value=good(9.0, "2026-12-20T20:04:00Z")), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["usage"]), 0)
        self.assertRegex(out.getvalue(), r"anthropic-private\t-.*HTTP 429, not asked again before")
        # A later success takes over at once.
        save("2026-12-20T20:08:00Z", good(3.0, "2026-12-20T20:08:00Z"))
        self.assertEqual(kept(), 3.0)
        self.assertNotIn("last_good", json.loads(usage.cache_file().read_text())["accounts"]["anthropic-private"])

    def test_last_good_reads_a_cache_file_of_the_older_format(self):
        good = Meter({"5h": Window(4.0, "2026-12-21T01:00:00Z")}, "anthropic_oauth", "2026-12-20T20:00:00Z", True, None)
        old = {"version": 1, "accounts": {"anthropic-private": {"cached_at": "2026-12-20T20:00:00Z", "meter": asdict(good)}}}
        usage.cache_file().write_text(json.dumps(old))
        self.assertEqual(usage.last_good("anthropic-private")[1], good)
        refused = Meter({}, "anthropic_oauth", "2026-12-20T20:02:00Z", False, "HTTP 429")
        usage._save_cache_entries({"anthropic-private": ("2026-12-20T20:02:00Z", refused)})
        self.assertEqual(usage.last_good("anthropic-private")[1], good)
        # An old refusal has nothing beside it, and a broken file holds nothing.
        old["accounts"]["anthropic-private"]["meter"] = asdict(refused)
        for text in (json.dumps(old), "{broken"):
            usage.cache_file().write_text(text)
            self.assertIsNone(usage.last_good("anthropic-private"))

    def test_other_meter_errors_are_asked_again_at_once(self):
        failed = Meter({}, "anthropic_oauth", "2026-12-20T20:00:00Z", False, "HTTP 500")
        with patch.object(meters, "read_meter", return_value=failed) as read:
            usage.read_account("anthropic-private")
            usage.read_account("anthropic-private")
        self.assertEqual(read.call_count, 2)

    def test_usage_marks_a_reset_window_stale_without_guessing_or_writing_its_baseline(self):
        sample = Meter({"5h": Window(100, "2026-12-21T01:00:00Z"),
                        "week": Window(30, "2026-12-26T05:00:00Z")},
                       "codex_rollout", "2026-12-20T23:00:00Z", True, None)
        with patch.object(usage, "read_all", return_value={"codex-plus": sample}), \
                patch.object(usage, "utc_now", return_value=datetime(2026, 12, 21, 2, tzinfo=timezone.utc)), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli.main(["usage", "--json"]), 0)
        meter = json.loads(out.getvalue())["codex-plus"]
        self.assertEqual(meter["windows"]["5h"]["used_percent"], 100)
        self.assertEqual(meter["meta"]["stale_reset"], ["5h"])
        self.assertEqual(sample.windows["5h"].used_percent, 100)
        self.assertIn("stale: refresh", usage._meter_notes("codex-plus", pace.effective_meter(
            sample, {"codex_stale_margin": 5.0}, datetime(2026, 12, 21, 2, tzinfo=timezone.utc)), "5h"))

    def test_usage_cli_json_and_table(self):
        fake_meter = Meter(
            windows={
                "5h": Window(12.0, "2026-12-21T01:00:00Z"),
                "week": Window(30.0, "2026-12-26T05:00:00Z"),
            },
            source="anthropic_oauth",
            read_at="2026-12-20T20:00:00Z",
            ok=True,
            error=None,
            meta={"extra_usage_is_enabled": False},
        )
        fake_all = {
            "anthropic-private": fake_meter,
            "anthropic-company": Meter({}, "anthropic_oauth", "2026-12-20T20:00:00Z", False, "account disabled"),
            "go": Meter(
                {
                    "5h": Window(0.0, "2026-12-21T01:00:00Z"),
                    "week": Window(12.0, "2026-12-21T00:00:00Z"),
                    "month": Window(96.0, "2026-12-26T08:55:03Z"),
                },
                "go_usage",
                "2026-12-20T20:00:00Z",
                True,
                None,
                {"statuses": {"5h": "ok", "week": "ok", "month": "ok"}},
            ),
            "codex-plus": fake_meter,
            "google-ai-pro": fake_meter,
        }
        buf = io.StringIO()
        with patch.object(usage, "read_all", return_value=fake_all), patch("sys.stdout", buf):
            rc = cli.main(["usage", "--json", "--fresh"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["go"]["windows"]["month"]["used_percent"], 96.0)

        buf = io.StringIO()
        with patch.object(usage, "read_all", return_value=fake_all), patch("sys.stdout", buf):
            rc = cli.main(["usage"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("ACCOUNT\tWINDOW\tUSED%", out)
        self.assertIn("anthropic-company", out)
        self.assertIn("account disabled", out)
        self.assertIn("96.0%", out)
