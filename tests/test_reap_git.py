"""`ah reap` and `ah disk` against a real Git: temporary repositories with a real submodule.

The mocked tests in test_reap.py cannot catch an invalid Git invocation (the `HEAD` ambiguity
that made every submodule worktree fail with exit 128), so nothing here is mocked except the
`gh` lookup, which is never reached because the runs are closed."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from ah import paths, reap, state, worktree
from support import APPLY_DISABLED, HcTest, apply_disabled

GIT = shutil.which("git")


def git(cwd, *args, check=True):
    proc = subprocess.run([GIT, "-C", str(cwd), *args], capture_output=True, text=True)
    if check and proc.returncode:
        raise AssertionError(f"git {args} failed in {cwd}: {proc.stderr}")
    return proc.stdout.strip()


class RealGit(HcTest):
    def setUp(self):
        super().setUp()
        # Worktrees may not live inside the state directory, so the repositories get their own.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name).resolve()
        home = self.tree / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Tester\n\temail = tester@example.invalid\n"
            "[protocol \"file\"]\n\tallow = always\n[init]\n\tdefaultBranch = main\n"
            "[commit]\n\tgpgsign = false\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
        self.enterContext(patch.dict(os.environ, env, clear=True))

        lib = self.tree / "lib-origin"
        self.make_repo(lib, {"HEAD": "a tracked file that is not a ref\n", "lib.txt": "lib\n"})
        app_seed = self.tree / "app-seed"
        self.make_repo(app_seed, {"README.md": "app\n"})
        git(app_seed, "submodule", "add", str(lib), "libs/lib")
        git(app_seed, "commit", "-qm", "add submodule")
        self.origin = self.tree / "app-origin.git"
        git(self.tree, "clone", "-q", "--bare", str(app_seed), str(self.origin))
        self.checkout = self.tree / "checkout"
        git(self.tree, "clone", "-q", str(self.origin), str(self.checkout))
        self.base = self.tree / "worktrees"
        self.local_config(f'[repos.lintel]\ncheckout="{self.checkout}"\nworktree_base="{self.base}"\n'
                          "submodules=true\n")

    def make_repo(self, path, files):
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        for name, text in files.items():
            (path / name).write_text(text)
        git(path, "add", "-A")
        git(path, "commit", "-qm", "seed")

    def new_worktree(self, branch="ticket", *, closed=True):
        path = worktree.new("lintel", branch)
        git(path, "push", "-q", "-u", "origin", branch)
        if closed:
            with state.transaction() as db:
                db.execute("UPDATE runs SET status='closed'")
        return path

    def modules(self, path):
        return Path(git(path, "rev-parse", "--absolute-git-dir")) / "modules" / "libs" / "lib"

    def item(self):
        item, = reap.plan()
        return item


class RealGitReapTests(RealGit):
    @apply_disabled
    def test_a_clean_pushed_worktree_with_an_initialized_submodule_is_safe_and_removed(self):
        path = self.new_worktree()
        self.assertTrue((path / "libs/lib/lib.txt").is_file())
        item = self.item()
        self.assertTrue(item["safe"], item)
        result, = reap.apply([item])
        self.assertEqual((result["result"], result["reason"]), ("applied", "run closed"), result)
        self.assertFalse(path.exists())
        self.assertEqual(reap.owned_worktrees(), [])
        self.assertIn("refs/heads/ticket", git(self.checkout, "branch", "--list", "--format=%(refname)"))
        # Moved, not deleted: the worktree and its Git directory, submodule repository included.
        trashed, = (paths.trash() / state.now()[:10]).iterdir()
        self.assertTrue((trashed / "tree/libs/lib/lib.txt").is_file())
        self.assertTrue((trashed / "gitdir/modules/libs/lib/objects").is_dir())
        self.assertNotIn(str(path), git(self.checkout, "worktree", "list", "--porcelain"))

    @apply_disabled
    def test_a_file_that_appears_in_the_submodule_after_the_checks_moves_with_it(self):
        path = self.new_worktree()
        moved = reap._to_trash

        def late(*args, **kwargs):
            (path / "libs/lib/later.txt").write_text("written after the last check\n")
            return moved(*args, **kwargs)

        with patch.object(reap, "_to_trash", late):
            result, = reap.apply([self.item()])
        self.assertEqual(result["result"], "applied", result)
        trashed, = (paths.trash() / state.now()[:10]).iterdir()
        self.assertEqual((trashed / "tree/libs/lib/later.txt").read_text(), "written after the last check\n")

    @apply_disabled
    def test_a_trashed_worktree_can_be_restored(self):
        path = self.new_worktree()
        git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
        self.assertEqual(reap.apply([self.item()])[0]["result"], "applied")
        trashed, = (paths.trash() / state.now()[:10]).iterdir()
        os.rename(trashed / "tree", path)
        os.rename(trashed / "gitdir", git_dir)
        git(self.checkout, "worktree", "repair", str(path))
        self.assertEqual(git(path, "status", "--porcelain"), "")
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "HEAD"), "ticket")

    @apply_disabled
    def test_a_deinitialized_submodule_is_checked_and_removed(self):
        path = self.new_worktree()
        git(path, "submodule", "deinit", "-q", "--all")
        self.assertTrue(self.modules(path).is_dir())
        item = self.item()
        self.assertTrue(item["safe"], item)
        self.assertEqual(reap.apply([item])[0]["result"], "applied")
        self.assertFalse(path.exists())

    @apply_disabled
    def test_work_that_exists_only_in_the_submodule_repository_keeps_the_worktree(self):
        cases = {
            "side branch": lambda lib: (git(lib, "switch", "-q", "-c", "side"), self.commit(lib), git(lib, "switch", "-q", "--detach", "origin/main")),
            "detached commit": lambda lib: (git(lib, "switch", "-q", "--detach"), self.commit(lib)),
            "local tag": lambda lib: (self.commit(lib), git(lib, "tag", "keep-me"), git(lib, "switch", "-q", "--detach", "origin/main")),
            "stash": lambda lib: ((lib / "lib.txt").write_text("changed\n"), git(lib, "stash", "push", "-q")),
            # Only the reflog still reaches it, and the parent worktree is clean again.
            "reflog only": lambda lib: (git(lib, "switch", "-q", "--detach"), self.commit(lib), git(lib, "switch", "-q", "--detach", "origin/main")),
        }
        for name, make in cases.items():
            for deinit in (False, True):
                with self.subTest(case=name, deinitialized=deinit):
                    path = self.new_worktree("t-" + name.replace(" ", "-") + ("-d" if deinit else ""))
                    make(path / "libs/lib")
                    if deinit:
                        git(path, "submodule", "deinit", "-q", "--force", "--all")
                    item = self.item() if len(reap.owned_worktrees()) == 1 else next(
                        i for i in reap.plan() if i["path"] == str(path))
                    self.assertFalse(item["safe"], item)
                    # A moved submodule HEAD already makes the parent worktree dirty.
                    moved = name == "detached commit" and not deinit
                    self.assertIn("uncommitted" if moved else "unpushed", item["reason"])
                    result = reap.apply([dict(item, safe=True)])[0]
                    self.assertEqual(result["result"], "skipped", result)
                    self.assertTrue(path.is_dir())
                    self.assertTrue(self.modules(path).is_dir())
                    self.retire(path)

    def commit(self, lib):
        (lib / "new.txt").write_text(os.urandom(4).hex())
        git(lib, "add", "-A")
        git(lib, "commit", "-qm", "local work")

    def retire(self, path):
        """Forget a worktree this test deliberately left, so the next case sees only its own."""
        with state.transaction() as db:
            db.execute("UPDATE worktrees SET removed=? WHERE path=?", (state.now(), str(path)))

    def test_a_published_submodule_commit_does_not_block_removal(self):
        path = self.new_worktree()
        lib = path / "libs/lib"
        git(lib, "switch", "-q", "-c", "feature")
        self.commit(lib)
        git(lib, "push", "-q", "origin", "feature")
        git(lib, "switch", "-q", "--detach", "origin/main")
        git(path, "submodule", "deinit", "-q", "--force", "--all")
        item = self.item()
        self.assertTrue(item["safe"], item)

    def test_dirty_or_unpushed_main_work_is_still_refused(self):
        path = self.new_worktree()
        (path / "scratch.txt").write_text("x")
        self.assertIn("uncommitted", self.item()["reason"])
        (path / "scratch.txt").unlink()
        git(path, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "unpushed")
        self.assertIn("unpushed", self.item()["reason"])
