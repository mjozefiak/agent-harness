"""Persistent deduplication, desktop notification delivery and digest queue."""
import json
import shutil
import subprocess
from datetime import datetime

from . import config, locks, state
from .wait import HcError, NotFound, hc_json, is_address

_BLOCKING = "desktop:blocking"
_ATTEMPTED = "desktop:attempted:"
_DIGEST = "desktop:digest"
_PARENT = "parent:"
MAX_TRIES = 5  # delivery attempts before a queued notification is given up on


def _enqueue(kind, body, dedupe_key, route):
    if not all(isinstance(value, str) and value.strip() for value in (kind, body, dedupe_key)):
        raise ValueError("notification kind, body and dedupe key are required")
    with state.transaction() as db:
        return bool(db.execute("""INSERT INTO notifications (key, kind, body, created, dedupe_key)
                                  VALUES (?, ?, ?, ?, ?) ON CONFLICT(dedupe_key) DO NOTHING""",
                               (route, kind, body, state.now(), dedupe_key)).rowcount)


def _desktop(kind, body):
    title = "⏸ " + " ".join(kind.splitlines())
    message = " ".join(body.splitlines())
    notifier = shutil.which("terminal-notifier")
    if notifier:
        command = [notifier, "-title", title, "-message", message]
    else:
        def literal(value):
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

        command = ["osascript", "-e",
                   f"display notification {literal(message)} with title {literal(title)}"]
    try:
        # None means it might have been displayed before the process timed out.
        return subprocess.run(command, capture_output=True, timeout=10).returncode == 0
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        return False


def _parent(address, body):
    """True: delivered. False: try again later. None: the target will never exist again."""
    if not is_address(address):
        return None
    try:
        result = hc_json("send", "--json", address, body, timeout=70)
    except NotFound:
        return None
    except HcError:
        return False
    if not isinstance(result, dict):
        return False
    # hc's normal successful reply describes the turn to which it sent.
    acknowledged = result.get("sent", result.get("ok", type(result.get("turn")) is int))
    return acknowledged is True


def _deliver(row, limit, *, new=False):
    route = row["key"] or ""
    if route.startswith(_PARENT):
        delivered = _parent(route[len(_PARENT):], row["body"])
        with state.transaction() as db:
            if delivered:
                db.execute("UPDATE notifications SET delivered=? WHERE id=?", (state.now(), row["id"]))
            elif delivered is None or row["tries"] + 1 >= MAX_TRIES:
                db.execute("UPDATE notifications SET abandoned=?, tries=tries+1 WHERE id=?",
                           (state.now(), row["id"]))
            else:
                db.execute("UPDATE notifications SET tries=tries+1 WHERE id=?", (row["id"],))
        return bool(delivered)
    if route != _BLOCKING and not route.startswith(_ATTEMPTED):
        return False

    slot = _ATTEMPTED + datetime.now().astimezone().date().isoformat()
    with state.transaction() as db:
        if route == slot or db.execute("SELECT COUNT(*) FROM notifications WHERE key=?",
                                      (slot,)).fetchone()[0] >= limit:
            if new:
                db.execute("UPDATE notifications SET key=? WHERE id=?", (_DIGEST, row["id"]))
            return False
        # Reserve a slot before delivery so a crash cannot cause duplicate popups
        # or exceed the daily cap. A definite failure releases the slot.
        db.execute("UPDATE notifications SET key=? WHERE id=?", (slot, row["id"]))
    delivered = _desktop(row["kind"], row["body"])
    with state.transaction() as db:
        if delivered:
            db.execute("UPDATE notifications SET delivered=? WHERE id=?", (state.now(), row["id"]))
        elif delivered is False:
            if row["tries"] + 1 >= MAX_TRIES:
                db.execute("UPDATE notifications SET key=?, abandoned=?, tries=tries+1 WHERE id=?",
                           (_BLOCKING, state.now(), row["id"]))
            else:
                db.execute("UPDATE notifications SET key=?, tries=tries+1 WHERE id=?",
                           (_BLOCKING, row["id"]))
    return delivered is True


