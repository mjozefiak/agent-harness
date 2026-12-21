"""Plan and recheck removal of worktrees and terminals owned by this harness."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import config, locks, paths, state, worktree
from .wait import HcError, Terminals, hc, is_address

_WORKTREE = "remove-worktree"
_TERMINAL = "close-terminal"
_PURGE = "purge-trash"
_STATUS = ("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")


class Unsafe(ValueError):
    """A check could not establish that the operation was safe."""


class CleanupDisabled(RuntimeError):
    """Moving or deleting is switched off until Block B closes docs/FOLLOWUPS.md."""


def disabled(what):
    """First statement of every function that moves or deletes: importing it does not make it usable."""
    raise CleanupDisabled(f"{what} disabled until Block B (see docs/FOLLOWUPS.md)")


@contextmanager
def _read_state():
    # A dry run must not initialize/migrate or take a SQLite write transaction.
    path = paths.database()
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def owned_worktrees(path=None, run_id=None):
    with _read_state() as db:
        if db is None:
            return []
        rows = db.execute("""SELECT w.*, r.status AS run_status FROM worktrees w JOIN runs r USING(run_id)
                             WHERE w.removed IS NULL AND w.repo=r.repo
                             AND (? IS NULL OR w.path=?) AND (? IS NULL OR w.run_id=?)
                             ORDER BY w.path""", (path, path, run_id, run_id))
        return [dict(row) for row in rows]


def _attempts(attempt_id=None):
    with _read_state() as db:
        if db is None:
            return []
        rows = db.execute("""SELECT attempt_id, run_id, name, cwd, worktree, status, t_end, terminal FROM attempts
                             WHERE (? IS NULL OR attempt_id=?) ORDER BY t_intent""",
                          (attempt_id, attempt_id))
        return [dict(row) for row in rows]


def _external(command, operation, *, allowed=(0,), env=None, mutating=False):
    error = ValueError if mutating else Unsafe
    try:
        proc = subprocess.run(command, capture_output=True, text=True, errors="surrogateescape",
                              timeout=30, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise error(f"{operation} unavailable") from exc
    if proc.returncode not in allowed:
        raise error(f"{operation} failed (exit {proc.returncode})")
    return proc


def _git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git(path, *args, allowed=(0,), mutating=False, options=()):
    """Run git in `path` without the caller's GIT_* redirects. `options` are `-c key=value` pairs."""
    prefix = [part for option in options for part in ("-c", option)]
    return _external(["git", "--no-optional-locks", *prefix, "-C", str(path), *args],
                     f"git {args[0]}", allowed=allowed, env=_git_env(), mutating=mutating)


def _registered(checkout, path):
    output = _git(checkout, "worktree", "list", "--porcelain", "-z").stdout
    for index, record in enumerate(output.split("\0\0")):
        fields = dict(part.split(" ", 1) if " " in part else (part, "")
                      for part in record.strip("\0").split("\0"))
        if fields.get("worktree") == str(path):
            if index == 0 or "locked" in fields or "prunable" in fields:
                raise Unsafe("main, locked or prunable worktree")
            return fields.get("branch")
    raise Unsafe("path is not registered in the configured repo")


def worktree_location(row, repos):
    settings = repos.get(row["repo"])
    if settings is None:
        raise Unsafe("unknown worktree repo")
    path = Path(row["path"])
    base = Path(settings["worktree_base"]).expanduser().resolve()
    checkout = Path(settings["checkout"]).expanduser().resolve()
    if (not path.is_absolute() or path != path.resolve() or path == base
            or not path.is_relative_to(base) or not path.is_dir()):
        raise Unsafe("worktree path missing or outside its configured base")
    for repo in repos.values():
        protected = Path(repo["checkout"]).expanduser().resolve()
        if path.is_relative_to(protected) or protected.is_relative_to(path):
            raise Unsafe("path overlaps a protected checkout")
    branch = row["branch"].removeprefix("refs/heads/")
    if branch in ("main", "master") or not branch:
        raise Unsafe("protected or invalid branch")
    if _registered(checkout, path) != "refs/heads/" + branch:
        raise Unsafe("registered worktree branch changed")
    return path, checkout, branch, settings


