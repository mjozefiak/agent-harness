"""Record a report durably before attempting to notify its parent."""
import os
import shlex
import sys
from dataclasses import asdict
from pathlib import Path

from . import inbox, ledger, locks, notify, state, usage
from .wait import HcError, Terminals, hc

_REPORT_STATES = {"completed": "reported", "blocked": "reported",
                  "failed": "failed", "abandoned": "abandoned"}


def _lookup(identifier):
    row = state.find_attempt(identifier)
    if row is None:
        raise ValueError(f"unknown attempt: {identifier}")
    return row


def _meter(account):
    """A fresh reading of the attempt's own account only: a cached one would give a 0 point delta."""
    try:
        meter = usage.read_account(account, fresh=True, allow_disabled=True)
    except (ValueError, OSError):
        return None
    return asdict(meter) if meter.ok else None


def _event_fields(row):
    return {key: row[key] for key in ("attempt_id", "run_id", "task_id")}


def _event(kind, fields):
    return next((event for event in ledger.read() if event.get("v") == 2
                 and event["ev"] == kind and all(event[key] == value for key, value in fields.items())), None)


def _close_finished(row):
    try:
        terminal = Terminals().owned(row)
        if terminal and terminal.get("state") == "finished":
            hc("rm", terminal["address"])
    except HcError:
        pass  # The reaper can retry. Never kill the program invoking ah done.


def report(attempt_id: str, status: str, report_path: Path) -> None:
    if status not in _REPORT_STATES:
        raise ValueError("invalid report status")
    try:
        path = report_path.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("report must be an existing file") from exc
    if not path.is_file():
        raise ValueError("report must be an existing file")

    # Resolve a name once so a concurrent launch cannot redirect this report.
    row = _lookup(attempt_id)
    attempt_id = row["attempt_id"]
    meter = _meter(row["account"]) if row["t_end"] is None else None
    target = _REPORT_STATES[status]
    fields = _event_fields(row)
    key = f"attempt-report:{attempt_id}"
    with locks.state_lock("reports"):
        row = _lookup(attempt_id)
        end = _event("end", fields)
        if end:
            if end.get("status") != status or end.get("report_path") != str(path):
                raise ValueError("attempt already has a different report")
            ledger.ensure_start(row)
        else:
            if row["status"] == "intent":
                # The agent reporting proves the launch happened even if `ah launch`
                # died before recording the terminal: accept the report, warn, and
                # attach the terminal when the label lookup finds it.
                try:
                    terminal = Terminals().owned(row)
                except HcError:
                    terminal = None
                if terminal is not None:
                    state.mark_launched(attempt_id, terminal["address"])
                else:
                    print(f"ah: warning: attempt {attempt_id} has no recorded terminal; "
                          "report accepted", file=sys.stderr)
            if row["t_end"] is None:
                state.mark_status(attempt_id, target, outcome=status if status != "completed" else None,
                                  report_path=str(path), meter_after=meter)
                row = _lookup(attempt_id)
            expected = row["outcome"] or "completed"
            if row["status"] != target or expected != status or row["report_path"] != str(path):
                raise ValueError("attempt already ended with a different result")
            ledger.ensure_start(row)
            ledger.append("end", **fields, t=row["t_end"], status=status, report_path=str(path),
                          meter_after=row["meter_after"], review_rounds=row["review_rounds"])
        single_line_path = " ".join(str(path).splitlines())
        body = f"DONE {attempt_id} {status} {single_line_path}"
        notify.queue_parent(row["parent_terminal"], body, key)
    notify.try_parent(key)
    _close_finished(_lookup(attempt_id))


def adjudicate(attempt_id: str, outcome: str, *, review_rounds: int | None = None) -> None:
    """Persist a final verdict and repair a missing outcome event on retry."""
    if outcome not in (*state.FINAL, "escalated"):
        raise ValueError("invalid adjudication outcome")
    target = "rejected" if outcome == "escalated" else outcome
    with locks.state_lock("reports"):
        row = _lookup(attempt_id)
        if row["attempt_id"] != attempt_id:
            raise ValueError("adjudication requires an attempt ID")
        fields = _event_fields(row)
        if row["status"] not in state.FINAL:
            state.mark_status(attempt_id, target, outcome=outcome, review_rounds=review_rounds)
            row = _lookup(attempt_id)
        if row["status"] != target or (row["outcome"] or row["status"]) != outcome:
            raise ValueError("attempt already has a different verdict")
        if _event("outcome", fields) is None:
            ledger.append("outcome", **fields, outcome=outcome, review_rounds=row["review_rounds"])


def _handle(args):
    attempt = args.attempt or os.environ.get("AH_ATTEMPT_ID")
    if not attempt:
        args.done_parser.error("an attempt ID/name or AH_ATTEMPT_ID is required")
    if os.environ.get("AH_SANDBOXED") == "1":
        # A sandboxed agent cannot, and must not be able to, write state.db or call out:
        # it leaves the report in its inbox and the orchestrator records it.
        inbox.submit(attempt, args.status, args.report)
        print("ah: report left in the inbox; the orchestrator records it", file=sys.stderr)
        return 0
    report(attempt, args.status, args.report)
    return 0


def _verdict(args):
    """Only the orchestrator grades: the owner's shell, or a launched L0 for attempts it started."""
    row = _lookup(args.attempt)
    caller = os.environ.get("AH_ATTEMPT_ID")
    if os.environ.get("AH_SANDBOXED") == "1":
        raise ValueError("a verdict is recorded by the orchestrator, not by an agent")
    if caller:
        me = state.find_attempt(caller)
        if (me is None or me["profile"] != "l0" or me["attempt_id"] == row["attempt_id"]
                or not me["terminal"] or me["terminal"] != row["parent_terminal"]):
            raise ValueError("a verdict is recorded by the orchestrator, not by an agent")
    if row["status"] == "reported" and _event("end", _event_fields(row)) is None:
        # A final status would stop `ah done` from repairing the interrupted ledger write.
        raise ValueError("the report is missing from the ledger; repeat it first: "
                         f"ah done {row['attempt_id']} --status {row['outcome'] or 'completed'} "
                         f"--report {shlex.quote(row['report_path'] or 'PATH')}")
    adjudicate(args.attempt, args.outcome)
    return 0


def register(subparsers):
    verdict = subparsers.add_parser("verdict", help="record the orchestrator's verdict on a reported attempt")
    verdict.add_argument("attempt", metavar="ATTEMPT_ID")
    verdict.add_argument("outcome", choices=("accepted", "rejected", "escalated"))
    verdict.set_defaults(func=_verdict)
    parser = subparsers.add_parser("done", help="record an attempt report")
    parser.add_argument("attempt", metavar="ATTEMPT_ID_OR_NAME", nargs="?")
    parser.add_argument("--status", choices=("completed", "blocked", "failed"), required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.set_defaults(func=_handle, done_parser=parser)
