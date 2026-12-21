"""Non-blocking product questions, twice-daily digest with recommendations, and answer -> decision."""
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, decisions, linear_bridge, notify, state


def _dedupe_key(ticket_id: str, text: str, spec_sha: str | None, qa_head: str | None,
                explicit: str | None) -> str:
    """Derived keys carry the spec and QA head the question was asked against, so the same
    wording asked for a newer version is a new question, never the old closed one."""
    if explicit is not None:
        key = explicit.strip()
        if not key:
            raise ValueError("dedupe_key cannot be empty")
        return key
    digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]
    return f"question:{ticket_id}:{spec_sha or '-'}:{qa_head or '-'}:{digest}"


def _bind(label: str, given: str | None, current: str | None, lin_id: str) -> str | None:
    """The value a question is bound to: the ticket's current one, or the one it is first given."""
    if given is None:
        return current
    clean = decisions._clean_sha(given, label)
    if current and current != clean:
        raise ValueError(f"{lin_id}: {label} is {current}, not {clean}; "
                         f"run `ah decision spec-update` first if the spec moved")
    return clean


def ask(
    ticket_id: str,
    text: str,
    recommendation: str,
    *,
    blocking: bool = False,
    spec_sha: str | None = None,
    qa_head: str | None = None,
    dedupe_key: str | None = None,
    repo: str | None = None,
    cfg: dict | None = None,
) -> dict:
    """Register a question bound to the spec/QA head of this moment; mark the ticket waiting."""
    lin_id = linear_bridge.normalize_ticket_id(ticket_id)
    text = (text or "").strip()
    recommendation = (recommendation or "").strip()
    if not text:
        raise ValueError("question text is required")
    if not recommendation:
        raise ValueError("question recommendation is required")

    cfg = cfg if cfg is not None else config.load()
    target_repo = repo or linear_bridge.bridge_config(cfg)["default_repo"]
    if target_repo not in cfg["repos"]:
        raise ValueError(f"unknown repo: {target_repo}")
    now = state.now()

    with state.transaction() as db:
        ticket = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        eff_spec = _bind("spec_sha", spec_sha, ticket["spec_sha"] if ticket else None, lin_id)
        eff_head = _bind("head", qa_head, ticket["qa_head"] if ticket else None, lin_id)
        dkey = _dedupe_key(lin_id, text, eff_spec, eff_head, dedupe_key)

        # Only an open question deduplicates. A derived key also matches the later generations
        # (`<key>:r2`, ...) that re-asking after a closed question had to take.
        open_q = db.execute(
            """SELECT * FROM ticket_questions WHERE status='open'
               AND (dedupe_key=? OR (? AND dedupe_key GLOB ?)) ORDER BY id LIMIT 1""",
            (dkey, int(dedupe_key is None), dkey + ":r[0-9]*")).fetchone()
        if open_q is not None:
            row = dict(open_q)
            row["blocking"] = bool(row["blocking"])
            row["duplicate"] = True
            row["notified"] = False
            return row
        closed_q = db.execute(
            "SELECT id, status FROM ticket_questions WHERE dedupe_key=?", (dkey,)).fetchone()
        if closed_q is not None:
            if dedupe_key is not None:
                raise ValueError(f"dedupe_key {dkey!r} already belongs to a {closed_q['status']} "
                                 f"question (#{closed_q['id']}); use a new key")
            # The key column is unique: asking again after a closed question takes the next
            # free generation of the derived key.
            base, gen = dkey, 2
            while db.execute("SELECT 1 FROM ticket_questions WHERE dedupe_key=?",
                             (dkey,)).fetchone() is not None:
                dkey = f"{base}:r{gen}"
                gen += 1

        if ticket is None:
            db.execute("""INSERT INTO tickets (
                linear_id, repo, state, waiting_decision, spec_sha, qa_head, updated_at
            ) VALUES (?,?,?,?,?,?,?)""", (
                lin_id, target_repo, "spec_waiting", 1, eff_spec, eff_head, now,
            ))
        else:
            next_state = (ticket["state"] if ticket["state"] in linear_bridge.TERMINAL_STATES
                          else "spec_waiting")
            db.execute("""UPDATE tickets
                          SET state=?, waiting_decision=?,
                              spec_sha=coalesce(spec_sha, ?),
                              qa_head=coalesce(qa_head, ?),
                              updated_at=?
                          WHERE linear_id=?""", (
                next_state, 0 if next_state in linear_bridge.TERMINAL_STATES else 1,
                eff_spec, eff_head, now, lin_id))

        cur = db.execute("""INSERT INTO ticket_questions (
            ticket_id, text, recommendation, blocking, spec_sha, qa_head,
            asked_at, status, dedupe_key
        ) VALUES (?,?,?,?,?,?,?,'open',?)""", (
            lin_id, text, recommendation, 1 if blocking else 0,
            eff_spec, eff_head, now, dkey,
        ))
        qid = cur.lastrowid

    body = f"[{lin_id}] {text} (Rekomendacja: {recommendation})"
    notified = notify.send(f"Decyzja {lin_id}", body, dkey, blocking=bool(blocking))

    return {
        "id": qid,
        "ticket_id": lin_id,
        "text": text,
        "recommendation": recommendation,
        "blocking": bool(blocking),
        "spec_sha": eff_spec,
        "qa_head": eff_head,
        "asked_at": now,
        "status": "open",
        "dedupe_key": dkey,
        "duplicate": False,
        "notified": notified,
    }