def _inactive(path, view):
    if Path.cwd().resolve().is_relative_to(path):
        raise Unsafe("current working directory uses this worktree")
    if view is None:
        raise Unsafe("hc terminal inventory unavailable")
    try:
        inventory = view.inventory()
    except HcError:
        raise Unsafe("hc terminal inventory unavailable") from None
    for row in inventory:
        if row.get("state") == "finished":
            continue
        if row.get("state") != "live" or not is_address(row.get("address")):
            raise Unsafe("unknown hc terminal state or address")
        detail = row
        if not (isinstance(row.get("foreground"), dict) and row["foreground"].get("cwd")):
            try:
                detail = view.detail(row["address"])
            except HcError:
                raise Unsafe("cannot verify current hc terminal directory") from None
            if detail is None:
                continue  # A foreign terminal that closed meanwhile cannot use the worktree.
        foreground = detail.get("foreground") or {}
        if not isinstance(foreground, dict):
            raise Unsafe("invalid hc foreground directory")
        cwds = [value for value in (row.get("cwd"), detail.get("cwd"), foreground.get("cwd"))
                if value]
        if not cwds or not all(isinstance(value, str) and Path(value).is_absolute() for value in cwds):
            raise Unsafe("unknown hc terminal directory")
        if any(Path(cwd).resolve().is_relative_to(path) for cwd in cwds):
            raise Unsafe("live hc terminal uses this worktree")


def _no_pending_attempt(path):
    if any(row["status"] in ("intent", "launched", "running")
           and any(place and Path(place).resolve().is_relative_to(path) for place in (row["cwd"], row["worktree"]))
           for row in _attempts()):
        raise Unsafe("worktree has an active attempt")


def _eligible(row, path, checkout, branch, settings):
    if row["run_status"] == "closed":
        return "run closed"
    base = "refs/remotes/origin/main"
    tip = _git(path, "rev-parse", "--verify", "HEAD").stdout.strip()
    if re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", tip) is None:
        raise Unsafe("invalid branch tip")
    base_tip = _git(checkout, "rev-parse", "--verify", base, allowed=(0, 128)).stdout.strip()
    if base_tip and tip != base_tip:
        ancestor = _git(checkout, "merge-base", "--is-ancestor", tip, base_tip, allowed=(0, 1))
        if ancestor.returncode == 0:
            return "branch merged into origin/main"
    # Squash merges need evidence for this exact tip, not just the branch name.
    command = ["gh", "pr", "list", "--repo", settings["github"], "--state", "merged",
               "--base", "main", "--head", branch, "--limit", "20", "--json", "headRefOid"]
    env = {**os.environ, "GH_CONFIG_DIR": str(Path(settings["gh_config_dir"]).expanduser()),
           "GH_PROMPT_DISABLED": "1"}
    result = json.loads(_external(command, "merged PR lookup", env=env).stdout)
    if isinstance(result, list) and any(isinstance(pr, dict) and pr.get("headRefOid") == tip
                                        for pr in result):
        return "exact branch tip matches a merged PR into main"
    raise Unsafe("merge unverified and run open")


def _tree_checks(row, repos, view):
    """All removal checks. The hc terminal check comes last, after the slow merged-PR lookup,
    so the answer is as close to the removal as the caller's own `view` is to now."""
    path, checkout, branch, settings = worktree_location(row, repos)
    _no_pending_attempt(path)
    if _git(path, *_STATUS).stdout:
        raise Unsafe("worktree has uncommitted changes")
    upstream = _git(path, "rev-parse", "--symbolic-full-name", "@{u}", allowed=(0, 128))
    if not upstream.stdout.strip().startswith("refs/remotes/") or upstream.returncode:
        raise Unsafe("no remote upstream")
    if _git(path, "rev-list", "--max-count=1", "@{u}..HEAD", "--").stdout:
        raise Unsafe("worktree has unpushed commits")
    reason = _eligible(row, path, checkout, branch, settings)
    children = _submodules(path, checkout)
    _inactive(path, view)
    return path, checkout, reason, children


def _terminal_reason(row, grace):
    if row["status"] in state.FINAL:
        return "attempt " + row["status"]
    if row["status"] == "reported" and row["t_end"]:
        ended = datetime.fromisoformat(row["t_end"])
        if ended.tzinfo and datetime.now(timezone.utc) - ended >= timedelta(seconds=grace):
            return "report retention elapsed"
    return None


