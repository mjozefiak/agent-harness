"""Transactional local state. No connection or filesystem access at import time."""
import json
import secrets
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, NamedTuple

from . import paths

ACTIVE = ("intent", "launched", "running", "reported")
FINAL = ("accepted", "rejected", "failed", "abandoned")
# Only mark_launched can attach a terminal and enter "launched".
_TRANSITIONS = {
    # A report from the agent itself proves the launch happened, even when `ah launch`
    # died before recording the terminal.
    "intent": {"reported", "failed", "abandoned"},
    "launched": {"running", "reported", "failed", "abandoned"},
    "running": {"reported", "failed", "abandoned"},
    "reported": set(FINAL),
}
_SCHEMA = (
    """CREATE TABLE runs (
        run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, repo TEXT NOT NULL,
        title TEXT NOT NULL, created TEXT NOT NULL, status TEXT NOT NULL)""",
    f"""CREATE TABLE attempts (
        attempt_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs,
        name TEXT NOT NULL, role TEXT NOT NULL, profile TEXT NOT NULL,
        provider TEXT NOT NULL, account TEXT NOT NULL, client TEXT NOT NULL,
        model TEXT NOT NULL, effort TEXT, terminal TEXT, parent_terminal TEXT,
        cwd TEXT NOT NULL, worktree TEXT, base_sha TEXT, brief TEXT, report_path TEXT,
        status TEXT NOT NULL CHECK(status IN {ACTIVE + FINAL}),
        t_intent TEXT NOT NULL, t_launch TEXT, t_end TEXT, outcome TEXT,
        review_rounds INTEGER NOT NULL DEFAULT 0 CHECK(review_rounds >= 0),
        meter_before TEXT, meter_after TEXT)""",
    "CREATE INDEX attempts_run ON attempts(run_id)",
    "CREATE INDEX attempts_name ON attempts(name)",
    """CREATE TABLE reservations (
        id INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts,
        provider TEXT NOT NULL, account TEXT NOT NULL, window TEXT NOT NULL,
        points REAL NOT NULL CHECK(points > 0), created TEXT NOT NULL, released TEXT)""",
    """CREATE UNIQUE INDEX held_window ON reservations(attempt_id, window)
       WHERE released IS NULL""",
    """CREATE INDEX held_account ON reservations(provider, account, window)
       WHERE released IS NULL""",
    """CREATE TABLE worktrees (
        path TEXT NOT NULL, repo TEXT NOT NULL, branch TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs, created TEXT NOT NULL, removed TEXT,
        PRIMARY KEY(path, run_id))""",
    "CREATE UNIQUE INDEX owned_path ON worktrees(path) WHERE removed IS NULL",
    """CREATE TABLE decisions (
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, question TEXT NOT NULL,
        answer TEXT, spec_revision TEXT, asked TEXT NOT NULL, answered TEXT, source TEXT)""",
    """CREATE TABLE notifications (
        id INTEGER PRIMARY KEY, key TEXT, kind TEXT NOT NULL, body TEXT NOT NULL,
        created TEXT NOT NULL, delivered TEXT, dedupe_key TEXT UNIQUE)""",
)
# Only live ownership is unique. Keep every removed generation, even within a run.
_WORKTREE_HISTORY = (
    "ALTER TABLE worktrees RENAME TO worktrees_v1",
    """CREATE TABLE worktrees (
        path TEXT NOT NULL, repo TEXT NOT NULL, branch TEXT NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs, created TEXT NOT NULL, removed TEXT)""",
    "INSERT INTO worktrees SELECT * FROM worktrees_v1",
    "DROP TABLE worktrees_v1",
    "CREATE UNIQUE INDEX owned_path ON worktrees(path) WHERE removed IS NULL",
)
# used_at_day_start per window for the daily pace allowance, and retry bookkeeping
# so that unreachable notification targets are eventually given up on.
_PACE_AND_NOTIFY = (
    """CREATE TABLE pace_snapshots (
        account TEXT NOT NULL, window TEXT NOT NULL, day TEXT NOT NULL,
        used REAL NOT NULL, resets_at TEXT NOT NULL, taken TEXT NOT NULL,
        PRIMARY KEY(account, window, day))""",
    "ALTER TABLE notifications ADD COLUMN tries INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE notifications ADD COLUMN abandoned TEXT",
)
# The day's snapshot keeps the raw reading and, apart from it, the points a stale Codex
# reading was widened by. Rows written before this column hold an effective value (raw plus a
# margin nobody recorded), and comparing a later raw reading with it undercounts the day's
# spending: the first fresh reading would replace the baseline and wipe out what was spent.
# Those rows cannot be repaired, so they are discarded; the next evaluation takes a baseline
# from a fresh reading, with its margin kept apart.
_STALE_MARGIN = (
    "ALTER TABLE pace_snapshots ADD COLUMN stale_margin REAL NOT NULL DEFAULT 0",
    "DELETE FROM pace_snapshots",
)
# v5 is reserved for B-sup; v6 belongs to B-bridge (independent and idempotent).
_BRIDGE = (
    """CREATE TABLE IF NOT EXISTS tickets (
        linear_id TEXT PRIMARY KEY,
        linear_uuid TEXT,
        repo TEXT NOT NULL,
        gh_issue INTEGER,
        gh_pr INTEGER,
        title TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'idea'
            CHECK(state IN (
                'idea', 'spec_waiting', 'spec_approved',
                'in_progress', 'build_ready', 'accepted', 'fixes', 'canceled'
            )),
        linear_state TEXT NOT NULL DEFAULT '',
        linear_state_type TEXT NOT NULL DEFAULT '',
        cycle_id TEXT,
        cycle_number INTEGER,
        in_active_cycle INTEGER NOT NULL DEFAULT 0,
        parent_id TEXT,
        is_block INTEGER NOT NULL DEFAULT 0,
        priority INTEGER NOT NULL DEFAULT 0,
        labels_json TEXT NOT NULL DEFAULT '[]',
        waiting_decision INTEGER NOT NULL DEFAULT 0,
        deferred_until TEXT,
        defer_reason TEXT,
        spec_sha TEXT,
        qa_head TEXT,
        content_hash TEXT,
        linear_updated_at TEXT,
        synced_at TEXT,
        updated_at TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS tickets_gh_issue
       ON tickets(repo, gh_issue) WHERE gh_issue IS NOT NULL""",
    "CREATE INDEX IF NOT EXISTS tickets_state ON tickets(state)",
    "CREATE INDEX IF NOT EXISTS tickets_cycle ON tickets(in_active_cycle, priority)",
    """CREATE TABLE IF NOT EXISTS ticket_dependencies (
        blocker_id TEXT NOT NULL,
        blocked_id TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'linear',
        updated_at TEXT NOT NULL,
        PRIMARY KEY(blocker_id, blocked_id))""",
    "CREATE INDEX IF NOT EXISTS ticket_deps_blocked ON ticket_dependencies(blocked_id)",
    """CREATE TABLE IF NOT EXISTS decision_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id TEXT NOT NULL,
        question_id INTEGER,
        decision_text TEXT NOT NULL,
        spec_sha TEXT NOT NULL,
        qa_head TEXT,
        recorded_at TEXT NOT NULL,
        linear_comment_id TEXT,
        reply_to_comment_id TEXT,
        file_path TEXT,
        superseded_at TEXT,
        invalid_reason TEXT)""",
    "CREATE INDEX IF NOT EXISTS decision_records_ticket ON decision_records(ticket_id, id DESC)",
    """CREATE TABLE IF NOT EXISTS ticket_questions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id TEXT NOT NULL,
        text TEXT NOT NULL,
        recommendation TEXT NOT NULL DEFAULT '',
        blocking INTEGER NOT NULL DEFAULT 0,
        spec_sha TEXT,
        qa_head TEXT,
        asked_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open'
            CHECK(status IN ('open', 'answered', 'stale', 'canceled')),
        answer_text TEXT,
        answered_at TEXT,
        decision_id INTEGER,
        digest_sent_at TEXT,
        dedupe_key TEXT NOT NULL UNIQUE)""",
    "CREATE INDEX IF NOT EXISTS ticket_questions_ticket ON ticket_questions(ticket_id, status)",
    "CREATE INDEX IF NOT EXISTS ticket_questions_status ON ticket_questions(status, asked_at)",
    """CREATE TABLE IF NOT EXISTS bridge_digest_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        slot TEXT NOT NULL UNIQUE,
        sent_at TEXT NOT NULL,
        question_count INTEGER NOT NULL DEFAULT 0,
        notice_count INTEGER NOT NULL DEFAULT 0)""",
)
_MIGRATIONS = (_SCHEMA, _WORKTREE_HISTORY, _PACE_AND_NOTIFY, _STALE_MARGIN)

