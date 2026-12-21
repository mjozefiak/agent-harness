"""Decision registry: Linear comment, state.db record, .ai/decisions/<LIN>.md, and validity checks."""
import json
import os
import re
import sys
from pathlib import Path

from . import config, linear_bridge, state

_SHA_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")


def _clean_sha(value: str, label: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value.strip()):
        raise ValueError(f"invalid {label}: {value!r}")
    return value.strip()


def _is_protected_checkout(target: Path, cfg: dict) -> bool:
    resolved = target.resolve()
    for settings in cfg.get("repos", {}).values():
        checkout = Path(settings["checkout"]).expanduser().resolve()
        if resolved == checkout or resolved.is_relative_to(checkout):
            return True
    return False


def _resolve_worktree(ticket_id: str, worktree: Path | str | None, cfg: dict) -> Path:
    if worktree is not None:
        path = Path(worktree).expanduser()
        if not path.is_dir():
            raise ValueError(f"worktree does not exist: {path}")
        resolved = path.resolve()
        if _is_protected_checkout(resolved, cfg):
            raise ValueError(f"refusing to write decision file inside protected checkout: {resolved}")
        return resolved

    with state.transaction() as db:
        row = db.execute("""SELECT w.path FROM worktrees w
                            JOIN runs r USING(run_id)
                            WHERE r.task_id=? AND w.removed IS NULL
                            ORDER BY w.rowid DESC LIMIT 1""", (ticket_id,)).fetchone()
    if row is not None:
        candidate = Path(row["path"]).expanduser()
        if candidate.is_dir():
            resolved = candidate.resolve()
            if _is_protected_checkout(resolved, cfg):
                raise ValueError(f"refusing to write decision file inside protected checkout: {resolved}")
            return resolved

    cwd = Path.cwd().resolve()
    if (cwd / ".git").is_file() and not _is_protected_checkout(cwd, cfg):
        return cwd
    raise ValueError("worktree is required (pass --worktree or register an active worktree for this ticket)")


def _write_decision_file(worktree_path: Path, ticket_id: str, *, decision_id: int,
                         recorded_at: str, spec_sha: str, qa_head: str | None,
                         text: str, question_id: int | None,
                         comment_id: str | None) -> Path:
    ai_dir = worktree_path / ".ai"
    decisions_dir = ai_dir / "decisions"
    for p in (ai_dir, decisions_dir):
        if p.is_symlink():
            raise ValueError(f"refusing to write through symlink: {p}")
    decisions_dir.mkdir(parents=True, exist_ok=True)
    target = decisions_dir / f"{ticket_id}.md"
    if target.is_symlink():
        raise ValueError(f"refusing to write through symlink: {target}")

    entry_lines = [
        f"## {recorded_at} (decision #{decision_id})",
        f"- Spec SHA: `{spec_sha}`",
        f"- QA HEAD: `{qa_head}`" if qa_head else "- QA HEAD: `-`",
        f"- Question ID: `{question_id}`" if question_id is not None else "- Question ID: `-`",
        f"- Linear comment: `{comment_id}`" if comment_id else "- Linear comment: `-`",
        "",
        text.strip(),
        "",
    ]
    entry = "\n".join(entry_lines)

    if target.exists():
        existing = target.read_text(encoding="utf-8").rstrip()
        content = existing + "\n\n" + entry
    else:
        content = f"# Decisions for {ticket_id}\n\n" + entry

    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)
    return target


