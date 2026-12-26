import contextlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ah import cli, decisions, linear_bridge, notify, questions, queue, state
from tests import support  # noqa: F401  (isolates the test process)
from tests.test_bridge import BridgeTestBase


class QuestionTests(BridgeTestBase):
    def setUp(self):
        super().setUp()
        self.wt = self.root / "wt-q"
        self.wt.mkdir()

    @patch("ah.notify._desktop", return_value=True)
    def test_ask_marks_waiting_and_queue_skips_to_next_ticket(self, desktop):
        # Seed two active-cycle tickets.
        with state.transaction() as db:
            for tid, prio in (("LIN-10", 1), ("LIN-11", 2)):
                db.execute("""INSERT INTO tickets (
                    linear_id, repo, title, state, in_active_cycle, priority, updated_at
                ) VALUES (?, 'lintel', ?, 'in_progress', 1, ?, ?)""", (tid, tid, prio, state.now()))

        self.mark_ready("LIN-10", "LIN-11")
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-10")

        # Ask non-blocking question on LIN-10 -> queue immediately skips LIN-10 and picks LIN-11.
        q = questions.ask("LIN-10", "Which export format?", "Markdown", spec_sha="spec-10")
        self.assertFalse(q["notified"])
        desktop.assert_not_called()
        self.assertEqual(linear_bridge.get_ticket("LIN-10")["state"], "spec_waiting")
        self.assertTrue(linear_bridge.get_ticket("LIN-10")["waiting_decision"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-11")

        # Answer question -> records decision (Linear + state.db + .ai/decisions/LIN-10.md) and unblocks LIN-10!
        ans = questions.answer(q["id"], "Use Markdown + PDF", worktree=self.wt)
        self.assertFalse(ans["stale"])
        self.assertEqual(ans["status"], "answered")
        self.assertTrue(Path(ans["decision"]["file_path"]).is_file())
        self.assertTrue(decisions.validate("LIN-10", spec_sha="spec-10")["valid"])
        self.assertFalse(linear_bridge.get_ticket("LIN-10")["waiting_decision"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-10")

    @patch("ah.notify._desktop", return_value=True)
    def test_blocking_notification_dedup_cap_3_and_overflow_to_digest(self, desktop):
        # 3 blocking questions trigger macOS notifications; duplicate is ignored; 4th overflows to digest!
        q1 = questions.ask("LIN-21", "Q1", "Rec 1", blocking=True)
        q1_dup = questions.ask("LIN-21", "Q1", "Rec 1", blocking=True)
        q2 = questions.ask("LIN-22", "Q2", "Rec 2", blocking=True)
        q3 = questions.ask("LIN-23", "Q3", "Rec 3", blocking=True)
        q4 = questions.ask("LIN-24", "Q4", "Rec 4", blocking=True)
        q_nonblock = questions.ask("LIN-25", "Q5", "Rec 5", blocking=False)

        self.assertTrue(q1["notified"])
        self.assertTrue(q1_dup["duplicate"])
        self.assertFalse(q1_dup["notified"])
        self.assertTrue(q2["notified"])
        self.assertTrue(q3["notified"])
        self.assertFalse(q4["notified"])       # 4th blocking hits notify_blocking_per_day=3
        self.assertFalse(q_nonblock["notified"])
        self.assertEqual(desktop.call_count, 3)

        # Excess blocking notification (q4) and non-blocking (q_nonblock) are both in digest, never lost.
        dig = questions.digest()
        by_ticket = {q["ticket_id"]: q for q in dig["questions"]}
        self.assertTrue(by_ticket["LIN-24"]["overflow_from_blocking"])
        self.assertEqual(by_ticket["LIN-24"]["recommendation"], "Rec 4")
        self.assertIn("Rec 4", dig["rendered"])
        self.assertIn("Rec 5", dig["rendered"])
        self.assertIn("nadmiar powiadomień -> digest", dig["rendered"])
        self.assertEqual(len(notify.pending()), 2)  # q4 overflow + q_nonblock

    @patch("ah.notify._desktop", return_value=True)
    def test_twice_daily_scheduled_digest_and_ack(self, _desktop):
        questions.ask("LIN-31", "Color palette?", "Follow macOS accent", blocking=False)

        # Europe/Warsaw in December is UTC+1.
        # 08:30 local (07:30 UTC) -> before first slot (09:00) -> not due.
        early = questions.digest(scheduled=True, now_dt=datetime(2026, 12, 21, 7, 30, tzinfo=timezone.utc))
        self.assertFalse(early["due"])

        # 09:15 local (08:15 UTC) -> morning slot due!
        morning = questions.digest(scheduled=True, ack=True,
                                   now_dt=datetime(2026, 12, 21, 8, 15, tzinfo=timezone.utc))
        self.assertTrue(morning["due"])
        self.assertEqual(morning["slot"], "2026-12-21:09")
        self.assertEqual(len(morning["questions"]), 1)
        self.assertEqual(notify.pending(), [])  # acknowledged

        # 12:00 local (11:00 UTC) -> morning slot already sent, evening slot not yet due.
        midday = questions.digest(scheduled=True, now_dt=datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc))
        self.assertFalse(midday["due"])
        self.assertTrue(midday["already_sent"])

        # 17:05 local (16:05 UTC) -> evening slot (2nd of the day) due!
        evening = questions.digest(scheduled=True, ack=True,
                                   now_dt=datetime(2026, 12, 21, 16, 5, tzinfo=timezone.utc))
        self.assertTrue(evening["due"])
        self.assertEqual(evening["slot"], "2026-12-21:17")

        # 19:00 local (18:00 UTC) -> both daily slots already sent.
        night = questions.digest(scheduled=True, now_dt=datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc))
        self.assertFalse(night["due"])

    @patch("ah.notify._desktop", return_value=True)
    def test_multiple_open_questions_keep_ticket_waiting_until_all_answered(self, _desktop):
        q1 = questions.ask("LIN-60", "First?", "Rec 1", spec_sha="s60")
        self.mark_ready("LIN-60")
        q2 = questions.ask("LIN-60", "Second?", "Rec 2", spec_sha="s60")
        questions.answer(q1["id"], "Answer 1", worktree=self.wt, post_linear=False)
        self.assertTrue(linear_bridge.get_ticket("LIN-60")["waiting_decision"])
        self.assertIsNone(queue.next_ticket())

        questions.answer(q2["id"], "Answer 2", worktree=self.wt, post_linear=False)
        self.assertFalse(linear_bridge.get_ticket("LIN-60")["waiting_decision"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-60")

    @patch("ah.notify._desktop", return_value=True)
    def test_cli_ask_digest_answer_flow(self, _desktop):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "question", "ask", "LIN-88",
                "--text", "Archive old notes?",
                "--recommendation", "Keep 30 days",
                "--spec-sha", "spec-88",
                "--json",
            ])
        self.assertEqual(rc, 0)
        qid = json.loads(out.getvalue())["id"]

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["question", "digest"]), 0)
        self.assertIn("Keep 30 days", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "question", "answer", str(qid),
                "--text", "Keep 30 days",
                "--worktree", str(self.wt),
                "--json",
            ])
        self.assertEqual(rc, 0)
        ans = json.loads(out.getvalue())
        self.assertFalse(ans["stale"])
        self.assertTrue(Path(ans["decision"]["file_path"]).is_file())