# v7 (B-pkg): receiving packages, idempotent.
_PACKAGES = (
    """CREATE TABLE IF NOT EXISTS packages (
        id TEXT PRIMARY KEY, request TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('deferred','ready','failed')),
        reason TEXT, fingerprint TEXT, build_sha TEXT, path TEXT,
        created TEXT NOT NULL, updated TEXT NOT NULL, detail TEXT)""",
    "CREATE INDEX IF NOT EXISTS packages_request ON packages(request, status)",
)

# v5. SQLite cannot widen a CHECK in place. Keep the v1 definitions frozen,
# including column order, and rebuild the referencing table with foreign keys on.
# Preserve row order: find_attempt orders name reuse by rowid.
_SUPERVISOR = (
    "ALTER TABLE reservations RENAME TO reservations_v4",
    "ALTER TABLE attempts RENAME TO attempts_v4",
    _SCHEMA[1].replace(str(ACTIVE + FINAL), str(ACTIVE + FINAL + ("lost",))),
    _SCHEMA[4],
    "INSERT INTO attempts SELECT * FROM attempts_v4 ORDER BY rowid",
    "INSERT INTO reservations SELECT * FROM reservations_v4",
    "DROP TABLE reservations_v4",
    "DROP TABLE attempts_v4",
    *_SCHEMA[2:4], *_SCHEMA[5:7],
    """CREATE TABLE IF NOT EXISTS retry_events (
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, layer TEXT NOT NULL,
        created TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS retry_task ON retry_events(task_id)",
    "CREATE TABLE IF NOT EXISTS retry_stops (task_id TEXT PRIMARY KEY, reason TEXT NOT NULL)",
    """CREATE TRIGGER IF NOT EXISTS retry_gate BEFORE INSERT ON attempts
        WHEN EXISTS (SELECT 1 FROM runs JOIN retry_stops USING(task_id) WHERE run_id=NEW.run_id)
        BEGIN SELECT RAISE(ABORT, 'ticket retry budget exhausted; see ah retry status'); END""",
    """CREATE TABLE IF NOT EXISTS deferred (
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL UNIQUE,
        reason TEXT NOT NULL, resume_at TEXT, created TEXT NOT NULL, ready_at TEXT,
        package_id TEXT)""",
    """CREATE TRIGGER IF NOT EXISTS deferred_started AFTER INSERT ON attempts
        BEGIN DELETE FROM deferred WHERE task_id=(SELECT task_id FROM runs WHERE run_id=NEW.run_id);
        END""",
    """CREATE TABLE IF NOT EXISTS supervisor_outage (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), label TEXT NOT NULL,
        since TEXT NOT NULL, resume TEXT)""",
)
_MIGRATIONS += (_SUPERVISOR,)  # v5
_MIGRATIONS += (_BRIDGE,)  # v6
_MIGRATIONS += (_PACKAGES,)  # v7
FINAL += ("lost",)
_TRANSITIONS["launched"].add("lost")
_TRANSITIONS["running"].add("lost")


class StateError(ValueError):
    """Unknown attempt, invalid transition or inconsistent run metadata."""


class CapacityError(StateError):
    """The available quota changed before the reservation could be committed."""


class DayStart(NamedTuple):
    used: float          # raw reading at the start of the local day
    stale_margin: float  # points added on top of it for cap checks only


@dataclass(frozen=True)
class Reservation:
    window: str
    points: float
    capacity: float  # Remaining points BEFORE subtracting other pending reservations.


def now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def _write(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield db


def _migrate(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == len(_MIGRATIONS):
        return
    with _write(db):
        # Another process may have initialized the database while we waited.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(_MIGRATIONS):
            raise StateError(f"unsupported state.db version {version}")
        for i in range(version, len(_MIGRATIONS)):
            for statement in _MIGRATIONS[i]:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {i + 1}")


@contextmanager
def _connection():
    path = paths.database()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 10000")
        db.execute("PRAGMA foreign_keys = ON")
        # Switching a new file to WAL can return BUSY without the busy handler.
        deadline = time.monotonic() + 10
        while True:
            try:
                mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        if mode != "wal":
            raise StateError(f"WAL unavailable for {path}")
        _migrate(db)
        yield db


def init() -> None:
    with _connection():
        pass


@contextmanager
def transaction():
    """Short write transactions for worktrees, decisions and notifications."""
    with _connection() as db, _write(db):
        yield db


def _readonly_copy(path):
    """Read-only handle on a private copy of the database and its WAL, in a temp directory."""
    tmp = tempfile.TemporaryDirectory(prefix="ah-readonly-")
    try:
        copy = Path(tmp.name) / path.name
        shutil.copyfile(path, copy)
        wal = path.with_name(path.name + "-wal")
        if wal.is_file():
            shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
        db = sqlite3.connect(copy)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except BaseException:
        tmp.cleanup()
        raise
    return db, tmp


@contextmanager
def readonly():
    """Read-only view for plans: never creates, migrates or writes anything in the state directory.

    Yields None when there is no database yet (an empty state). A clean database (no WAL files, so
    no writer holds it open) is opened `immutable`, which creates no `-shm`/`-wal` side files. A
    live one (both `-wal` and `-shm` present) is read with `mode=ro`. A database whose `-wal` and
    `-shm` do not come as a pair (a copy taken while a writer was active) would need a new `-shm`
    next to it, so the database and its WAL are read from a private copy in a temp directory.
    The schema may be older than the current one, so callers must tolerate missing tables
    (see `has_table`).
    """
    path = paths.database()
    if not path.is_file():
        yield None
        return
    wal = path.with_name(path.name + "-wal").exists()
    shm = path.with_name(path.name + "-shm").exists()
    db = tmp = None
    if wal == shm:
        flags = "mode=ro" if wal else "mode=ro&immutable=1"
        try:
            db = sqlite3.connect(f"{path.as_uri()}?{flags}", uri=True)
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        except sqlite3.Error:
            if db is not None:
                db.close()
            db = None
            if not wal:
                raise
    if db is None:
        db, tmp = _readonly_copy(path)
    else:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only = ON")
    try:
        yield db
    finally:
        db.close()
        if tmp is not None:
            tmp.cleanup()


def has_table(db, name: str) -> bool:
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _run(db, task_id, repo, title, run_id):
    if not task_id.strip() or not repo.strip():
        raise StateError("task_id and repo required")
    run_id = run_id or "r_" + secrets.token_hex(8)
    db.execute("""INSERT INTO runs VALUES (?,?,?,?,?, 'active')
                  ON CONFLICT(run_id) DO NOTHING""", (run_id, task_id, repo, title, now()))
    row = db.execute("SELECT task_id, repo FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if tuple(row) != (task_id, repo):
        raise StateError(f"run {run_id} belongs to another task or repo")
    return run_id


def create_run(task_id: str, repo: str, title: str = "") -> str:
    with transaction() as db:
        return _run(db, task_id, repo, title, None)


def _json(meter):
    return json.dumps(meter, allow_nan=False) if meter is not None else None


def new_attempt_id() -> str:
    return "a_" + secrets.token_hex(8)


def record_intent(*, task_id: str, repo: str, name: str, role: str, profile: str,
                  provider: str, account: str, client: str, model: str, cwd: str,
                  run_id: str | None = None, title: str = "", effort: str | None = None,
                  parent_terminal: str | None = None, worktree: str | None = None,
                  base_sha: str | None = None, brief: str | None = None,
                  report_path: str | None = None, meter_before: dict | None = None,
                  reservation: Iterable[Reservation] = (), attempt_id: str | None = None) -> str:
    attempt_id = attempt_id or new_attempt_id()
    with transaction() as db:
        # BEGIN IMMEDIATE serializes the check and insert, including across runs.
        if db.execute(f"SELECT 1 FROM attempts WHERE name=? AND status IN {ACTIVE}",
                      (name,)).fetchone():
            raise StateError(f"active attempt already named {name}")
        run_id = _run(db, task_id, repo, title or name, run_id)
        db.execute("""INSERT INTO attempts
            (attempt_id,run_id,name,role,profile,provider,account,client,model,effort,
             parent_terminal,cwd,worktree,base_sha,brief,report_path,meter_before,t_intent,status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'intent')""",
            (attempt_id, run_id, name, role, profile, provider, account, client, model, effort,
             parent_terminal, cwd, worktree, base_sha, brief, report_path, _json(meter_before), now()))
        for request in reservation:
            _reserve(db, attempt_id, provider, account, request)
    return attempt_id


def _attempt(db, attempt_id):
    row = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        raise StateError(f"unknown attempt {attempt_id}")
    return row


def mark_launched(attempt_id: str, terminal: str) -> None:
    if not terminal or not terminal.strip():
        raise StateError("terminal required")
    with transaction() as db:
        row = _attempt(db, attempt_id)
        if row["terminal"] == terminal:
            return
        if row["status"] != "intent":
            raise StateError(f"cannot launch from {row['status']}")
        db.execute("UPDATE attempts SET status='launched', terminal=?, t_launch=? WHERE attempt_id=?",
                   (terminal, now(), attempt_id))


def mark_status(attempt_id: str, status: str, *, outcome: str | None = None,
                report_path: str | None = None, review_rounds: int | None = None,
                meter_after: dict | None = None) -> None:
    with transaction() as db:
        current = _attempt(db, attempt_id)["status"]
        if status != current and status not in _TRANSITIONS.get(current, ()):
            raise StateError(f"invalid transition {current} -> {status}")
        end = now() if status != current and (status == "reported" or status in FINAL) else None
        db.execute("""UPDATE attempts SET status=?, t_end=coalesce(t_end,?),
                      outcome=coalesce(?,outcome), report_path=coalesce(?,report_path),
                      review_rounds=coalesce(?,review_rounds), meter_after=coalesce(?,meter_after)
                      WHERE attempt_id=?""",
                   (status, end, outcome, report_path, review_rounds, _json(meter_after), attempt_id))
        if end:
            _release(db, attempt_id)


_SELECT = "SELECT a.*, r.task_id, r.repo, r.title FROM attempts a JOIN runs r USING(run_id)"


def _decode(row):
    result = dict(row)
    for key in ("meter_before", "meter_after"):
        if result[key] is not None:
            result[key] = json.loads(result[key])
    return result


def find_attempt(identifier: str) -> dict | None:
    with _connection() as db:
        row = db.execute(_SELECT + " WHERE a.attempt_id=?", (identifier,)).fetchone()
        if row is None:
            row = db.execute(_SELECT + f""" WHERE a.name=?
                             ORDER BY a.status IN {ACTIVE} DESC, a.rowid DESC LIMIT 1""",
                             (identifier,)).fetchone()
        return _decode(row) if row else None


def attempts(*, active: bool = False, run_id: str | None = None) -> list[dict]:
    query = _SELECT + " WHERE (? IS NULL OR a.run_id=?)"
    if active:
        query += f" AND a.status IN {ACTIVE}"
    with _connection() as db:
        return [_decode(row) for row in db.execute(query + " ORDER BY a.rowid", (run_id, run_id))]


def active_attempts() -> list[dict]:
    return attempts(active=True)


def _reserve(db, attempt_id, provider, account, request):
    window, points, capacity = request.window, request.points, request.capacity
    if (not isinstance(window, str) or not window.strip()
            or type(points) not in (int, float) or not 0 < points <= 100
            or type(capacity) not in (int, float) or not 0 <= capacity <= 100):
        raise StateError("invalid reservation window, points or capacity")
    rows = db.execute("""SELECT points FROM reservations
                         WHERE provider=? AND account=? AND window=? AND released IS NULL""",
                      (provider, account, window))
    # Compare decimal meter values without rounding a small overshoot down to zero.
    held = sum(Decimal(str(row[0])) for row in rows)
    if held + Decimal(str(points)) > Decimal(str(capacity)):
        raise CapacityError(f"{account}/{window}: {held} held + {points} exceeds {capacity}")
    cur = db.execute("""INSERT INTO reservations(attempt_id,provider,account,window,points,created)
                        VALUES (?,?,?,?,?,?)""", (attempt_id, provider, account, window, points, now()))
    return cur.lastrowid


def reserve(attempt_id: str, request: Reservation) -> int:
    with transaction() as db:
        row = _attempt(db, attempt_id)
        if row["status"] not in ("intent", "launched", "running"):
            raise StateError("attempt already ended")
        return _reserve(db, attempt_id, row["provider"], row["account"], request)


def _release(db, attempt_id):
    return db.execute("UPDATE reservations SET released=? WHERE attempt_id=? AND released IS NULL",
                      (now(), attempt_id)).rowcount


def release(attempt_id: str) -> int:
    with transaction() as db:
        return _release(db, attempt_id)


def active_reservations(provider: str, account: str) -> list[dict]:
    with _connection() as db:
        rows = db.execute("""SELECT * FROM reservations
                             WHERE provider=? AND account=? AND released IS NULL ORDER BY id""",
                          (provider, account))
        return [dict(row) for row in rows]


def day_start_snapshot(account: str, window: str, day: str, used: float, resets_at: str,
                       stale_margin: float = 0.0) -> DayStart:
    """Return the day's starting reading, recording this one if it is the day's first.

    `used` is always the raw reading and `stale_margin` the points a stale reading was
    widened by; they are never added together here, so a later fresh reading is compared with
    like. A window that reset since the stored reading (its resets_at moved, or usage fell)
    starts a new snapshot from the current reading.
    """
    from datetime import datetime  # local: keep module import free of side effects
    with transaction() as db:
        row = db.execute("""SELECT used, resets_at, stale_margin FROM pace_snapshots
                            WHERE account=? AND window=? AND day=?""", (account, window, day)).fetchone()
        if row is not None:
            try:
                moved = abs((datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
                             - datetime.fromisoformat(row["resets_at"].replace("Z", "+00:00"))
                             ).total_seconds()) > 3600
            except ValueError:
                moved = True
            if not moved and used >= row["used"] - 1e-6:
                return DayStart(row["used"], row["stale_margin"])
        db.execute("""INSERT OR REPLACE INTO pace_snapshots(account, window, day, used, resets_at, taken, stale_margin)
                      VALUES (?,?,?,?,?,?,?)""", (account, window, day, used, resets_at, now(), stale_margin))
        return DayStart(used, stale_margin)
