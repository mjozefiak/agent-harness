"""Supervisor acceptance, including restart of L0 under the real CLI and fake hc."""
import io
import json
import os
import plistlib
import subprocess
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ah import cli, disk, done, inbox, ledger, locks, manifest, notify, paths, reap, state
from tests.support import HcTest


class SupervisorTests(HcTest):
    def setUp(self):
        super().setUp()
        self.desktop = self.enterContext(patch.object(notify, "_desktop", return_value=True))
        self.enterContext(patch.object(done, "_meter", return_value=None))
        self.enterContext(patch.object(reap, "apply", side_effect=AssertionError))
        self.enterContext(patch.object(disk, "apply", side_effect=AssertionError))

    def attempt(self, name="agent", address="t1"):
        aid = state.record_intent(task_id=name, repo="lintel", name=name, role="routine",
                                  profile="routine", provider="go", account="go", client="claude-go",
                                  model="glm-5.3", cwd=str(self.root), parent_terminal="t0",
                                  reservation=[state.Reservation("5h", 1, 10)])
        if address:
            state.mark_launched(aid, address)
        return aid

    def once(self):
        with redirect_stdout(io.StringIO()) as out:
            rc = cli.main(["supervise", "--once"])
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def test_restart_recovers_agents_and_produces_one_resume_per_outage(self):
        from ah import supervisor
        first = self.attempt()
        second = self.attempt("lost-launch-write", None)
        self.hc.add("t1", attempt=first)
        self.hc.add("t2", attempt=second, screen="private screen")
        self.hc.add("t4", attempt="a_0123456789abcdef")
        self.hc.add("t0", labels={"role": "l0"}, status="done")
        supervisor.defer("LIN-7", resume_at="2030-01-01T00:00:00Z")
        with patch.object(state, "now", return_value="2026-12-20T01:00:00Z"):
            self.assertFalse(self.once()["resume"])
        with patch.object(state, "now", return_value="2026-12-20T01:16:00Z"):
            result = self.once()
            self.once()
        self.assertEqual(result["orphans"], [{"attempt_id": "a_0123456789abcdef", "terminal": "t4"}])
        self.assertIn("reap", result)
        self.assertIn("disk", result)
        self.assertEqual(state.find_attempt(second)["terminal"], "t2")
        resume, = (self.root / "resume").glob("*.md")
        self.assertEqual(result["resume"], str(resume))
        self.assertEqual(resume.stat().st_mode & 0o777, 0o600)
        content = resume.read_text()
        for value in (first, second, "t1", "t2", "LIN-7"):
            self.assertIn(value, content)
        self.assertNotIn("private screen", content)
        self.assertEqual([e["ev"] for e in ledger.read()], ["start", "start"])
        self.desktop.assert_called_once()
        self.hc.update("t0", status={"state": "working"})
        self.once()
        self.hc.update("t0", status={"state": "error"})
        self.assertFalse(self.once()["resume"])
        self.assertFalse(self.hc.called("run"))

    def test_missing_l0_after_grace_and_inbox_before_loss(self):
        aid = self.attempt()
        report = self.root / "report.md"
        report.write_text("private report content")
        manifest.write(aid, run_id=state.find_attempt(aid)["run_id"], repo="lintel",
                       name="agent", model="glm-5.3", client="claude-go", cwd=self.root,
                       worktree=None, branch=None, gitdir=None, head=None, checkout=self.root,
                       report_dir=self.root)
        inbox.directory(aid).mkdir(parents=True)
        inbox.submit(aid, "completed", report)
        with patch.object(state, "now", return_value="2026-12-20T01:00:00Z"):
            self.assertEqual(self.once()["ingested"], [aid])
        self.assertEqual(state.find_attempt(aid)["status"], "reported")
        with patch.object(state, "now", return_value="2026-12-20T01:15:00Z"):
            content = Path(self.once()["resume"]).read_text()
        self.assertIn(str(report), content)
        self.assertNotIn("private report content", content)

    def test_hc_failure_never_marks_lost_then_loss_releases_and_records_once(self):
        aid = self.attempt()
        state.mark_status(aid, "running")
        other = self.attempt("other", "t9")
        self.hc.set(down=True)
        self.assertTrue(self.once()["errors"])
        self.assertEqual(state.find_attempt(aid)["status"], "running")
        self.hc.set(down=False)
        self.assertEqual(set(self.once()["lost"]), {aid, other})
        self.assertFalse(self.once()["lost"])
        self.assertEqual(state.find_attempt(aid)["status"], "lost")
        self.assertFalse(state.active_reservations("go", "go"))
        end, = [e for e in ledger.read() if e["ev"] == "end" and e["attempt_id"] == aid]
        self.assertEqual((end["terminal"], end["status"]), ("t1", "lost"))
        self.assertIn("not_found", end["evidence"])

    def test_uncertain_ownership_or_pending_report_never_releases(self):
        aid = self.attempt()
        self.hc.add("t7", attempt=aid)
        self.assertFalse(self.once()["lost"])
        self.hc.set(terminals={})
        inbox.directory(aid).mkdir(parents=True)
        (inbox.directory(aid) / "done.json").write_text("{}")
        with patch.object(inbox, "_read", side_effect=OSError):
            self.assertFalse(self.once()["lost"])
        self.assertTrue(state.active_reservations("go", "go"))

    def test_deferred_rechecks_screen_and_clock_then_returns_to_l0_once(self):
        from ah import supervisor
        self.hc.add("t0", labels={"role": "l0"})
        supervisor.defer("QA", screen=True)
        supervisor.defer("LIN-1", resume_at="2026-12-20T03:00:00Z")
        with patch.object(state, "now", return_value="2026-12-20T02:59:59Z"), \
                patch.object(locks, "_screen_locked", side_effect=[True, None]):
            for _ in range(2):
                result = self.once()
                self.assertEqual({row["task_id"] for row in result["deferred"]}, {"QA", "LIN-1"})
                self.assertFalse(self.hc.sent)
        with patch.object(state, "now", return_value="2026-12-20T03:00:00Z"), \
                patch.object(locks, "_screen_locked", return_value=False):
            self.assertFalse(self.once()["deferred"])
            self.once()
        self.assertEqual(len(self.hc.sent), 2)
        self.assertTrue(all(address == "t0" for address, _ in self.hc.sent))
        self.assertFalse(self.hc.called("run"))

    def test_lock_and_deadline(self):
        from ah import supervisor
        with locks.state_lock("supervisor"):
            self.assertTrue(self.once()["busy"])
        self.assertFalse(self.hc.calls)
        start = time.monotonic()
        with patch.object(reap, "plan", side_effect=lambda: time.sleep(3)):
            self.assertRaises(TimeoutError, supervisor.once, timeout=0.25)
        self.assertLess(time.monotonic() - start, 1.5)

    def test_migration_from_v4_preserves_active_rows_and_foreign_keys(self):
        with patch.object(state, "_MIGRATIONS", state._MIGRATIONS[:4]):
            aid = self.attempt()
        state.init()
        with state.transaction() as db:
            for statement in state._MIGRATIONS[4]:
                db.execute(statement)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(state.active_reservations("go", "go")[0]["attempt_id"], aid)
        self.assertEqual(state.find_attempt(aid)["status"], "launched")

    def test_install_generates_only_and_escapes_paths(self):
        home = self.root / "home & spaces"
        target = home / "supervisor.plist"
        self.local_toml.write_text(f'[clients]\ngh = "{home}/gh tools/gh"\n')
        env = dict(os.environ, HOME=str(home), AH_STATE_DIR=str(home / ".lintel-agents"))
        result = subprocess.run([paths.ROOT / "bin/ah-supervisor-install", "--output", target],
                                capture_output=True, text=True, env=env, check=True)
        plist = plistlib.loads(target.read_bytes())
        self.assertEqual(plist["StartInterval"], 300)
        self.assertEqual(plist["ProgramArguments"], [str(paths.ROOT / "bin/ah"), "supervise", "--once"])
        variables = plist["EnvironmentVariables"]
        self.assertEqual(variables["AH_STATE_DIR"], env["AH_STATE_DIR"])
        self.assertIn("/usr/sbin", variables["PATH"].split(":"))
        self.assertIn(str(home / "gh tools"), variables["PATH"].split(":"))
        for key in ("StandardOutPath", "StandardErrorPath"):
            self.assertEqual(Path(plist[key]).parent, home / ".lintel-agents/logs")
        self.assertIn("launchctl bootstrap", result.stdout)
        self.assertFalse((home / "Library/LaunchAgents").exists())

    def test_only_oversized_supervisor_log_is_truncated(self):
        logs = self.root / "logs"
        logs.mkdir()
        log = logs / "supervisor.log"
        log.write_text("keep")
        self.once()
        self.assertEqual(log.read_text(), "keep")
        with log.open("ab") as f:
            f.truncate(5 * 1024 * 1024 + 1)
            self.once()
            self.assertEqual(os.fstat(f.fileno()).st_size, 0)
            f.write(b"more")
        self.assertEqual(log.read_text(), "more")

    def test_package_waits_for_free_build_and_qa_locks(self):
        from ah import qa_package as qp
        self.local_config("[repos.lintel]\nbuild_slots=1\n")
        self.hc.add("t3", labels={"role": "l0"})
        qp._defer(qp.parse_request(block="LIN-12"), "build_slot_busy", "")
        qp._defer(qp.parse_request(pr="lintel#7"), "qa_lock_busy", "")
        with patch.object(locks, "_screen_locked", return_value=False):
            with locks.state_lock("qa"):
                with locks.state_lock("build-1"):
                    self.assertEqual({r["reason"] for r in self.once()["deferred"]},
                                     {"build_slot_busy", "qa_lock_busy"})
                    self.assertFalse(self.hc.sent)
                self.assertEqual([r["task_id"] for r in self.once()["ready"]], ["block:LIN-12"])
            self.assertEqual(len(self.once()["ready"]), 2)
            self.assertEqual(len(self.hc.sent), 2)
            with state.transaction() as db:
                db.execute("DELETE FROM packages")
            self.assertEqual(self.once()["ready"], [])

    def test_denied_cli_launch_defers_until_budget_reset(self):
        from ah import budget
        reset = "2026-12-21T02:00:00Z"
        brief = self.root / "brief"
        brief.touch()
        with patch.object(budget, "check", return_value=budget.Decision(False, "peak", (), resume_at=reset)), \
                redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["launch", "--profile", "routine", "--name", "a", "--task-id", "LIN-10",
                           "--model", "sonnet", "--cwd", str(self.root), "--brief", str(brief)])
        self.assertEqual(rc, 1)
        self.assertIn("denied by budget", err.getvalue())
        with patch.object(state, "now", return_value="2026-12-21T01:00:00Z"):
            row, = self.once()["deferred"]
        self.assertEqual((row["task_id"], row["reason"]), ("LIN-10", "resume_at"))
        self.assertFalse(state.attempts())

    def test_local_label_and_grace_and_second_outage(self):
        (paths.config_dir() / "supervisor.toml").write_text(
            '[policy]\nl0_terminal_label="team=ops"\nl0_grace_minutes=0\n')
        self.hc.add("t3", labels={"team": "ops"})
        self.assertFalse(self.once()["resume"])
        self.hc.update("t3", status={"state": "error"})
        first = self.once()["resume"]
        self.assertTrue(first)
        self.hc.update("t3", status={"state": "working"})
        self.assertFalse(self.once()["resume"])
        self.hc.set(terminals={})
        self.assertNotEqual(first, self.once()["resume"])
        self.assertEqual(self.desktop.call_count, 2)

    def test_stale_ready_message_does_not_send_after_relock(self):
        from ah import supervisor
        self.hc.add("t0", labels={"role": "l0"})
        supervisor.defer("QA", screen=True)
        self.hc.set(send_fail=True)
        with patch.object(locks, "_screen_locked", side_effect=[False, True, False]):
            self.once()
            self.hc.set(send_fail=False)
            self.once()
            self.assertFalse(self.hc.sent)
            self.once()
            self.assertEqual(len(self.hc.sent), 1)

    def test_cli_qa_screen_denial_and_successful_dispatch_clears_queue(self):
        from ah import launch
        run = state.create_run("qa1", "lintel")
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees VALUES (?,?,?,?,?,NULL)",
                       (str(self.root), "lintel", "qa", run, state.now()))
        brief = self.root / "brief"
        brief.touch()
        with patch.object(launch, "_probe_screen", side_effect=launch.LaunchError(
                "QA needs a verified unlocked screen")), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["launch", "--profile", "qa", "--name", "agent",
                                       "--cwd", str(self.root), "--brief", str(brief)]), 1)
        with state.transaction() as db:
            self.assertEqual(tuple(db.execute("SELECT task_id, reason FROM deferred").fetchone()),
                             ("qa1", "screen_locked"))
        self.attempt("qa1")
        with state.transaction() as db:
            self.assertFalse(db.execute("SELECT * FROM deferred").fetchall())

    def test_no_retry_handoff_for_exhausted_ticket(self):
        from ah import retry, supervisor
        self.local_config("[policy]\nretry_budget_per_ticket=1")
        self.hc.add("t3", labels={"role": "l0"})
        supervisor.defer("LIN-3", screen=True)
        retry.note("LIN-3", "client")
        with patch.object(locks, "_screen_locked", return_value=False):
            self.assertFalse(self.once()["ready"])
        self.assertFalse(self.hc.sent)

    def test_repair_after_crash_before_notification_or_end(self):
        from ah import retry, supervisor
        self.local_config("[policy]\nretry_budget_per_ticket=1")
        self.hc.add("t3", labels={"role": "l0"})
        with patch.object(notify, "send", side_effect=OSError), self.assertRaises(OSError):
            retry.note("LIN-3", "client")
        aid = self.attempt()
        ledger.ensure_start(state.find_attempt(aid))
        with patch.object(ledger, "append", side_effect=OSError), self.assertRaises(OSError):
            supervisor.once()
        self.once()
        self.once()
        self.assertEqual([e["ev"] for e in ledger.read()], ["start", "end"])
        self.desktop.assert_called_once()

    def test_independent_explicit_deferral_and_invalid_time(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["supervise", "--defer", "LIN-4", "--screen"]), 75)
        self.assertEqual(json.loads(out.getvalue())["reason"], "screen_locked")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["supervise", "--defer", "LIN-4", "--resume-at", "2026-01-01"]), 1)

    def test_resume_includes_optional_bridge_queue_and_package_waits(self):
        # Minimum read contract for parallel B6/B7 migrations.
        with state.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tickets(
                          linear_id TEXT, repo TEXT, state TEXT, updated_at TEXT, in_active_cycle INTEGER,
                          waiting_decision INTEGER, deferred_until TEXT)""")
            db.execute("""INSERT INTO tickets(linear_id,repo,state,updated_at,in_active_cycle,waiting_decision)
                          VALUES ('LIN-22','lintel','idea',?,1,0)""", (state.now(),))
            db.execute("""CREATE TABLE IF NOT EXISTS packages(
                          id TEXT, request TEXT, status TEXT, reason TEXT, created TEXT, updated TEXT)""")
            db.execute("""INSERT INTO packages(id,request,status,reason,created,updated)
                          VALUES ('p_1','block:LIN-77','deferred','screen_locked',?,?)""",
                       (state.now(), state.now()))
        (paths.config_dir() / "supervisor.toml").write_text("[policy]\nl0_grace_minutes=0\n")
        with patch.object(locks, "_screen_locked", side_effect=[True, False, False]):
            content = Path(self.once()["resume"]).read_text()
            self.assertIn("LIN-22", content)
            self.assertIn("block:LIN-77", content)
            self.hc.add("t3", labels={"role": "l0"})
            self.once()
            self.once()
        self.assertEqual(len(self.hc.sent), 1)
        self.assertIn("block:LIN-77", self.hc.sent[0][1])