def _current_slot(local_now: datetime, hours: list[int]) -> str | None:
    due_hours = [h for h in sorted(hours) if h <= local_now.hour]
    if not due_hours:
        return None
    return f"{local_now.date().isoformat()}:{due_hours[-1]:02d}"


def _render_digest(questions_list: list[dict], extra_notices: list[dict], slot: str | None) -> str:
    if not questions_list and not extra_notices:
        return "Brak otwartych pytań ani zaległych powiadomień."
    lines = [f"# Digest decyzji ({slot or 'manual'})"]
    if questions_list:
        lines.append("")
        lines.append("## Otwarte pytania")
        for q in questions_list:
            tag = "[BLOKUJĄCE] " if q["blocking"] else ""
            overflow = " (nadmiar powiadomień -> digest)" if q.get("overflow_from_blocking") else ""
            lines.append(f"- #{q['id']} {tag}**{q['ticket_id']}**: {q['text']}{overflow}")
            lines.append(f"  Rekomendacja: {q['recommendation']}")
    if extra_notices:
        lines.append("")
        lines.append("## Pozostałe powiadomienia")
        for n in extra_notices:
            lines.append(f"- [{n['kind']}] {n['body']}")
    return "\n".join(lines)


def digest(
    *,
    ack: bool = False,
    scheduled: bool = False,
    now_dt: datetime | None = None,
    cfg: dict | None = None,
) -> dict:
    """Build the consolidated digest (2x/day schedule when `scheduled=True`) with recommendations."""
    cfg = cfg if cfg is not None else config.load()
    bcfg = linear_bridge.bridge_config(cfg)
    tz = ZoneInfo(cfg["policy"]["pace_timezone"])
    utc_now = now_dt.astimezone(timezone.utc) if now_dt is not None else datetime.now(timezone.utc)
    local_now = utc_now.astimezone(tz)
    slot = _current_slot(local_now, bcfg["digest_hours"])

    with state.transaction() as db:
        slot_sent = bool(
            slot and db.execute("SELECT 1 FROM bridge_digest_runs WHERE slot=?", (slot,)).fetchone()
        )
        open_rows = [dict(r) for r in db.execute("""
            SELECT * FROM ticket_questions
            WHERE status='open'
            ORDER BY blocking DESC, id ASC
        """).fetchall()]

    if scheduled and (slot is None or slot_sent):
        return {
            "due": False,
            "slot": slot,
            "already_sent": slot_sent,
            "questions": [],
            "notices": [],
            "rendered": "",
        }

    pending_notices = notify.pending()
    pending_by_key = {n["dedupe_key"]: n for n in pending_notices}
    question_keys: set[str] = set()

    questions_out: list[dict] = []
    for row in open_rows:
        dkey = row["dedupe_key"]
        question_keys.add(dkey)
        in_digest = dkey in pending_by_key
        questions_out.append({
            "id": row["id"],
            "ticket_id": row["ticket_id"],
            "text": row["text"],
            "recommendation": row["recommendation"],
            "blocking": bool(row["blocking"]),
            "spec_sha": row["spec_sha"],
            "asked_at": row["asked_at"],
            "dedupe_key": dkey,
            "overflow_from_blocking": bool(row["blocking"]) and in_digest,
        })

    extra_notices = [n for n in pending_notices if n["dedupe_key"] not in question_keys]
    rendered = _render_digest(questions_out, extra_notices, slot)

    if ack:
        now_iso = state.now()
        if pending_notices:
            notify.acknowledge([n["dedupe_key"] for n in pending_notices])
        with state.transaction() as db:
            for q in questions_out:
                db.execute("UPDATE ticket_questions SET digest_sent_at=? WHERE id=?",
                           (now_iso, q["id"]))
            if slot is not None:
                db.execute("""INSERT INTO bridge_digest_runs (slot, sent_at, question_count, notice_count)
                              VALUES (?,?,?,?)
                              ON CONFLICT(slot) DO NOTHING""",
                           (slot, now_iso, len(questions_out), len(extra_notices)))

    return {
        "due": True,
        "slot": slot,
        "already_sent": slot_sent,
        "questions": questions_out,
        "notices": extra_notices,
        "rendered": rendered,
    }