def _close_target(row, view):
    if view is None:
        raise Unsafe("hc terminal inventory unavailable")
    try:
        terminal = view.owned(row)
    except HcError as exc:
        raise Unsafe(str(exc)) from None
    if terminal is None:
        raise Unsafe("no owned terminal in hc")
    if terminal["address"] == os.environ.get("HC_TERMINAL_ID"):
        raise Unsafe("current terminal")
    if terminal.get("state") not in ("live", "finished"):
        raise Unsafe("terminal liveness unverified")
    return terminal


def plan() -> list[dict]:
    cfg = config.load()
    trees = owned_worktrees()
    grace = cfg["policy"]["reported_terminal_grace_seconds"]
    attempts = [(row, reason) for row in _attempts() if (reason := _terminal_reason(row, grace))]
    days = cfg["policy"]["trash_retention_days"]
    purges = [dict(action=_PURGE, path=str(entry), run_id=None, safe=True,
                   reason=f"trashed more than {days} days ago") for entry in _expired_trash(days)]
    if not trees and not attempts:
        return purges
    view = Terminals()
    try:
        view.inventory()
    except HcError:
        view = None
    items = []
    for row, reason in attempts:
        item = dict(action=_TERMINAL, path=row["cwd"], run_id=row["run_id"],
                    attempt_id=row["attempt_id"])
        try:
            terminal = _close_target(row, view)
            item.update(safe=True, reason=reason, terminal=terminal["address"])
        except (Unsafe, HcError) as exc:
            item.update(safe=False, reason=str(exc))
        items.append(item)
    for row in trees:
        item = dict(action=_WORKTREE, path=row["path"], run_id=row["run_id"])
        try:
            _, _, reason, _ = _tree_checks(row, cfg["repos"], view)
            item.update(safe=True, reason=reason)
        except (OSError, ValueError, RuntimeError) as exc:
            item.update(safe=False, reason=str(exc))
        items.append(item)
    return items + purges


def _close(item, grace):
    rows = _attempts(item["attempt_id"])
    if not rows or rows[0]["run_id"] != item["run_id"] or rows[0]["cwd"] != item["path"]:
        raise Unsafe("attempt ownership changed")
    row = rows[0]
    reason = _terminal_reason(row, grace)
    if reason is None:
        raise Unsafe("attempt no longer eligible")
    terminal = _close_target(row, Terminals())
    if terminal["address"] != item["terminal"]:
        raise Unsafe("owned terminal address changed")
    address = terminal["address"]
    if terminal["state"] == "live":
        hc("kill", address)
        try:
            terminal = Terminals().owned(row)
        except HcError as exc:
            raise Unsafe(str(exc)) from None
        if terminal is None:
            return reason
        if terminal["address"] != address or terminal.get("state") != "finished":
            raise Unsafe("cannot confirm the killed terminal is the same finished terminal")
    hc("rm", address)
    return reason


def _check_refs(path, *prefix):
    """Include detached HEAD, local tags and all other refs, even without a checkout."""
    def git(*args, **kwargs):
        result = _git(path, *prefix, *args, **kwargs)
        if result.stderr:
            raise Unsafe("cannot verify submodule references")
        return result

    # The trailing `--` is required: a repository root always has a `HEAD` file, and with
    # `--work-tree=.` Git refuses an argument that is both a revision and a path (exit 128).
    # `--reflog` counts a commit that only a reflog still reaches, such as one made on a detached
    # HEAD before `submodule update` checked out the pinned commit again.
    if (not git("remote").stdout.strip()
            or git("rev-list", "--max-count=1", "HEAD", "--all", "--reflog", "--not", "--remotes", "--").stdout
            or git("rev-parse", "--verify", "--quiet", "refs/stash", allowed=(0, 1)).returncode == 0):
        raise Unsafe("submodule has unpushed commits or a stash")


