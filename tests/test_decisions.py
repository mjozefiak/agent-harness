import contextlib
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from ah import cli, decisions, linear_bridge, queue, questions, state
from tests.test_bridge import BridgeTestBase


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, check=True)
    return proc.stdout.strip()


def _init_git_worktree(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "feat/lin-42")
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    (path / "spec.md").write_text("v1 spec\n")
    _git(path, "add", "spec.md")
    _git(path, "commit", "-m", "initial spec")
    return _git(path, "rev-parse", "HEAD")


class DecisionRegistryTests(BridgeTestBase):
    def setUp(self):
        super().setUp()
        self.wt = self.root / "wt-lin-42"
        self.wt.mkdir()

    def test_record_posts_linear_comment_saves_db_and_writes_worktree_file_without_commit(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main([
                "decision", "record", "LIN-42",
                "--text", "Use native sheet for settings",
                "--spec-sha", "sha-spec-v1",
                "--worktree", str(self.wt),
                "--reply-to", "cmt-parent-9",
                "--json",
            ])
        self.assertEqual(rc, 0)
        rec = json.loads(out.getvalue())
        decision_file = Path(rec["file_path"])
        self.assertEqual(decision_file, (self.wt / ".ai" / "decisions" / "LIN-42.md").resolve())
        self.assertTrue(decision_file.is_file())
        content = decision_file.read_text(encoding="utf-8")
        self.assertIn("Use native sheet for settings", content)
        self.assertIn("sha-spec-v1", content)
        self.assertTrue(rec["linear_comment_id"])

        # Verify Linear CLI received --reply-to.
        calls = self.linear_calls()
        self.assertEqual(calls[0][:3], ["issue", "comment", "add"])
        self.assertIn("--reply-to", calls[0])
        self.assertEqual(calls[0][calls[0].index("--reply-to") + 1], "cmt-parent-9")

        # Verify state.db stores version and timestamp.
        rows = decisions.list_decisions("LIN-42")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["spec_sha"], "sha-spec-v1")
        self.assertTrue(rows[0]["recorded_at"].endswith("Z"))

    def test_record_refuses_protected_checkout(self):
        checkout = self.root / "protected-lintel"
        checkout.mkdir()
        self.local_toml.write_text(
            f'[bridge]\nlinear_cli = "{self.linear_bin}"\ngh_cli = "{self.gh_bin}"\n'
            f'[repos.lintel]\ncheckout = "{checkout}"\n'
        )
        with self.assertRaisesRegex(ValueError, "protected checkout"):
            decisions.record("LIN-42", "Nope", "sha-1", worktree=checkout, post_linear=False)

    def test_record_resolves_registered_worktree_from_state_db(self):
        run_id = state.create_run("LIN-77", "lintel", "Ticket 77")
        wt77 = self.root / "wt-77"
        wt77.mkdir()
        with state.transaction() as db:
            db.execute("INSERT INTO worktrees VALUES (?, 'lintel', 'feat/77', ?, ?, NULL)",
                       (str(wt77), run_id, state.now()))
        rec = decisions.record("LIN-77", "Approved automatically", "sha-77", post_linear=False)
        self.assertEqual(Path(rec["file_path"]), (wt77 / ".ai" / "decisions" / "LIN-77.md").resolve())
        self.assertTrue(Path(rec["file_path"]).is_file())


