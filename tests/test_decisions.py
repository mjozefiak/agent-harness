import contextlib
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from ah import cli, decisions, questions, state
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

        # Subsequent validity check against either spec SHA rejects the stale approval.
        v_new = decisions.validate("LIN-42", spec_sha="spec-sha-v2")
        self.assertFalse(v_new["valid"])
        self.assertEqual(v_new["reason"], "late_answer_spec_changed")
        v_old = decisions.validate("LIN-42", spec_sha="spec-sha-v1")
        self.assertFalse(v_old["valid"])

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
