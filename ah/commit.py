"""`ah commit`: the trusted commit/push step for an attempt that cannot run git itself.

A sandboxed agent (Codex in `workspace-write`) cannot write the worktree's Git directory, and
the sandbox must not be widened to reach it: a writable `.git` is a way out of it. So such an
agent only edits files and reports; the orchestrator then runs this command outside the sandbox.

Nothing the agent wrote is trusted here. The worktree must belong to the attempt's run and be
a registered, unlocked worktree of a configured protected checkout, on its own branch, and the
database, the launch manifest and Git must all agree on which one. Hooks are never run (also
not on push), because a hook path can point at scripts inside the worktree and a pre-push hook
would see the token.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from . import config, inbox, locks, manifest, reap, state, worktree

# Everything that could still be writing into the worktree.
_RUNNING = ("intent", "launched", "running")
_NO_HOOKS = "core.hooksPath=/dev/null"
_REMOTE = "origin"


def _attempt(identifier):
    if not identifier:
        raise ValueError("an attempt ID/name or AH_ATTEMPT_ID is required")
    inbox.ingest_quietly()  # a sandboxed agent's report only exists in its inbox until now
    row = state.find_attempt(identifier)
    if row is None:
        raise ValueError(f"unknown attempt: {identifier}")
    if row["status"] in _RUNNING:
        raise ValueError("attempt has not reported yet; commit after `ah done`")
    return row


def _same(label, found, expected):
    if found != expected:
        raise ValueError(f"{label} does not match the attempt's launch manifest")


def _locate(row, cfg):
    """The worktree this attempt may commit in, proven from three independent sources.

    The database row and the worktree's `.git` pointer can both be rewritten by a client that
    is not sandboxed, so neither is believed on its own: both are compared with the launch
    manifest (written by `ah launch` where the agent cannot write) and with what Git itself
    reports. Everything is checked under the dispatch lock the caller holds."""
    record = manifest.load(row["attempt_id"])
    for key in ("run_id", "repo", "model", "client", "cwd", "worktree"):
        _same(f"attempt {key}", row[key], record[key])
    if not record["worktree"]:
        raise ValueError("attempt has no worktree")
    owned = reap.owned_worktrees(record["worktree"], record["run_id"])
    if len(owned) != 1:
        raise ValueError("worktree is not owned by this attempt's run")
    path, checkout, branch, settings = reap.worktree_location(owned[0], cfg["repos"])
    _same("worktree branch", branch, record["branch"])
    _same("protected checkout", str(checkout), record["checkout"])
    if not Path(row["cwd"]).resolve().is_relative_to(path):
        raise ValueError("attempt did not run in this worktree")

    # `<worktree>/.git` is a file: it must lead to this worktree's own Git directory, and that
    # directory must lead back. A pointer into a sibling worktree would commit there instead.
    git_dir = reap.worktree_git_dir(path, checkout)
    _same("worktree Git directory", str(git_dir), record["gitdir"])
    pointer = path / ".git"
    if not pointer.is_file() or pointer.is_symlink():
        raise ValueError("worktree .git is not a plain pointer file")
    if pointer.read_text(errors="replace").strip() != f"gitdir: {git_dir}":
        raise ValueError("worktree .git does not point to its own Git directory")
    back = git_dir / "gitdir"
    if not back.is_file() or Path(back.read_text(errors="replace").strip()).resolve() != pointer.resolve():
        raise ValueError("worktree Git directory does not point back to this worktree")
    ref = reap._git(path, "symbolic-ref", "-q", "HEAD", allowed=(0, 1), options=[_NO_HOOKS]).stdout.strip()
    _same("checked-out branch", ref, "refs/heads/" + branch)
    descends = reap._git(path, "merge-base", "--is-ancestor", record["head"], "HEAD", allowed=(0, 1),
                         options=[_NO_HOOKS])
    if descends.returncode:
        raise ValueError("worktree HEAD no longer descends from the commit the attempt started on")
    # Under the dispatch lock no launch can be half way in: whatever is recorded is all there is.
    reap._no_pending_attempt(path)
    return path, branch, settings


def _identity(path):
    for key in ("user.name", "user.email"):
        if not reap._git(path, "config", "--get", key, allowed=(0, 1)).stdout.strip():
            raise ValueError(f"git {key} is not configured for the repository")


def _trailer(cfg, model):
    return cfg.get("commit", {}).get("coauthors", {}).get(model)


def _head(path):
    return reap._git(path, "rev-parse", "--verify", "HEAD", options=[_NO_HOOKS]).stdout.strip()


def gh_environment(settings):
    """Select the repository account without inheriting a caller's token."""
    env = {**os.environ, "GH_CONFIG_DIR": str(Path(settings["gh_config_dir"]).expanduser()),
           "GH_PROMPT_DISABLED": "1"}
    for ambient in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(ambient, None)
    return env


