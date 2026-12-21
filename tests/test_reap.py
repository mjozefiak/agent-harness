import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ah import cli, disk, paths, reap, state
from support import APPLY_DISABLED, HcTest, apply_disabled
from test_done import attempt


class ReapFixture(HcTest):
    def setUp(self):
        super().setUp()
        self.checkout = self.root / "main checkout"
        self.checkout.mkdir()
        self.base = self.root / "worktrees"
        self.base.mkdir()
        self.local_config(f'[repos.lintel]\ncheckout="{self.checkout}"\nworktree_base="{self.base}"\n')
        self.registrations = {}
        self.git_dirs = {}
        self.path, self.run_id = self.worktree("ticket")
        self.git_dir = self.checkout / ".git" / "worktrees" / "ticket"
        self.git_dir.mkdir(parents=True)
        self.dirty = ""
        self.upstream = "refs/remotes/origin/ticket\n"
        self.unpushed = ""
        self.tracked_cache = ""
        self.submodule = ""
        self.shared_submodule_config = False
        self.tip = "a" * 40
        self.base_tip = "b" * 40
        self.ancestor = False
        self.merged = []

        self.real_run = subprocess.run
        self.shared_config_origin = None
        self.unpushed_submodule = ""
        self.local_refs = {}
        self.external = self.enterContext(patch("ah.reap.subprocess.run", side_effect=self.git))

    def worktree(self, name):
        path = self.base / name
        path.mkdir()
        run_id = state.create_run("LIN-1", "lintel")
        with state.transaction() as db:
            db.execute("UPDATE runs SET status='closed' WHERE run_id=?", (run_id,))
            db.execute("""INSERT INTO worktrees (path, repo, branch, run_id, created)
                          VALUES (?, 'lintel', ?, ?, ?)""", (str(path), name, run_id, state.now()))
        self.registrations[path] = name
        self.git_dirs[str(path)] = self.checkout / ".git" / "worktrees" / name
        if name != "ticket":
            self.git_dirs[str(path)].mkdir(parents=True)
        return path, run_id

    def git(self, command, **kwargs):
        if command[0] == str(self.hc.dir / "hc"):  # the fake hc is real code under test
            return self.real_run(command, **kwargs)
        if command[0] == "gh":
            self.assertIn("--state", command)
            self.assertIn("merged", command)
            return subprocess.CompletedProcess(command, 0, json.dumps(self.merged), "")
        self.assertEqual(command[:3], ["git", "--no-optional-locks", "-C"])
        args = tuple(command[4:])
        code = 0
        if args[:2] == ("--git-dir=.", "--work-tree=."):
            args = args[2:]
        if args == ("worktree", "list", "--porcelain", "-z"):
            stdout = f"worktree {self.checkout}\0branch refs/heads/main\0\0"
            stdout += "".join(f"worktree {path}\0branch refs/heads/{name}\0\0"
                              for path, name in self.registrations.items())
        elif args[0] == "status":
            stdout = self.dirty
        elif args == ("rev-parse", "--symbolic-full-name", "@{u}"):
            stdout = self.upstream
            code = 0 if self.upstream else 128
        elif args[0] == "rev-list" and "--all" in args:
            self.assertEqual(args[2:], ("HEAD", "--all", "--reflog", "--not", "--remotes", "--"))
            stdout = self.local_refs.get(command[3], self.unpushed_submodule)
        elif args[0] == "rev-list":
            self.assertEqual(args, ("rev-list", "--max-count=1", "@{u}..HEAD", "--"))
            stdout = self.unpushed
        elif args == ("remote",):
            stdout = "origin\n"
        elif args == ("rev-parse", "--verify", "--quiet", "refs/stash"):
            stdout, code = "", 1
        elif args == ("ls-files", "--stage", "-z"):
            stdout = self.submodule if command[3] == str(self.path) else ""
        elif args == ("ls-files", "-z", "--", ".build"):
            stdout = self.tracked_cache
        elif args == ("rev-parse", "--absolute-git-dir"):
            stdout = str(self.git_dirs[command[3]]) + "\n"
        elif args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
            stdout = str(self.checkout / ".git") + "\n"
        elif args == ("rev-parse", "--verify", "HEAD"):
            stdout = self.tip + "\n"
        elif args == ("rev-parse", "--verify", "refs/remotes/origin/main"):
            stdout = self.base_tip + "\n"
        elif args == ("merge-base", "--is-ancestor", self.tip, self.base_tip):
            stdout = ""
            code = 0 if self.ancestor else 1
        elif args[:2] == ("config", "--show-origin"):
            origin = (self.git_dir / "config.worktree") if not self.shared_submodule_config \
                else (self.checkout / ".git" / "config")
            stdout = f"file:{origin}\tsubmodule.child.url\n"
        elif args[:2] in (("worktree", "remove"), ("worktree", "prune"), ("submodule", "deinit")):
            self.fail(f"cleanup must never delete or prune: {args}")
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
        self.hc.add("t7", cwd=str(self.checkout), foreground_cwd=str(self.path / "dir"))
        self.assertIn("live hc", reap.plan()[0]["reason"])

    def test_hc_failure_and_unowned_or_protected_paths_are_not_eligible(self):
        self.hc.set(down=True)
        self.assertFalse(reap.plan()[0]["safe"])
        self.hc.set(down=False)
        self.registrations[self.path] = "different"
        self.assertIn("branch changed", reap.plan()[0]["reason"])
        forged = dict(action="remove-worktree", path=str(self.checkout), run_id=self.run_id, safe=True)
        self.skipTest(APPLY_DISABLED)
        self.assertEqual(reap.apply([forged])[0]["result"], "skipped")

    @apply_disabled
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

    def test_terminals_need_own_label_and_report_retention(self):
        ended = attempt(self.root, terminal="t11")
        old_report = attempt(self.root, terminal="t30")
        recent_report = attempt(self.root, terminal="t13")
        state.mark_status(ended, "failed")
        state.mark_status(old_report, "reported")
        state.mark_status(recent_report, "reported")
        with state.transaction() as db:
            past = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            db.execute("UPDATE attempts SET t_end=? WHERE attempt_id=?", (past, old_report))
        self.hc.add("t30", attempt=old_report, cwd=str(self.root))
        self.hc.add("t2", attempt="unowned", cwd=str(self.root))
        self.hc.add("t13", attempt=recent_report, cwd=str(self.root))
        plan = [item for item in reap.plan() if item["action"] == "close-terminal"]
        self.assertEqual(len(plan), 2)  # the failed one and the old report; the recent report is kept
        self.assertFalse(next(item for item in plan if item["attempt_id"] == ended)["safe"])
        self.assertTrue(next(item for item in plan if item["attempt_id"] == old_report)["safe"])
        self.skipTest(APPLY_DISABLED)
        results = reap.apply(plan)
        self.assertEqual({item["result"] for item in results}, {"applied", "skipped"})
        self.assertEqual([c[:2] for c in self.hc.calls if c[0] in ("kill", "rm")],
                         [["kill", "t30"], ["rm", "t30"]])
        self.assertEqual(sorted(self.hc.terminals), ["t13", "t2"])

    def test_a_terminal_recorded_for_someone_else_is_never_closed(self):
        mine = attempt(self.root, terminal="t30")
        state.mark_status(mine, "failed")
        self.hc.add("t30", attempt="another-attempt", cwd=str(self.root))
        item, = [i for i in reap.plan() if i["action"] == "close-terminal"]
        self.assertFalse(item["safe"])
        self.assertIn("no owned terminal", item["reason"])

    def test_planning_reads_each_terminal_once_and_tolerates_foreign_terminals_vanishing(self):
        for i in range(6):
            self.hc.add(f"t{50 + i}", cwd=str(self.root))
        before = len(self.hc.called("get"))
        self.assertTrue(reap.plan()[0]["safe"])
        gets = [c for c in self.hc.called("get")][before:]
        self.assertEqual(len(gets), len({tuple(c) for c in gets}))  # no repeats
        # A terminal that closes between `ls` and `get` is not an error.
        real = reap.Terminals.detail

        def vanishing(view, address, timeout=10):
            if address == "t50":
                return None
            return real(view, address, timeout)

        with patch.object(reap.Terminals, "detail", vanishing):
            self.assertTrue(reap.plan()[0]["safe"])

    def module_repo(self, path):
        (path / "objects").mkdir(parents=True)
        (path / "refs").mkdir()
        (path / "HEAD").write_text("ref: refs/heads/main")
        return path

    @apply_disabled
    def test_apply_reads_hc_afresh_for_every_worktree_after_its_slow_lookups(self):
        self.worktree("other")
        for i in range(3):
            self.hc.add(f"t{i}", cwd=str(self.root))
        plan = reap.plan()
        before = len(self.hc.called("get"))
        self.assertEqual([r["result"] for r in reap.apply(plan)], ["applied", "applied"])
        # Two snapshots per worktree, three terminals each; nothing is carried over to the next worktree.
        self.assertEqual(len(self.hc.called("get")) - before, 12)

    @apply_disabled
    def test_every_worktree_gets_a_final_hc_read_after_the_pr_lookup_and_before_its_removal(self):
        self.worktree("other")
        with state.transaction() as db:
            db.execute("UPDATE runs SET status='active'")
        self.merged = [{"headRefOid": self.tip}]  # makes every worktree do the network lookup
        plan = reap.plan()
        events = []
        recorded = self.external.side_effect

        def record(command, **kwargs):
            if command[0] == str(self.hc.dir / "hc"):
                events.append(f"hc {command[1]}")
            elif command[0] == "gh":
                events.append("gh")
            return recorded(command, **kwargs)

        self.external.side_effect = record
        moved = reap._to_trash

        def move(*args, **kwargs):
            events.append("remove")
            return moved(*args, **kwargs)

        self.enterContext(patch.object(reap, "_to_trash", move))
        self.assertEqual([r["result"] for r in reap.apply(plan)], ["applied", "applied"])
        removals = [i for i, event in enumerate(events) if event == "remove"]
        self.assertEqual(len(removals), 2)
        previous = -1
        for index in removals:
            before = events[previous + 1:index]
            last_read = max(i for i, event in enumerate(before) if event == "hc ls")
            self.assertNotIn("gh", before[last_read:])  # nothing slow between the last look and the removal
            self.assertIn("gh", before[:last_read])     # and that look is itself after the lookup
            previous = index

    def test_deinitialized_and_nested_local_refs_prevent_any_deletion(self):
        child, modules = self.make_submodule()
        other = self.module_repo(modules / "libs" / "other")
        nested = self.module_repo(other / "modules" / "nested")
        plan = reap.plan()
        self.assertTrue(plan[0]["safe"])
        for repo in (other, nested):
            self.local_refs = {str(repo): "unpublished-tag-tip"}
            self.assertIn("unpushed", reap.plan()[0]["reason"])
            self.skipTest(APPLY_DISABLED)
            self.assertEqual(reap.apply(plan)[0]["result"], "skipped")
            self.assertTrue((child / "Sources").exists())
            self.assertTrue(nested.exists())

    def test_deinitialized_repository_without_any_checkout_is_checked(self):
        repo = self.module_repo(self.git_dir / "modules" / "old")
        self.local_refs[str(repo)] = "local-only"
        self.assertIn("unpushed", reap.plan()[0]["reason"])
        self.assertTrue(repo.is_dir())

    def test_unknown_module_store_content_stops_cleanup(self):
        child, modules = self.make_submodule()
        (modules / "unknown").touch()
        self.assertFalse(reap.plan()[0]["safe"])
        self.assertTrue(child.exists())

    def make_submodule(self):
        self.submodule = "160000 1234 0\tchild\0"
        child = self.path / "child"
        child.mkdir()
        (child / ".git").write_text("gitdir: something")
        (child / "Sources").mkdir()
        modules = self.git_dir / "modules"
        modules.mkdir()
        self.module_repo(modules / "child")
        return child, modules

    @apply_disabled
    def test_applying_moves_the_worktree_and_its_git_directory_with_the_modules_to_the_trash(self):
        child, modules = self.make_submodule()
        (self.path / "child" / "Sources" / "late.txt").write_text("arrived after the checks\n")
        (self.git_dir / "HEAD").write_text("ref: refs/heads/ticket\n")
        result, = reap.apply(reap.plan())
        self.assertEqual(result["result"], "applied")
        trashed, = list((paths.trash() / state.now()[:10]).iterdir())
        self.assertEqual(trashed.name, "ticket")
        self.assertFalse(self.path.exists() or self.git_dir.exists())
        self.assertEqual((trashed / "tree/child/Sources/late.txt").read_text(), "arrived after the checks\n")
        self.assertTrue((trashed / "gitdir/modules/child/objects").is_dir())  # the module repository too
        self.assertEqual((trashed / "gitdir/HEAD").read_text(), "ref: refs/heads/ticket\n")
        record = json.loads((trashed / "trash.json").read_text())
        self.assertEqual((record["worktree"], record["gitdir"]), (str(self.path), str(self.git_dir)))
        self.assertEqual(reap.owned_worktrees(), [])

    @apply_disabled
    def test_the_move_happens_under_the_dispatch_lock(self):
        held = []
        moved = reap._to_trash

        def watch(*args, **kwargs):
            with (self.root / "dispatch.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return moved(*args, **kwargs)

        with patch.object(reap, "_to_trash", watch):
            self.assertEqual(reap.apply(reap.plan())[0]["result"], "applied")
        self.assertEqual(held, [True])

    @apply_disabled
    def test_submodule_with_unpushed_commits_or_local_content_keeps_the_worktree(self):
        child, modules = self.make_submodule()
        self.unpushed_submodule = "deadbeef\n"
        item, = reap.plan()
        self.assertFalse(item["safe"])
        self.assertIn("unpushed", item["reason"])
        result, = reap.apply([dict(item, safe=True)])
        self.assertEqual(result["result"], "skipped")
        self.assertTrue((child / ".git").exists() and (child / "Sources").exists() and modules.exists())
        self.unpushed_submodule = ""
        self.dirty = "?? scratch\n"
        self.assertIn("uncommitted", reap.plan()[0]["reason"])

    @apply_disabled
    def test_a_failed_move_puts_everything_back_and_leaves_an_owned_worktree(self):
        child, modules = self.make_submodule()
        real = os.rename
        calls = []

        def flaky(source, target):
            calls.append(str(source))
            if len(calls) == 2:  # the Git directory: after the worktree itself was already moved
                raise OSError(18, "Cross-device link")
            return real(source, target)

        with patch.object(reap.os, "rename", flaky):
            result, = reap.apply(reap.plan())
        self.assertEqual(result["result"], "skipped")
        self.assertIn("stays where it is", result["reason"])
        self.assertTrue((child / "Sources").exists() and modules.exists())
        self.assertTrue(self.git_dir.is_dir())
        self.assertEqual(len(reap.owned_worktrees()), 1)  # still ours, to be retried
        self.assertEqual(list((paths.trash() / state.now()[:10]).iterdir()), [])


class TrashTests(ReapFixture):
    def trashed(self, days_ago, name="old"):
        day = (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()
        entry = paths.trash() / day / name
        (entry / "tree").mkdir(parents=True)
        (entry / "tree" / "work.txt").write_text("kept for a while\n")
        return entry

    @apply_disabled
    def test_the_trash_is_kept_for_the_retention_and_only_then_purged(self):
        fresh, edge, old = self.trashed(0, "fresh"), self.trashed(6, "six"), self.trashed(7, "seven")
        stranger = paths.trash() / "not-a-date"
        stranger.mkdir()
        (self.path / "scratch").write_text("x")  # keep the real worktree out of this test
        self.dirty = "?? scratch\n"
        purges = [item for item in reap.plan() if item["action"] == "purge-trash"]
        self.assertEqual([item["path"] for item in purges], [str(old)])
        self.assertTrue(old.exists())  # a plan deletes nothing
        results = [r for r in reap.apply(reap.plan()) if r["action"] == "purge-trash"]
        self.assertEqual([r["result"] for r in results], ["applied"])
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and edge.exists() and stranger.exists())
        self.assertFalse(old.parent.exists())  # the emptied day folder goes with it

    @apply_disabled
    def test_only_expired_trash_can_be_purged_whatever_the_plan_says(self):
        fresh = self.trashed(1)
        outside = self.root / "precious"
        outside.mkdir()
        (self.path / "scratch").write_text("x")
        self.dirty = "?? scratch\n"
        for target in (fresh, outside, paths.trash()):
            result, = [r for r in reap.apply([dict(action="purge-trash", path=str(target), safe=True, run_id=None)])]
            self.assertEqual(result["result"], "skipped", target)
        self.assertTrue(fresh.exists() and outside.exists())

    def test_the_retention_is_a_policy_setting(self):
        self.local_config(f'[repos.lintel]\ncheckout="{self.checkout}"\nworktree_base="{self.base}"\n'
                          '[policy]\ntrash_retention_days = 2\n')
        self.trashed(2)
        self.dirty = "?? scratch\n"
        self.assertEqual(len([i for i in reap.plan() if i["action"] == "purge-trash"]), 1)


class ApplyDisabledTests(ReapFixture):
    """Cleanup is a plan only until Block B (docs/FOLLOWUPS.md): the command line refuses `--apply`."""

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_reap_apply_is_refused_before_anything_is_read_or_changed(self):
        before = sorted(p.name for p in self.root.rglob("*"))
        with patch.object(reap, "apply", side_effect=AssertionError("apply ran")), \
                patch.object(reap, "plan", side_effect=AssertionError("plan ran")), \
                patch.object(reap, "_to_trash", side_effect=AssertionError("moved")), \
                patch.object(reap, "_purge", side_effect=AssertionError("purged")):
            rc, out, err = self.run_cli("reap", "--apply")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("reap apply disabled until Block B (see docs/FOLLOWUPS.md)", err)
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), before)
        self.assertTrue(self.path.exists())

    def test_reap_still_prints_its_plan(self):
        rc, out, err = self.run_cli("reap")
        self.assertEqual(rc, 0, err)
        self.assertEqual([item["path"] for item in json.loads(out)], [str(self.path)])
        self.assertTrue(self.path.exists())

    def test_disk_apply_is_refused_and_removes_no_build_cache(self):
        cache = self.path / ".build"
        cache.mkdir()
        (cache / "cache").write_bytes(b"x")
        with patch.object(disk, "apply", side_effect=AssertionError("apply ran")), \
                patch.object(disk, "_remove", side_effect=AssertionError("removed")):
            rc, out, err = self.run_cli("disk", "--apply")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("disk apply disabled until Block B (see docs/FOLLOWUPS.md)", err)
        self.assertTrue((cache / "cache").exists())
        rc, out, err = self.run_cli("disk")
        self.assertEqual(rc, 0, err)
        self.assertTrue((cache / "cache").exists())


