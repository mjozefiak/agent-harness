"""`ah commit` on real repositories: the trusted commit step for agents that cannot run git."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from ah import cli, commit, reap, state, worktree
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
                     worktree_path="default", task_id="ticket"):  # `worktree new` names the run's task after the branch
        attempt_id = state.record_intent(
            task_id=task_id, repo="lintel", name=name, role="worker-web", profile="worker-web",
            provider="codex", account="codex-plus", client="codex", model=model or self.model,
            cwd=str(cwd or self.path), run_id=run_id or self.run_id,
            worktree=str(self.path) if worktree_path == "default" else worktree_path)
        if status != "intent":
            state.mark_launched(attempt_id, "t2")
        if status in ("running", "reported"):
            state.mark_status(attempt_id, "running" if status == "running" else "reported")
        return attempt_id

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

    def test_the_command_warns_when_no_trailer_is_configured_for_the_model(self):
        (self.path / "a.txt").write_text("a\n")
        bare = self.make_attempt(name="unlisted", model="gpt-6.3-astra")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["commit", bare, "-m", "x"]), 0)
        self.assertIn("no Co-Authored-By", err.getvalue())


class RulesTests(CommitFixture):
    def test_the_brief_rules_keep_codex_out_of_git_and_ask_for_a_proposed_message(self):
        rules = (reap.paths.ROOT / "templates/brief-rules.md").read_text()
        for needle in ("`git commit`", "Proponowany commit:", "`ah commit`", "`ah done`"):
            self.assertIn(needle, rules)


class PushTests(CommitFixture):
    def setUp(self):
        super().setUp()
        self.token = self.enterContext(patch.object(commit, "_token", return_value="s3cr3t-token"))
        real = reap._external
        self.pushes = []

        def capture(command, operation, **kwargs):
            if operation == "git push":
                self.pushes.append((command, kwargs["env"]))
                # The local origin needs no credentials, and the fake helper must not run.
                command = [part for part in command if not part.startswith("credential.helper")]
                command = [part for part in command if part != "-c"]
            return real(command, operation, **kwargs)

        self.enterContext(patch.object(reap, "_external", capture))

    def test_push_sends_exactly_the_attempts_branch_with_the_repos_gh_account(self):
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
        self.assertEqual(command[-4:], ["push", "--set-upstream", "origin", "HEAD:refs/heads/ticket"])
        self.assertNotIn("--force", " ".join(command))
        self.assertEqual(env["GH_CONFIG_DIR"], str(self.gh_dir))
        self.assertEqual(env["GH_TOKEN"], "s3cr3t-token")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("s3cr3t-token", json.dumps(result))
        self.assertTrue(env["GIT_TERMINAL_PROMPT"] == "0" and env["GH_PROMPT_DISABLED"] == "1")

    def test_without_a_token_the_push_does_not_touch_credential_helpers(self):
        self.token.return_value = None
        self.edit()
        commit.commit(self.attempt, "msg", push=True)
        command, env = self.pushes[0]
        self.assertNotIn("credential.helper=", command)
        self.assertNotIn("GH_TOKEN", env)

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
