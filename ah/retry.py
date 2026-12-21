"""One retry budget per ticket, across roles, runs, clients and repositories."""
import json

from . import budget, config, launch, notify, state
from .meters.common import parse_iso

LAYERS = ("rescue", "client", "escalation", "autofix")


def _snapshot(db, task, policy):
    if not task.strip() or any(c in task for c in "\0\r\n"):
        raise ValueError("invalid task ID")
    events = [dict(row) for row in db.execute(
        "SELECT layer, created FROM retry_events WHERE task_id=? ORDER BY id", (task,))]
    # Adjudication records cumulative review rounds. A review fix can also
    # already have been counted at dispatch, so don't add the two totals.
    rounds = db.execute("""SELECT coalesce(max(review_rounds), 0) FROM attempts
                           JOIN runs USING(run_id) WHERE task_id=?""", (task,)).fetchone()[0]
    rounds = max(rounds, sum(e["layer"] == "autofix" for e in events))
    limit, maximum = policy["retry_budget_per_ticket"], policy["review_rounds_max"]
    reason = None
    if rounds >= maximum:
        reason = f"review limit reached ({rounds}/{maximum})"
    elif len(events) >= limit:
        reason = f"retry budget exhausted ({len(events)}/{limit})"
    return dict(task_id=task, used=len(events), limit=limit, review_rounds=rounds,
                review_rounds_max=maximum, exhausted=bool(reason), reason=reason, events=events)


def status(task: str) -> dict:
    policy = config.load()["policy"]
    with state.transaction() as db:
        return _snapshot(db, task, policy)


def _alert(task, reason):
    message = f"{task}: {reason}. See ah retry status {task}"
    notify.send("Ticket stopped", message, f"retry-stop:{task}", blocking=True)
    return message


def repair_notifications():
    """A crash can separate a durable stop from enqueueing its one alert."""
    with state.transaction() as db:
        missing = db.execute("""SELECT task_id, reason FROM retry_stops
                                WHERE NOT EXISTS (SELECT 1 FROM notifications
                                    WHERE dedupe_key='retry-stop:' || task_id)""").fetchall()
    for row in missing:
        _alert(row["task_id"], row["reason"])


def _check(task, policy, layer=None):
    with state.transaction() as db:
        info = _snapshot(db, task, policy)
        denied = info["exhausted"]
        if layer and not denied:
            db.execute("INSERT INTO retry_events(task_id, layer, created) VALUES (?,?,?)",
                       (task, layer, state.now()))
            info = _snapshot(db, task, policy)
        if info["exhausted"]:
            # Also block a launch already between its CLI check and record_intent.
            db.execute("INSERT OR REPLACE INTO retry_stops VALUES (?,?)", (task, info["reason"]))
        else:
            db.execute("DELETE FROM retry_stops WHERE task_id=?", (task,))
    if info["exhausted"]:
        message = _alert(task, info["reason"])
        if denied:
            raise launch.LaunchError(message)
    return info


def note(task: str, layer: str) -> dict:
    if layer not in LAYERS:
        raise ValueError("unknown retry layer")
    return _check(task, config.load()["policy"], layer)


def _resume_at(args, cfg):
    # Block A's launch exception only carries the reason, not Decision.resume_at.
    # Recheck the same compatible routes only on denial. No reservation or launch.
    role = args.profile or args.role
    profile = cfg["roles"].get(role, role)
    options = {k: v for k, v in vars(args).items() if k in launch._OVERRIDES and v is not None}
    cwd = launch._directory(args.cwd)
    repo, _ = launch._scope(cfg, cwd, args.repo, preview=False)
    estimates = launch._estimates(args.est_points) if args.est_points else None
    times = []
    for route in launch._routes(cfg, cfg["repos"][repo], role, profile, args.name, args.brief,
                                cwd, options, args.add_dirs or (), estimates, "PREVIEW"):
        decision = budget.check(route.account, route.model, profile,
                                est_points=route.estimates, batch=route.batch)
        if decision.allowed:
            return None
        if decision.resume_at:
            times.append(decision.resume_at)
    return min(times, key=parse_iso, default=None)


def _launch(args):
    if args.dry_run:
        return launch.handler(args)
    cfg = config.load()
    # Pin an implicit task too. Launch revalidates the run and its owner
    # under dispatch.lock and rejects the pinned task if ownership changed.
    if args.task_id is None:
        _, owner = launch._scope(cfg, launch._directory(args.cwd), args.repo, preview=False)
        run = args.run_id or (owner and owner["run_id"])
        if run:
            with state.transaction() as db:
                row = db.execute("SELECT task_id FROM runs WHERE run_id=?", (run,)).fetchone()
            if not row:
                raise launch.LaunchError("unknown run")
            args.task_id = row["task_id"]
        else:
            args.task_id = args.name
    _check(args.task_id, cfg["policy"])
    try:
        return launch.handler(args)
    except launch.LaunchError as exc:
        from . import supervisor
        if str(exc).startswith("all compatible routes denied by budget:"):
            resume = _resume_at(args, cfg)
            if resume:
                supervisor.defer(args.task_id, resume_at=resume)
        elif str(exc) in ("cannot verify that the QA screen is unlocked",
                          "QA needs a verified unlocked screen"):
            supervisor.defer(args.task_id, screen=True)
        raise


def _handle(args):
    info = note(args.task, args.layer) if args.action == "note" else status(args.task)
    print(json.dumps(info))
    return 0


def register(subparsers):
    subparsers.choices["launch"].set_defaults(func=_launch)
    parser = subparsers.add_parser("retry", help="record or inspect ticket retries")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)
    record = commands.add_parser("note")
    record.add_argument("task")
    record.add_argument("--layer", required=True, choices=LAYERS)
    commands.add_parser("status").add_argument("task")