def record(
    ticket_id: str,
    text: str,
    spec_sha: str,
    *,
    worktree: Path | str | None = None,
    qa_head: str | None = None,
    question_id: int | None = None,
    reply_to: str | None = None,
    post_linear: bool = True,
    repo: str | None = None,
    cfg: dict | None = None,
) -> dict:
    """Record an owner decision in Linear, state.db and <worktree>/.ai/decisions/<LIN>.md."""
    lin_id = linear_bridge.normalize_ticket_id(ticket_id)
    text = (text or "").strip()
    if not text:
        raise ValueError("decision text is required")
    clean_spec = _clean_sha(spec_sha, "spec_sha")
    clean_head = _clean_sha(qa_head, "head") if qa_head is not None else None
    cfg = cfg if cfg is not None else config.load()
    wt_path = _resolve_worktree(lin_id, worktree, cfg)
    bcfg = linear_bridge.bridge_config(cfg)
    target_repo = repo or bcfg["default_repo"]
    if target_repo not in cfg["repos"]:
        raise ValueError(f"unknown repo: {target_repo}")

    comment_id = None
    if post_linear:
        header = f"**Decision recorded** (`spec: {clean_spec}`"
        if clean_head:
            header += f", `qa-head: {clean_head}`"
        header += ")"
        comment = linear_bridge.linear_comment_add(
            lin_id, f"{header}\n\n{text}", reply_to=reply_to, cfg=cfg,
        )
        comment_id = comment.get("comment_id")

    recorded_at = state.now()
    decision_file = wt_path / ".ai" / "decisions" / f"{lin_id}.md"

    with state.transaction() as db:
        db.execute("""UPDATE decision_records SET superseded_at=?
                      WHERE ticket_id=? AND superseded_at IS NULL""",
                   (recorded_at, lin_id))
        cur = db.execute("""INSERT INTO decision_records (
            ticket_id, question_id, decision_text, spec_sha, qa_head, recorded_at,
            linear_comment_id, reply_to_comment_id, file_path
        ) VALUES (?,?,?,?,?,?,?,?,?)""", (
            lin_id, question_id, text, clean_spec, clean_head, recorded_at,
            comment_id, reply_to, str(decision_file),
        ))
        decision_id = cur.lastrowid

        other_open = db.execute(
            "SELECT COUNT(*) FROM ticket_questions WHERE ticket_id=? AND status='open' AND (? IS NULL OR id != ?)",
            (lin_id, question_id, question_id),
        ).fetchone()[0]
        waiting = 1 if other_open > 0 else 0

        existing = db.execute("SELECT state FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        if existing is None:
            new_state = "spec_waiting" if waiting else "spec_approved"
            db.execute("""INSERT INTO tickets (
                linear_id, repo, state, waiting_decision, spec_sha, qa_head, updated_at
            ) VALUES (?,?,?,?,?,?,?)""", (
                lin_id, target_repo, new_state, waiting, clean_spec, clean_head, recorded_at,
            ))
        else:
            cur_state = existing["state"]
            if cur_state in ("idea", "spec_waiting") and not waiting:
                next_state = "spec_approved"
            else:
                next_state = cur_state
            db.execute("""UPDATE tickets
                          SET state=?, waiting_decision=?, spec_sha=?, qa_head=?, updated_at=?
                          WHERE linear_id=?""", (
                next_state, waiting, clean_spec, clean_head, recorded_at, lin_id,
            ))

    written_path = _write_decision_file(
        wt_path, lin_id,
        decision_id=decision_id,
        recorded_at=recorded_at,
        spec_sha=clean_spec,
        qa_head=clean_head,
        text=text,
        question_id=question_id,
        comment_id=comment_id,
    )

    return {
        "id": decision_id,
        "ticket_id": lin_id,
        "text": text,
        "spec_sha": clean_spec,
        "qa_head": clean_head,
        "recorded_at": recorded_at,
        "file_path": str(written_path),
        "linear_comment_id": comment_id,
        "reply_to": reply_to,
        "question_id": question_id,
    }


def record_qa_head(ticket_id: str, head: str) -> dict:
    """Bind the QA-verified git HEAD SHA to the active decision and ticket."""
    lin_id = linear_bridge.normalize_ticket_id(ticket_id)
    clean_head = _clean_sha(head, "head")
    now = state.now()
    with state.transaction() as db:
        row = db.execute("""SELECT id, spec_sha FROM decision_records
                            WHERE ticket_id=? AND superseded_at IS NULL AND invalid_reason IS NULL
                            ORDER BY id DESC LIMIT 1""", (lin_id,)).fetchone()
        if row is None:
            raise ValueError(f"no active decision for {lin_id}")
        db.execute("UPDATE decision_records SET qa_head=? WHERE id=?", (clean_head, row["id"]))
        db.execute("UPDATE tickets SET qa_head=?, updated_at=? WHERE linear_id=?",
                   (clean_head, now, lin_id))
    return {"ticket_id": lin_id, "decision_id": row["id"], "spec_sha": row["spec_sha"], "qa_head": clean_head}


def update_spec(ticket_id: str, spec_sha: str, *, repo: str | None = None,
                cfg: dict | None = None) -> dict:
    """Record that a ticket's specification moved to a new SHA (invalidates older approvals/questions)."""
    lin_id = linear_bridge.normalize_ticket_id(ticket_id)
    clean_spec = _clean_sha(spec_sha, "spec_sha")
    cfg = cfg if cfg is not None else config.load()
    target_repo = repo or linear_bridge.bridge_config(cfg)["default_repo"]
    now = state.now()
    with state.transaction() as db:
        exists = db.execute("SELECT 1 FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        if exists:
            db.execute("UPDATE tickets SET spec_sha=?, updated_at=? WHERE linear_id=?",
                       (clean_spec, now, lin_id))
        else:
            db.execute("INSERT INTO tickets (linear_id, repo, spec_sha, updated_at) VALUES (?,?,?,?)",
                       (lin_id, target_repo, clean_spec, now))
    return {"ticket_id": lin_id, "spec_sha": clean_spec, "updated_at": now}


def validate(ticket_id: str, *, spec_sha: str, head: str | None = None) -> dict:
    """Check whether the latest recorded approval for a ticket is still valid."""
    lin_id = linear_bridge.normalize_ticket_id(ticket_id)
    clean_spec = _clean_sha(spec_sha, "spec_sha")
    clean_head = _clean_sha(head, "head") if head is not None else None

    with state.transaction() as db:
        decision = db.execute("""SELECT * FROM decision_records
                                 WHERE ticket_id=? ORDER BY id DESC LIMIT 1""", (lin_id,)).fetchone()
        ticket = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()

    def result(valid: bool, reason: str) -> dict:
        return {
            "ticket_id": lin_id,
            "valid": valid,
            "reason": reason,
            "decision_id": decision["id"] if decision else None,
            "recorded_spec_sha": decision["spec_sha"] if decision else None,
            "expected_qa_head": (
                (decision["qa_head"] if decision and decision["qa_head"] else None)
                or (ticket["qa_head"] if ticket and ticket["qa_head"] else None)
            ),
            "checked_spec_sha": clean_spec,
            "checked_head": clean_head,
            "recorded_at": decision["recorded_at"] if decision else None,
        }

    if ticket is not None and ticket["state"] == "canceled":
        return result(False, "ticket_canceled")
    if decision is None:
        return result(False, "no_decision")
    if decision["invalid_reason"]:
        return result(False, decision["invalid_reason"])
    if decision["superseded_at"]:
        return result(False, "superseded")
    if decision["spec_sha"] != clean_spec:
        return result(False, "spec_sha_changed")
    if ticket is not None and ticket["spec_sha"] and ticket["spec_sha"] != decision["spec_sha"]:
        return result(False, "spec_sha_changed")

    expected_head = decision["qa_head"] or (ticket["qa_head"] if ticket else None)
    if expected_head:
        if clean_head is None:
            return result(False, "head_required_after_qa")
        if clean_head != expected_head:
            return result(False, "new_commit_after_qa")

    return result(True, "ok")


def list_decisions(ticket_id: str | None = None) -> list[dict]:
    lin_id = linear_bridge.normalize_ticket_id(ticket_id) if ticket_id else None
    with state.transaction() as db:
        rows = db.execute("""SELECT * FROM decision_records
                             WHERE (? IS NULL OR ticket_id=?)
                             ORDER BY id DESC""", (lin_id, lin_id)).fetchall()
        return [dict(row) for row in rows]


def _handle(args):
    if args.action == "record":
        res = record(
            args.ticket, args.text, args.spec_sha,
            worktree=args.worktree, qa_head=args.head,
            reply_to=args.reply_to, post_linear=not args.no_linear,
            repo=args.repo,
        )
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(res["file_path"])
        return 0
    if args.action == "valid":
        res = validate(args.ticket, spec_sha=args.spec_sha, head=args.head)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            status = "valid" if res["valid"] else f"invalid ({res['reason']})"
            print(f"{res['ticket_id']}: {status}")
        if not res["valid"]:
            print(f"ah: decision for {res['ticket_id']} is not valid: {res['reason']}", file=sys.stderr)
            return 1
        return 0
    if args.action == "qa-head":
        res = record_qa_head(args.ticket, args.head)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.action == "spec-update":
        res = update_spec(args.ticket, args.spec_sha, repo=args.repo)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    items = list_decisions(args.ticket)
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=False))
    else:
        print("ID\tTICKET\tSPEC_SHA\tQA_HEAD\tRECORDED_AT\tFILE")
        for d in items:
            print(d["id"], d["ticket_id"], d["spec_sha"], d["qa_head"] or "-",
                  d["recorded_at"], d["file_path"] or "-", sep="\t")
    return 0


