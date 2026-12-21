"""Launch manifests: what an attempt was started with, kept where the agent cannot write.

`state.db` and the Git metadata of a worktree are both reachable by a client that is not
sandboxed, and `ah done` from a sandboxed one must not be trusted with either. The manifest
is written once by `ah launch`, before the agent exists, into `<state dir>/private/attempts/`.
`ah commit` and the inbox compare what they find in the database and in Git against it.
"""
import json
import os
import stat
from pathlib import Path

from . import paths, reap, state

_FIELDS = ("v", "attempt_id", "run_id", "repo", "name", "model", "client", "cwd", "worktree",
           "branch", "gitdir", "head", "checkout", "report_dir", "created")


def path(attempt_id: str) -> Path:
    return paths.private() / "attempts" / f"{attempt_id}.json"


def capture(worktree: Path, checkout: Path) -> dict:
    """The worktree's branch, its own Git directory and HEAD, proven against the protected checkout."""
    gitdir = reap.worktree_git_dir(worktree, checkout)
    ref = reap._git(worktree, "symbolic-ref", "-q", "HEAD", allowed=(0, 1)).stdout.strip()
    if not ref.startswith("refs/heads/"):
        raise reap.Unsafe("worktree is not on a branch")
    head = reap._git(worktree, "rev-parse", "--verify", "HEAD").stdout.strip()
    return {"branch": ref.removeprefix("refs/heads/"), "gitdir": str(gitdir), "head": head}


def write(attempt_id: str, *, run_id, repo, name, model, client, cwd, worktree, branch, gitdir, head,
          checkout, report_dir) -> Path:
    record = dict(v=1, attempt_id=attempt_id, run_id=run_id, repo=repo, name=name, model=model,
                  client=client, cwd=str(cwd), worktree=str(worktree) if worktree else None,
                  branch=branch, gitdir=gitdir, head=head, checkout=str(checkout),
                  report_dir=str(report_dir), created=state.now())
    target = path(attempt_id)
    for directory in (paths.private(), target.parent):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
        os.link(temporary, target)  # one manifest per attempt, never replaced
    finally:
        temporary.unlink(missing_ok=True)
    return target


def load(attempt_id: str) -> dict:
    target = path(attempt_id)
    try:
        info = target.lstat()
    except FileNotFoundError:
        raise ValueError("attempt has no launch manifest") from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or info.st_size > 65536):
        raise ValueError("launch manifest is not trustworthy")
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("launch manifest is unreadable") from None
    if (not isinstance(record, dict) or record.get("v") != 1 or record.keys() != set(_FIELDS)
            or record["attempt_id"] != attempt_id):
        raise ValueError("launch manifest does not belong to this attempt")
    return record
