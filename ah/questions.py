"""Non-blocking product questions, twice-daily digest with recommendations, and answer -> decision."""
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, decisions, linear_bridge, notify, state


def _dedupe_key(ticket_id: str, text: str, explicit: str | None) -> str:
    if explicit is not None:
        key = explicit.strip()
        if not key:
            raise ValueError("dedupe_key cannot be empty")
        return key
    digest = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]
    return f"question:{ticket_id}:{digest}"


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
    """Register a question, mark the ticket waiting for decision, and notify per policy."""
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
    dkey = _dedupe_key(lin_id, text, dedupe_key)
    now = state.now()

    with state.transaction() as db:
        existing_q = db.execute(
            "SELECT * FROM ticket_questions WHERE dedupe_key=?", (dkey,)
        ).fetchone()
        if existing_q is not None:
            row = dict(existing_q)
            row["blocking"] = bool(row["blocking"])
            row["duplicate"] = True
            row["notified"] = False
            return row

        ticket = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        eff_spec = decisions._clean_sha(spec_sha, "spec_sha") if spec_sha is not None else (
            ticket["spec_sha"] if ticket else None
        )
        eff_head = decisions._clean_sha(qa_head, "head") if qa_head is not None else (
            ticket["qa_head"] if ticket else None
        )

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
                          SET state=?, waiting_decision=1,
                              spec_sha=coalesce(?, spec_sha),
                              qa_head=coalesce(?, qa_head),
                              updated_at=?
                          WHERE linear_id=?""", (next_state, eff_spec, eff_head, now, lin_id))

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


def _stale_reason(question: dict, ticket: dict | None, latest_decision: dict | None,
                  *, spec_sha: str | None, head: str | None) -> str | None:
    if ticket is not None and ticket["state"] == "canceled":
        return "ticket_canceled"
    asked_spec = question.get("spec_sha")
    current_spec = spec_sha or (ticket["spec_sha"] if ticket else None)
    if asked_spec and current_spec and asked_spec != current_spec:
        return "late_answer_spec_changed"
    asked_head = question.get("qa_head")
    current_head = head or (ticket["qa_head"] if ticket else None)
    if asked_head and current_head and asked_head != current_head:
        return "late_answer_head_changed"
    if latest_decision is not None and latest_decision["recorded_at"] > question["asked_at"]:
        if latest_decision["superseded_at"] is None and latest_decision["invalid_reason"] is None:
            # Answering a sibling question on the same spec SHA does not invalidate other open questions.
            if latest_decision.get("question_id") is None or (
                asked_spec and latest_decision["spec_sha"] != asked_spec
            ):
                return "late_answer_superseded"
    return None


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
    """Answer an open question; fresh answers record a decision, late answers are rejected as stale."""
    text = (text or "").strip()
    if not text:
        raise ValueError("answer text is required")

    with state.transaction() as db:
        q_row = db.execute("SELECT * FROM ticket_questions WHERE id=?", (question_id,)).fetchone()
        if q_row is None:
            raise ValueError(f"unknown question {question_id}")
        question = dict(q_row)
        if question["status"] != "open":
            raise ValueError(f"question {question_id} is already {question['status']}")
        lin_id = question["ticket_id"]
        t_row = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        ticket = dict(t_row) if t_row else None
        d_row = db.execute("""SELECT * FROM decision_records WHERE ticket_id=?
                              ORDER BY id DESC LIMIT 1""", (lin_id,)).fetchone()
        latest_decision = dict(d_row) if d_row else None

    stale = _stale_reason(question, ticket, latest_decision, spec_sha=spec_sha, head=head)
    now = state.now()

    if stale is not None:
        with state.transaction() as db:
            db.execute("""UPDATE ticket_questions
                          SET status='stale', answer_text=?, answered_at=?
                          WHERE id=?""", (text, now, question_id))
            # If there is no newer valid decision protecting the ticket, record an explicitly
            # invalidated audit entry so `decision valid` reports the late answer clearly.
            has_newer_valid = (
                latest_decision is not None
                and latest_decision["recorded_at"] > question["asked_at"]
                and latest_decision["superseded_at"] is None
                and latest_decision["invalid_reason"] is None
            )
            if not has_newer_valid:
                db.execute("""INSERT INTO decision_records (
                    ticket_id, question_id, decision_text, spec_sha, qa_head,
                    recorded_at, superseded_at, invalid_reason
                ) VALUES (?,?,?,?,?,?,?,?)""", (
                    lin_id, question_id, text,
                    question["spec_sha"] or spec_sha or "unknown",
                    question["qa_head"] or head,
                    now, now, stale,
                ))
            remaining = db.execute(
                "SELECT COUNT(*) FROM ticket_questions WHERE ticket_id=? AND status='open'",
                (lin_id,),
            ).fetchone()[0]
            if remaining == 0:
                db.execute("UPDATE tickets SET waiting_decision=0, updated_at=? WHERE linear_id=?",
                           (now, lin_id))
        notify.acknowledge([question["dedupe_key"]])
        return {
            "question_id": question_id,
            "ticket_id": lin_id,
            "status": "stale",
            "stale": True,
            "reason": stale,
            "decision": None,
        }

    eff_spec = question["spec_sha"] or spec_sha or (ticket["spec_sha"] if ticket else None)
    if not eff_spec:
        raise ValueError("spec_sha is required to record decision (pass --spec-sha)")
    eff_head = head or question["qa_head"]

    decision = decisions.record(
        lin_id, text, eff_spec,
        worktree=worktree,
        qa_head=eff_head,
        question_id=question_id,
        reply_to=reply_to,
        post_linear=post_linear,
        repo=ticket["repo"] if ticket else None,
        cfg=cfg,
    )

    with state.transaction() as db:
        db.execute("""UPDATE ticket_questions
                      SET status='answered', answer_text=?, answered_at=?, decision_id=?
                      WHERE id=?""", (text, now, decision["id"], question_id))
        remaining = db.execute(
            "SELECT COUNT(*) FROM ticket_questions WHERE ticket_id=? AND status='open'",
            (lin_id,),
        ).fetchone()[0]
        if remaining == 0:
            db.execute("""UPDATE tickets
                          SET waiting_decision=0,
                              state=CASE WHEN state='spec_waiting' THEN 'spec_approved' ELSE state END,
                              updated_at=?
                          WHERE linear_id=?""", (now, lin_id))
    notify.acknowledge([question["dedupe_key"]])

    return {
        "question_id": question_id,
        "ticket_id": lin_id,
        "status": "answered",
        "stale": False,
        "reason": "ok",
        "decision": decision,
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