def register(subparsers):
    parser = subparsers.add_parser("decision", help="record and verify owner decisions")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)

    p_rec = commands.add_parser("record", help="record a decision in Linear, state.db and .ai/decisions/")
    p_rec.add_argument("ticket", metavar="LIN_ID")
    p_rec.add_argument("--text", required=True)
    p_rec.add_argument("--spec-sha", required=True)
    p_rec.add_argument("--head", "--qa-head", dest="head")
    p_rec.add_argument("--worktree")
    p_rec.add_argument("--reply-to")
    p_rec.add_argument("--repo")
    p_rec.add_argument("--no-linear", action="store_true",
                       help="skip posting the comment to Linear")
    p_rec.add_argument("--json", action="store_true")

    p_val = commands.add_parser("valid", help="check whether the recorded approval is still valid")
    p_val.add_argument("ticket", metavar="LIN_ID")
    p_val.add_argument("--spec-sha", required=True)
    p_val.add_argument("--head")
    p_val.add_argument("--json", action="store_true")

    p_qa = commands.add_parser("qa-head", help="record the QA-verified HEAD SHA for the active decision")
    p_qa.add_argument("ticket", metavar="LIN_ID")
    p_qa.add_argument("--head", required=True)

    p_spec = commands.add_parser("spec-update", help="record a newer spec SHA on a ticket")
    p_spec.add_argument("ticket", metavar="LIN_ID")
    p_spec.add_argument("--spec-sha", required=True)
    p_spec.add_argument("--repo")

    p_ls = commands.add_parser("ls", help="list recorded decisions")
    p_ls.add_argument("ticket", metavar="LIN_ID", nargs="?")
    p_ls.add_argument("--json", action="store_true")
