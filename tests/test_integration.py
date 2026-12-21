"""End-to-end flow of one attempt through every module, with only the outside world faked:
`hc` is a stand-in executable on PATH, usage meters are canned, clients are empty scripts.

HARNESS-v3 §6: scenario 1 (exhausted Go month with a free 5h window, missing Claude week
window, disabled stage24 are blocked) and scenario 2 (a crash between starting the terminal
and writing state does not re-run the change; picking a task up twice gives one process)."""
import contextlib
import io
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ah import account, budget, cli, config, done, launch, ledger, paths, reap, state, usage, wait
from ah.meters.common import Meter, Window, format_iso_us
from support import HcTest


def now():
    return datetime(2026, 12, 20, 20, tzinfo=timezone.utc)


def iso(delta):
    return format_iso_us(now() + delta)


def claude_meter(five=10.0, week=20.0, *, windows=None):
    windows = windows if windows is not None else {
        "5h": Window(five, iso(timedelta(hours=3))), "week": Window(week, iso(timedelta(days=5)))}
    return Meter(windows=windows, source="anthropic_oauth", read_at=iso(timedelta(seconds=-1)), ok=True,
                 error=None, meta={"extra_usage_is_enabled": False, "spend_enabled": False})


def go_meter(month=50.0, five=0.0):
    windows = {"5h": Window(five, iso(timedelta(hours=3))), "week": Window(10.0, iso(timedelta(days=5))),
               "month": Window(month, iso(timedelta(days=5)))}
    return Meter(windows=windows, source="go_usage", read_at=iso(timedelta(seconds=-1)), ok=True, error=None,
                 meta={"statuses": {"5h": "ok", "week": "ok", "month": "ok"}, "rate_limited": False})


class Crash(BaseException):
    """The launcher process dies: nothing after the failing line runs, no handler cleans up."""


class Integration(HcTest):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.work = self.home / "work"
        self.work.mkdir(parents=True)
        for client in ("claude", "codex", "agy"):
            program = self.home / ".local/bin" / client
            program.parent.mkdir(parents=True, exist_ok=True)
            program.write_text("#!/bin/sh\n")
            program.chmod(0o755)
        # The default `clients.hc` (~/.local/bin/hc) is the fake: nothing is wired in through PATH.
        self.local_toml.unlink()
        (self.home / ".local/bin/hc").symlink_to(self.hc.dir / "hc")
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), HC_TERMINAL_ID="t31p"))
        self.enterContext(patch.object(budget, "utc_now", side_effect=now))
        self.enterContext(patch.object(account, "utc_now", side_effect=now))
        self.meters = {"anthropic-private": claude_meter(), "go": go_meter()}
        self.enterContext(patch.object(usage, "read_account", side_effect=self.read))
        self.enterContext(patch.object(launch.trust, "prepare", return_value=True))
        self.enterContext(patch.object(launch, "_client_version", return_value="1.0.0"))
        self.hc.add("t31p", status="done", name="l0")
        self.brief = self.root / "briefs" / "task.md"
        self.brief.parent.mkdir()
        self.brief.write_text("do the task")
        self.report = self.root / "reports" / "task.md"
        self.report.parent.mkdir()
        self.report.write_text("finished\n")

    def read(self, name, **kwargs):
        return self.meters[name]

    def start(self, name="impl-1", **overrides):
        options = {"model": "sonnet", "effort": "low", "est_points": {"5h": 5, "week": 1}, **overrides}
        options = {key: value for key, value in options.items() if value is not None}
        return launch.launch("routine", name, self.brief, self.work, options)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()