class CleanupDisabledTests(ReapFixture):
    """Importing a cleanup function does not make it usable: each one refuses before it touches anything."""

    MESSAGE = r"disabled until Block B \(see docs/FOLLOWUPS\.md\)"

    def mocks(self):
        names = [(os, "rename"), (os, "replace"), (os, "remove"), (os, "unlink"), (os, "rmdir"),
                 (shutil, "rmtree"), (shutil, "move"), (Path, "rename"), (Path, "replace"),
                 (Path, "unlink"), (Path, "rmdir")]
        return [self.enterContext(patch.object(owner, name)) for owner, name in names]

    def assertRefused(self, function, *args):
        mocks = self.mocks()
        with self.assertRaisesRegex(reap.CleanupDisabled, self.MESSAGE):
            function(*args)
        for mock in mocks:
            mock.assert_not_called()

    def test_every_function_that_moves_or_deletes_refuses_first(self):
        item = dict(action="remove-worktree", path=str(self.path), run_id=self.run_id, safe=True)
        purge = dict(action="purge-trash", path=str(paths.trash() / "2000-01-01" / "x"), safe=True, run_id=None)
        for name, function, args in (
                ("reap.apply", reap.apply, ([item],)),
                ("reap._purge", reap._purge, (purge, 7)),
                ("reap._to_trash", reap._to_trash, (self.path, self.git_dir, self.checkout, {}, {})),
                ("reap._remove", reap._remove, (item, {})),
                ("disk.apply", disk.apply, (dict(items=[]),)),
                ("disk._remove", disk._remove, (dict(path=str(self.path / ".build"), action="remove-build-cache",
                                                     run_id=self.run_id), {}, 0))):
            with self.subTest(name):
                self.assertRefused(function, *args)

    def test_a_real_plan_applied_from_python_leaves_the_worktree_and_the_state_alone(self):
        (self.path / "restoring").mkdir()
        (self.path / "restoring" / "work.txt").write_text("keep")
        plan = reap.plan()
        self.assertRefused(reap.apply, plan)
        self.assertEqual((self.path / "restoring" / "work.txt").read_text(), "keep")
        self.assertEqual(len(reap.owned_worktrees()), 1)
        self.assertFalse(paths.trash().exists())

    def test_an_expired_trash_entry_survives_apply_and_purge(self):
        entry = paths.trash() / "2000-01-01" / "old"
        entry.mkdir(parents=True)
        (entry / "file").write_text("x")
        item = dict(action="purge-trash", path=str(entry), safe=True, run_id=None)
        for function, args in ((reap.apply, ([item],)), (reap._purge, (item, 7))):
            with self.subTest(function.__name__), self.assertRaises(reap.CleanupDisabled):
                function(*args)
        self.assertEqual((entry / "file").read_text(), "x")