def _try_key(dedupe_key, limit=0, *, new=False):
    with state.transaction() as db:
        row = db.execute("""SELECT * FROM notifications
                            WHERE dedupe_key=? AND delivered IS NULL AND abandoned IS NULL""",
                         (dedupe_key,)).fetchone()
    return row is not None and _deliver(row, limit, new=new)


def send(kind: str, body: str, dedupe_key: str, blocking: bool) -> bool:
    limit = config.load()["policy"]["notify_blocking_per_day"] if blocking else 0
    with locks.state_lock("notifications"):
        if not _enqueue(kind, body, dedupe_key, _BLOCKING if blocking else _DIGEST):
            return False
        return _try_key(dedupe_key, limit, new=True) if blocking else False


def queue_parent(address: str | None, body: str, dedupe_key: str) -> None:
    route = _PARENT + (address if is_address(address) else "")
    _enqueue("attempt-report", body, dedupe_key, route)


def try_parent(dedupe_key: str) -> bool:
    with locks.state_lock("notifications"):
        return _try_key(dedupe_key)


def pending() -> list[dict]:
    """The digest: notices that were queued for reading rather than shown (ordinary ones and
    blocking ones over the daily cap). Delivery bookkeeping for parents stays internal."""
    with state.transaction() as db:
        rows = db.execute("""SELECT kind, body, created, dedupe_key FROM notifications
                             WHERE delivered IS NULL AND abandoned IS NULL AND key=? ORDER BY id""",
                          (_DIGEST,))
        return [dict(row) for row in rows]


def undelivered() -> list[dict]:
    """Everything still waiting for delivery, including queued messages to parents."""
    with state.transaction() as db:
        rows = db.execute("""SELECT kind, body, created, dedupe_key, key AS route, tries FROM notifications
                             WHERE delivered IS NULL AND abandoned IS NULL ORDER BY id""")
        return [dict(row) for row in rows]


def acknowledge(dedupe_keys: list[str]) -> int:
    """Mark digest entries as read so the next digest does not repeat them."""
    with locks.state_lock("notifications"), state.transaction() as db:
        return sum(db.execute("""UPDATE notifications SET delivered=?
                                 WHERE dedupe_key=? AND key=? AND delivered IS NULL""",
                              (state.now(), key, _DIGEST)).rowcount for key in dedupe_keys)


def retry_report() -> dict:
    limit = config.load()["policy"]["notify_blocking_per_day"]
    with locks.state_lock("notifications"):
        with state.transaction() as db:
            rows = db.execute("""SELECT * FROM notifications WHERE delivered IS NULL
                                 AND abandoned IS NULL AND key != ? ORDER BY id""", (_DIGEST,)).fetchall()
        delivered = sum(_deliver(row, limit) for row in rows)
        with state.transaction() as db:
            gone = db.execute("SELECT COUNT(*) FROM notifications WHERE abandoned IS NOT NULL").fetchone()[0]
    return {"delivered": delivered, "abandoned_total": gone}


def retry() -> int:
    return retry_report()["delivered"]


def _handle(args):
    if args.action == "send":
        print("delivered" if send(args.kind, args.body, args.dedupe_key, args.blocking) else "queued or duplicate")
    elif args.action == "retry":
        print(json.dumps(retry_report()))
    else:
        entries = pending()
        print(json.dumps(entries, ensure_ascii=False))
        if args.ack:
            acknowledge([entry["dedupe_key"] for entry in entries])
    return 0


def register(subparsers):
    parser = subparsers.add_parser("notify", help="send, retry or list queued notifications")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)
    notification = commands.add_parser("send")
    notification.add_argument("kind")
    notification.add_argument("body")
    notification.add_argument("--dedupe-key", required=True)
    notification.add_argument("--blocking", action="store_true")
    commands.add_parser("retry")
    digest = commands.add_parser("digest")
    digest.add_argument("--ack", action="store_true",
                        help="mark the listed entries as read so they are not listed again")
