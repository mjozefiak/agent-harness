import os
from dataclasses import dataclass
from unittest.mock import patch
from uuid import uuid4

from ah import cli, done, ledger, notify, state
from support import IsolatedTest


def attempt(root, *, name=None, run_id=None, parent_terminal="t31p", launched=True, client="opencode"):
    attempt_id = state.record_intent(task_id="LIN-1", repo="lintel", name=name or uuid4().hex, role="impl",
                                     profile="worker-app", provider="go", account="go",
                                     client=client, model="glm-5.3", cwd=str(root),
                                     run_id=run_id, parent_terminal=parent_terminal,
                                     reservation=[state.Reservation("5h", 1, 100)])
    if launched:
        state.mark_launched(attempt_id, "t2")
    return attempt_id


class DoneTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.report = self.root / "agent report.md"
        self.report.write_text("Done\n")

    @patch("ah.done.terminals", return_value=[])
    @patch("ah.notify.hc_json", return_value={"turn": 1, "started": None})
    def test_report_resolves_latest_name_releases_and_dedupes(self, send, _):
        old = attempt(self.root, name="worker")
        state.mark_status(old, "failed")
        new = attempt(self.root, name="worker")
        done.report("worker", "completed", self.report)
        done.report(new, "completed", self.report)
        self.assertEqual(state.find_attempt(old)["status"], "failed")
        self.assertEqual(state.find_attempt(new)["status"], "reported")
        self.assertEqual(state.active_reservations("go", "go"), [])
        send.assert_called_once_with("send", "--json", "t31p", f"DONE {new} completed {self.report}",
                                     timeout=70)
        end, = ledger.read()
        self.assertEqual((end["ev"], end["attempt_id"], end["report_path"]),
                         ("end", new, str(self.report)))

    @patch("ah.done.terminals", return_value=[])
    @patch("ah.notify.hc_json", side_effect=notify.HcError("no parent"))
    def test_dead_parent_is_retryable_and_blocked_stays_reported(self, send, _):
        identifier = attempt(self.root)
        done.report(identifier, "blocked", self.report)
        row = state.find_attempt(identifier)
        self.assertEqual((row["status"], row["outcome"]), ("reported", "blocked"))
        queued, = notify.pending()
        self.assertIn(str(self.report), queued["body"])
        send.side_effect = None
        send.return_value = {"sent": True}
        self.assertEqual(notify.retry(), 1)
        self.assertEqual(notify.pending(), [])

    @patch("ah.done.terminals", return_value=[])
    @patch("ah.notify.hc_json")
    def test_missing_parent_and_failed_report(self, send, _):
        identifier = attempt(self.root, parent_terminal=None, launched=False)
        done.report(identifier, "failed", self.report)
        self.assertEqual(state.find_attempt(identifier)["status"], "failed")
        self.assertEqual(len(notify.pending()), 1)
        self.assertEqual(notify.retry(), 0)
        send.assert_not_called()

    @patch("ah.done.terminals", return_value=[])
    @patch("ah.notify.hc_json", return_value={"sent": True})
    def test_retry_repairs_missing_ledger_then_adjudicates_once(self, _, __):
        identifier = attempt(self.root)
        with patch("ah.done.ledger.append", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                done.report(identifier, "completed", self.report)
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")
        done.report(identifier, "completed", self.report)
        done.adjudicate(identifier, "accepted", review_rounds=2)
        done.adjudicate(identifier, "accepted")
        self.assertEqual([event["ev"] for event in ledger.read()], ["end", "outcome"])
        with self.assertRaises(ValueError):
            done.adjudicate(identifier, "rejected")

    @patch("ah.done.hc")
    @patch("ah.done.terminals")
    def test_meter_and_finish_only_owned_terminal(self, terminals, hc):
        identifier = attempt(self.root, parent_terminal=None)
        terminals.return_value = [
            {"address": "t2", "state": "finished", "labels": {}},
            {"address": "t3", "state": "finished", "labels": {"ah.attempt": identifier}},
        ]

        @dataclass
        class Meter:
            ok: bool = True

        with patch.object(done.usage, "read_all", return_value={"go": Meter()}, create=True):
            done.report(identifier, "completed", self.report)
        hc.assert_called_once_with("rm", "t3")
        self.assertEqual(state.find_attempt(identifier)["meter_after"], {"ok": True})

    def test_rejects_directory_or_unknown_attempt(self):
        identifier = attempt(self.root)
        with self.assertRaises(ValueError):
            done.report(identifier, "completed", self.root)
        with self.assertRaises(ValueError):
            done.report("unknown", "completed", self.report)
        self.assertEqual(list(ledger.read()), [])

    @patch("ah.done.terminals", return_value=[])
    def test_cli_uses_attempt_id_from_agent_environment(self, _):
        identifier = attempt(self.root, parent_terminal=None)
        with patch.dict(os.environ, AH_ATTEMPT_ID=identifier):
            self.assertEqual(cli.main(["done", "--status", "completed",
                                       "--report", str(self.report)]), 0)
        self.assertEqual(state.find_attempt(identifier)["status"], "reported")