class TestHarnessScenario4Acceptance(BridgeTestBase):
    """HARNESS-v3 §6 pkt 4:
    Zmiana specyfikacji, nowy commit po QA albo spóźniona odpowiedź właściciela
    nie pozwalają użyć nieaktualnej zgody.
    """

    def setUp(self):
        super().setUp()
        self.wt = self.root / "git-wt-lin-42"
        self.head1 = _init_git_worktree(self.wt)

    def test_spec_change_invalidates_approval(self):
        decisions.record("LIN-42", "Approve spec v1", "spec-sha-v1", worktree=self.wt, post_linear=False)
        self.assertTrue(decisions.validate("LIN-42", spec_sha="spec-sha-v1")["valid"])

        # Spec changes to v2 -> CLI exits 1 and reports spec_sha_changed.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["decision", "valid", "LIN-42", "--spec-sha", "spec-sha-v2", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["valid"])
        self.assertEqual(payload["reason"], "spec_sha_changed")

        # Even checking with the old SHA fails once ticket spec_sha moved to v2.
        decisions.update_spec("LIN-42", "spec-sha-v2")
        stale = decisions.validate("LIN-42", spec_sha="spec-sha-v1")
        self.assertFalse(stale["valid"])
        self.assertEqual(stale["reason"], "spec_sha_changed")

    def test_new_commit_after_qa_invalidates_approval(self):
        decisions.record("LIN-42", "Spec + QA approved", "spec-sha-v1",
                         worktree=self.wt, post_linear=False)
        decisions.record_qa_head("LIN-42", self.head1)

        # Valid at the exact QA-verified HEAD.
        ok = decisions.validate("LIN-42", spec_sha="spec-sha-v1", head=self.head1)
        self.assertTrue(ok["valid"])

        # Omitting --head after QA is refused.
        no_head = decisions.validate("LIN-42", spec_sha="spec-sha-v1")
        self.assertFalse(no_head["valid"])
        self.assertEqual(no_head["reason"], "head_required_after_qa")

        # A new commit lands after QA in the real local git worktree.
        (self.wt / "patch.txt").write_text("untested change after QA\n")
        _git(self.wt, "add", "patch.txt")
        _git(self.wt, "commit", "-m", "post-QA tweak")
        head2 = _git(self.wt, "rev-parse", "HEAD")
        self.assertNotEqual(self.head1, head2)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main([
                "decision", "valid", "LIN-42",
                "--spec-sha", "spec-sha-v1",
                "--head", head2,
                "--json",
            ])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["valid"])
        self.assertEqual(payload["reason"], "new_commit_after_qa")

    @patch("ah.notify._desktop", return_value=True)
    def test_late_owner_answer_after_spec_change_cannot_be_used(self, _desktop):
        # Question asked against spec v1.
        q = questions.ask(
            "LIN-42", "Show badge in sidebar?", "Hide by default",
            spec_sha="spec-sha-v1",
        )
        # Before owner replies, spec moves to v2.
        decisions.update_spec("LIN-42", "spec-sha-v2")

        # Owner answers late -> rejected as stale, CLI exits 1.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main([
                "question", "answer", str(q["id"]),
                "--text", "Show badge",
                "--worktree", str(self.wt),
                "--no-linear",
                "--json",
            ])
        self.assertEqual(rc, 1)
        res = json.loads(out.getvalue())
        self.assertTrue(res["stale"])
        self.assertEqual(res["reason"], "late_answer_spec_changed")
        self.assertIsNone(res["decision"])

        # The rejected answer approves nothing, for either SHA, and does not move the spec back.
        self.assertFalse(decisions.validate("LIN-42", spec_sha="spec-sha-v2")["valid"])
        self.assertFalse(decisions.validate("LIN-42", spec_sha="spec-sha-v1")["valid"])
        self.assertEqual(decisions.list_decisions("LIN-42"), [])
        self.assertEqual(linear_bridge.get_ticket("LIN-42")["spec_sha"], "spec-sha-v2")

    @patch("ah.notify._desktop", return_value=True)
    def test_late_owner_answer_after_qa_commit_or_superseding_decision_cannot_override(self, _desktop):
        # Case A: question asked at head1, then new commit head2 lands before answer.
        q1 = questions.ask(
            "LIN-43", "Keep dark border?", "Yes",
            spec_sha="spec-43-v1", qa_head=self.head1,
        )
        (self.wt / "change.txt").write_text("post-qa\n")
        _git(self.wt, "add", "change.txt")
        _git(self.wt, "commit", "-m", "new commit")
        head2 = _git(self.wt, "rev-parse", "HEAD")

        late_head = questions.answer(q1["id"], "Keep it", head=head2, worktree=self.wt, post_linear=False)
        self.assertTrue(late_head["stale"])
        self.assertEqual(late_head["reason"], "late_answer_head_changed")
        self.assertFalse(decisions.validate("LIN-43", spec_sha="spec-43-v1", head=head2)["valid"])

        # Case B: question asked, then a newer decision already superseded it; late answer must not clobber it.
        q2 = questions.ask("LIN-44", "Old question?", "Option A", spec_sha="spec-44-v1")
        decisions.record("LIN-44", "Newer explicit decision", "spec-44-v1",
                         worktree=self.wt, post_linear=False)
        late_sup = questions.answer(q2["id"], "Stale reply", worktree=self.wt, post_linear=False)
        self.assertTrue(late_sup["stale"])
        self.assertEqual(late_sup["reason"], "late_answer_superseded")
        # The newer explicit decision remains intact and valid.
        self.assertTrue(decisions.validate("LIN-44", spec_sha="spec-44-v1")["valid"])


