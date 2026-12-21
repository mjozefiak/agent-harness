"""Create and register owned Git worktrees."""
import fcntl
import os
import sqlite3
import subprocess
from contextlib import contextmanager
from pathlib import Path

from . import config, paths, state


class WorktreeError(ValueError):
    pass


@contextmanager
def dispatch_lock():
    """Serialize ownership checks and start handoffs in one state directory."""
    root = paths.state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def contains(root: Path, path: Path) -> bool:
    if path.is_relative_to(root):
        return True
    # Match the filesystem's spelling rules, including case-insensitive APFS.
    if root.exists():
        for candidate in (path, *path.parents):
            try:
                if root.samefile(candidate):
                    return True
            except FileNotFoundError:
                continue
    return False


def overlaps(first: Path, second: Path) -> bool:
    """One contains the other, in either direction."""
    return contains(first, second) or contains(second, first)


def protected(cfg, path, *, include_parents=False):
    for repo in cfg["repos"].values():
        if not repo["protected"]:
            continue
        root = Path(repo["checkout"]).expanduser().resolve()
        if contains(root, path) or (include_parents and contains(path, root)):
            return True
    return False


def _git(cwd, args, action, *, timeout=60):
    # Discard process-local repository redirects before operating on an explicit checkout.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(["git", "-C", str(cwd), *args], env=env, text=True,
                              capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git {action} failed ({type(exc).__name__})") from None
    if proc.returncode:
        raise WorktreeError(f"git {action} failed (exit {proc.returncode})")
    return proc.stdout.strip()


def new(repo: str, branch: str, base: str = "origin/main", *, run_id: str | None = None) -> Path:
    cfg = config.load()
    entry = cfg["repos"].get(repo)
    if entry is None:
        raise WorktreeError("unknown repository")
    if not branch or branch.startswith("-") or any(p in {"", ".", ".."} for p in branch.split("/")):
        raise WorktreeError("invalid branch name")
    if not base or base.startswith("-"):
        raise WorktreeError("invalid base reference")

    checkout = Path(entry["checkout"]).expanduser().resolve()
    root = Path(entry["worktree_base"]).expanduser().resolve()
    target = root / branch
    with dispatch_lock():
        if os.path.lexists(target):
            raise WorktreeError(f"worktree path already exists: {target}")
        if target.resolve() != target or protected(cfg, target, include_parents=True):
            raise WorktreeError("worktree path escapes its base or overlaps a protected checkout")
        # A misconfigured base must not point into the state directory or its scratchpad.
        if contains(paths.state_dir(), target):
            raise WorktreeError("worktree path is inside the state directory")
        _git(checkout, ["check-ref-format", "refs/heads/" + branch], "check branch name")
        sha = _git(checkout, ["rev-parse", "--verify", "--end-of-options", base + "^{commit}"],
                   "resolve base reference")
        with state.transaction() as db:
            if run_id is not None:
                owner = db.execute("SELECT repo FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if owner is None or owner["repo"] != repo:
                    raise WorktreeError("worktree run does not own this repository")
            existing = db.execute(
                "SELECT path FROM worktrees WHERE removed IS NULL AND (path=? OR run_id=?)",
                (str(target), run_id)).fetchone()
            if existing is not None:
                raise WorktreeError("worktree path or run already has an owner")

        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(checkout, ["worktree", "add", "-b", branch, "--", str(target), sha], "worktree add")
            if entry["submodules"]:
                _git(target, ["submodule", "update", "--init", "--recursive"], "submodule update", timeout=600)
        except WorktreeError as exc:
            raise WorktreeError(f"{exc}. Inspect {target} before retrying") from None
        try:
            owner = run_id or state.create_run(branch, repo)
            with state.transaction() as db:
                db.execute("INSERT INTO worktrees(path,repo,branch,run_id,created) VALUES(?,?,?,?,?)",
                           (str(target), repo, branch, owner, state.now()))
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise WorktreeError(f"worktree exists at {target}; recording ownership failed "
                                f"({type(exc).__name__})") from None
    return target


def register(subparsers):
    parser = subparsers.add_parser("worktree")
    commands = parser.add_subparsers(required=True)
    create = commands.add_parser("new")
    create.add_argument("repo")
    create.add_argument("branch")
    create.add_argument("--base", default="origin/main")
    create.add_argument("--run-id")
    create.set_defaults(func=handler)


def handler(args) -> int:
    print(new(args.repo, args.branch, base=args.base, run_id=args.run_id))
    return 0
