"""Append-only events. V1 lines are independent starts, even for repeated names."""
import fcntl
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Iterator

from . import config, locks, models, paths
from .state import now

_IDS = ("attempt_id", "run_id", "task_id")
_EVENTS = ("start", "end", "outcome")
_END_OUTCOMES = ("failed", "abandoned", "blocked")
# v1 rows may hold a bare alias. They all predate the 5.6 models, so they keep the meaning
# the alias had then; `[aliases]` can move on without relabelling history. v2 stores full IDs.
_V1_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5",
               "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-2"}


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("expected an ISO date or timestamp")
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _valid_ids(event):
    return all(isinstance(event.get(k), str) and event[k].strip() for k in _IDS)


def append(ev: str, *, attempt_id: str, run_id: str, task_id: str, **fields) -> None:
    event = dict(fields, v=2, ev=ev, attempt_id=attempt_id, run_id=run_id, task_id=task_id)
    if ev not in _EVENTS or not _valid_ids(event):
        raise ValueError("invalid event or missing attempt_id/run_id/task_id")
    _timestamp(event.setdefault("t", now()))
    if ev == "end":
        status = event.get("status")
        if not isinstance(status, str) or not status.strip():
            raise ValueError("end status required")
        if status in _END_OUTCOMES and not event.get("outcome"):
            event["outcome"] = status
    if ev == "outcome" and not event.get("outcome"):
        raise ValueError("outcome required")
    if event.get("model"):
        event["model"], effort = models.resolve(config.load(), event["model"], event.get("effort"))
        if effort is not None:
            event["effort"] = effort
    line = (json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n").encode()
    path = paths.ledger()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        # Keep a partial final line from swallowing the next event after a crash.
        if f.seek(0, 2):
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def read() -> Iterator[dict]:
    try:
        stream = paths.ledger().open("rb")
    except FileNotFoundError:
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        # Snapshot the append boundary. Never hold a shared lock across a yield.
        remaining = os.fstat(stream.fileno()).st_size
        fcntl.flock(stream, fcntl.LOCK_UN)
        while remaining:
            line = stream.readline(remaining)
            if not line:
                break
            remaining -= len(line)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get("v", 1) == 1:
                yield event
            elif event["v"] == 2 and event.get("ev") in _EVENTS and _valid_ids(event):
                yield event


def ensure_start(row, *, cli_version=None):
    """Serialize launch and crash recovery so a fast report cannot duplicate a start."""
    fields = ("name", "role", "profile", "provider", "account", "client", "model",
              "effort", "terminal", "meter_before")
    with locks.state_lock("starts"):
        if any(event.get("v") == 2 and event.get("ev") == "start"
               and all(event[key] == row[key] for key in _IDS) for event in read()):
            return
        append("start", **{key: row[key] for key in (*_IDS, *fields)},
               t=row["t_launch"] or row["t_intent"], harness="ah", cli_version=cli_version)


def _starts():
    attempts = defaultdict(dict)
    for event in read():
        if event.get("v", 1) == 1:
            yield event, None, None
        else:
            key = tuple(event[k] for k in _IDS)
            attempts[key].setdefault(event["ev"], event)
    for events in attempts.values():
        if "start" in events:
            yield events["start"], events.get("end"), events.get("outcome")


def _time(event):
    try:
        return _timestamp(event.get("t"))
    except ValueError:
        return None


def _label(event, key):
    value = event.get(key)
    return value if isinstance(value, str) and value else "?"


def stats(since: str | None = None, *, by_effort: bool = False) -> list[dict]:
    cutoff = _timestamp(since) if since else None
    groups = {}
    cfg = config.load()
    for start, end, result in _starts():
        t = _time(start)
        if cutoff and (t is None or t < cutoff):
            continue
        model = _label(start, "model")
        if start.get("v", 1) == 1:
            model = _V1_ALIASES.get(model, model)
        model, suffix = models.resolve(cfg, model)
        provider = _label(start, "provider")
        if provider in cfg["accounts"]:
            provider = cfg["accounts"][provider]["provider"]
        key = _label(start, "role"), provider, model
        if by_effort:
            key += (_label({"effort": start.get("effort") or suffix}, "effort"),)
        row = groups.setdefault(key, dict(role=key[0], provider=provider, model=key[2],
                                starts=0, timed=0, seconds=0.0, outcomes=Counter()))
        if by_effort:
            row["effort"] = key[3]
        row["starts"] += 1
        finish = _time(end) if end else None
        if t and finish and finish >= t:
            row["seconds"] += (finish - t).total_seconds()
            row["timed"] += 1
        outcome = (result or {}).get("outcome") or (end or {}).get("outcome")
        if not outcome and end and end.get("status") in _END_OUTCOMES:
            outcome = end["status"]
        if isinstance(outcome, str) and outcome:
            row["outcomes"][outcome] += 1
    return [groups[key] for key in sorted(groups)]