class FullFlowTests(Integration):
    def test_launch_deny_then_allow_then_done_wait_and_reap(self):
        # 1. The budget says no: nothing is started, recorded or reserved.
        self.meters["anthropic-private"] = claude_meter(five=84.0)
        with self.assertRaisesRegex(launch.LaunchError, "denied by budget"):
            self.start()
        self.assertEqual(self.hc.called("run"), [])
        self.assertEqual(state.attempts(), [])

        # 2. The budget says yes: intent + reservation, a fake `hc run`, then the address is recorded.
        self.meters["anthropic-private"] = claude_meter()
        attempt_id = self.start()
        row = state.find_attempt(attempt_id)
        self.assertEqual(row["status"], "launched")
        self.assertEqual(row["terminal"], "t101")
        self.assertEqual(self.hc.terminals["t101"]["labels"]["ah.attempt"], attempt_id)
        held = state.active_reservations("anthropic", "anthropic-private")
        self.assertEqual({r["window"]: r["points"] for r in held}, {"5h": 5.0, "week": 1.0})
        started, = ledger.read()
        self.assertEqual((started["ev"], started["attempt_id"], started["terminal"]), ("start", attempt_id, "t101"))
        # The agent line carries the attempt id for `ah done`, and every unset comes before assignments.
        argv = self.hc.terminals["t101"]["argv"]
        self.assertIn(f"AH_ATTEMPT_ID={attempt_id}", argv)
        self.assertLess(max(i for i, a in enumerate(argv) if a == "-u"),
                        min(i for i, a in enumerate(argv) if "=" in a and a != "-u"))

        # 3. The held points count against the next launch.
        self.meters["anthropic-private"] = claude_meter(five=79.0)
        with self.assertRaisesRegex(launch.LaunchError, "denied by budget"):
            self.start("impl-2", task_id="OTHER")
        self.meters["anthropic-private"] = claude_meter()

        # 4. `ah wait` before the report: the terminal is working, nothing to return yet.
        with self.assertRaises(TimeoutError):
            wait.wait(attempt_id, "all", 0)

        # 5. The agent runs `ah done` with its attempt id in the environment.
        # Run the real wrapper through the launcher's env prefix without shell initialization.
        agent_bin = self.home / ".local/bin"
        security = agent_bin / "security"
        security.write_text("#!/bin/sh\nexit 1\n")
        security.chmod(0o755)
        prefix = argv[:argv.index(str(agent_bin / "claude"))]
        path = next(arg[5:] for arg in prefix if arg.startswith("PATH="))
        self.assertEqual(shutil.which("ah", path=path), str(paths.ROOT / "bin/ah"))
        self.assertIn(str(paths.ROOT / "bin/ah"), argv[-1])
        for tool in ("hc", "agy", "security"):
            self.assertEqual(shutil.which(tool, path=path), str(agent_bin / tool))
        result = subprocess.run([*prefix, "ah", "done", "--status", "completed", "--report", str(self.report)],
                                cwd=self.work, env={"HOME": str(self.home), "FAKE_HC_STATE": str(self.hc.state_file)},
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = state.find_attempt(attempt_id)
        self.assertEqual(row["status"], "reported")
        self.assertIsNone(row["meter_after"])  # unavailable Keychain must not block a report
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])
        self.assertEqual(self.hc.sent, [["t31p", f"DONE {attempt_id} completed {self.report}"]])
        events = [e["ev"] for e in ledger.read()]
        self.assertEqual(events, ["start", "end"])

        # 6. `ah wait` now sees the report.
        rows = wait.wait(attempt_id, "all", 0)
        self.assertEqual([r["status"] for r in rows], ["reported"])

        # 7. `ah reap` plans only what this harness created: the attempt's terminal and its worktree.
        self.hc.add("t900", cwd=str(self.root))                                  # a stranger's terminal
        self.hc.add("t901", attempt="a_someone_else", cwd=str(self.root))        # another harness
        stranger = self.root / "worktrees" / "foreign"
        stranger.mkdir(parents=True)
        mine = self.root / "worktrees" / "mine"
        mine.mkdir()
        run_id = state.create_run("LIN-1", "lintel")
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees (path, repo, branch, run_id, created) VALUES (?, 'lintel', 'mine', ?, ?)",
                       (str(mine), run_id, state.now()))
            past = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
            db.execute("UPDATE attempts SET t_end=? WHERE attempt_id=?", (past, attempt_id))
        plan = reap.plan()
        self.assertEqual({item["attempt_id"] for item in plan if item["action"] == "close-terminal"},
                         {attempt_id})
        self.assertNotIn(str(stranger), {item["path"] for item in plan})
        self.assertTrue(all(item["action"] in ("close-terminal", "remove-worktree") for item in plan))
        own_worktrees = [item for item in plan if item["action"] == "remove-worktree"]
        self.assertEqual([item["path"] for item in own_worktrees], [str(mine)])
        self.assertFalse(own_worktrees[0]["safe"])  # not a git checkout: left alone, with a reason
        close, = [item for item in plan if item["action"] == "close-terminal"]
        self.assertTrue(close["safe"])
        # `reap --apply` is disabled until Block B (docs/FOLLOWUPS.md): the plan is all there is to check.
        self.assertEqual(sorted(self.hc.terminals), ["t101", "t31p", "t900", "t901"])


