import io
import os
from dataclasses import dataclass
from unittest.mock import patch
from uuid import uuid4

from ah import cli, done, ledger, notify, state
from support import HcTest, IsolatedTest


def attempt(root, *, name=None, run_id=None, parent_terminal="t31p", launched=True, client="opencode",
            terminal="t2", account="go"):
    attempt_id = state.record_intent(task_id="LIN-1", repo="lintel", name=name or uuid4().hex, role="impl",
                                     profile="worker-app", provider="go", account=account,
                                     client=client, model="glm-5.3", cwd=str(root),
                                     run_id=run_id, parent_terminal=parent_terminal,
                                     reservation=[state.Reservation("5h", 1, 100)])
    if launched:
        state.mark_launched(attempt_id, terminal)
    return attempt_id


class DoneTests(HcTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(done.usage, "read_account", side_effect=OSError("offline")))
        self.report = self.root / "agent report.md"
        self.report.write_text("Done\n")

    def test_report_resolves_latest_name_releases_and_dedupes(self):
        old = attempt(self.root, name="worker")
        state.mark_status(old, "failed")
        new = attempt(self.root, name="worker")
        self.hc.add("t31p", status="done")
        done.report("worker", "completed", self.report)
        done.report(new, "completed", self.report)
        self.assertEqual(state.find_attempt(old)["status"], "failed")
        self.assertEqual(state.find_attempt(new)["status"], "reported")
        self.assertEqual(state.active_reservations("go", "go"), [])
        self.assertEqual(self.hc.sent, [["t31p", f"DONE {new} completed {self.report}"]])
        start, end = ledger.read()
        self.assertEqual(start["ev"], "start")
        self.assertEqual((end["ev"], end["attempt_id"], end["report_path"]),
                         ("end", new, str(self.report)))

    def test_dead_parent_is_retryable_and_blocked_stays_reported(self):
        self.hc.set(send_fail=True)
        identifier = attempt(self.root)
        done.report(identifier, "blocked", self.report)
        row = state.find_attempt(identifier)
        self.assertEqual((row["status"], row["outcome"]), ("reported", "blocked"))
        queued, = notify.undelivered()
        self.assertIn(str(self.report), queued["body"])
        self.hc.set(send_fail=False)
        self.hc.add("t31p", status="done")
        self.assertEqual(notify.retry(), 1)
        self.assertEqual(notify.undelivered(), [])

    def test_missing_parent_and_failed_report(self):
        identifier = attempt(self.root, parent_terminal=None, launched=False)
        done.report(identifier, "failed", self.report)
        self.assertEqual(state.find_attempt(identifier)["status"], "failed")
        # No parent address exists, so nothing can ever be delivered: the message is given up on
        # at once (state and ledger still hold the report) rather than retried forever.
        self.assertEqual(notify.undelivered(), [])
        with state.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM notifications WHERE abandoned IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(notify.retry(), 0)
        self.assertEqual(self.hc.called("send"), [])

    def test_retry_repairs_missing_ledger_then_adjudicates_once(self):
        self.hc.add("t31p", status="done")
        identifier = attempt(self.root)
        with patch("ah.done.ledger.append", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                done.report(identifier, "completed", self.report)
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")
        done.report(identifier, "completed", self.report)
        done.adjudicate(identifier, "accepted")
        done.adjudicate(identifier, "accepted")
        self.assertEqual([event["ev"] for event in ledger.read()], ["start", "end", "outcome"])
        with self.assertRaises(ValueError):
            done.adjudicate(identifier, "rejected")

    def verdict(self, identifier, **env):
        with patch.dict(os.environ), patch("sys.stderr", new_callable=io.StringIO) as err:
            for key in ("AH_ATTEMPT_ID", "AH_SANDBOXED"):
                os.environ.pop(key, None)
            os.environ.update(env)
            return cli.main(["verdict", identifier, "accepted"]), err.getvalue()

    def test_verdict_belongs_to_the_shell_or_the_l0_that_started_the_attempt(self):
        def l0(terminal):
            value = state.record_intent(task_id="L0", repo="lintel", name=uuid4().hex, role="l0-orchestrator",
                                        profile="l0", provider="go", account="go", client="opencode",
                                        model="glm-5.3", cwd=str(self.root), run_id=None,
                                        parent_terminal=None, reservation=[])
            state.mark_launched(value, terminal)
            return value
        boss, other = l0("t10"), l0("t11")
        worker = attempt(self.root, parent_terminal="t10", terminal="t12")
        sibling = attempt(self.root, parent_terminal="t10", terminal="t13")
        nested = attempt(self.root, parent_terminal="t12", terminal="t14")
        self.assertEqual(self.verdict(worker)[0], 1)  # still running
        for value in (worker, nested):
            done.report(value, "completed", self.report)
        for env in ({"AH_ATTEMPT_ID": worker}, {"AH_ATTEMPT_ID": sibling}, {"AH_ATTEMPT_ID": other},
                    {"AH_ATTEMPT_ID": "unknown"}, {"AH_ATTEMPT_ID": boss, "AH_SANDBOXED": "1"}):
            code, err = self.verdict(worker, **env)
            self.assertEqual((code, "orchestrator" in err), (1, True), env)
        self.assertEqual(self.verdict(nested, AH_ATTEMPT_ID=worker)[0], 1)
        self.assertEqual(state.find_attempt(worker)["status"], "reported")
        self.assertEqual(self.verdict(worker, AH_ATTEMPT_ID=boss)[0], 0)
        self.assertEqual(self.verdict(nested)[0], 0)

    def test_verdict_waits_for_an_interrupted_report(self):
        identifier = attempt(self.root, parent_terminal=None)
        with patch("ah.done.ledger.append", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                done.report(identifier, "completed", self.report)
        code, err = self.verdict(identifier)
        self.assertEqual((code, "ah done" in err), (1, True))
        done.report(identifier, "completed", self.report)
        self.assertEqual(self.verdict(identifier)[0], 0)
        row, = ledger.stats()
        self.assertEqual((row["timed"], row["outcomes"]), (1, {"accepted": 1}))

    def test_verdict_racing_an_interrupted_report_is_refused_under_the_lock(self):
        # The verdict starts while the attempt still runs; the report gets the lock first and
        # loses its ledger write. The check must see the state as it is under the lock.
        identifier = attempt(self.root, parent_terminal=None)
        original, raced = done.locks.state_lock, []

        def lock(name):
            if name == "reports" and not raced:
                raced.append(True)
                with patch("ah.done.ledger.append", side_effect=OSError("write failed")):
                    with self.assertRaises(OSError):
                        done.report(identifier, "completed", self.report)
            return original(name)
        with patch.object(done.locks, "state_lock", side_effect=lock):
            code, err = self.verdict(identifier)
        self.assertEqual((code, "ah done" in err), (1, True))
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")
        done.report(identifier, "completed", self.report)
        self.assertEqual(self.verdict(identifier)[0], 0)
        self.assertEqual(ledger.stats()[0]["timed"], 1)

    def test_sandboxed_verdict_does_not_open_the_state(self):
        with patch.object(done.state, "find_attempt", side_effect=AssertionError("state opened")):
            self.assertEqual(self.verdict("a_0123456789abcdef", AH_SANDBOXED="1")[0], 1)

    def test_meter_is_read_fresh_for_the_attempts_account_only_and_only_its_terminal_is_removed(self):
        identifier = attempt(self.root, parent_terminal=None, terminal="t3", account="codex-plus",
                             client="codex")
        self.hc.add("t2", attempt="someone-else", state="finished")
        self.hc.add("t3", attempt=identifier, state="finished")

        @dataclass
        class Meter:
            ok: bool = True

        with patch.object(done.usage, "read_account", return_value=Meter()) as read, \
                patch.object(done.usage, "read_all", side_effect=AssertionError("all providers read")):
            done.report(identifier, "completed", self.report)
        read.assert_called_once_with("codex-plus", fresh=True, allow_disabled=True)
        self.assertEqual([c for c in self.hc.called("rm")], [["rm", "t3"]])
        self.assertIn("t2", self.hc.terminals)
        self.assertEqual(state.find_attempt(identifier)["meter_after"], {"ok": True})

    def test_report_in_intent_state_is_accepted_with_a_warning(self):
        # `ah launch` died before recording the terminal: the agent's own report still lands.
        identifier = attempt(self.root, parent_terminal=None, launched=False)
        err = io.StringIO()
        with patch("sys.stderr", err):
            done.report(identifier, "completed", self.report)
        row = state.find_attempt(identifier)
        self.assertEqual(row["status"], "reported")
        self.assertIn("no recorded terminal", err.getvalue())
        self.assertEqual(state.active_reservations("go", "go"), [])

    def test_report_in_intent_state_attaches_the_labeled_terminal_when_found(self):
        identifier = attempt(self.root, parent_terminal=None, launched=False)
        self.hc.add("t77", attempt=identifier, status="working")
        done.report(identifier, "completed", self.report)
        row = state.find_attempt(identifier)
        self.assertEqual((row["status"], row["terminal"]), ("reported", "t77"))

    def test_hc_being_down_never_blocks_a_report(self):
        identifier = attempt(self.root, parent_terminal=None)
        self.hc.set(down=True)
        done.report(identifier, "completed", self.report)
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")

    def test_rejects_directory_or_unknown_attempt(self):
        identifier = attempt(self.root)
        with self.assertRaises(ValueError):
            done.report(identifier, "completed", self.root)
        with self.assertRaises(ValueError):
            done.report("unknown", "completed", self.report)
        self.assertEqual(list(ledger.read()), [])

    def test_cli_uses_attempt_id_from_agent_environment(self):
        identifier = attempt(self.root, parent_terminal=None)
        with patch.dict(os.environ, AH_ATTEMPT_ID=identifier):
            self.assertEqual(cli.main(["done", "--status", "completed",
                                       "--report", str(self.report)]), 0)
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")