def _stale_reason(question: dict, ticket: dict | None, newer: list[dict], *,
                  spec_arg: str | None, head_arg: str | None) -> str | None:
    """Why an answer can no longer be used. The question carries the spec and QA head of the
    moment it was asked; the ticket's current ones and the caller's arguments must all match it."""
    if ticket is not None and ticket["state"] == "canceled":
        return "ticket_canceled"
    asked_spec = question["spec_sha"]
    if asked_spec != (ticket["spec_sha"] if ticket else None):
        return "late_answer_spec_changed"
    if asked_spec is None:
        # An answer never gives a question its version: it would approve a spec nobody asked about.
        return "needs_spec"
    if spec_arg is not None and spec_arg != asked_spec:
        return "late_answer_spec_changed"
    asked_head = question["qa_head"]
    if asked_head != (ticket["qa_head"] if ticket else None):
        return "late_answer_head_changed"
    if head_arg is not None and head_arg != asked_head:
        return "late_answer_head_changed"
    for later in newer:
        # A decision taken on the same spec by answering a sibling question does not void this one;
        # a direct decision, or one on another version, does, whatever has become of it since.
        if later["question_id"] is None or later["spec_sha"] != asked_spec:
            return "late_answer_superseded"
    return None


def _load(db, question_id: int) -> tuple[dict, dict | None, list[dict]]:
    q_row = db.execute("SELECT * FROM ticket_questions WHERE id=?", (question_id,)).fetchone()
    if q_row is None:
        raise ValueError(f"unknown question {question_id}")
    question = dict(q_row)
    t_row = db.execute("SELECT * FROM tickets WHERE linear_id=?", (question["ticket_id"],)).fetchone()
    # The whole decision history of the ticket since the question was asked, not just the active one:
    # a later answer to another question must not hide an earlier direct decision.
    newer = [dict(r) for r in db.execute("""SELECT * FROM decision_records
                                            WHERE ticket_id=? AND recorded_at > ?
                                              AND (question_id IS NULL OR question_id != ?)
                                            ORDER BY id""",
                                         (question["ticket_id"], question["asked_at"], question_id))]
    return question, (dict(t_row) if t_row else None), newer


