"""Wait for a fixed membership of attempts, independent of hc parent links."""
import json
import math
import os
import re
import selectors
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Literal

from . import state

ATTEMPT_LABEL = "ah.attempt"
ENDED = ("reported", *state.FINAL)
_ADDRESS = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)*t[0-9a-z]+")
_CHECKPOINT = 5.0
_AGY_AUTH_GRACE = 15


class HcError(ValueError):
    """The terminal registry or a terminal operation was unavailable."""


def is_address(value):
    return isinstance(value, str) and _ADDRESS.fullmatch(value) is not None


def hc(*args, timeout=10):
    try:
        proc = subprocess.run(["hc", *args], capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HcError(f"hc {args[0]} unavailable") from exc
    if proc.returncode:
        raise HcError(f"hc {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def hc_json(*args, timeout=10):
    try:
        return json.loads(hc(*args, timeout=timeout))
    except json.JSONDecodeError as exc:
        raise HcError(f"invalid hc {args[0]} response") from exc


def terminals(timeout=10):
    data = hc_json("ls", "--all", "--json", timeout=timeout)
    rows = data.get("terminals") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise HcError("invalid hc terminal inventory")
    return rows


def owned_terminal(attempt_id, rows):
    matches = [row for row in rows if isinstance(row.get("labels"), dict)
               and row["labels"].get(ATTEMPT_LABEL) == attempt_id]
    if not matches:
        return None
    if len(matches) != 1 or not is_address(matches[0].get("address")):
        raise HcError(f"ambiguous hc ownership for {attempt_id}")
    return matches[0]


def _status(terminal):
    if terminal is None:
        return None
    if terminal.get("state") == "finished":
        return "finished"
    status = terminal.get("status")
    return status.get("state") if isinstance(status, dict) else status


def _starting_auth(row, terminal):
    status = terminal.get("status")
    if (row["client"] != "agy" or row["status"] in ENDED or not row["t_launch"]
            or not isinstance(status, dict) or status.get("kind") != "auth"):
        return False
    launched = datetime.fromisoformat(row["t_launch"])
    return bool(launched.tzinfo and
                (datetime.now(timezone.utc) - launched).total_seconds() < _AGY_AUTH_GRACE)


def _resolve(target):
    if isinstance(target, str):
        members = state.attempts(run_id=target)
        if members:
            return [row["attempt_id"] for row in members]
        target = [target]
    ids = []
    for identifier in target:
        attempt_id = identifier.removeprefix(ATTEMPT_LABEL + "=")
        row = state.find_attempt(attempt_id)
        if row is None or row["attempt_id"] != attempt_id:
            raise ValueError(f"unknown attempt or empty run: {identifier}")
        ids.append(attempt_id)
    if not ids:
        raise ValueError("no attempts selected")
    return list(dict.fromkeys(ids))


def _snapshot(ids, inventory):
    result = []
    for attempt_id in ids:
        terminal = owned_terminal(attempt_id, inventory)
        row = state.find_attempt(attempt_id)
        if row is None or row["attempt_id"] != attempt_id:
            raise ValueError(f"attempt disappeared: {attempt_id}")
        if terminal and row["status"] == "intent":
            try:
                state.mark_launched(attempt_id, terminal["address"])
            except state.StateError:
                row = state.find_attempt(attempt_id)
                if row is None or row["status"] == "intent":
                    raise
            else:
                row = state.find_attempt(attempt_id)
        fields = ("attempt_id", "run_id", "task_id", "name", "status", "outcome", "report_path")
        entry = {**{key: row[key] for key in fields},
                 "terminal": terminal["address"] if terminal else row["terminal"],
                 "hc_status": _status(terminal)}
        if entry["hc_status"] == "blocked" and _starting_auth(row, terminal):
            entry["hc_starting"] = True
        result.append(entry)
    return result


def _result(rows, mode):
    # A stalled or vanished process needs attention even in all mode.
    blocked = [row for row in rows if row["hc_status"] == "blocked" and not row.get("hc_starting")]
    for row in blocked:
        try:
            screen = hc("read", "--lines", "20", row["terminal"], timeout=3)
            row["screen"] = "\n".join(screen.splitlines()[-20:])[-8192:]
        except HcError:
            row["screen"] = None
    if blocked or any(row["hc_status"] in {"error", "finished"} and row["status"] not in ENDED
                      for row in rows):
        return rows
    reached = any if mode == "any" else all
    if reached(row["status"] in ENDED for row in rows):
        return rows
    return None


@contextmanager
def _events(ids):
    command = ["hc", "events", "--json"]
    if len(ids) == 1:
        command.extend(["--label", f"{ATTEMPT_LABEL}={ids[0]}"])
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise HcError("hc events unavailable") from exc
    try:
        with process.stdout, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)

            def wait_for_event(seconds):
                if selector.select(seconds) and not os.read(process.stdout.fileno(), 65536):
                    raise HcError("hc events stream ended")

            yield wait_for_event
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def wait(target: list[str] | str, mode: Literal["any", "all"],
         timeout: float | None = None) -> list[dict]:
    if mode not in ("any", "all"):
        raise ValueError("wait mode must be any or all")
    if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
        raise ValueError("wait timeout must be a finite nonnegative number")
    deadline = None if timeout is None else time.monotonic() + timeout
    ids = _resolve(target)

    def remaining():
        return _CHECKPOINT if deadline is None else deadline - time.monotonic()

    def snapshot():
        try:
            inventory = terminals(timeout=min(10, max(0.1, remaining())) if timeout else 10)
        except HcError:
            result = _result(_snapshot(ids, []), mode)
            if result is None:
                if remaining() <= 0:
                    raise TimeoutError("wait timed out") from None
                raise
            return result
        return _result(_snapshot(ids, inventory), mode)

    result = snapshot()
    if result is not None:
        return result
    if remaining() <= 0:
        raise TimeoutError("wait timed out")
    with _events(ids) as wake:
        while True:
            result = snapshot()
            if result is not None:
                return result
            seconds = remaining()
            if seconds <= 0:
                raise TimeoutError("wait timed out")
            # A report can change SQLite without emitting an hc event.
            try:
                wake(min(seconds, _CHECKPOINT))
            except HcError:
                result = snapshot()
                if result is not None:
                    return result
                raise


def _handle(args):
    targets = args.targets[0] if len(args.targets) == 1 else args.targets
    print(json.dumps(wait(targets, args.mode, args.timeout), ensure_ascii=False))
    return 0


def register(subparsers):
    parser = subparsers.add_parser("wait", help="wait for attempts or a run")
    parser.add_argument("targets", nargs="+", metavar="ATTEMPT_OR_RUN")
    parser.add_argument("--mode", choices=("any", "all"), default="all")
    parser.add_argument("--timeout", type=float)
    parser.set_defaults(func=_handle)
