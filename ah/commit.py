"""`ah commit`: the trusted commit/push step for an attempt that cannot run git itself.

A sandboxed agent (Codex in `workspace-write`) cannot write the worktree's Git directory, and
the sandbox must not be widened to reach it: a writable `.git` is a way out of it. So such an
agent only edits files and reports; the orchestrator then runs this command outside the sandbox.

Nothing the agent wrote is trusted here. The worktree must belong to the attempt's run and be
a registered, unlocked worktree of a configured protected checkout, on its own branch. Hooks
are never run, because a hook path can point at scripts inside the worktree.
"""
import argparse
import json
import os
import sys
from pathlib import Path

from . import config, locks, reap, state

# Everything that could still be writing into the worktree.
_RUNNING = ("intent", "launched", "running")
_NO_HOOKS = "core.hooksPath=/dev/null"
_REMOTE = "origin"


def _attempt(identifier):
    if not identifier:
        raise ValueError("an attempt ID/name or AH_ATTEMPT_ID is required")
    row = state.find_attempt(identifier)
    if row is None:
        raise ValueError(f"unknown attempt: {identifier}")
    if row["status"] in _RUNNING:
        raise ValueError("attempt has not reported yet; commit after `ah done`")
    return row


def _locate(row, cfg):
    """The worktree this attempt may commit in: owned by its run, inside its configured base."""
    if not row["worktree"]:
        raise ValueError("attempt has no worktree")
    owned = reap.owned_worktrees(row["worktree"], row["run_id"])
    if len(owned) != 1:
        raise ValueError("worktree is not owned by this attempt's run")
    path, checkout, branch, settings = reap.worktree_location(owned[0], cfg["repos"])
    if not Path(row["cwd"]).resolve().is_relative_to(path):
        raise ValueError("attempt did not run in this worktree")
    # `.git` of the worktree is a file the agent could have rewritten to point elsewhere.
    reap.worktree_git_dir(path, checkout)
    reap._no_pending_attempt(path)
    return path, branch, settings


def _identity(path):
    for key in ("user.name", "user.email"):
        if not reap._git(path, "config", "--get", key, allowed=(0, 1)).stdout.strip():
            raise ValueError(f"git {key} is not configured for the repository")


def _trailer(cfg, model):
    return cfg.get("commit", {}).get("coauthors", {}).get(model)


def _head(path):
    return reap._git(path, "rev-parse", "--verify", "HEAD").stdout.strip()


def _token(settings):
    """The token of the repository's own gh account, or None. It is only ever put in the push env."""
    env = {**os.environ, "GH_CONFIG_DIR": str(Path(settings["gh_config_dir"]).expanduser()),
           "GH_PROMPT_DISABLED": "1"}
    for ambient in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(ambient, None)
    try:
        token = reap._external(["gh", "auth", "token"], "gh auth token", env=env, mutating=True)
    except ValueError:
        return None
    return token.stdout.strip() or None


def _push(path, branch, settings):
    """Plain fast-forward push of the attempt's own branch with the repository's gh account."""
    env = reap._git_env()
    for ambient in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(ambient, None)
    env.update(GH_CONFIG_DIR=str(Path(settings["gh_config_dir"]).expanduser()), GH_PROMPT_DISABLED="1",
               GIT_TERMINAL_PROMPT="0")
    options = []
    token = _token(settings)
    if token:
        env["GH_TOKEN"] = token
        options = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    reap._external(["git", "--no-optional-locks", *options, "-C", str(path), "push", "--set-upstream",
                    _REMOTE, f"HEAD:refs/heads/{branch}"], "git push", env=env, mutating=True)


def commit(identifier, message, *, push=False):
    message = (message or "").strip()
    if not message or "\0" in message:
        raise ValueError("a non-empty commit message is required")
    row = _attempt(identifier)
    cfg = config.load()
    with locks.state_lock("cleanup"):  # `ah reap` takes it too: no removal under our feet
        path, branch, settings = _locate(row, cfg)
        _identity(path)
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
            _push(path, branch, settings)
    return dict(attempt_id=row["attempt_id"], path=str(path), branch=branch, commit=sha,
                committed=committed, pushed=push, trailer=trailer)


def _handle(args):
    result = commit(args.attempt or os.environ.get("AH_ATTEMPT_ID"), args.message, push=args.push)
    if result["trailer"] is None:
        print("ah: warning: no Co-Authored-By configured for this attempt's model "
              "(commit.coauthors in ah-local.toml)", file=sys.stderr)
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
