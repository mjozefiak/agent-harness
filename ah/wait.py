"""Wait for a fixed membership of attempts, independent of hc parent links."""
import json
import math
import os
import re
import selectors
import subprocess
import time
from datetime import datetime, timezone
from typing import Literal

from . import config, ledger, state

ATTEMPT_LABEL = "ah.attempt"
ENDED = ("reported", *state.FINAL)
_ADDRESS = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)*t[0-9a-z]+")
_CHECKPOINT = 5.0
_AGY_AUTH_GRACE = 15


class HcError(ValueError):
    """The terminal registry or a terminal operation was unavailable."""


class NotFound(HcError):
    """hc has no such terminal (it finished and was removed, or never existed)."""


def is_address(value):
    return isinstance(value, str) and _ADDRESS.fullmatch(value) is not None


def hc_path():
    """The configured `hc`, never whichever one the caller's PATH happens to have."""
    try:
        return config.client_path("hc")
    except (OSError, ValueError) as exc:
        raise HcError("hc path is not configured") from exc


def hc(*args, timeout=10):
    try:
        proc = subprocess.run([hc_path(), *args], capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HcError(f"hc {args[0]} unavailable") from exc
    if proc.returncode:
        try:
            kind = json.loads(proc.stdout)["error"]["kind"]
        except (ValueError, KeyError, TypeError):
            kind = None
        if kind == "not_found":
            raise NotFound(f"hc {args[0]}: no such terminal")
        raise HcError(f"hc {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def hc_json(*args, timeout=10):
    try:
        return json.loads(hc(*args, timeout=timeout))
    except json.JSONDecodeError as exc:
        raise HcError(f"invalid hc {args[0]} response") from exc


def _rows(data, what):
    rows = data.get("terminals") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise HcError(f"invalid hc {what}")
    return rows


def terminals(timeout=10):
    return _rows(hc_json("ls", "--all", "--json", timeout=timeout), "terminal inventory")


def _bounded_timeout(timeout, deadline):
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HcError("hc deadline reached")
    return min(timeout, remaining)


class Terminals:
    """Reads hc once per operation. `hc ls` has neither labels nor structured status.

    The attempt's terminal address recorded in state.db is the source of truth;
    `hc get` supplies the labels (ownership) and the structured status. The
    ah.attempt label only recovers an address for an attempt stuck in `intent`.
    A terminal that disappears meanwhile is "absent", never an error.
    """

    def __init__(self, deadline=None):
        self.deadline = deadline
        self._inventory = None
        self._detail = {}

    def inventory(self, timeout=10):
        if self._inventory is None:
            self._inventory = terminals(timeout=_bounded_timeout(timeout, self.deadline))
        return self._inventory

    def detail(self, address, timeout=10):
        if address not in self._detail:
            try:
                data = hc_json("get", "--json", address, timeout=_bounded_timeout(timeout, self.deadline))
            except NotFound:
                data = None
            else:
                data = data.get("terminal", data) if isinstance(data, dict) else None
                if not isinstance(data, dict) or not is_address(data.get("address")):
                    raise HcError("invalid hc terminal")
            self._detail[address] = data
        return self._detail[address]

    def owned(self, row, timeout=10):
        """The hc terminal that carries this attempt's label, or None."""
        attempt_id = row["attempt_id"]
        address = row.get("terminal")
        if not address:
            found = _rows(hc_json("ls", "--all", "--json", "--label",
                                  f"{ATTEMPT_LABEL}={attempt_id}",
                                  timeout=_bounded_timeout(timeout, self.deadline)), "terminal lookup")
            if len(found) > 1:
                raise HcError(f"ambiguous hc ownership for {attempt_id}")
            if found:
                address = found[0].get("address")
            else:
                # The terminal is named after the attempt. Ownership is still verified by label.
                address = row["name"]
        elif not is_address(address):
            raise HcError(f"invalid recorded terminal for {attempt_id}")
        detail = self.detail(address, timeout)
        labels = detail.get("labels") if detail else None
        if not isinstance(labels, dict) or labels.get(ATTEMPT_LABEL) != attempt_id:
            return None
        return detail


def owned_terminal(row, view=None):
    return (view or Terminals()).owned(row)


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


def _snapshot(ids, view, reconciled):
    result = []
    for attempt_id in ids:
        row = state.find_attempt(attempt_id)
        if row is None or row["attempt_id"] != attempt_id:
            raise ValueError(f"attempt disappeared: {attempt_id}")
        try:
            terminal = view.owned(row) if view is not None else None
        except HcError:
            terminal = None
        if terminal and row["status"] == "intent":
            try:
                state.mark_launched(attempt_id, terminal["address"])
            except state.StateError:
                row = state.find_attempt(attempt_id)
                if row is None or row["status"] == "intent":
                    raise
            else:
                row = state.find_attempt(attempt_id)
        if row["status"] in ("launched", "running") and attempt_id not in reconciled:
            ledger.ensure_start(row)
            reconciled.add(attempt_id)
        fields = ("attempt_id", "run_id", "task_id", "name", "status", "outcome", "report_path")
        entry = {**{key: row[key] for key in fields},
                 "terminal": terminal["address"] if terminal else row["terminal"],
                 "hc_status": _status(terminal)}
        if entry["hc_status"] == "blocked" and _starting_auth(row, terminal):
            entry["hc_starting"] = True
        result.append(entry)
    return result


def _result(rows, mode, deadline):
    # A stalled or vanished process needs attention even in all mode.
    blocked = [row for row in rows if row["hc_status"] == "blocked" and not row.get("hc_starting")]
    for row in blocked:
        try:
            screen = hc("read", "--lines", "20", row["terminal"], timeout=_bounded_timeout(3, deadline))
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


class _Events:
    """One `hc events` stream per attempt label, so unrelated terminals never wake us.

    A stream that ends (the hc daemon restarted) is reopened on the next wait; the
    caller keeps polling SQLite in the meantime and gives up only at its timeout.
    """

    _RETRY = 1.0
    _MAX_STREAMS = 8

    def __init__(self, ids):
        self.ids = ids[: self._MAX_STREAMS]
        self.selector = selectors.DefaultSelector()
        self.processes = {}
        self.retry_at = 0.0

    def _open(self):
        for attempt_id in self.ids:
            if attempt_id in self.processes:
                continue
            try:
                process = subprocess.Popen(
                    [hc_path(), "events", "--json", "--label", f"{ATTEMPT_LABEL}={attempt_id}"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except (OSError, HcError):
                break
            self.processes[attempt_id] = process
            self.selector.register(process.stdout, selectors.EVENT_READ, attempt_id)

    def _drop(self, attempt_id):
        process = self.processes.pop(attempt_id)
        self.selector.unregister(process.stdout)
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def wake(self, seconds):
        """Wait for an event, or `seconds`. Return True if the streams are healthy."""
        until = time.monotonic() + seconds
        if time.monotonic() >= self.retry_at and len(self.processes) < len(self.ids):
            self._open()
            self.retry_at = time.monotonic() + self._RETRY
        seconds = max(0, until - time.monotonic())
        if not self.processes:
            time.sleep(min(seconds, self._RETRY))
            return False
        healthy = True
        for key, _ in self.selector.select(seconds):
            if not os.read(key.fileobj.fileno(), 65536):
                self._drop(key.data)
                healthy = False
        return healthy

    def close(self):
        for attempt_id in list(self.processes):
            self._drop(attempt_id)
        self.selector.close()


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

    reconciled = set()
    # Zero means one poll, including hc status, without waiting for events.
    probe_deadline = time.monotonic() + 1 if timeout == 0 else deadline

    def snapshot():
        from . import inbox  # inbox -> manifest -> reap -> wait: imported late
        # A sandboxed agent's `ah done` only leaves a file; recording it is this command's job.
        inbox.ingest_quietly()
        # hc being down is not fatal: SQLite still learns of reports from `ah done`.
        return _result(_snapshot(ids, Terminals(probe_deadline), reconciled), mode, probe_deadline)

    result = snapshot()
    if result is not None:
        return result
    if remaining() <= 0:
        raise TimeoutError("wait timed out")
    events = _Events(ids)
    try:
        while True:
            seconds = remaining()
            if seconds <= 0:
                raise TimeoutError("wait timed out")
            # A report can change SQLite without emitting an hc event.
            events.wake(min(seconds, _CHECKPOINT))
            result = snapshot()
            if result is not None:
                return result
    finally:
        events.close()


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
