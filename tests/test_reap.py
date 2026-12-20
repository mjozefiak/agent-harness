import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ah import paths, reap, state
from support import IsolatedTest
from test_done import attempt
from test_wait import terminal


class ReapFixture(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.checkout = self.root / "main checkout"
        self.checkout.mkdir()
        self.base = self.root / "worktrees"
        self.base.mkdir()
        (self.root / "ah-local.toml").write_text(
            f'[repos.lintel]\ncheckout="{self.checkout}"\nworktree_base="{self.base}"\n')
        self.registrations = {}
        self.path, self.run_id = self.worktree("ticket")
        self.git_dir = self.checkout / ".git" / "worktrees" / "ticket"
        self.git_dir.mkdir(parents=True)
        self.dirty = ""
        self.upstream = "refs/remotes/origin/ticket\n"
        self.unpushed = ""
        self.tracked_cache = ""
        self.submodule = ""
        self.removal_code = 0
        self.shared_submodule_config = False
        self.tip = "a" * 40
        self.base_tip = "b" * 40
        self.ancestor = False
        self.merged = []

        self.external = self.enterContext(patch("ah.reap.subprocess.run", side_effect=self.git))
        self.inventory = self.enterContext(patch("ah.reap.terminals", return_value=[]))

    def worktree(self, name):
        path = self.base / name
        path.mkdir()
        run_id = state.create_run("LIN-1", "lintel")
        with state.transaction() as db:
            db.execute("UPDATE runs SET status='closed' WHERE run_id=?", (run_id,))
            db.execute("""INSERT INTO worktrees (path, repo, branch, run_id, created)
                          VALUES (?, 'lintel', ?, ?, ?)""", (str(path), name, run_id, state.now()))
        self.registrations[path] = name
        return path, run_id

    def git(self, command, **kwargs):
        if command[0] == "gh":
            self.assertIn("--state", command)
            self.assertIn("merged", command)
            return subprocess.CompletedProcess(command, 0, json.dumps(self.merged), "")
        self.assertEqual(command[:3], ["git", "--no-optional-locks", "-C"])
        args = tuple(command[4:])
        code = 0
        if args == ("worktree", "list", "--porcelain", "-z"):
            stdout = f"worktree {self.checkout}\0branch refs/heads/main\0\0"
            stdout += "".join(f"worktree {path}\0branch refs/heads/{name}\0\0"
                              for path, name in self.registrations.items())
        elif args[0] == "status":
            stdout = self.dirty
        elif args == ("rev-parse", "--symbolic-full-name", "@{u}"):
            stdout = self.upstream
            code = 0 if self.upstream else 128
        elif args[0] == "rev-list":
            stdout = self.unpushed
        elif args == ("ls-files", "--stage", "-z"):
            stdout = self.submodule
        elif args == ("ls-files", "-z", "--", ".build"):
            stdout = self.tracked_cache
        elif args == ("rev-parse", "--absolute-git-dir"):
            stdout = str(self.git_dir) + "\n"
        elif args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
            stdout = str(self.checkout / ".git") + "\n"
        elif args == ("rev-parse", "--verify", "HEAD"):
            stdout = self.tip + "\n"
        elif args == ("rev-parse", "--verify", "refs/remotes/origin/main"):
            stdout = self.base_tip + "\n"
        elif args == ("merge-base", "--is-ancestor", self.tip, self.base_tip):
            stdout = ""
            code = 0 if self.ancestor else 1
        elif args[:2] == ("submodule", "deinit"):
            self.assertEqual(args, ("submodule", "deinit", "--all"))
            (self.path / "child" / ".git").unlink()
            stdout = ""
        elif args[0:2] == ("config", "--local"):
            code = 0 if self.shared_submodule_config else 1
            stdout = "submodule.child.url\n" if self.shared_submodule_config else ""
        elif args[:2] == ("worktree", "remove"):
            self.assertEqual(args, ("worktree", "remove", "--", str(self.path)))
            self.assertFalse((self.git_dir / "modules").exists())
            stdout = ""
            code = self.removal_code
        else:
            self.fail(f"unexpected Git operation: {args}")
        return subprocess.CompletedProcess(command, code, stdout, "")


class ReapTests(ReapFixture):
    def test_dry_run_does_not_create_schema_or_take_write_transaction(self):
        with patch.dict(os.environ, AH_STATE_DIR=str(self.root / "empty")):
            self.assertEqual(reap.plan(), [])
            self.assertFalse(paths.database().exists())
        with patch("ah.reap.state.transaction", side_effect=AssertionError("dry run wrote state")):
            item, = reap.plan()
        self.assertTrue(item["safe"])

    def test_requires_upstream_pushed_clean_and_inactive(self):
        self.upstream = ""
        self.assertIn("upstream", reap.plan()[0]["reason"])
        self.upstream = "refs/remotes/origin/ticket\n"
        self.unpushed = "1234\n"
        self.assertIn("unpushed", reap.plan()[0]["reason"])
        self.unpushed = ""
        self.dirty = "?? file\n"
        self.assertIn("uncommitted", reap.plan()[0]["reason"])
        self.dirty = ""
        self.inventory.return_value = [{"address": "t7", "state": "live", "cwd": str(self.checkout),
                                        "foreground": {"cwd": str(self.path / "dir")}}]
        self.assertIn("live hc", reap.plan()[0]["reason"])

    def test_hc_failure_and_unowned_or_protected_paths_are_not_eligible(self):
        self.inventory.side_effect = reap.HcError("no inventory")
        self.assertFalse(reap.plan()[0]["safe"])
        self.inventory.side_effect = None
        self.registrations[self.path] = "different"
        self.assertIn("branch changed", reap.plan()[0]["reason"])
        forged = dict(action="remove-worktree", path=str(self.checkout), run_id=self.run_id, safe=True)
        self.assertEqual(reap.apply([forged])[0]["result"], "skipped")

    def test_apply_rechecks_state_and_records_removal(self):
        plan = reap.plan()
        self.unpushed = "1234\n"
        self.assertEqual(reap.apply(plan)[0]["result"], "skipped")
        self.unpushed = ""
        result, = reap.apply(plan)
        self.assertEqual(result["result"], "applied")
        self.assertEqual(reap.owned_worktrees(), [])

    def test_open_run_needs_ancestry_or_exact_merged_pr_tip(self):
        with state.transaction() as db:
            db.execute("UPDATE runs SET status='active' WHERE run_id=?", (self.run_id,))
        self.merged = [{"headRefOid": "c" * 40}]
        self.assertIn("merge unverified", reap.plan()[0]["reason"])
        self.merged = [{"headRefOid": self.tip}]
        self.assertTrue(reap.plan()[0]["safe"])
        self.ancestor = True
        self.merged = []
        self.assertIn("origin/main", reap.plan()[0]["reason"])
        self.base_tip = self.tip
        self.assertFalse(reap.plan()[0]["safe"])

    @patch("ah.reap.hc")
    def test_terminals_need_own_label_and_report_retention(self, hc):
        ended = attempt(self.root)
        old_report = attempt(self.root)
        recent_report = attempt(self.root)
        state.mark_status(ended, "failed")
        state.mark_status(old_report, "reported")
        state.mark_status(recent_report, "reported")
        with state.transaction() as db:
            past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            db.execute("UPDATE attempts SET t_end=? WHERE attempt_id=?", (past, old_report))
        old = terminal(old_report, "t30")
        finished = dict(old, state="finished")
        foreign = dict(terminal("unowned", "t2"), cwd=str(self.root),
                       foreground={"cwd": str(self.root)})
        recent = dict(terminal(recent_report, "t13"), cwd=str(self.root),
                      foreground={"cwd": str(self.root)})
        current = [foreign, recent, dict(old, cwd=str(self.root), foreground={"cwd": str(self.root)})]
        self.inventory.return_value = current
        plan = [item for item in reap.plan() if item["action"] == "close-terminal"]
        self.assertEqual(len(plan), 2)
        self.assertFalse(next(item for item in plan if item["attempt_id"] == ended)["safe"])
        self.inventory.side_effect = [current, [foreign, recent, finished]]
        results = reap.apply(plan)
        self.assertEqual({item["result"] for item in results}, {"applied", "skipped"})
        self.assertEqual([call.args for call in hc.call_args_list], [("kill", "t30"), ("rm", "t30")])

    def test_submodule_deinit_preserves_metadata_without_force(self):
        self.submodule = "160000 1234 0\tchild\0"
        child = self.path / "child"
        child.mkdir()
        (child / ".git").write_text("gitdir: something")
        modules = self.git_dir / "modules"
        modules.mkdir()
        (modules / "retained").touch()
        result, = reap.apply(reap.plan())
        self.assertEqual(result["result"], "applied")
        archives = list((self.checkout / ".git").glob("ah-reaped-submodules-*"))
        self.assertEqual(len(archives), 1)
        self.assertTrue((archives[0] / "modules" / "retained").exists())
        commands = [call.args[0][4:] for call in self.external.call_args_list]
        self.assertIn(["submodule", "deinit", "--all"], commands)
        self.assertFalse(any("--force" in cmd for cmd in commands))

    def test_submodule_restored_on_failed_removal_with_shared_config(self):
        self.submodule = "160000 1234 0\tchild\0"
        child = self.path / "child"
        child.mkdir()
        (child / ".git").write_text("gitdir: something")
        modules = self.git_dir / "modules"
        modules.mkdir()
        self.shared_submodule_config = True
        self.removal_code = 128
        result, = reap.apply(reap.plan())
        self.assertEqual(result["result"], "error")
        self.assertTrue((child / ".git").exists())
        self.assertTrue(modules.exists())
        self.assertEqual(len(reap.owned_worktrees()), 1)