def _close_stale(db, question: dict, text: str, now: str) -> None:
    """Close a rejected question. Decisions, spec and QA head are left exactly as they were;
    only the ticket's waiting flag and pre-build state are recomputed."""
    if question["status"] == "open":
        db.execute("""UPDATE ticket_questions SET status='stale', answer_text=?, answered_at=?
                      WHERE id=?""", (text, now, question["id"]))
    linear_bridge.reconcile_ticket(db, question["ticket_id"], now)


def _stale_result(question: dict, reason: str, comment_id: str | None = None) -> dict:
    return {
        "question_id": question["id"],
        "ticket_id": question["ticket_id"],
        "status": "stale",
        "stale": True,
        "reason": reason,
        "decision": None,
        "linear_comment_id": comment_id,
    }


def answer(
    question_id: int,
    text: str,
    *,
    spec_sha: str | None = None,
    head: str | None = None,
    worktree: Path | str | None = None,
    reply_to: str | None = None,
    post_linear: bool = True,
    cfg: dict | None = None,
) -> dict:
    """Answer an open question. A fresh answer records a decision; a late one is rejected.

    The freshness check (current spec and QA head vs the question and the arguments) runs inside
    a `BEGIN IMMEDIATE` transaction twice: before anything is published, and again in the
    transaction that writes the decision, because publishing to Linear happens in between.
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("answer text is required")
    spec_arg = decisions._clean_sha(spec_sha, "spec_sha") if spec_sha is not None else None
    head_arg = decisions._clean_sha(head, "head") if head is not None else None
    cfg = cfg if cfg is not None else config.load()

    with state.transaction() as db:
        question, ticket, newer = _load(db, question_id)
        if question["status"] == "answered":
            raise ValueError(f"question {question_id} is already answered")
        reason = _stale_reason(question, ticket, newer, spec_arg=spec_arg, head_arg=head_arg)
        if reason is None and question["status"] != "open":
            reason = "question_closed"
        if reason is not None:
            _close_stale(db, question, text, state.now())
    if reason is not None:
        notify.acknowledge([question["dedupe_key"]])
        return _stale_result(question, reason)

    lin_id = question["ticket_id"]
    prep = decisions.prepare(lin_id, text, question["spec_sha"], worktree=worktree,
                             qa_head=question["qa_head"],
                             repo=ticket["repo"] if ticket else None, cfg=cfg)
    comment_id = decisions.post_comment(prep, reply_to=reply_to, post_linear=post_linear)

    decision = None
    with state.transaction() as db:
        question, ticket, newer = _load(db, question_id)
        if question["status"] == "answered":
            raise ValueError(f"question {question_id} is already answered")
        reason = _stale_reason(question, ticket, newer, spec_arg=spec_arg, head_arg=head_arg)
        if reason is None and question["status"] != "open":
            reason = "question_closed"  # closed meanwhile (e.g. a spec update staled it)
        if reason is not None:
            _close_stale(db, question, text, state.now())
        else:
            answered_at = state.now()

            def mark_answered(db_, decision_id):
                db_.execute("""UPDATE ticket_questions
                               SET status='answered', answer_text=?, answered_at=?, decision_id=?
                               WHERE id=?""", (text, answered_at, decision_id, question_id))

            decision = decisions.insert(db, prep, question_id=question_id, reply_to=reply_to,
                                        comment_id=comment_id, after_db=mark_answered)
    if decision is not None:
        decision.pop("closed_question_keys", None)
    notify.acknowledge([question["dedupe_key"]])
    if reason is not None:
        return _stale_result(question, reason, comment_id)
    return {
        "question_id": question_id,
        "ticket_id": lin_id,
        "status": "answered",
        "stale": False,
        "reason": "ok",
        "decision": decision,
        "linear_comment_id": comment_id,
    }


def list_questions(ticket_id: str | None = None, *, include_closed: bool = False) -> list[dict]:
    lin_id = linear_bridge.normalize_ticket_id(ticket_id) if ticket_id else None
    query = "SELECT * FROM ticket_questions WHERE (? IS NULL OR ticket_id=?)"
    if not include_closed:
        query += " AND status='open'"
    query += " ORDER BY id ASC"
    with state.transaction() as db:
        rows = [dict(r) for r in db.execute(query, (lin_id, lin_id)).fetchall()]
    for row in rows:
        row["blocking"] = bool(row["blocking"])
    return rows


def _handle(args):
    if args.action == "ask":
        res = ask(
            args.ticket, args.text, args.recommendation,
            blocking=args.blocking, spec_sha=args.spec_sha, qa_head=args.head,
            dedupe_key=args.dedupe_key, repo=args.repo,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            note = "duplicate" if res["duplicate"] else ("notified" if res["notified"] else "digest")
            print(f"question #{res['id']} ({res['ticket_id']}, {note})")
        return 0
    if args.action == "digest":
        res = digest(ack=args.ack, scheduled=args.scheduled)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif res["rendered"]:
            print(res["rendered"])
        else:
            print("digest not due")
        return 0
    if args.action == "answer":
        res = answer(
            args.question_id, args.text,
            spec_sha=args.spec_sha, head=args.head,
            worktree=args.worktree, reply_to=args.reply_to,
            post_linear=not args.no_linear,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        elif res["stale"]:
            print(f"question #{res['question_id']} stale ({res['reason']})")
            if res.get("linear_comment_id"):
                print(f"ah: a Linear comment ({res['linear_comment_id']}) was already posted "
                      "for the rejected answer", file=sys.stderr)
        else:
            print(res["decision"]["file_path"])
        if res["stale"]:
            print(f"ah: late answer for question #{res['question_id']} rejected ({res['reason']})",
                  file=sys.stderr)
            return 1
        return 0
    items = list_questions(args.ticket, include_closed=args.all)
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=False))
    else:
        print("ID\tTICKET\tSTATUS\tBLOCKING\tRECOMMENDATION\tTEXT")
        for q in items:
            blk = "yes" if q["blocking"] else "no"
            print(q["id"], q["ticket_id"], q["status"], blk, q["recommendation"], q["text"], sep="\t")
    return 0


def register(subparsers):
    parser = subparsers.add_parser("question", help="ask non-blocking questions, build digests and record answers")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)

    p_ask = commands.add_parser("ask", help="ask a question without blocking the queue")
    p_ask.add_argument("ticket", metavar="LIN_ID")
    p_ask.add_argument("--text", required=True)
    p_ask.add_argument("--recommendation", required=True)
    p_ask.add_argument("--blocking", action="store_true",
                       help="send macOS notification (subject to daily cap and dedup)")
    p_ask.add_argument("--spec-sha")
    p_ask.add_argument("--head")
    p_ask.add_argument("--dedupe-key")
    p_ask.add_argument("--repo")
    p_ask.add_argument("--json", action="store_true")

    p_dig = commands.add_parser("digest", help="show consolidated digest with recommendations")
    p_dig.add_argument("--ack", action="store_true",
                       help="mark digest slot and queued notices as read")
    p_dig.add_argument("--scheduled", action="store_true",
                       help="emit only when a configured 2x/day slot is due and unsent")
    p_dig.add_argument("--json", action="store_true")

    p_ans = commands.add_parser("answer", help="answer a question and record the decision")
    p_ans.add_argument("question_id", type=int)
    p_ans.add_argument("--text", required=True)
    p_ans.add_argument("--spec-sha")
    p_ans.add_argument("--head")
    p_ans.add_argument("--worktree")
    p_ans.add_argument("--reply-to")
    p_ans.add_argument("--no-linear", action="store_true")
    p_ans.add_argument("--json", action="store_true")

    p_ls = commands.add_parser("ls", help="list questions")
    p_ls.add_argument("ticket", metavar="LIN_ID", nargs="?")
    p_ls.add_argument("--all", action="store_true")
    p_ls.add_argument("--json", action="store_true")
