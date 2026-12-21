"""`ah commit` on real repositories: the trusted commit step for agents that cannot run git."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from ah import cli, commit, inbox, manifest, paths, reap, state, wait, worktree
from support import HcTest
from test_reap_git import git


class CommitFixture(HcTest):
    model = "gpt-6.2-sol"

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name).resolve()
        home = self.tree / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Repo Owner\n\temail = owner@example.invalid\n"
            "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
        self.enterContext(patch.dict(os.environ, env, clear=True))

        seed = self.tree / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "keep.txt").write_text("keep\n")
        (seed / "gone.txt").write_text("gone\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "seed")
        self.origin = self.tree / "origin.git"
        git(self.tree, "clone", "-q", "--bare", str(seed), str(self.origin))
        self.checkout = self.tree / "checkout"
        git(self.tree, "clone", "-q", str(self.origin), str(self.checkout))
        self.gh_dir = self.tree / "gh-config"
        self.local_config(f'[repos.lintel]\ncheckout="{self.checkout}"\nworktree_base="{self.tree / "wt"}"\n'
                          f'submodules=false\ngh_config_dir="{self.gh_dir}"\n'
                          '[commit.coauthors]\n"gpt-6.2-sol" = "Codex Worker <noreply@example.invalid>"\n')
        self.path = worktree.new("lintel", "ticket")
        self.run_id = reap.owned_worktrees()[0]["run_id"]
        self.attempt = self.make_attempt()

    def make_attempt(self, *, name="impl", status="reported", cwd=None, run_id=None, model=None,
                     worktree_path="default", task_id="ticket", provider="codex"):  # `worktree new` names the run's task after the branch
        attempt_id = state.record_intent(
            task_id=task_id, repo="lintel", name=name, role="worker-web", profile="worker-web",
            provider=provider, account="codex-plus", client="codex", model=model or self.model,
            cwd=str(cwd or self.path), run_id=run_id or self.run_id,
            worktree=str(self.path) if worktree_path == "default" else worktree_path)
        self.manifest(attempt_id, name, cwd or self.path, run_id or self.run_id, model or self.model,
                      self.path if worktree_path == "default" else worktree_path)
        if status != "intent":
            state.mark_launched(attempt_id, "t2")
        if status in ("running", "reported"):
            state.mark_status(attempt_id, "running" if status == "running" else "reported")
        return attempt_id

    def manifest(self, attempt_id, name, cwd, run_id, model, tree):
        """What `ah launch` records for the attempt, where the agent cannot write."""
        identity = (manifest.capture(Path(tree), self.checkout) if tree
                    else dict(branch=None, gitdir=None, head=None))
        manifest.write(attempt_id, run_id=run_id, repo="lintel", name=name, model=model, client="codex",
                       cwd=cwd, worktree=tree, checkout=self.checkout, report_dir=self.tree / "reports",
                       **identity)

    def edit(self):
        (self.path / "keep.txt").write_text("changed\n")
        (self.path / "gone.txt").unlink()
        (self.path / "new.txt").write_text("new\n")

    def log(self, fmt="%B"):
        return git(self.path, "log", "-1", f"--format={fmt}")


class CommitTests(CommitFixture):
    def test_everything_the_agent_changed_is_committed_with_the_repo_author_and_the_model_trailer(self):
        self.edit()
        before = git(self.path, "rev-parse", "HEAD")
        result = commit.commit(self.attempt, "Fix the thing\n\nLonger explanation.")
        self.assertTrue(result["committed"])
        self.assertEqual(result["commit"], git(self.path, "rev-parse", "HEAD"))
        self.assertNotEqual(result["commit"], before)
        self.assertEqual(git(self.path, "show", "--stat", "--format=", "--name-status", "HEAD").split(),
                         ["D", "gone.txt", "M", "keep.txt", "A", "new.txt"])
        self.assertEqual(self.log("%an <%ae>|%cn"), "Repo Owner <owner@example.invalid>|Repo Owner")
        body = self.log()
        self.assertTrue(body.startswith("Fix the thing\n\nLonger explanation."), body)
        self.assertEqual(body.splitlines()[-1], "Co-Authored-By: Codex Worker <noreply@example.invalid>")
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertFalse(result["pushed"])
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/main"), before)  # nothing was pushed

    def test_the_trailer_follows_the_attempts_model_and_is_optional(self):
        (self.path / "a.txt").write_text("a\n")
        other = self.make_attempt(name="claude-worker", model="claude-sonnet-5-5")
        result = commit.commit(other, "By Claude")
        self.assertEqual(self.log().splitlines()[-1], "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>")
        self.assertEqual(result["trailer"], "Claude Sonnet 5.5 <noreply@anthropic.com>")
        (self.path / "b.txt").write_text("b\n")
        bare = self.make_attempt(name="unlisted", model="gpt-6.3-astra")
        self.assertIsNone(commit.commit(bare, "No trailer configured")["trailer"])
        self.assertNotIn("Co-Authored-By", self.log())

    def test_hooks_never_run_even_when_the_repository_points_them_into_the_worktree(self):
        marker = self.tree / "hook-ran"
        for directory in (self.checkout / ".git" / "hooks", self.path / ".husky"):
            directory.mkdir(parents=True, exist_ok=True)
            for name in ("pre-commit", "commit-msg", "post-commit", "prepare-commit-msg"):
                hook = directory / name
                hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
                hook.chmod(0o755)
        git(self.checkout, "config", "core.hooksPath", str(self.path / ".husky"))
        self.edit()
        self.assertTrue(commit.commit(self.attempt, "msg")["committed"])
        self.assertFalse(marker.exists())

    def test_nothing_to_commit_is_reported_not_forced(self):
        before = git(self.path, "rev-parse", "HEAD")
        result = commit.commit(self.attempt, "msg")
        self.assertEqual((result["committed"], result["commit"]), (False, before))

    def test_refuses_what_it_cannot_prove_belongs_to_the_attempt(self):
        self.edit()
        running = self.make_attempt(name="still-running", status="running")
        with self.assertRaisesRegex(ValueError, "not reported"):
            commit.commit(running, "msg")
        other_run = state.create_run("LIN-2", "lintel")
        state.mark_status(running, "abandoned")
        foreign = self.make_attempt(name="foreign", run_id=other_run, task_id="LIN-2")
        with self.assertRaisesRegex(ValueError, "not owned by this attempt's run"):
            commit.commit(foreign, "msg")
        with self.assertRaisesRegex(ValueError, "no worktree"):
            commit.commit(self.make_attempt(name="bare", worktree_path=None), "msg")
        with self.assertRaisesRegex(ValueError, "did not run in this worktree"):
            commit.commit(self.make_attempt(name="elsewhere", cwd=self.tree), "msg")
        for bad in ("", "  \n", "a\0b"):
            with self.assertRaisesRegex(ValueError, "message"):
                commit.commit(self.attempt, bad)
        with self.assertRaisesRegex(ValueError, "unknown attempt"):
            commit.commit("nope", "msg")
        self.assertEqual(git(self.path, "status", "--porcelain").count("\n"), 2)  # still uncommitted

    def test_refuses_while_another_attempt_may_still_be_writing_there(self):
        self.edit()
        self.make_attempt(name="reviewer", status="running")
        with self.assertRaisesRegex(ValueError, "active attempt"):
            commit.commit(self.attempt, "msg")

    def test_refuses_a_worktree_whose_git_pointer_was_redirected_or_branch_changed(self):
        self.edit()
        git(self.path, "switch", "-q", "--detach")
        with self.assertRaisesRegex(ValueError, "branch changed"):
            commit.commit(self.attempt, "msg")
        git(self.path, "switch", "-q", "ticket")
        decoy = self.tree / "decoy"
        git(self.tree, "clone", "-q", str(self.origin), str(decoy))
        (self.path / ".git").write_text(f"gitdir: {decoy / '.git'}\n")
        with self.assertRaises(ValueError):
            commit.commit(self.attempt, "msg")
        self.assertEqual(git(decoy, "status", "--porcelain"), "")

    def test_a_missing_git_identity_is_a_clear_error(self):
        (Path(os.environ["HOME"]) / ".gitconfig").write_text("[commit]\n\tgpgsign = false\n")
        self.edit()
        with self.assertRaisesRegex(ValueError, "user.name"):
            commit.commit(self.attempt, "msg")

    def test_the_command_prints_json_and_takes_the_attempt_from_the_environment(self):
        self.edit()
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, AH_ATTEMPT_ID=self.attempt), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["commit", "-m", "from env"]), 0)
        result = json.loads(out.getvalue())
        self.assertEqual((result["attempt_id"], result["committed"], result["branch"]),
                         (self.attempt, True, "ticket"))
        self.assertEqual(err.getvalue(), "")
        err = io.StringIO()
        with patch.dict(os.environ, {"AH_ATTEMPT_ID": ""}), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["commit", "-m", "x"]), 1)
        self.assertIn("attempt", err.getvalue())

    def test_a_missing_trailer_warns_only_for_claude_models(self):
        def run(attempt):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["commit", attempt, "-m", "x"]), 0)
            return err.getvalue()

        (self.path / "a.txt").write_text("a\n")
        # Codex and Gemini have no entry: no trailer and no warning.
        self.assertNotIn("Co-Authored-By", run(self.make_attempt(name="unlisted", model="gpt-6.3-astra")))
        self.assertNotIn("Co-Authored-By", self.log())
        (self.path / "b.txt").write_text("b\n")
        claude = self.make_attempt(name="no-entry", model="claude-haiku-5-5", provider="anthropic")
        with patch.object(commit, "_trailer", return_value=None):
            self.assertIn("no Co-Authored-By", run(claude))


class OwnershipTests(CommitFixture):
    """Nothing the agent could have rewritten is believed on its own."""

    def sibling(self):
        other = worktree.new("lintel", "sibling")
        run_id = next(w["run_id"] for w in reap.owned_worktrees() if w["path"] == str(other))
        return other, run_id

    def assertUntouched(self, other, before_other, before_main):
        self.assertEqual(git(other, "rev-parse", "HEAD"), before_other)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), before_main)
        self.assertEqual(git(self.origin, "branch", "--list", "--format=%(refname)"), "refs/heads/main")

    def test_a_git_pointer_into_a_sibling_worktree_of_the_same_repo_commits_nowhere(self):
        other, other_run = self.sibling()
        self.make_attempt(name="sibling-impl", run_id=other_run, task_id="sibling", cwd=other,
                          worktree_path=str(other))  # reported: it may legitimately exist
        before_other, before_main = git(other, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "main")
        self.edit()
        sibling_git_dir = git(other, "rev-parse", "--absolute-git-dir")
        (self.path / ".git").write_text(f"gitdir: {sibling_git_dir}\n")
        with self.assertRaisesRegex(ValueError, "Git directory does not match"):
            commit.commit(self.attempt, "msg", push=True)
        self.assertUntouched(other, before_other, before_main)

    def test_a_git_directory_that_does_not_point_back_is_refused(self):
        self.edit()
        git_dir = Path(git(self.path, "rev-parse", "--absolute-git-dir"))
        (git_dir / "gitdir").write_text(str(self.tree / "elsewhere" / ".git") + "\n")
        with self.assertRaisesRegex(ValueError, "not registered|point back"):
            commit.commit(self.attempt, "msg")

    def test_the_main_checkout_is_never_committed_in_whatever_the_pointer_says(self):
        before_main = git(self.checkout, "rev-parse", "main")
        self.edit()
        (self.path / ".git").write_text(f"gitdir: {self.checkout / '.git'}\n")
        with self.assertRaises(ValueError):
            commit.commit(self.attempt, "msg", push=True)
        self.assertEqual(git(self.checkout, "rev-parse", "main"), before_main)
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "")

    def test_rewriting_the_database_row_to_another_attempts_worktree_does_not_move_the_commit(self):
        other, other_run = self.sibling()
        other_attempt = self.make_attempt(name="sibling-impl", run_id=other_run, task_id="sibling", cwd=other,
                                          worktree_path=str(other))
        (other / "draft.txt").write_text("sibling's unfinished draft\n")
        before_other, before_main = git(other, "rev-parse", "HEAD"), git(self.checkout, "rev-parse", "main")
        with state.transaction() as db:
            db.execute("UPDATE attempts SET run_id=?, cwd=?, worktree=? WHERE attempt_id=?",
                       (other_run, str(other), str(other), self.attempt))
        with self.assertRaisesRegex(ValueError, "does not match the attempt's launch manifest"):
            commit.commit(self.attempt, "msg", push=True)
        self.assertUntouched(other, before_other, before_main)
        self.assertEqual(git(other, "status", "--porcelain"), "?? draft.txt")
        self.assertTrue(commit.commit(other_attempt, "the sibling's own commit")["committed"])

    def test_an_attempt_without_a_manifest_is_refused(self):
        self.edit()
        manifest.path(self.attempt).unlink()
        with self.assertRaisesRegex(ValueError, "no launch manifest"):
            commit.commit(self.attempt, "msg")

    def test_a_branch_that_no_longer_descends_from_the_launch_commit_is_refused(self):
        self.edit()
        git(self.path, "checkout", "-q", "--orphan", "rewritten")
        git(self.path, "commit", "-qm", "unrelated root", "--allow-empty")
        git(self.path, "branch", "-M", "ticket")
        with self.assertRaisesRegex(ValueError, "no longer descends"):
            commit.commit(self.attempt, "msg")

    def test_the_whole_commit_runs_under_the_dispatch_lock(self):
        import fcntl
        seen = []
        real = reap._git

        def watch(path, *args, **kwargs):
            if args[0] == "add":
                with (self.root / "dispatch.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        seen.append("free")
                    except BlockingIOError:
                        seen.append("held")
            return real(path, *args, **kwargs)

        self.edit()
        with patch.object(reap, "_git", watch):
            commit.commit(self.attempt, "msg")
        self.assertEqual(seen, ["held"])

    def test_an_attempt_that_launched_in_the_worktree_meanwhile_blocks_the_commit(self):
        self.edit()
        self.make_attempt(name="late-launch", status="launched")
        with self.assertRaisesRegex(ValueError, "active attempt"):
            commit.commit(self.attempt, "msg")
        self.assertEqual(git(self.path, "status", "--porcelain").count("\n"), 2)


class RulesTests(CommitFixture):
    def test_the_brief_rules_keep_codex_out_of_git_and_ask_for_a_proposed_message(self):
        rules = (reap.paths.ROOT / "templates/brief-rules.md").read_text()
        for needle in ("`git commit`", "Proponowany commit:", "`ah commit`", "`ah done`"):
            self.assertIn(needle, rules)


class PushFixture(CommitFixture):
    def setUp(self):
        super().setUp()
        self.token = self.enterContext(patch.object(commit, "_token", return_value="s3cr3t-token"))
        real = reap._external
        self.pushes = []

        def capture(command, operation, **kwargs):
            if operation == "git push":
                self.pushes.append((list(command), kwargs["env"]))
                # The local origin needs no credentials, and the fake helper must not run.
                kept, skip = [], False
                for index, part in enumerate(command):
                    if skip:
                        skip = False
                    elif part == "-c" and command[index + 1].startswith("credential.helper"):
                        skip = True
                    else:
                        kept.append(part)
                command = kept
            return real(command, operation, **kwargs)

        self.enterContext(patch.object(reap, "_external", capture))


class PushTests(PushFixture):
    def test_push_sends_exactly_the_pinned_commit_to_the_attempts_branch_with_the_repos_gh_account(self):
        self.edit()
        os.environ["GH_TOKEN"] = "ambient-token-of-someone-else"
        os.environ["GITHUB_TOKEN"] = "ambient-too"
        result = commit.commit(self.attempt, "msg", push=True)
        self.assertTrue(result["pushed"])
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/ticket"), result["commit"])
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/main"),
                         git(self.checkout, "rev-parse", "origin/main"))
        self.assertEqual(git(self.path, "rev-parse", "--abbrev-ref", "@{u}"), "origin/ticket")
        command, env = self.pushes[0]
        self.assertEqual(command[command.index("push"):],
                         ["push", "--no-verify", "--no-follow-tags", "origin", f"{result['commit']}:refs/heads/ticket"])
        self.assertIn("core.hooksPath=/dev/null", command)
        self.assertIn("credential.helper=", command)
        self.assertNotIn("--force", " ".join(command))
        self.assertFalse(any(part.startswith("+") for part in command))
        self.assertEqual(env["GH_CONFIG_DIR"], str(self.gh_dir))
        self.assertEqual(env["GH_TOKEN"], "s3cr3t-token")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("s3cr3t-token", json.dumps(result))
        self.assertTrue(env["GIT_TERMINAL_PROMPT"] == "0" and env["GH_PROMPT_DISABLED"] == "1")

    def test_without_a_token_nothing_is_committed_or_pushed(self):
        self.token.return_value = None
        self.edit()
        before = git(self.path, "rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "no gh token.*push refused"):
            commit.commit(self.attempt, "msg", push=True)
        self.assertEqual(self.pushes, [])
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), before)  # refused before touching the worktree

    def test_a_pre_push_hook_never_runs_and_never_sees_the_token(self):
        marker = self.tree / "pre-push-ran"
        for directory in (self.checkout / ".git" / "hooks", self.path / ".husky"):
            directory.mkdir(parents=True, exist_ok=True)
            hook = directory / "pre-push"
            hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
            hook.chmod(0o755)
        git(self.checkout, "config", "core.hooksPath", str(self.path / ".husky"))
        self.edit()
        self.assertTrue(commit.commit(self.attempt, "msg", push=True)["pushed"])
        self.assertFalse(marker.exists())
        git(self.checkout, "config", "--unset", "core.hooksPath")
        (self.path / "more.txt").write_text("more\n")
        self.assertTrue(commit.commit(self.attempt, "msg 2", push=True)["pushed"])  # the default hooks dir too
        self.assertFalse(marker.exists())

    def test_somebody_elses_local_tags_are_not_published(self):
        git(self.checkout, "config", "push.followTags", "true")
        git(self.checkout, "tag", "-a", "unrelated", "-m", "mine", "HEAD")
        self.edit()
        commit.commit(self.attempt, "msg", push=True)
        self.assertEqual(git(self.origin, "tag", "--list"), "")
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/ticket"), git(self.path, "rev-parse", "HEAD"))

    def test_an_already_committed_branch_can_be_pushed_later(self):
        self.edit()
        commit.commit(self.attempt, "msg")
        self.assertFalse(self.pushes)
        result = commit.commit(self.attempt, "msg again", push=True)
        self.assertFalse(result["committed"])
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/ticket"), result["commit"])

    def test_a_rejected_push_fails_without_echoing_git_output(self):
        other = self.tree / "other"
        git(self.tree, "clone", "-q", str(self.origin), str(other))
        git(other, "switch", "-q", "-c", "ticket")
        (other / "x.txt").write_text("x")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "diverge")
        git(other, "push", "-q", "origin", "ticket")
        self.edit()
        with self.assertRaises(ValueError) as caught:
            commit.commit(self.attempt, "msg", push=True)
        self.assertRegex(str(caught.exception), r"^git push failed \(exit \d+\)$")
        self.assertNotEqual(git(self.origin, "rev-parse", "refs/heads/ticket"), git(self.path, "rev-parse", "HEAD"))


class SandboxedAgentTests(PushFixture):
    """A stand-in Codex in the sandbox: it edits files, writes its report and runs `ah done`
    with AH_SANDBOXED=1, and may touch nothing else. The orchestrator takes it from there."""

    def setUp(self):
        super().setUp()
        self.reports = self.tree / "reports"
        self.reports.mkdir()
        self.agent = state.record_intent(
            task_id="ticket", repo="lintel", name="codex-impl", role="worker-web", profile="worker-web",
            provider="codex", account="codex-plus", client="codex", model=self.model, cwd=str(self.path),
            run_id=self.run_id, worktree=str(self.path), parent_terminal="t31p")
        state.mark_launched(self.agent, "t2")
        self.manifest(self.agent, "codex-impl", self.path, self.run_id, self.model, self.path)
        (paths.inbox() / self.agent).mkdir(parents=True)
        self.enterContext(patch.object(wait.config, "client_path", wraps=wait.config.client_path))
        self.enterContext(patch("ah.done.usage.read_account", side_effect=OSError("offline")))
        self.hc.add("t31p", status="done")

    def codex(self, *argv, attempt=None, sandboxed=True, report=None):
        """The agent's `ah done`, in its own process, with the environment the launcher gives it."""
        env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "AH_STATE_DIR": str(paths.state_dir()),
               "AH_CONFIG_DIR": os.environ["AH_CONFIG_DIR"], "AH_ATTEMPT_ID": attempt or self.agent,
               "FAKE_HC_STATE": str(self.hc.state_file)}
        if sandboxed:
            env["AH_SANDBOXED"] = "1"
        command = [str(paths.ROOT / "bin/ah"), "done", "--status", "completed",
                   "--report", str(report or self.reports / "report.md"), *argv]
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)

    def freeze_state(self):
        """Make the state directory unwritable for the agent's `ah done`, except its own inbox."""
        for target in (paths.state_dir(),):
            target.chmod(0o500)
            self.addCleanup(target.chmod, 0o700)
        (paths.inbox()).chmod(0o500)
        self.addCleanup((paths.inbox()).chmod, 0o700)

    def test_report_commit_and_push_through_the_inbox_without_the_agent_touching_state(self):
        (self.path / "keep.txt").write_text("edited by the sandboxed agent\n")
        (self.reports / "report.md").write_text("done\nProponowany commit: Fix keep\n")
        before = (paths.database().read_bytes(), sorted(p.name for p in paths.state_dir().iterdir()))
        self.freeze_state()
        result = self.codex()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((paths.inbox() / self.agent / "done.json").is_file())
        paths.state_dir().chmod(0o700)
        paths.inbox().chmod(0o700)
        self.assertEqual((paths.database().read_bytes(), sorted(p.name for p in paths.state_dir().iterdir())), before)
        self.assertEqual(state.find_attempt(self.agent)["status"], "launched")  # nothing recorded yet
        self.assertEqual(self.hc.sent, [])  # and the agent notified nobody

        rows = wait.wait(self.agent, "all", 5)
        self.assertEqual([(r["status"], r["report_path"]) for r in rows],
                         [("reported", str(self.reports / "report.md"))])
        self.assertEqual(self.hc.sent, [["t31p", f"DONE {self.agent} completed {self.reports / 'report.md'}"]])
        self.assertTrue((paths.inbox() / self.agent / "done.ingested").is_file())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["commit", self.agent, "-m", "Fix keep", "--push"]), 0)
        committed = json.loads(out.getvalue())
        self.assertTrue(committed["committed"] and committed["pushed"])
        self.assertEqual(git(self.origin, "rev-parse", "refs/heads/ticket"), committed["commit"])
        self.assertEqual(git(self.path, "show", "--format=", "--name-only", "HEAD"), "keep.txt")

    def test_commit_alone_ingests_the_inbox_first(self):
        (self.path / "keep.txt").write_text("edited\n")
        (self.reports / "report.md").write_text("done\n")
        self.assertEqual(self.codex().returncode, 0)
        self.assertEqual(state.find_attempt(self.agent)["status"], "launched")
        self.assertTrue(commit.commit(self.agent, "Fix keep")["committed"])
        self.assertEqual(state.find_attempt(self.agent)["status"], "reported")

    def test_reap_ingests_the_inbox_before_it_plans(self):
        (self.reports / "report.md").write_text("done\n")
        self.assertEqual(self.codex().returncode, 0)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["reap"])
        self.assertEqual(state.find_attempt(self.agent)["status"], "reported")

    def test_a_sandboxed_done_needs_an_attempt_id_an_inbox_and_a_report(self):
        (self.reports / "report.md").write_text("ok\n")
        for case, kwargs, message in (
                ("name instead of ID", dict(attempt="codex-impl"), "needs the attempt ID"),
                ("no inbox", dict(attempt="a_0123456789abcdef"), "no inbox"),
                ("no report", dict(report=self.reports / "missing.md"), "existing file")):
            with self.subTest(case):
                result = self.codex(**kwargs)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
        self.assertFalse((paths.inbox() / self.agent / "done.json").exists())

    def refused(self, payload):
        (paths.inbox() / self.agent / "done.json").write_text(json.dumps(payload))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(inbox.ingest(), [])
        self.assertEqual(state.find_attempt(self.agent)["status"], "launched")
        self.assertTrue((paths.inbox() / self.agent / "done.rejected").is_file())
        self.assertFalse((paths.inbox() / self.agent / "done.json").exists())
        return err.getvalue()

    def test_a_forged_or_misdirected_report_is_refused_once_and_recorded_nowhere(self):
        (self.reports / "report.md").write_text("ok\n")
        outside = self.tree / "elsewhere.md"
        outside.write_text("not in the report directory\n")
        base = dict(v=1, attempt_id=self.agent, status="completed", report_path=str(self.reports / "report.md"))
        self.assertIn("different attempt", self.refused({**base, "attempt_id": "a_0123456789abcdef"}))
        self.assertIn("under the attempt's report directory", self.refused({**base, "report_path": str(outside)}))
        (self.reports / "link.md").symlink_to(outside)
        self.assertIn("under the attempt's report directory", self.refused({**base, "report_path": str(self.reports / "link.md")}))
        self.assertIn("invalid report status", self.refused({**base, "status": "accepted"}))
        self.assertIn("unexpected shape", self.refused({"v": 1}))
        (paths.inbox() / self.agent / "done.json").write_text("{not json")
        with contextlib.redirect_stderr(io.StringIO()):
            inbox.ingest()
        self.assertEqual(state.find_attempt(self.agent)["status"], "launched")

    def test_a_report_for_an_attempt_without_a_manifest_or_another_run_is_refused(self):
        (self.reports / "report.md").write_text("ok\n")
        manifest.path(self.agent).unlink()
        self.assertIn("no launch manifest", self.refused(
            dict(v=1, attempt_id=self.agent, status="completed", report_path=str(self.reports / "report.md"))))

    def test_a_second_different_report_for_an_ended_attempt_is_refused(self):
        (self.reports / "report.md").write_text("ok\n")
        self.assertEqual(self.codex().returncode, 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(inbox.ingest(), [self.agent])
            self.assertEqual(inbox.ingest(), [])  # nothing left to do
        self.assertEqual(self.codex("--status", "failed").returncode, 0)  # the last --status wins
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(inbox.ingest(), [])
        self.assertIn("different report", err.getvalue())
        row = state.find_attempt(self.agent)
        self.assertEqual((row["status"], row["outcome"]), ("reported", None))


class TokenTests(CommitFixture):
    def test_the_token_comes_from_the_repos_gh_config_dir_and_ambient_tokens_are_ignored(self):
        seen = {}

        def fake(command, operation, **kwargs):
            seen.update(command=command, env=kwargs["env"])
            return subprocess.CompletedProcess(command, 0, "tok\n", "")

        settings = {"gh_config_dir": str(self.gh_dir)}
        with patch.dict(os.environ, GH_TOKEN="ambient"), patch.object(reap, "_external", fake):
            self.assertEqual(commit._token(settings), "tok")
        self.assertEqual(seen["command"], ["gh", "auth", "token"])
        self.assertEqual(seen["env"]["GH_CONFIG_DIR"], str(self.gh_dir))
        self.assertNotIn("GH_TOKEN", seen["env"])

    def test_no_gh_means_no_token_not_a_failure(self):
        with patch.object(reap.subprocess, "run", side_effect=FileNotFoundError("gh")):
            self.assertIsNone(commit._token({"gh_config_dir": str(self.gh_dir)}))