class BlockedStartTests(Integration):
    """HARNESS-v3 §6.1: what must not start, does not."""

    def refused(self, **overrides):
        with self.assertRaises(launch.LaunchError) as caught:
            self.start(**overrides)
        self.assertEqual(self.hc.called("run"), [])
        self.assertEqual(state.attempts(), [])
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])
        return str(caught.exception)

    def test_exhausted_go_month_is_blocked_even_with_a_free_five_hour_window(self):
        account.confirm("go", "use-balance-off", True)
        self.meters["go"] = go_meter(month=99.0, five=0.0)
        message = self.refused(model="deepseek-v4.1-flash", client="claude-go", account="go",
                               effort=None, est_points={"5h": 1, "week": 1, "month": 1})
        self.assertIn("month usage 99.0%", message)
        # The same Go account starts as soon as the month has room and the balance is confirmed off.
        self.meters["go"] = go_meter(month=50.0)
        self.assertTrue(self.start(model="deepseek-v4.1-flash", client="claude-go", account="go",
                                   effort=None, est_points={"5h": 1, "week": 1, "month": 1}))

    def test_a_missing_claude_week_window_blocks_the_start(self):
        self.meters["anthropic-private"] = claude_meter(windows={
            "5h": Window(10.0, iso(timedelta(hours=3)))})
        self.assertIn("week", self.refused())

    def test_disabled_stage24_never_starts(self):
        self.assertFalse(account.is_enabled("stage24"))
        self.meters["anthropic-company"] = claude_meter()
        self.assertIn("account is disabled", self.refused(account="anthropic-company"))

    def test_go_without_the_balance_confirmation_is_blocked(self):
        self.meters["go"] = go_meter()
        self.assertIn("not confirmed", self.refused(model="deepseek-v4.1-flash", client="claude-go",
                                                    account="go", effort=None, est_points={"5h": 1, "week": 1, "month": 1}))


