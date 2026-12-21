"""The report channel of a sandboxed agent.

A Codex agent in `workspace-write` may write its report directory and one inbox directory
named after its attempt, and nothing else: not `state.db`, not the locks, not the Git
metadata. `ah done` (with `AH_SANDBOXED=1`) therefore only drops `done.json` into that inbox.
The orchestrator moves it into the real state: `ah wait`, `ah reap` and `ah commit` call
`ingest()` first. Everything in the inbox is untrusted input and is validated against the
launch manifest, which only `ah launch` writes.
"""
import json
import os
import re
import sqlite3
import stat
import sys
from pathlib import Path

from . import locks, manifest, paths, state

STATUSES = ("completed", "blocked", "failed")
_ID = re.compile(r"a_[0-9a-f]{16}")
_LIMIT = 65536


def directory(attempt_id: str) -> Path:
    return paths.inbox() / attempt_id


def submit(attempt_id: str, status: str, report: Path) -> Path:
    """The sandboxed side of `ah done`: touches the attempt's inbox and nothing else."""
    if not _ID.fullmatch(attempt_id or ""):
        raise ValueError("a sandboxed `ah done` needs the attempt ID (AH_ATTEMPT_ID), not a name")
    if status not in STATUSES:
        raise ValueError("invalid report status")
    try:
        resolved = report.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("report must be an existing file") from exc
    if not resolved.is_file():
        raise ValueError("report must be an existing file")
    inbox = directory(attempt_id)
    if not inbox.is_dir():
        raise ValueError("this attempt has no inbox")
    target = inbox / "done.json"
    temporary = inbox / f"done.json.{os.getpid()}.tmp"
    payload = dict(v=1, attempt_id=attempt_id, status=status, report_path=str(resolved), t=state.now())
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _warn(message):
    print("ah: warning: " + " ".join(str(message).split())[:300], file=sys.stderr)


def _read(path: Path) -> dict:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT:
        raise ValueError("done.json is not a regular file of reasonable size")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(payload, dict) or payload.get("v") != 1
            or not all(isinstance(payload.get(key), str) for key in ("attempt_id", "status", "report_path"))):
        raise ValueError("done.json has an unexpected shape")
    return payload


def _accept(attempt_id: str, payload: dict) -> None:
    from . import done  # done imports this module lazily too: keep the cycle out of import time
    if payload["attempt_id"] != attempt_id:
        raise ValueError("done.json names a different attempt")
    if payload["status"] not in STATUSES:
        raise ValueError("invalid report status")
    row = state.find_attempt(attempt_id)
    if row is None or row["attempt_id"] != attempt_id:
        raise ValueError("unknown attempt")
    record = manifest.load(attempt_id)
    if (record["run_id"], record["repo"], record["client"]) != (row["run_id"], row["repo"], row["client"]):
        raise ValueError("database and launch manifest disagree")
    try:
        report = Path(payload["report_path"]).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("report does not exist") from None
    allowed = Path(record["report_dir"]).resolve()
    if not report.is_file() or not report.is_relative_to(allowed):
        raise ValueError("report is not a file under the attempt's report directory")
    done.report(attempt_id, payload["status"], report)


def ingest() -> list[str]:
    """Record every valid `done.json` waiting in an inbox. Returns the attempt IDs it recorded.

    A malformed or refused report is renamed `done.rejected` and warned about once. A failure
    of the database or the disk leaves the file where it is, to be retried by the next call."""
    root = paths.inbox()
    if not root.is_dir():
        return []
    recorded = []
    with locks.state_lock("inbox"):
        for entry in sorted(root.iterdir()):
            file = entry / "done.json"
            if (not _ID.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir()
                    or not os.path.lexists(file)):
                continue
            try:
                _accept(entry.name, _read(file))
            except (OSError, sqlite3.Error) as exc:
                _warn(f"inbox {entry.name}: will retry ({type(exc).__name__})")
                continue
            except ValueError as exc:
                try:
                    os.replace(file, entry / "done.rejected")
                except OSError:
                    pass
                _warn(f"inbox {entry.name}: report refused: {exc}")
                continue
            try:
                os.replace(file, entry / "done.ingested")
            except OSError:
                pass
            recorded.append(entry.name)
    return recorded


def ingest_quietly() -> list[str]:
    """`ingest()` for commands whose own job must not fail because the inbox could not be read."""
    try:
        return ingest()
    except (OSError, ValueError, sqlite3.Error) as exc:
        _warn(f"inbox could not be read ({type(exc).__name__})")
        return []