def _token(settings, *, gh="gh"):
    """Read the repository token for a single child process."""
    try:
        token = reap._external([gh, "auth", "token"], "gh auth token",
                               env=gh_environment(settings), mutating=True)
    except ValueError:
        return None
    return token.stdout.strip() or None


def _push(path, branch, sha, settings, token):
    """Fast-forward push of exactly the commit just made to the attempt's own branch.

    No hook can run (not even a pre-push one, which would see the token), no tag rides along,
    the refspec has no `+`, and only the repository's own gh account can authenticate."""
    env = reap._git_env()
    for ambient in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(ambient, None)
    env.update(GH_CONFIG_DIR=str(Path(settings["gh_config_dir"]).expanduser()), GH_PROMPT_DISABLED="1",
               GIT_TERMINAL_PROMPT="0", GH_TOKEN=token)
    options = ["-c", _NO_HOOKS, "-c", "push.followTags=false", "-c", "credential.helper=",
               "-c", "credential.helper=!gh auth git-credential"]
    reap._external(["git", "--no-optional-locks", *options, "-C", str(path), "push", "--no-verify",
                    "--no-follow-tags", _REMOTE, f"{sha}:refs/heads/{branch}"],
                   "git push", env=env, mutating=True)
    # `--set-upstream` ignores a SHA source; `ah reap` needs the tracking branch.
    reap._git(path, "branch", "--set-upstream-to", f"{_REMOTE}/{branch}", branch, mutating=True,
              options=[_NO_HOOKS])


def commit(identifier, message, *, push=False):
    message = (message or "").strip()
    if not message or "\0" in message:
        raise ValueError("a non-empty commit message is required")
    row = _attempt(identifier)
    cfg = config.load()
    with locks.state_lock("cleanup"):  # `ah reap` takes it too: no removal under our feet
        with worktree.dispatch_lock():  # and no launch can start in the worktree until we are done
            path, branch, settings = _locate(row, cfg)
            _identity(path)
            token = None
            if push:
                token = _token(settings)
                if not token:
                    raise ValueError("no gh token for the repository's account "
                                     f"(gh auth login with GH_CONFIG_DIR={settings['gh_config_dir']}): "
                                     "push refused")
            trailer = _trailer(cfg, row["model"])
            reap._git(path, "add", "-A", "--", ".", mutating=True, options=[_NO_HOOKS])
            staged = reap._git(path, "diff", "--cached", "--quiet", allowed=(0, 1), options=[_NO_HOOKS])
            committed = staged.returncode == 1
            if committed:
                command = ["commit", "--no-verify", "-m", message]
                if trailer:
                    command += ["--trailer", f"Co-Authored-By: {trailer}"]
                reap._git(path, *command, mutating=True, options=[_NO_HOOKS])
            sha = _head(path)
        if push:
            _push(path, branch, sha, settings, token)
    return dict(attempt_id=row["attempt_id"], path=str(path), branch=branch, commit=sha,
                committed=committed, pushed=push, trailer=trailer, provider=row["provider"])


def _handle(args):
    result = commit(args.attempt or os.environ.get("AH_ATTEMPT_ID"), args.message, push=args.push)
    # Only Claude models are expected to carry a trailer; Codex and Gemini simply have none.
    if result["trailer"] is None and result["provider"] == "anthropic":
        print("ah: warning: no Co-Authored-By configured for this attempt's model "
              "(commit.coauthors in ~/.config/agent-harness/local.toml)", file=sys.stderr)
    if not result["committed"]:
        print("ah: nothing to commit", file=sys.stderr)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def register(subparsers):
    parser = subparsers.add_parser(
        "commit", help="commit (and push) an attempt's worktree from outside the agent's sandbox")
    parser.add_argument("attempt", metavar="ATTEMPT_ID_OR_NAME", nargs="?")
    parser.add_argument("-m", "--message", required=True)
    parser.add_argument("--push", action="store_true",
                        help="push the branch to origin with the repository's gh account")
    parser.set_defaults(func=_handle)