class CrashAndDoublePickupTests(Integration):
    """HARNESS-v3 §6.2."""

    def test_a_crash_after_the_terminal_started_does_not_run_the_change_twice(self):
        with patch.object(launch.state, "mark_launched", side_effect=Crash):
            with self.assertRaises(Crash):
                self.start()
        row, = state.attempts()
        self.assertEqual(row["status"], "intent")  # the address never reached state.db
        self.assertEqual(len(self.hc.terminals), 2)  # l0 + the live agent
        self.assertTrue(state.active_reservations("anthropic", "anthropic-private"))

        # The same task cannot be launched again: the intent is still live.
        with self.assertRaisesRegex(launch.LaunchError, row["attempt_id"]):
            self.start()
        self.assertEqual(len(self.hc.called("run")), 1)

        # `ah wait` recovers the address from the unique label and does not start anything.
        with self.assertRaises(TimeoutError):
            wait.wait(row["attempt_id"], "all", 0)
        recovered = state.find_attempt(row["attempt_id"])
        self.assertEqual((recovered["status"], recovered["terminal"]), ("launched", "t101"))

        start, = ledger.read()
        self.assertEqual((start["ev"], start["terminal"], start["meter_before"]),
                         ("start", "t101", row["meter_before"]))
        # The agent's own report still lands, closes the reservation, and nothing was started twice.
        with patch.dict(os.environ, AH_ATTEMPT_ID=row["attempt_id"]):
            rc, _, err = self.cli("done", "--status", "completed", "--report", str(self.report))
        self.assertEqual(rc, 0, err)
        self.assertEqual(state.find_attempt(row["attempt_id"])["status"], "reported")
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), [])
        self.assertEqual(len(self.hc.called("run")), 1)

        self.assertEqual([event["ev"] for event in ledger.read()], ["start", "end"])
        self.assertEqual(ledger.stats()[0]["timed"], 1)

    def test_crash_after_recording_the_address_recovers_one_start(self):
        with patch.object(ledger, "append", side_effect=Crash):
            with self.assertRaises(Crash):
                self.start()
        row, = state.attempts()
        self.assertEqual(row["status"], "launched")
        for _ in range(2):
            with self.assertRaises(TimeoutError):
                wait.wait(row["attempt_id"], "all", 0)
        done.report(row["attempt_id"], "completed", self.report)
        self.assertEqual([event["ev"] for event in ledger.read()], ["start", "end"])

    def test_an_agent_that_reports_before_the_address_is_recorded_is_accepted(self):
        with patch.object(launch.state, "mark_launched", side_effect=Crash):
            with self.assertRaises(Crash):
                self.start()
        attempt_id = state.attempts()[0]["attempt_id"]
        with patch.dict(os.environ, AH_ATTEMPT_ID=attempt_id):
            rc, _, err = self.cli("done", "--status", "completed", "--report", str(self.report))
        self.assertEqual(rc, 0, err)
        row = state.find_attempt(attempt_id)
        self.assertEqual((row["status"], row["terminal"]), ("reported", "t101"))
        self.assertEqual([event["ev"] for event in ledger.read()], ["start", "end"])

    def test_picking_the_same_ticket_up_twice_gives_one_process_and_one_attempt(self):
        first = self.start("pickup-a", task_id="SAME-TICKET")
        with self.assertRaisesRegex(launch.LaunchError, first):
            self.start("pickup-b", task_id="SAME-TICKET")
        self.assertEqual(len(self.hc.called("run")), 1)
        self.assertEqual([a["attempt_id"] for a in state.attempts()], [first])

    def test_two_launchers_racing_for_the_same_ticket_start_exactly_one_process(self):
        self.race(_pickup_worker)
        self.assertEqual(len(self.hc.called("run")), 1)
        self.assertEqual(len(state.attempts()), 1)
        self.assertEqual(sum(1 for t in self.hc.terminals.values() if "ah.attempt" in t["labels"]), 1)

    def test_the_budget_is_not_charged_for_a_refused_pickup(self):
        self.start("pickup-a", task_id="SAME-TICKET")
        before = state.active_reservations("anthropic", "anthropic-private")
        with self.assertRaises(launch.LaunchError):
            self.start("pickup-b", task_id="SAME-TICKET")
        self.assertEqual(state.active_reservations("anthropic", "anthropic-private"), before)


def _pickup_worker(barrier, index):
    # Runs in a fresh process: the parent's environment (state dir, HOME, fake hc on PATH) is inherited.
    from unittest.mock import patch as _patch
    from ah import budget as _budget, launch as _launch, usage as _usage
    from test_integration import claude_meter as _meter
    with _patch.object(_budget, "utc_now", side_effect=now), \
            _patch.object(_usage, "read_account", return_value=_meter()), \
            _patch.object(_launch.trust, "prepare", return_value=True), \
            _patch.object(_launch, "_client_version", return_value="1.0.0"):
        barrier.wait()
        brief = paths.state_dir() / "briefs" / "task.md"
        try:
            _launch.launch("routine", f"racer-{index}", brief, brief.parent.parent / "home" / "work",
                           {"model": "sonnet", "effort": "low", "est_points": {"5h": 5, "week": 1},
                            "task_id": "SAME-TICKET"})
        except _launch.LaunchError:
            pass
