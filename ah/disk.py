"""Reclaim local build caches on the state volume when it is below policy."""
import json
import os
import shutil
import stat
import sys
from pathlib import Path

from . import config, locks, paths, reap, worktree
from .wait import HcError, Terminals


def _volume():
    path = paths.state_dir()
    while not path.exists():
        path = path.parent
    return path


def _threshold(cfg):
    return cfg["policy"]["disk_min_free_gb"] * 10**9


def _allocated(cache, device):
    pending = [cache]
    seen = set()
    size = 0
    while pending:
        path = pending.pop()
        info = path.lstat()
        if info.st_dev != device or (stat.S_ISDIR(info.st_mode) and path.is_mount()):
            raise reap.Unsafe("build cache crosses a filesystem boundary")
        if (info.st_dev, info.st_ino) in seen:
            continue
        seen.add((info.st_dev, info.st_ino))
        size += info.st_blocks * 512
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
    return size


def _check(row, cfg, inventory, device):
    path, checkout, branch, settings = reap.worktree_location(row, cfg["repos"])
    cache = path / ".build"
    try:
        info = cache.lstat()
    except FileNotFoundError as exc:
        raise reap.Unsafe("build cache absent") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_dev != device:
        raise reap.Unsafe("build cache is not a directory on the monitored volume")
    reap._no_pending_attempt(path)
    reap._inactive(path, inventory)
    if reap._git(path, "ls-files", "-z", "--", ".build").stdout:
        raise reap.Unsafe("build cache contains tracked files")
    reason = reap._eligible(row, path, checkout, branch, settings)
    return cache, info, reason


def _inventory():
    view = Terminals()
    try:
        view.inventory()
    except HcError:
        return None
    return view


def plan() -> dict:
    cfg = config.load()
    threshold = _threshold(cfg)
    volume = _volume()
    free = shutil.disk_usage(volume).free
    items = []
    if free < threshold:
        rows = reap.owned_worktrees()
        inventory = _inventory() if rows else None
        device = volume.stat().st_dev
        for row in rows:
            path = Path(row["path"]) / ".build"
            if not os.path.lexists(path):
                continue
            item = dict(action="remove-build-cache", path=str(path), run_id=row["run_id"])
            try:
                cache, _, reason = _check(row, cfg, inventory, device)
                item.update(safe=True, reason=reason, bytes=_allocated(cache, device))
            except (OSError, ValueError, RuntimeError) as exc:
                item.update(safe=False, reason=str(exc), bytes=0)
            items.append(item)
        items.sort(key=lambda item: (-item["bytes"], item["path"]))
    return {"free_bytes": free, "threshold_bytes": threshold, "items": items}


def _remove(item, cfg, device):
    reap.disabled("disk _remove")
    path = Path(item["path"])
    if path.name != ".build" or item["action"] != "remove-build-cache":
        raise reap.Unsafe("not a build cache")
    rows = reap.owned_worktrees(str(path.parent), item["run_id"])
    if len(rows) != 1:
        raise reap.Unsafe("worktree ownership changed")
    cache, info, reason = _check(rows[0], cfg, Terminals(), device)
    _allocated(cache, device)  # Reject mounts added since the plan was made.
    if not shutil.rmtree.avoids_symlink_attacks:
        raise reap.Unsafe("platform cannot remove directories safely")
    fd = os.open(cache.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current = os.stat(cache.name, dir_fd=fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise reap.Unsafe("build cache changed since validation")
        reap._no_pending_attempt(cache.parent)
        reap._inactive(cache.parent, Terminals())  # a new snapshot for every item, taken after the lookups
        shutil.rmtree(cache.name, dir_fd=fd)
    finally:
        os.close(fd)
    return reason


def apply(plan: dict) -> dict:
    reap.disabled("disk apply")
    cfg = config.load()
    volume = _volume()
    threshold = _threshold(cfg)
    free = shutil.disk_usage(volume).free
    results = []
    with locks.state_lock("cleanup"):
        for item in plan["items"]:
            result = dict(item, result="skipped")
            try:
                if item.get("safe") is True:
                    if shutil.disk_usage(volume).free >= threshold:
                        result["reason"] = "disk pressure cleared"
                    else:
                        with worktree.dispatch_lock():
                            reason = _remove(item, cfg, volume.stat().st_dev)
                        result.update(result="applied", reason=reason)
            except reap.Unsafe as exc:
                result["reason"] = str(exc)
            except (OSError, ValueError, KeyError, RuntimeError) as exc:
                result.update(result="error", reason=str(exc))
            results.append(result)
    return {"free_bytes": free, "free_after_bytes": shutil.disk_usage(volume).free,
            "threshold_bytes": threshold, "items": results}


APPLY_DISABLED = "disk apply disabled until Block B (see docs/FOLLOWUPS.md)"


def _handle(args):
    if args.apply:
        # Removing `.build` has no retention or trash yet: it stays a plan (docs/FOLLOWUPS.md).
        print(f"ah disk: {APPLY_DISABLED}", file=sys.stderr)
        return 2
    result = plan()
    print(json.dumps(result, ensure_ascii=False))
    return int(any(item.get("result") == "error" for item in result["items"]))


def register(subparsers):
    parser = subparsers.add_parser("disk", help="plan build-cache cleanup below the disk threshold")
    parser.add_argument("--apply", action="store_true", help="disabled until Block B")
    parser.set_defaults(func=_handle)
