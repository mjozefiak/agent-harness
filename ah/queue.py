"""Deterministic work queue: active cycle first, then critical path, skipping unready tickets."""
import json
import re
from datetime import datetime, timezone

from . import state
from .linear_bridge import TERMINAL_STATES

_STATE_RANK = {
    "fixes": 0,
    "in_progress": 1,
    "spec_approved": 2,
    "idea": 3,
}
_ID_SPLIT = re.compile(r"^([A-Z][A-Z0-9]*)-(\d+)$")


def _parse_iso(stamp: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _id_sort_key(linear_id: str) -> tuple[str, int]:
    match = _ID_SPLIT.fullmatch(linear_id)
    if match:
        return (match.group(1), int(match.group(2)))
    return (linear_id, 0)


def _critical_path_metrics(non_terminal: set[str],
                           adj: dict[str, set[str]]) -> tuple[dict[str, int], dict[str, int]]:
    """Compute (longest directed chain depth, transitive downstream count) safely with cycle guard."""
    depth_memo: dict[str, int] = {}

    def depth(node: str, visiting: set[str]) -> int:
        if node in depth_memo:
            return depth_memo[node]
        best = 0
        for nxt in adj.get(node, ()):
            if nxt not in non_terminal or nxt in visiting:
                continue
            best = max(best, 1 + depth(nxt, visiting | {nxt}))
        depth_memo[node] = best
        return best

    def reachable(start: str) -> int:
        seen: set[str] = set()
        stack = [n for n in adj.get(start, ()) if n in non_terminal]
        while stack:
            cur = stack.pop()
            if cur == start or cur in seen:
                continue
            seen.add(cur)
            for nxt in adj.get(cur, ()):
                if nxt in non_terminal and nxt not in seen and nxt != start:
                    stack.append(nxt)
        return len(seen)

    depths = {node: depth(node, {node}) for node in non_terminal}
    downstream = {node: reachable(node) for node in non_terminal}
    return depths, downstream


def rank(*, repo: str | None = None, now: str | None = None,
         include_blocks: bool = False) -> dict:
    """Rank eligible tickets and explain skipped tickets."""
    now_iso = now or state.now()
    now_dt = _parse_iso(now_iso)
    if now_dt is None:
        raise ValueError(f"invalid timestamp: {now_iso}")

    with state.transaction() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM tickets").fetchall()]
        deps = db.execute("SELECT blocker_id, blocked_id FROM ticket_dependencies").fetchall()
        open_questions = {
            r[0] for r in db.execute(
                "SELECT DISTINCT ticket_id FROM ticket_questions WHERE status='open'").fetchall()
        }
        # Supervisor state (docs/CONTRACTS.md, B-sup): a wait that is not ready yet, and an
        # exhausted retry budget, both keep the ticket out of the queue.
        waiting_supervisor = {
            r[0] for r in db.execute("SELECT task_id FROM deferred WHERE ready_at IS NULL")
        } if state.has_table(db, "deferred") else set()
        retry_stopped = {
            r[0] for r in db.execute("SELECT task_id FROM retry_stops")
        } if state.has_table(db, "retry_stops") else set()

    by_id = {row["linear_id"]: row for row in rows}
    non_terminal = {
        tid for tid, row in by_id.items() if row["state"] not in TERMINAL_STATES
    }
    parent_ids_with_children = {
        row["parent_id"] for row in rows
        if row.get("parent_id") and row["state"] not in TERMINAL_STATES
    }

    blockers_of: dict[str, list[str]] = {}
    adj: dict[str, set[str]] = {}
    for edge in deps:
        blocker, blocked = edge["blocker_id"], edge["blocked_id"]
        blockers_of.setdefault(blocked, []).append(blocker)
        adj.setdefault(blocker, set()).add(blocked)

    depths, downstream = _critical_path_metrics(non_terminal, adj)

    eligible: list[dict] = []
    skipped: list[dict] = []

    for row in rows:
        if repo is not None and row["repo"] != repo:
            continue
        tid = row["linear_id"]
        reasons: list[str] = []

        if row["state"] in TERMINAL_STATES:
            reasons.append("terminal")
        elif row["state"] == "build_ready":
            reasons.append("build_ready")

        if row["is_block"] or tid in parent_ids_with_children:
            if not include_blocks:
                reasons.append("block_parent")
        elif "state:agent-ready" not in json.loads(row["labels_json"]):
            reasons.append("not_agent_ready")

        if row["waiting_decision"] or row["state"] == "spec_waiting" or tid in open_questions:
            reasons.append("waiting_decision")

        if row.get("deferred_until"):
            until_dt = _parse_iso(row["deferred_until"])
            if until_dt is None or until_dt > now_dt:
                reasons.append("deferred")

        if tid in waiting_supervisor:
            reasons.append("supervisor_deferred")
        if tid in retry_stopped:
            reasons.append("retry_exhausted")

        active_blockers = sorted(
            b for b in blockers_of.get(tid, ())
            if b not in by_id or by_id[b]["state"] not in TERMINAL_STATES
        )
        if active_blockers:
            reasons.append("blocked")

        cp_depth = depths.get(tid, 0)
        ds_count = downstream.get(tid, 0)
        entry = {
            "linear_id": tid,
            "repo": row["repo"],
            "gh_issue": row["gh_issue"],
            "title": row["title"],
            "state": row["state"],
            "in_active_cycle": bool(row["in_active_cycle"]),
            "priority": row["priority"],
            "parent_id": row["parent_id"],
            "critical_path_depth": cp_depth,
            "downstream_count": ds_count,
            "on_critical_path": cp_depth > 0,
            "blocked_by": active_blockers,
            "deferred_until": row.get("deferred_until"),
            "defer_reason": row.get("defer_reason"),
            "skip_reasons": reasons,
        }
        if reasons:
            skipped.append(entry)
        else:
            eligible.append(entry)

    def sort_key(item: dict):
        prio = item["priority"] if item["priority"] in (1, 2, 3, 4) else 5
        return (
            0 if item["in_active_cycle"] else 1,
            -item["critical_path_depth"],
            -item["downstream_count"],
            prio,
            _STATE_RANK.get(item["state"], 9),
            _id_sort_key(item["linear_id"]),
        )

    eligible.sort(key=sort_key)
    skipped.sort(key=lambda item: _id_sort_key(item["linear_id"]))
    return {"eligible": eligible, "skipped": skipped}


def next_ticket(*, repo: str | None = None, now: str | None = None,
                include_blocks: bool = False) -> dict | None:
    ranked = rank(repo=repo, now=now, include_blocks=include_blocks)
    return ranked["eligible"][0] if ranked["eligible"] else None


def _handle(args):
    if args.action == "next":
        item = next_ticket(repo=args.repo, include_blocks=args.include_blocks)
        if args.json:
            print(json.dumps(item, indent=2, ensure_ascii=False))
        elif item is None:
            print("no eligible tickets")
        else:
            gh = f"#{item['gh_issue']}" if item["gh_issue"] is not None else "-"
            cyc = "active-cycle" if item["in_active_cycle"] else "backlog"
            print(f"{item['linear_id']}\t{item['repo']}\t{gh}\t{item['state']}\t"
                  f"{cyc}\tcp={item['critical_path_depth']}\t{item['title']}")
        return 0
    ranked = rank(repo=args.repo, include_blocks=args.include_blocks)
    if args.json:
        payload = ranked if args.all else ranked["eligible"]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print("LINEAR\tREPO\tGH\tSTATE\tCYCLE\tCP\tPRIO\tSTATUS\tTITLE")
    for item in ranked["eligible"]:
        gh = f"#{item['gh_issue']}" if item["gh_issue"] is not None else "-"
        cyc = "active" if item["in_active_cycle"] else "-"
        print(item["linear_id"], item["repo"], gh, item["state"], cyc,
              item["critical_path_depth"], item["priority"], "ready", item["title"], sep="\t")
    if args.all:
        for item in ranked["skipped"]:
            gh = f"#{item['gh_issue']}" if item["gh_issue"] is not None else "-"
            cyc = "active" if item["in_active_cycle"] else "-"
            why = ",".join(item["skip_reasons"])
            print(item["linear_id"], item["repo"], gh, item["state"], cyc,
                  item["critical_path_depth"], item["priority"], f"skip:{why}", item["title"], sep="\t")
    return 0


def register(subparsers):
    parser = subparsers.add_parser("queue", help="work queue ordered by active cycle and critical path")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)

    p_next = commands.add_parser("next", help="return the next eligible ticket")
    p_next.add_argument("--repo")
    p_next.add_argument("--include-blocks", action="store_true")
    p_next.add_argument("--json", action="store_true")

    p_ls = commands.add_parser("ls", help="list ranked tickets")
    p_ls.add_argument("--repo")
    p_ls.add_argument("--all", action="store_true", help="include skipped tickets with reasons")
    p_ls.add_argument("--include-blocks", action="store_true")
    p_ls.add_argument("--json", action="store_true")
