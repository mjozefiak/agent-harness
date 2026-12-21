import os
import subprocess
from unittest.mock import patch

from ah import config, state, worktree
from support import IsolatedTest


class WorktreeTests(IsolatedTest):
    def setUp(self):
        super().setUp()
        self.checkout = self.root / "main"
        self.checkout.mkdir()
        self.base = self.root / "worktrees"
        self.base.mkdir()
        cfg = config.load()
        cfg["repos"]["lintel"].update(checkout=str(self.checkout), worktree_base=str(self.base))
        cfg_patch = patch.object(worktree.config, "load", return_value=cfg)
        cfg_patch.start()
        self.addCleanup(cfg_patch.stop)
        self.state_root = self.root / "state"
        env = patch.dict(os.environ, AH_STATE_DIR=str(self.state_root))
        env.start()
        self.addCleanup(env.stop)

    def git(self, argv, **kwargs):
        output = "abcd1234\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

    def test_create_resolves_base_updates_submodules_and_registers_branch(self):
        with patch.object(worktree.subprocess, "run", side_effect=self.git) as run:
            target = worktree.new("lintel", "feature/topic", base="origin/integration")
        self.assertEqual(target, self.base / "feature/topic")
        self.assertIn("origin/integration^{commit}", run.call_args_list[1].args[0])
        self.assertEqual(run.call_args_list[2].args[0][3:],
                         ["worktree", "add", "-b", "feature/topic", "--", str(target), "abcd1234"])
        self.assertEqual(run.call_args_list[3].args[0][3:], ["submodule", "update", "--init", "--recursive"])
        with state.transaction() as db:
            row = db.execute("SELECT * FROM worktrees JOIN runs USING(run_id)").fetchone()
        self.assertEqual((row["path"], row["branch"], row["task_id"]), (str(target), "feature/topic", "feature/topic"))

    def test_existing_paths_and_symlink_escapes_are_refused(self):
        (self.base / "taken").mkdir()
        (self.base / "redirect").symlink_to(self.checkout, target_is_directory=True)
        (self.base / "dangling").symlink_to(self.root / "missing", target_is_directory=True)
        with patch.object(worktree.subprocess, "run") as git:
            for branch in ("taken", "../main", "redirect/new", "dangling"):
                with self.subTest(branch=branch), self.assertRaises(worktree.WorktreeError):
                    worktree.new("lintel", branch)
        git.assert_not_called()

    def test_existing_run_ownership(self):
        other = state.create_run("task", "lintel-web")
        owner = state.create_run("task", "lintel")
        with patch.object(worktree.subprocess, "run", side_effect=self.git) as git:
            with self.assertRaisesRegex(worktree.WorktreeError, "does not own"):
                worktree.new("lintel", "branch", run_id=other)
            self.assertFalse(any("worktree" in call.args[0] for call in git.call_args_list))
            worktree.new("lintel", "branch", run_id=owner)
            with self.assertRaisesRegex(worktree.WorktreeError, "already has an owner"):
                worktree.new("lintel", "other", run_id=owner)
        with state.transaction() as db:
            row = db.execute("SELECT run_id FROM worktrees").fetchone()
        self.assertEqual(row["run_id"], owner)

    def test_failed_submodule_setup_has_recovery_path_and_no_owned_tree(self):
        def git(argv, **kwargs):
            if "submodule" in argv:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="SECRET")
            return self.git(argv, **kwargs)

        with patch.object(worktree.subprocess, "run", side_effect=git):
            with self.assertRaisesRegex(worktree.WorktreeError, "Inspect .*topic") as error:
                worktree.new("lintel", "topic")
        self.assertNotIn("SECRET", str(error.exception))
        with state.transaction() as db:
            self.assertIsNone(db.execute("SELECT path FROM worktrees").fetchone())