def _check_module_store(root):
    # Module names may contain slashes. Descend through namespace directories and
    # each repository's own modules/ directory, never through its object database.
    try:
        root.lstat()
    except FileNotFoundError:
        return
    if root.is_symlink() or not root.is_dir() or root.is_mount():
        raise Unsafe("unverified submodule storage")
    for entry in root.iterdir():
        if entry.is_symlink() or not entry.is_dir() or entry.is_mount():
            raise Unsafe("unknown data in submodule storage")
        if not os.path.lexists(entry / "HEAD"):
            if not any(entry.iterdir()):
                raise Unsafe("incomplete submodule repository")
            _check_module_store(entry)
            continue
        if not all((entry / name).is_dir() and not (entry / name).is_symlink()
                   for name in ("objects", "refs")) or (entry / "HEAD").is_symlink():
            raise Unsafe("invalid submodule repository")
        # core.worktree can point to a missing directory after deinit.
        _check_refs(entry, "--git-dir=.", "--work-tree=.")
        # A nonstandard nested repository or linked worktree must never be
        # swept up merely because its parent was safe.
        standard = {"branches", "hooks", "info", "logs", "modules", "objects", "refs", "rr-cache", "reftable"}
        for child in entry.iterdir():
            if child.is_symlink() or (child.is_dir() and child.name not in standard):
                raise Unsafe("unverified nested submodule data")
        _check_module_store(entry / "modules")


def _check_checkouts(path):
    markers = []
    for line in _git(path, "ls-files", "--stage", "-z").stdout.split("\0"):
        if not line.startswith("160000 "):
            continue
        name = line.partition("\t")[2]
        child = path / name
        if not name or not child.is_relative_to(path) or child != child.resolve() or child == path:
            raise Unsafe("submodule path escapes worktree")
        if os.path.lexists(child / ".git"):
            if (child.is_mount() or (child / ".git").is_symlink()
                    or _git(child, *_STATUS, "--ignored=matching").stdout):
                raise Unsafe("submodule contains local content")
            _check_refs(child)
            _check_checkouts(child)
            markers.append(child)
        elif child.exists() and any(child.iterdir()):
            raise Unsafe("unverified content in deinitialized submodule")
    return markers


def worktree_git_dir(path, checkout):
    """The worktree's own Git directory, proven to be one of the protected checkout's linked worktrees."""
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir").stdout.strip())
    common_dir = Path(_git(checkout, "rev-parse", "--path-format=absolute",
                           "--git-common-dir").stdout.strip())
    if (not git_dir.is_absolute() or git_dir.resolve() != git_dir
            or git_dir.parent != common_dir.resolve() / "worktrees"):
        raise Unsafe("cannot verify worktree Git metadata")
    return git_dir


def _submodules(path, checkout):
    git_dir = worktree_git_dir(path, checkout)
    _check_module_store(git_dir / "modules")
    return git_dir, _check_checkouts(path)


def _trash_name(path, settings):
    base = Path(settings["worktree_base"]).expanduser().resolve()
    return "__".join(path.relative_to(base).parts)


def _to_trash(path, git_dir, checkout, row, settings):
    """Move the worktree, its Git directory (with every submodule repository in it) out of the way.

    Nothing is deleted: `<state dir>/trash/<date>/<name>/{tree,gitdir,trash.json}` keeps it all
    until `trash_retention_days` have passed. Without its administrative directory the
    checkout no longer lists the worktree, so no `git worktree prune` is needed (and none is
    run: it would also drop the registrations of unrelated worktrees that are merely unmounted).
    Putting `gitdir` back where `trash.json` says and running `git worktree repair` restores it."""
    disabled("reap _to_trash")
    day = state.now()[:10]
    target = paths.trash() / day / _trash_name(path, settings)
    suffix = 1
    while os.path.lexists(target):
        suffix += 1
        target = target.with_name(f"{target.name}-{suffix}")
    target.mkdir(mode=0o700, parents=True)
    moved = []
    try:
        for source, destination in ((path, target / "tree"), (git_dir, target / "gitdir")):
            os.rename(source, destination)
            moved.append((source, destination))
        (target / "trash.json").write_text(json.dumps(dict(
            trashed=state.now(), repo=row["repo"], run_id=row["run_id"], branch=row["branch"],
            worktree=str(path), gitdir=str(git_dir), checkout=str(checkout),
            restore="move tree and gitdir back, then `git worktree repair`")), encoding="utf-8")
    except OSError as exc:
        for source, destination in reversed(moved):
            try:
                os.rename(destination, source)
            except OSError:
                pass
        try:
            target.rmdir()
        except OSError:
            pass
        raise Unsafe(f"cannot move the worktree to the trash ({exc.strerror}); it stays where it is") from None
    return target


