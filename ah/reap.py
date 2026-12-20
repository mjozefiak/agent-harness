"""Plan and recheck removal of worktrees and terminals owned by this harness."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, locks, paths, state
from .wait import HcError, Terminals, hc, is_address

_WORKTREE = "remove-worktree"
_TERMINAL = "close-terminal"
_STATUS = ("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")


class Unsafe(ValueError):
    """A check could not establish that the operation was safe."""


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
        rows = db.execute("""SELECT attempt_id, run_id, name, cwd, status, t_end, terminal FROM attempts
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


def _git(path, *args, allowed=(0,), mutating=False):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    return _external(["git", "--no-optional-locks", "-C", str(path), *args],
                     f"git {args[0]}", allowed=allowed, env=env, mutating=mutating)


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
           and Path(row["cwd"]).resolve().is_relative_to(path) for row in _attempts()):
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
    path, checkout, branch, settings = worktree_location(row, repos)
    _no_pending_attempt(path)
    _inactive(path, view)
    if _git(path, *_STATUS).stdout:
        raise Unsafe("worktree has uncommitted changes")
    upstream = _git(path, "rev-parse", "--symbolic-full-name", "@{u}", allowed=(0, 128))
    if not upstream.stdout.strip().startswith("refs/remotes/") or upstream.returncode:
        raise Unsafe("no remote upstream")
    if _git(path, "rev-list", "--max-count=1", "@{u}..HEAD").stdout:
        raise Unsafe("worktree has unpushed commits")
    _submodules(path)  # clean and fully pushed, or the worktree stays
    reason = _eligible(row, path, checkout, branch, settings)
    return path, checkout, reason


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
    if not trees and not attempts:
        return []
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
            _, _, reason = _tree_checks(row, cfg["repos"], view)
            item.update(safe=True, reason=reason)
        except (OSError, ValueError, RuntimeError) as exc:
            item.update(safe=False, reason=str(exc))
        items.append(item)
    return items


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


def _submodules(path):
    """Initialized submodule checkouts. Each must be clean and fully pushed, else leave the worktree."""
    markers = []
    for line in _git(path, "ls-files", "--stage", "-z").stdout.split("\0"):
        if not line.startswith("160000 "):
            continue
        name = line.partition("\t")[2]
        child = path / name
        if not name or not child.is_relative_to(path) or child != child.resolve() or child == path:
            raise Unsafe("submodule path escapes worktree")
        if (child / ".git").exists():
            if child.is_mount() or _git(child, *_STATUS, "--ignored=matching").stdout:
                raise Unsafe("submodule contains local content")
            # Everything reachable locally must already exist on a remote: the
            # data is destroyed with the checkout and never archived.
            if (not _git(child, "remote").stdout.strip()
                    or _git(child, "rev-list", "--max-count=1", "HEAD", "--branches", "--not", "--remotes").stdout
                    or _git(child, "rev-parse", "--verify", "--quiet", "refs/stash", allowed=(0, 1)).returncode == 0):
                raise Unsafe("submodule has unpushed commits or a stash")
            markers.append(child)
    return markers


def _worktree_local_submodule_config(path, git_dir):
    """True when every submodule setting lives in this worktree's own config file."""
    output = _git(path, "config", "--show-origin", "--name-only", "--get-regexp",
                  r"^submodule\..*\.", allowed=(0, 1)).stdout
    origins = {line.split("\t", 1)[0] for line in output.splitlines() if line}
    return bool(origins) and origins <= {f"file:{git_dir / 'config.worktree'}"}


def _clear_submodules(path, checkout, children):
    """Remove the submodule checkouts and repositories that block `git worktree remove`.

    A submodule that is clean and fully pushed loses nothing: the remote keeps it.
    Nothing is archived. `deinit` is used only when it cannot edit the config shared
    with the protected checkout; otherwise the checkouts are deleted in place.
    """
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir").stdout.strip())
    common_dir = Path(_git(checkout, "rev-parse", "--path-format=absolute",
                           "--git-common-dir").stdout.strip())
    if not git_dir.is_absolute() or git_dir.resolve().parent != common_dir.resolve() / "worktrees":
        raise Unsafe("cannot verify worktree Git metadata")
    modules = git_dir / "modules"
    if not children and not os.path.lexists(modules):
        return
    if not children:
        raise Unsafe("submodule repositories without a verified checkout")
    if git_dir.resolve() != git_dir or modules.is_symlink():
        raise Unsafe("worktree Git metadata is symlinked")
    if _worktree_local_submodule_config(path, git_dir) and all((c / ".git").is_file() for c in children):
        _git(path, "submodule", "deinit", "--all", mutating=True)
    else:
        for child in children:
            if child.is_symlink() or not child.is_dir():
                raise Unsafe("submodule checkout changed")
            shutil.rmtree(child)
            child.mkdir()
    if os.path.lexists(modules):
        shutil.rmtree(modules)


def _remove(item, repos):
    rows = owned_worktrees(item["path"], item["run_id"])
    if len(rows) != 1:
        raise Unsafe("worktree ownership changed")
    row = rows[0]
    view = Terminals()
    path, checkout, reason = _tree_checks(row, repos, view)
    children = _submodules(path)
    _clear_submodules(path, checkout, children)
    _, _, reason = _tree_checks(row, repos, Terminals())
    _git(checkout, "worktree", "remove", "--", str(path), mutating=True)
    with state.transaction() as db:
        db.execute("""UPDATE worktrees SET removed=?
                      WHERE path=? AND run_id=? AND removed IS NULL""",
                   (state.now(), str(path), row["run_id"]))
    return reason


def apply(plan: list[dict]) -> list[dict]:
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
                        reason = _remove(item, cfg["repos"])
                    else:
                        raise Unsafe("unknown cleanup action")
                    result.update(result="applied", reason=reason)
            except Unsafe as exc:
                result.update(result="skipped", reason=str(exc))
            except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
                result.update(result="error", reason=str(exc))
            results.append(result)
    return results


def _handle(args):
    items = plan()
    if args.apply:
        items = apply(items)
    print(json.dumps(items, ensure_ascii=False))
    return int(any(item.get("result") == "error" for item in items))


def register(subparsers):
    parser = subparsers.add_parser("reap", help="plan cleanup of owned worktrees and terminals")
    parser.add_argument("--apply", action="store_true")
    parser.set_defaults(func=_handle)
