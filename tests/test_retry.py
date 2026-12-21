"""HARNESS §6.6: stop a recurring failure across clients and runs."""
import io
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from ah import budget, cli, notify, state
from tests.support import HcTest


class RetryTests(HcTest):
    def setUp(self):
        super().setUp()
        self.desktop = self.enterContext(patch.object(notify, "_desktop", return_value=True))
        self.quota = self.enterContext(patch.object(budget, "check", side_effect=AssertionError))
        self.brief = self.root / "brief.md"
        self.brief.write_text("private prompt")

    def command(self, *args, code=0):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            rc = cli.main(list(args))
        self.assertEqual(rc, code, err.getvalue())
        return err.getvalue() if code else json.loads(out.getvalue())

    def denied(self, *args):
        return self.command("launch", "--profile", "routine", "--name", "replacement",
                            "--cwd", str(self.root), "--brief", str(self.brief), *args, code=1)

    def test_shared_budget_evidence_and_single_stop(self):
        for i, layer in enumerate(("rescue", "client", "escalation"), 1):
            info = self.command("retry", "note", "LIN-9", "--layer", layer)
            self.assertEqual(info["used"], i)
        for _ in range(2):
            self.assertIn("3/3", self.denied("--task-id", "LIN-9"))
        self.command("retry", "note", "LIN-9", "--layer", "autofix", code=1)
        info = self.command("retry", "status", "LIN-9")
        self.assertTrue(info["exhausted"])
        self.assertEqual([e["layer"] for e in info["events"]], ["rescue", "client", "escalation"])
        self.assertTrue(all(e["created"].endswith("Z") for e in info["events"]))
        self.assertEqual(self.command("retry", "status", "LIN-99")["used"], 0)
        self.desktop.assert_called_once()
        self.assertIn("LIN-9", self.desktop.call_args.args[1])
        self.assertIn("retry status", self.desktop.call_args.args[1])
        self.assertEqual(state.attempts(), [])
        self.assertFalse(self.hc.called("run"))

    def test_review_limit_and_task_inferred_from_run_or_tree(self):
        self.local_config("[policy]\nretry_budget_per_ticket=9\nreview_rounds_max=2")
        run = state.create_run("LIN-8", "lintel")
        for _ in range(2):
            self.command("retry", "note", "LIN-8", "--layer", "autofix")
        self.assertIn("review", self.denied("--run-id", run))
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees VALUES (?,?,?,?,?,NULL)",
                       (str(self.root), "lintel", "branch", run, state.now()))
        self.assertIn("review", self.denied())
        self.desktop.assert_called_once()

    def test_adjudicated_rounds_count_too(self):
        aid = state.record_intent(task_id="LIN-5", repo="lintel", name="old", role="review",
                                  profile="review", provider="anthropic", account="anthropic-private",
                                  client="claude", model="opus", cwd=str(self.root))
        state.mark_status(aid, "failed", review_rounds=3)
        self.assertIn("review", self.denied("--task-id", "LIN-5"))
        self.desktop.assert_called_once()

    def test_concurrent_notes_do_not_overspend(self):
        from ah import retry
        self.local_config("[policy]\nretry_budget_per_ticket=1")
        def consume(_):
            try:
                retry.note("LIN-1", "client")
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(consume, range(4))), 1)
        self.assertEqual(retry.status("LIN-1")["used"], 1)
        self.desktop.assert_called_once()

    def test_denial_is_checked_again_at_intent_even_after_cli_guard(self):
        import sqlite3
        from ah import retry
        self.local_config("[policy]\nretry_budget_per_ticket=1")
        retry.note("LIN-42", "rescue")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "retry budget"):
            state.record_intent(task_id="LIN-42", repo="lintel", name="racer", role="review",
                                profile="review", provider="anthropic", account="anthropic-private",
                                client="claude", model="opus", cwd=str(self.root))
        self.assertFalse(state.attempts())