def _remove(item, repos):
    """Each worktree gets its own hc snapshots, both taken after the slow lookups: a snapshot
    kept from an earlier worktree or from before a network call would not show a terminal
    that entered this one since. Whatever appears in the worktree meanwhile is moved with it."""
    disabled("reap _remove")
    rows = owned_worktrees(item["path"], item["run_id"])
    if len(rows) != 1:
        raise Unsafe("worktree ownership changed")
    row = rows[0]
    _tree_checks(row, repos, Terminals())
    _no_pending_attempt(Path(row["path"]))
    # The last look at hc is the end of these checks: only a state read separates it from the move.
    path, checkout, reason, (git_dir, _) = _tree_checks(row, repos, Terminals())
    _no_pending_attempt(path)
    _to_trash(path, git_dir, checkout, row, repos[row["repo"]])
    with state.transaction() as db:
        db.execute("""UPDATE worktrees SET removed=?
                      WHERE path=? AND run_id=? AND removed IS NULL""",
                   (state.now(), str(path), row["run_id"]))
    return reason


def _expired_trash(days):
    root = paths.trash()
    if root.is_symlink() or not root.is_dir():
        return []
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days)
    expired = []
    for folder in sorted(root.iterdir()):
        try:
            trashed = date.fromisoformat(folder.name)
        except ValueError:
            continue  # not ours
        if folder.is_symlink() or not folder.is_dir() or trashed > cutoff:
            continue
        expired.extend(sorted(folder.iterdir()))
    return expired


def _purge(item, days):
    """The only place anything is deleted: trash older than the retention, nothing else."""
    disabled("reap _purge")
    entry = Path(item["path"])
    root = paths.trash().resolve()
    if entry.parent.parent != root or entry not in _expired_trash(days):
        raise Unsafe("not expired trash")
    if entry.is_symlink() or not entry.is_dir():
        entry.unlink()
    else:
        shutil.rmtree(entry)
    try:
        entry.parent.rmdir()
    except OSError:
        pass
    return f"trashed more than {days} days ago"


def apply(plan: list[dict]) -> list[dict]:
    disabled("reap apply")
    cfg = config.load()
    results = []
    with locks.state_lock("cleanup"):
        for item in plan:
            result = dict(item, result="skipped")
            try:
                if item.get("safe") is True:
                    if item["action"] == _TERMINAL:
                        reason = _close(item, cfg["policy"]["reported_terminal_grace_seconds"])
                    elif item["action"] == _WORKTREE:
                        with worktree.dispatch_lock():
                            reason = _remove(item, cfg["repos"])
                    elif item["action"] == _PURGE:
                        reason = _purge(item, cfg["policy"]["trash_retention_days"])
                    else:
                        raise Unsafe("unknown cleanup action")
                    result.update(result="applied", reason=reason)
            except Unsafe as exc:
                result.update(result="skipped", reason=str(exc))
            except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
                result.update(result="error", reason=str(exc))
            results.append(result)
    return results


APPLY_DISABLED = "reap apply disabled until Block B (see docs/FOLLOWUPS.md)"


def _handle(args):
    if args.apply:
        # Cleanup stays a plan until its remaining holes are closed (docs/FOLLOWUPS.md). `apply()`
        # and the helpers below are kept for that work; nothing on the command line reaches them.
        print(f"ah reap: {APPLY_DISABLED}", file=sys.stderr)
        return 2
    from . import inbox  # inbox -> manifest -> reap: imported late
    inbox.ingest_quietly()  # a sandboxed agent's report only exists in its inbox until now
    items = plan()
    print(json.dumps(items, ensure_ascii=False))
    return int(any(item.get("result") == "error" for item in items))


def register(subparsers):
    parser = subparsers.add_parser("reap", help="plan cleanup of owned worktrees and terminals")
    parser.add_argument("--apply", action="store_true", help="disabled until Block B")
    parser.set_defaults(func=_handle)