class TestReviewRound1Cases(BridgeTestBase):
    """Review r-b-bridge blockers 4-5 and majors 1-4 as regression tests (HARNESS-v3 §6.4)."""

    def setUp(self):
        super().setUp()
        self.wt = self.root / "git-wt"
        self.head1 = _init_git_worktree(self.wt)

    def cli_answer(self, qid, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["question", "answer", str(qid), "--text", "late", "--worktree", str(self.wt),
                           "--no-linear", "--json", *extra])
        return rc, json.loads(out.getvalue())

    def valid(self, ticket, spec, head=None):
        return decisions.validate(ticket, spec_sha=spec, head=head)

    @patch("ah.notify._desktop", return_value=True)
    def test_ask_v1_then_spec_update_v2_then_answer_v1_does_not_roll_the_spec_back(self, _d):
        q = questions.ask("LIN-1", "Badge?", "No", spec_sha="v1")
        decisions.update_spec("LIN-1", "v2")
        rc, res = self.cli_answer(q["id"], "--spec-sha", "v1")
        self.assertEqual((rc, res["stale"], res["reason"]), (1, True, "late_answer_spec_changed"))
        ticket = linear_bridge.get_ticket("LIN-1")
        self.assertEqual(ticket["spec_sha"], "v2")
        self.assertEqual(decisions.list_decisions("LIN-1"), [])
        self.assertFalse(self.valid("LIN-1", "v1")["valid"])
        self.assertFalse((self.wt / ".ai").exists())

    @patch("ah.notify._desktop", return_value=True)
    def test_question_without_a_sha_cannot_approve_a_later_spec(self, _d):
        q = questions.ask("LIN-2", "Badge?", "No")            # asked before any spec existed
        self.assertIsNone(q["spec_sha"])
        decisions.update_spec("LIN-2", "v2")
        rc, res = self.cli_answer(q["id"])                     # no SHA given at all
        self.assertEqual((rc, res["stale"]), (1, True))
        rc, res = self.cli_answer(q["id"], "--spec-sha", "v2")
        self.assertEqual((rc, res["stale"]), (1, True))
        self.assertEqual(decisions.list_decisions("LIN-2"), [])
        self.assertNotEqual(linear_bridge.get_ticket("LIN-2")["state"], "spec_approved")

    @patch("ah.notify._desktop", return_value=True)
    def test_spec_change_while_the_comment_is_being_published_is_not_lost(self, _d):
        q = questions.ask("LIN-3", "Badge?", "No", spec_sha="v1")
        real = decisions.post_comment

        def move_spec_during_publish(prep, **kwargs):
            comment = real(prep, **kwargs)
            decisions.update_spec("LIN-3", "v2")
            return comment

        with patch.object(decisions, "post_comment", side_effect=move_spec_during_publish):
            res = questions.answer(q["id"], "Yes", worktree=self.wt)
        self.assertEqual((res["stale"], res["reason"]), (True, "late_answer_spec_changed"))
        self.assertTrue(res["linear_comment_id"])              # reported, so it can be retracted
        self.assertEqual(linear_bridge.get_ticket("LIN-3")["spec_sha"], "v2")
        self.assertEqual(decisions.list_decisions("LIN-3"), [])
        self.assertFalse((self.wt / ".ai" / "decisions" / "LIN-3.md").exists())

    @patch("ah.notify._desktop", return_value=True)
    def test_answer_never_clears_the_qa_head_and_a_head_moved_since_the_question_is_stale(self, _d):
        decisions.record("LIN-4", "v1 approved", "v1", worktree=self.wt, post_linear=False)
        q = questions.ask("LIN-4", "Border?", "Yes")           # bound to v1, no QA yet
        decisions.record_qa_head("LIN-4", "H1")
        # QA happened after the question: the answer is late for the QA-verified build.
        res = questions.answer(q["id"], "Keep", worktree=self.wt, post_linear=False)
        self.assertEqual((res["stale"], res["reason"]), (True, "late_answer_head_changed"))
        self.assertEqual(linear_bridge.get_ticket("LIN-4")["qa_head"], "H1")
        self.assertFalse(self.valid("LIN-4", "v1", "H2")["valid"])
        self.assertTrue(self.valid("LIN-4", "v1", "H1")["valid"])

        # A question asked after QA is answered normally and QA protection survives the decision.
        q2 = questions.ask("LIN-4", "Corner radius?", "8pt")
        self.assertEqual(q2["qa_head"], "H1")
        ok = questions.answer(q2["id"], "8pt", worktree=self.wt, post_linear=False)
        self.assertFalse(ok["stale"])
        self.assertEqual(linear_bridge.get_ticket("LIN-4")["qa_head"], "H1")
        for head, reason in ((None, "head_required_after_qa"), ("H2", "new_commit_after_qa")):
            res = self.valid("LIN-4", "v1", head)
            self.assertEqual((res["valid"], res["reason"]), (False, reason))
        self.assertTrue(self.valid("LIN-4", "v1", "H1")["valid"])

    def test_record_cannot_roll_back_a_moved_spec_or_clear_the_qa_head(self):
        decisions.record("LIN-5", "ok", "v1", worktree=self.wt, post_linear=False)
        decisions.record_qa_head("LIN-5", "H1")
        decisions.record("LIN-5", "more", "v1", worktree=self.wt, post_linear=False)  # no head given
        self.assertEqual(linear_bridge.get_ticket("LIN-5")["qa_head"], "H1")
        decisions.update_spec("LIN-5", "v2")
        with self.assertRaisesRegex(ValueError, "spec moved to v2"):
            decisions.record("LIN-5", "old", "v1", worktree=self.wt, post_linear=False)
        self.assertEqual(linear_bridge.get_ticket("LIN-5")["spec_sha"], "v2")

    def test_spec_change_voids_the_approval_and_the_queue_stops_offering_the_ticket(self):
        decisions.record("LIN-6", "ok", "v1", worktree=self.wt, post_linear=False)
        self.assertEqual(linear_bridge.get_ticket("LIN-6")["state"], "spec_approved")
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-6")
        changed = decisions.update_spec("LIN-6", "v2")
        self.assertTrue(changed["changed"])
        ticket = linear_bridge.get_ticket("LIN-6")
        self.assertEqual((ticket["state"], ticket["waiting_decision"]), ("spec_waiting", True))
        self.assertIsNone(queue.next_ticket())
        self.assertEqual(self.valid("LIN-6", "v1")["reason"], "spec_sha_changed")
        self.assertEqual(self.valid("LIN-6", "v2")["reason"], "spec_sha_changed")
        self.assertFalse(decisions.update_spec("LIN-6", "v2")["changed"])  # idempotent

        # A fresh decision on the new spec releases it.
        decisions.record("LIN-6", "ok v2", "v2", worktree=self.wt, post_linear=False)
        self.assertEqual(linear_bridge.get_ticket("LIN-6")["state"], "spec_approved")
        self.assertTrue(self.valid("LIN-6", "v2")["valid"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-6")

    @patch("ah.notify._desktop", return_value=True)
    def test_rejected_answer_releases_the_queue_and_a_new_version_gets_a_new_question(self, _d):
        q1 = questions.ask("LIN-7", "Badge?", "No", spec_sha="v1")
        self.assertIsNone(queue.next_ticket())
        decisions.update_spec("LIN-7", "v2")                   # closes the v1 question as stale
        self.assertEqual(questions.list_questions("LIN-7"), [])
        ticket = linear_bridge.get_ticket("LIN-7")
        self.assertEqual((ticket["state"], ticket["waiting_decision"]), ("idea", False))
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-7")

        q2 = questions.ask("LIN-7", "Badge?", "No")            # identical wording, new version
        self.assertFalse(q2["duplicate"])
        self.assertNotEqual(q2["id"], q1["id"])
        self.assertEqual((q2["status"], q2["spec_sha"]), ("open", "v2"))
        self.assertTrue(questions.ask("LIN-7", "Badge?", "No")["duplicate"])  # same version: deduplicated
        self.assertEqual(len(questions.list_questions("LIN-7")), 1)
        self.assertIsNone(queue.next_ticket())

        res = questions.answer(q1["id"], "Yes", worktree=self.wt, post_linear=False)  # answers the old one
        self.assertEqual((res["stale"], res["reason"]), (True, "late_answer_spec_changed"))
        self.assertTrue(linear_bridge.get_ticket("LIN-7")["waiting_decision"])  # v2 question still open

    @patch("ah.notify._desktop", return_value=True)
    def test_head_rejection_recomputes_state_and_frees_the_queue(self, _d):
        q = questions.ask("LIN-8", "Border?", "Yes", spec_sha="v1", qa_head=self.head1)
        self.assertIsNone(queue.next_ticket())
        res = questions.answer(q["id"], "Keep", head="other", worktree=self.wt, post_linear=False)
        self.assertEqual(res["reason"], "late_answer_head_changed")
        self.assertFalse(linear_bridge.get_ticket("LIN-8")["waiting_decision"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-8")
        with self.assertRaisesRegex(ValueError, "dedupe_key"):
            questions.ask("LIN-8", "Border?", "Yes", spec_sha="v1", qa_head=self.head1, dedupe_key=q["dedupe_key"])

    @patch("ah.notify._desktop", return_value=True)
    def test_refused_decision_file_publishes_nothing_and_can_be_retried(self, _d):
        q = questions.ask("LIN-9", "Badge?", "No", spec_sha="v1")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.wt / ".ai").symlink_to(elsewhere)
        with self.assertRaisesRegex(ValueError, "symlink"):
            questions.answer(q["id"], "Yes", worktree=self.wt)           # posts to Linear when it can
        self.assertEqual(self.linear_calls(), [])                         # refused before any comment
        self.assertEqual(decisions.list_decisions("LIN-9"), [])
        self.assertEqual([x["status"] for x in questions.list_questions("LIN-9", include_closed=True)], ["open"])
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertIsNone(queue.next_ticket())                            # not offered, not approved
        self.assertEqual(linear_bridge.get_ticket("LIN-9")["state"], "spec_waiting")

        (self.wt / ".ai").unlink()
        ok = questions.answer(q["id"], "Yes", worktree=self.wt)           # safe retry
        self.assertFalse(ok["stale"])
        self.assertTrue(self.valid("LIN-9", "v1")["valid"])
        self.assertEqual(queue.next_ticket()["linear_id"], "LIN-9")
        self.assertEqual(len(self.linear_calls()), 1)

    @patch("ah.notify._desktop", return_value=True)
    def test_a_failing_file_write_rolls_the_whole_decision_back(self, _d):
        q = questions.ask("LIN-10", "Badge?", "No", spec_sha="v1")
        with patch.object(decisions, "_write_decision_file", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                questions.answer(q["id"], "Yes", worktree=self.wt, post_linear=False)
        self.assertEqual(decisions.list_decisions("LIN-10"), [])
        self.assertEqual([x["status"] for x in questions.list_questions("LIN-10", include_closed=True)], ["open"])
        self.assertFalse(self.valid("LIN-10", "v1")["valid"])
        self.assertIsNone(queue.next_ticket())
        self.assertFalse(questions.answer(q["id"], "Yes", worktree=self.wt, post_linear=False)["stale"])
