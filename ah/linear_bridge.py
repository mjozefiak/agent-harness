"""Deterministic Linear <-> GitHub bridge and durable ticket state in state.db."""
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from . import config, state

TICKET_STATES = (
    "idea",
    "spec_waiting",
    "spec_approved",
    "in_progress",
    "build_ready",
    "accepted",
    "fixes",
    "canceled",
)
TERMINAL_STATES = frozenset({"accepted", "canceled"})
STATE_LABELS = {
    "idea": "pomysł",
    "spec_waiting": "spec (czeka na odpowiedź)",
    "spec_approved": "spec zatwierdzona",
    "in_progress": "w realizacji",
    "build_ready": "build do testu",
    "accepted": "odebrany",
    "fixes": "poprawki",
    "canceled": "anulowany",
}

_TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_GH_ISSUE_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)")
_GH_PR_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)")
_LINEAR_MARKER_RE = re.compile(r"<!--\s*ah:linear:([A-Z][A-Z0-9]*-\d+)\s*-->")
_BRIDGE_BLOCK_RE = re.compile(
    r"\n*<!--\s*ah:linear:[A-Z][A-Z0-9]*-\d+\s*-->\s*\n<!--\s*ah:bridge:start\s*-->.*?<!--\s*ah:bridge:end\s*-->",
    re.S,
)

_ISSUES_QUERY = """
query BridgeIssues($teamKey: String!, $after: String) {
  teams(filter: { key: { eq: $teamKey } }) {
    nodes {
      id
      key
      activeCycle { id number }
    }
  }
  issues(first: 100, after: $after, filter: { team: { key: { eq: $teamKey } } }) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      identifier
      title
      description
      priority
      updatedAt
      state { id name type }
      cycle { id number }
      parent { identifier }
      children { nodes { identifier } }
      labels { nodes { name } }
      relations { nodes { type relatedIssue { identifier } } }
      inverseRelations { nodes { type issue { identifier } } }
      attachments { nodes { url sourceType } }
    }
  }
}
""".strip()


class BridgeError(ValueError):
    """Sanitized Linear or GitHub bridge failure."""


def normalize_ticket_id(ticket_id: str) -> str:
    if not isinstance(ticket_id, str):
        raise ValueError("ticket ID must be a string")
    normalized = ticket_id.strip().upper()
    if not _TICKET_RE.fullmatch(normalized):
        raise ValueError(f"invalid Linear ticket ID: {ticket_id!r} (expected e.g. LIN-124)")
    return normalized


def bridge_config(cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else config.load()
    raw = cfg.get("bridge") or {}
    return {
        "linear_cli": str(Path(raw.get("linear_cli", "/opt/homebrew/bin/linear")).expanduser()),
        "gh_cli": str(Path(raw.get("gh_cli", "/opt/homebrew/bin/gh")).expanduser()),
        "linear_team": raw.get("linear_team", "LIN"),
        "default_repo": raw.get("default_repo", "lintel"),
        "repo_labels": dict(raw.get("repo_labels", {"area:web": "lintel-web"})),
        "digest_hours": list(raw.get("digest_hours", [9, 17])),
    }


def _sanitize(text: str, secrets: tuple[str, ...] = ()) -> str:
    cleaned = (text or "").strip()
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned[:400]


def _graphql_error_message(payload) -> str | None:
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if not errors:
        return None
    if isinstance(errors, list):
        parts = []
        for err in errors:
            if isinstance(err, dict):
                parts.append(str(err.get("message") or err))
            else:
                parts.append(str(err))
        return "; ".join(parts) or "GraphQL error"
    return str(errors)


def linear_api(query: str, variables: dict | None = None, *, cfg: dict | None = None,
               timeout: float = 30) -> dict:
    """Execute a Linear GraphQL query/mutation via `linear api` and check payload errors.

    Known pitfall: `linear api` may exit 0 even when GraphQL returns top-level `errors`.
    """
    bcfg = bridge_config(cfg)
    cmd = [bcfg["linear_cli"], "api", "--no-input"]
    if variables is not None:
        cmd += ["--variables-json", json.dumps(variables, ensure_ascii=False)]
    cmd.append(query)
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BridgeError(f"linear api failed to run: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        detail = _sanitize(proc.stderr or proc.stdout)
        raise BridgeError(f"linear api exited {proc.returncode}" + (f": {detail}" if detail else ""))
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise BridgeError("linear api returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise BridgeError("linear api returned unexpected JSON shape")
    gql_error = _graphql_error_message(payload)
    if gql_error:
        raise BridgeError(f"linear GraphQL error: {_sanitize(gql_error)}")
    data = payload.get("data")
    if data is None:
        raise BridgeError("linear api response missing data")
    return data


def linear_comment_add(issue_id: str, body: str, *, reply_to: str | None = None,
                       cfg: dict | None = None, timeout: float = 30) -> dict:
    """Post a Linear issue comment; replies always pass `--reply-to`."""
    ticket = normalize_ticket_id(issue_id)
    body = (body or "").strip()
    if not body:
        raise ValueError("comment body is required")
    bcfg = bridge_config(cfg)
    cmd = [bcfg["linear_cli"], "issue", "comment", "add", "--no-input", "-y", ticket, "--body", body]
    if reply_to is not None:
        reply_id = str(reply_to).strip()
        if not reply_id:
            raise ValueError("reply_to comment ID cannot be empty")
        cmd += ["--reply-to", reply_id]
    else:
        reply_id = None
    try:
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BridgeError(f"linear comment add failed to run: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        detail = _sanitize(proc.stderr or proc.stdout)
        raise BridgeError(f"linear comment add exited {proc.returncode}"
                          + (f": {detail}" if detail else ""))
    stdout = (proc.stdout or "").strip()
    comment_id = None
    if stdout.startswith("{"):
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
        gql_error = _graphql_error_message(payload)
        if gql_error:
            raise BridgeError(f"linear GraphQL error: {_sanitize(gql_error)}")
        if isinstance(payload, dict):
            comment_id = payload.get("id") or (payload.get("comment") or {}).get("id")
    if not comment_id:
        match = _UUID_RE.search(stdout)
        if match:
            comment_id = match.group(0)
    return {"issue_id": ticket, "comment_id": comment_id, "reply_to": reply_id}


def _repo_settings(repo: str, cfg: dict) -> dict:
    settings = cfg["repos"].get(repo)
    if settings is None:
        raise BridgeError(f"unknown repo: {repo}")
    return settings


def gh_token(repo: str, *, cfg: dict | None = None, timeout: float = 15) -> str:
    """Read GH_TOKEN from the repo's configured gh_config_dir without exposing it."""
    cfg = cfg if cfg is not None else config.load()
    bcfg = bridge_config(cfg)
    settings = _repo_settings(repo, cfg)
    env = {k: v for k, v in os.environ.items()
           if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")}
    env["GH_CONFIG_DIR"] = str(Path(settings["gh_config_dir"]).expanduser())
    env["GH_PROMPT_DISABLED"] = "1"
    try:
        proc = subprocess.run([bcfg["gh_cli"], "auth", "token"], text=True,
                              capture_output=True, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BridgeError(f"gh auth token failed to run: {exc.__class__.__name__}") from exc
    token = (proc.stdout or "").strip()
    if proc.returncode != 0 or not token:
        raise BridgeError(f"no gh token for repo {repo} (gh_config_dir={settings['gh_config_dir']})")
    return token


def gh_run(repo: str, args: list[str], *, cfg: dict | None = None,
           timeout: float = 30, token: str | None = None) -> str:
    """Run `gh` authenticated strictly with the repo's gh_config_dir token."""
    cfg = cfg if cfg is not None else config.load()
    bcfg = bridge_config(cfg)
    settings = _repo_settings(repo, cfg)
    tok = token if token is not None else gh_token(repo, cfg=cfg)
    env = {k: v for k, v in os.environ.items()
           if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")}
    env["GH_CONFIG_DIR"] = str(Path(settings["gh_config_dir"]).expanduser())
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_TOKEN"] = tok
    try:
        proc = subprocess.run([bcfg["gh_cli"], *args], text=True,
                              capture_output=True, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BridgeError(f"gh command failed to run: {exc.__class__.__name__}") from exc
    if proc.returncode != 0:
        detail = _sanitize(proc.stderr or proc.stdout, secrets=(tok,))
        raise BridgeError(f"gh exited {proc.returncode}" + (f": {detail}" if detail else ""))
    return proc.stdout


def resolve_repo(labels: list[str], *, existing_repo: str | None = None,
                 cfg: dict | None = None) -> str:
    """Repo for a ticket with no GitHub link: explicit label, then the recorded repo, then default."""
    cfg = cfg if cfg is not None else config.load()
    bcfg = bridge_config(cfg)
    label_set = set(labels)
    for label, repo in bcfg["repo_labels"].items():
        if label in label_set and repo in cfg["repos"]:
            return repo
    if existing_repo and existing_repo in cfg["repos"]:
        return existing_repo
    return bcfg["default_repo"]


def derive_state(*, linear_state: str, linear_state_type: str,
                 existing_state: str | None = None, waiting_decision: bool = False,
                 has_valid_decision: bool = False) -> str:
    """Map Linear workflow state + local decision/question flags to HARNESS B2 state."""
    stype = (linear_state_type or "").strip().lower()
    sname = (linear_state or "").strip().lower()
    if stype in ("canceled", "duplicate"):
        return "canceled"
    if stype == "completed":
        return "accepted"
    # Reopened after acceptance enters `fixes` (poprawki).
    if existing_state == "accepted":
        return "fixes"
    if waiting_decision or sname == "needs decision":
        return "spec_waiting"
    if sname == "in review":
        return "build_ready"
    if stype == "started":
        return "fixes" if existing_state == "fixes" else "in_progress"
    if stype == "unstarted":
        if existing_state in ("spec_approved", "fixes"):
            return existing_state
        return "spec_approved" if has_valid_decision else "idea"
    if existing_state == "fixes":
        return "fixes"
    return "spec_approved" if has_valid_decision else "idea"


# --- local facts shared by sync, questions and decisions -------------------------------------

def _tables(db, *names: str) -> bool:
    return all(state.has_table(db, name) for name in names)


def valid_decision_tickets(db) -> set[str]:
    """Tickets whose active decision still matches the ticket's current spec SHA."""
    if not _tables(db, "tickets", "decision_records"):
        return set()
    return {r[0] for r in db.execute("""
        SELECT DISTINCT d.ticket_id FROM decision_records d
        LEFT JOIN tickets t ON t.linear_id = d.ticket_id
        WHERE d.superseded_at IS NULL AND d.invalid_reason IS NULL
          AND (t.spec_sha IS NULL OR t.spec_sha = d.spec_sha)""")}


def reapproval_tickets(db) -> set[str]:
    """Tickets whose approval was voided by a spec change and not yet replaced."""
    if not _tables(db, "decision_records"):
        return set()
    return {r[0] for r in db.execute("""
        SELECT DISTINCT d.ticket_id FROM decision_records d
        WHERE d.invalid_reason = 'spec_sha_changed'
          AND NOT EXISTS (SELECT 1 FROM decision_records n
                          WHERE n.ticket_id = d.ticket_id AND n.id > d.id
                            AND n.superseded_at IS NULL AND n.invalid_reason IS NULL)""")}


def reconcile_ticket(db, lin_id: str, now: str) -> None:
    """Recompute `waiting_decision` and the pre-build state from local facts (inside a txn).

    Open questions, a pending re-approval after a spec change, or Linear's own `Needs decision`
    hold a ticket; otherwise a ticket parked in `spec_waiting` returns to `spec_approved` (valid
    decision for the current spec) or `idea`. Build states are never rewritten here.
    """
    row = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
    if row is None:
        return
    if row["state"] in TERMINAL_STATES:
        waiting = False
    else:
        open_q = db.execute("SELECT 1 FROM ticket_questions WHERE ticket_id=? AND status='open' LIMIT 1",
                            (lin_id,)).fetchone() is not None
        waiting = (open_q or lin_id in reapproval_tickets(db)
                   or (row["linear_state"] or "").strip().lower() == "needs decision")
    new_state = row["state"]
    if new_state in ("idea", "spec_waiting", "spec_approved"):
        if waiting:
            new_state = "spec_waiting"
        elif lin_id in valid_decision_tickets(db):
            new_state = "spec_approved"
        elif new_state == "spec_waiting":
            new_state = "idea"
    if new_state != row["state"] or int(waiting) != row["waiting_decision"]:
        db.execute("UPDATE tickets SET state=?, waiting_decision=?, updated_at=? WHERE linear_id=?",
                   (new_state, int(waiting), now, lin_id))


def _render_bridge_block(linear_id: str, ticket_state: str, blockers: list[str],
                         blocks: list[str], gh_numbers: dict[str, int]) -> str:
    def fmt(tid: str) -> str:
        num = gh_numbers.get(tid)
        return f"{tid} (#{num})" if num is not None else tid

    lines = [
        f"<!-- ah:linear:{linear_id} -->",
        "<!-- ah:bridge:start -->",
        f"Linear: {linear_id}",
        f"State: {ticket_state} ({STATE_LABELS.get(ticket_state, ticket_state)})",
    ]
    if blockers:
        lines.append("Blocked by: " + ", ".join(fmt(tid) for tid in sorted(blockers)))
    if blocks:
        lines.append("Blocks: " + ", ".join(fmt(tid) for tid in sorted(blocks)))
    lines.append("<!-- ah:bridge:end -->")
    return "\n".join(lines)


def _compose_gh_body(description: str, linear_id: str, ticket_state: str,
                     blockers: list[str], blocks: list[str],
                     gh_numbers: dict[str, int]) -> str:
    base = _BRIDGE_BLOCK_RE.sub("", (description or "").rstrip()).rstrip()
    block = _render_bridge_block(linear_id, ticket_state, blockers, blocks, gh_numbers)
    return f"{base}\n\n{block}\n" if base else f"{block}\n"


def _content_hash(title: str, body: str, ticket_state: str,
                  blockers: list[str], blocks: list[str]) -> str:
    payload = json.dumps({
        "title": title,
        "body": body,
        "state": ticket_state,
        "blockers": sorted(blockers),
        "blocks": sorted(blocks),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def fetch_linear_issues(*, team: str | None = None, cfg: dict | None = None) -> tuple[str | None, list[dict]]:
    bcfg = bridge_config(cfg)
    team_key = team or bcfg["linear_team"]
    active_cycle_id = None
    issues: list[dict] = []
    after = None
    while True:
        data = linear_api(_ISSUES_QUERY, {"teamKey": team_key, "after": after}, cfg=cfg)
        if active_cycle_id is None:
            teams = (data.get("teams") or {}).get("nodes") or []
            if teams:
                active = teams[0].get("activeCycle")
                if isinstance(active, dict):
                    active_cycle_id = active.get("id")
        conn = data.get("issues") or {}
        nodes = conn.get("nodes") or []
        issues.extend(nodes)
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_info.get("endCursor"):
            break
        after = page_info["endCursor"]
    return active_cycle_id, issues


_GH_LIST_LIMIT = 500


def _gh_list(repo: str, *, cfg: dict | None = None,
             token: str | None = None) -> tuple[dict[int, dict], bool]:
    """Read-only `gh issue list`; the flag says the list hit the limit (may be incomplete)."""
    cfg = cfg if cfg is not None else config.load()
    slug = _repo_settings(repo, cfg)["github"]
    raw = gh_run(repo, [
        "issue", "list", "-R", slug, "--state", "all", "--limit", str(_GH_LIST_LIMIT),
        "--json", "number,title,body,state,labels,url",
    ], cfg=cfg, token=token)
    try:
        items = json.loads(raw or "[]")
    except ValueError as exc:
        raise BridgeError(f"gh issue list returned invalid JSON for {repo}") from exc
    if not isinstance(items, list):
        raise BridgeError(f"gh issue list returned unexpected shape for {repo}")
    return ({int(item["number"]): item for item in items if "number" in item},
            len(items) >= _GH_LIST_LIMIT)


def fetch_gh_issues(repo: str, *, cfg: dict | None = None,
                    token: str | None = None) -> dict[int, dict]:
    return _gh_list(repo, cfg=cfg, token=token)[0]


def _parse_created_issue_number(stdout: str) -> int:
    match = _GH_ISSUE_URL_RE.search(stdout or "")
    if match:
        return int(match.group(2))
    digits = re.search(r"\b(\d+)\b", (stdout or "").strip())
    if digits:
        return int(digits.group(1))
    raise BridgeError("could not parse created GitHub issue number")


# --- sync (local only) and push (explicit GitHub write) --------------------------------------

def _labels(raw: dict) -> list[str]:
    return [n["name"] for n in ((raw.get("labels") or {}).get("nodes") or []) if n and n.get("name")]


def _collect(cfg: dict, *, team: str | None) -> dict:
    """Read everything external a plan needs. Reads only: no Linear or GitHub write."""
    active_cycle_id, issues = fetch_linear_issues(team=team, cfg=cfg)
    blockers_map: dict[str, set[str]] = {}
    blocks_map: dict[str, set[str]] = {}
    edges: set[tuple[str, str]] = set()
    synced_ids: set[str] = set()
    for raw in issues:
        lin_id = normalize_ticket_id(raw["identifier"])
        synced_ids.add(lin_id)
        for rel in (raw.get("relations") or {}).get("nodes") or []:
            if (rel or {}).get("type") == "blocks":
                target = ((rel.get("relatedIssue") or {}).get("identifier") or "").strip().upper()
                if target and _TICKET_RE.fullmatch(target):
                    edges.add((lin_id, target))
        for rel in (raw.get("inverseRelations") or {}).get("nodes") or []:
            if (rel or {}).get("type") == "blocks":
                source = ((rel.get("issue") or {}).get("identifier") or "").strip().upper()
                if source and _TICKET_RE.fullmatch(source):
                    edges.add((source, lin_id))
    for blocker, blocked in edges:
        blocks_map.setdefault(blocker, set()).add(blocked)
        blockers_map.setdefault(blocked, set()).add(blocker)

    gh_by_repo: dict[str, dict[int, dict]] = {}
    truncated: set[str] = set()
    for repo_key in sorted(cfg["repos"]):
        gh_by_repo[repo_key], cut = _gh_list(repo_key, cfg=cfg, token=gh_token(repo_key, cfg=cfg))
        if cut:
            truncated.add(repo_key)
    return {
        "active_cycle_id": active_cycle_id, "issues": issues, "edges": edges,
        "synced_ids": synced_ids, "blockers_map": blockers_map, "blocks_map": blocks_map,
        "gh_by_repo": gh_by_repo, "truncated": truncated,
        "repo_by_slug": {s["github"]: name for name, s in cfg["repos"].items()},
    }


def _snapshot(db) -> dict:
    """Local facts a plan depends on. `db` may be None (no database yet) or a read-only handle."""
    snap = {"rows": {}, "deps": set(), "open_q": set(), "valid": set(), "reapproval": set()}
    if _tables(db, "tickets"):
        snap["rows"] = {r["linear_id"]: dict(r) for r in db.execute("SELECT * FROM tickets")}
    if _tables(db, "ticket_dependencies"):
        snap["deps"] = {(r[0], r[1]) for r in db.execute(
            "SELECT blocker_id, blocked_id FROM ticket_dependencies")}
    if _tables(db, "ticket_questions"):
        snap["open_q"] = {r[0] for r in db.execute(
            "SELECT DISTINCT ticket_id FROM ticket_questions WHERE status='open'")}
    snap["valid"] = valid_decision_tickets(db)
    snap["reapproval"] = reapproval_tickets(db)
    return snap


def _marker_index(ctx: dict) -> dict[str, set[tuple[str, int]]]:
    index: dict[str, set[tuple[str, int]]] = {}
    for repo_key, items in ctx["gh_by_repo"].items():
        for num, item in items.items():
            match = _LINEAR_MARKER_RE.search(item.get("body") or "")
            if match:
                index.setdefault(match.group(1).upper(), set()).add((repo_key, num))
    return index


def _existing_links(raw: dict, prev: dict | None, lin_id: str, ctx: dict,
                    markers: dict) -> tuple[set[tuple[str, int]], list[tuple[str, int]]]:
    """Every GitHub issue/PR already tied to the ticket, each as a (repo, number) pair."""
    issues: set[tuple[str, int]] = set(markers.get(lin_id, ()))
    prs: list[tuple[str, int]] = []
    if prev is not None and prev.get("gh_issue") is not None:
        issues.add((prev["repo"], prev["gh_issue"]))
    by_slug = ctx["repo_by_slug"]
    for att in (raw.get("attachments") or {}).get("nodes") or []:
        url = (att or {}).get("url") or ""
        m_issue = _GH_ISSUE_URL_RE.search(url)
        if m_issue and m_issue.group(1) in by_slug:
            issues.add((by_slug[m_issue.group(1)], int(m_issue.group(2))))
        m_pr = _GH_PR_URL_RE.search(url)
        if m_pr and m_pr.group(1) in by_slug:
            pair = (by_slug[m_pr.group(1)], int(m_pr.group(2)))
            if pair not in prs:
                prs.append(pair)
    return issues, prs


def _plan(ctx: dict, snap: dict, cfg: dict, *, repo_filter: str | None = None,
          only: str | None = None, repo_override: str | None = None) -> dict:
    """Pure planning step. The repo always comes from an existing link, never from a default."""
    rows = snap["rows"]
    claimed = {(r["repo"], r["gh_issue"]): tid for tid, r in rows.items() if r["gh_issue"] is not None}
    markers = _marker_index(ctx)
    entries, actions, skipped, unlinked = [], [], [], []
    now = state.now()

    for raw in ctx["issues"]:
        lin_id = normalize_ticket_id(raw["identifier"])
        if only is not None and lin_id != only:
            continue
        prev = rows.get(lin_id)
        labels = _labels(raw)
        issues, prs = _existing_links(raw, prev, lin_id, ctx, markers)

        reason = None
        gh_issue = None
        if len(issues) > 1:
            reason = "link_conflict: " + ", ".join(f"{r}#{n}" for r, n in sorted(issues))
            target_repo = None
        elif issues:
            target_repo, gh_issue = next(iter(issues))
        elif prs:
            pr_repos = sorted({r for r, _ in prs})
            target_repo = pr_repos[0]
            if len(pr_repos) > 1:
                reason = "link_conflict: PRs in " + ", ".join(pr_repos)
        else:
            target_repo = repo_override or resolve_repo(
                labels, existing_repo=prev["repo"] if prev else None, cfg=cfg)
        if reason is None and issues and any(r != target_repo for r, _ in prs):
            reason = f"link_conflict: PR repo differs from {target_repo}#{gh_issue}"
        if reason is None and gh_issue is not None:
            owner = claimed.get((target_repo, gh_issue))
            if owner is not None and owner != lin_id:
                reason = f"gh_issue_taken: {target_repo}#{gh_issue} belongs to {owner}"
        if reason is not None:
            skipped.append({"linear_id": lin_id, "reason": reason})
            continue
        if repo_filter is not None and target_repo != repo_filter:
            continue
        if gh_issue is not None:
            claimed[(target_repo, gh_issue)] = lin_id

        st = raw.get("state") or {}
        linear_state = st.get("name") or ""
        linear_state_type = st.get("type") or ""
        cycle = raw.get("cycle") or {}
        cycle_id = cycle.get("id")
        in_active_cycle = 1 if (ctx["active_cycle_id"] and cycle_id == ctx["active_cycle_id"]) else 0
        parent_id = (raw.get("parent") or {}).get("identifier")
        parent_id = normalize_ticket_id(parent_id) if parent_id else None
        children_nodes = (raw.get("children") or {}).get("nodes") or []
        is_block = 1 if (children_nodes or (raw.get("title") or "").startswith("Blok")) else 0
        # Waiting follows the facts of now: open questions, a pending re-approval, or Linear's own
        # `Needs decision`. A flag left over from an earlier sync must not outlive them.
        waiting = 1 if (lin_id in snap["open_q"] or lin_id in snap["reapproval"]
                        or linear_state.strip().lower() == "needs decision") else 0
        if linear_state_type.lower() in ("completed", "canceled", "duplicate"):
            waiting = 0
        ticket_state = derive_state(
            linear_state=linear_state, linear_state_type=linear_state_type,
            existing_state=prev["state"] if prev else None,
            waiting_decision=bool(waiting), has_valid_decision=lin_id in snap["valid"])
        title = (raw.get("title") or "").strip()
        description = raw.get("description") or ""
        blockers = sorted(ctx["blockers_map"].get(lin_id, ()))
        blocks = sorted(ctx["blocks_map"].get(lin_id, ()))
        chash = _content_hash(title, description, ticket_state, blockers, blocks)
        gh_pr = next((n for r, n in prs if r == target_repo), None)
        if gh_pr is None and prev is not None and prev["repo"] == target_repo:
            gh_pr = prev["gh_pr"]

        changed = (
            prev is None or prev["repo"] != target_repo or prev["state"] != ticket_state
            or prev["content_hash"] != chash or prev["gh_issue"] != gh_issue
            or prev["gh_pr"] != gh_pr or prev["in_active_cycle"] != in_active_cycle
            or prev["priority"] != (raw.get("priority") or 0) or prev["parent_id"] != parent_id
            or prev["waiting_decision"] != waiting or prev["linear_state"] != linear_state
            or prev["cycle_id"] != cycle_id
        )
        item_actions = []
        if gh_issue is not None and (prev is None or prev["gh_issue"] is None):
            item_actions.append({
                "action": "link_existing", "linear_id": lin_id, "repo": target_repo,
                "gh_issue": gh_issue, "details": f"link {lin_id} <-> {target_repo}#{gh_issue} (local)"})
        elif changed:
            item_actions.append({
                "action": "update_state", "linear_id": lin_id, "repo": target_repo,
                "gh_issue": gh_issue, "details": f"update local state for {lin_id} -> {ticket_state}"})
        if gh_issue is None and ticket_state not in TERMINAL_STATES:
            unlinked.append(lin_id)
        actions.extend(item_actions)
        entries.append({
            "linear_id": lin_id, "linear_uuid": raw.get("id"), "repo": target_repo,
            "gh_issue": gh_issue, "gh_pr": gh_pr, "title": title, "description": description,
            "state": ticket_state, "linear_state": linear_state,
            "linear_state_type": linear_state_type, "cycle_id": cycle_id,
            "cycle_number": cycle.get("number"), "in_active_cycle": in_active_cycle,
            "parent_id": parent_id, "is_block": is_block, "priority": int(raw.get("priority") or 0),
            "labels_json": json.dumps(sorted(labels), ensure_ascii=False),
            "waiting_decision": waiting, "content_hash": chash,
            "linear_updated_at": raw.get("updatedAt"), "blockers": blockers, "blocks": blocks,
            "actions": item_actions,
        })

    relevant = {e for e in snap["deps"] if e[0] in ctx["synced_ids"] or e[1] in ctx["synced_ids"]}
    return {
        "entries": entries, "actions": actions, "skipped": skipped, "unlinked": unlinked,
        "deps_added": sorted(ctx["edges"] - relevant),
        "deps_removed": sorted(relevant - ctx["edges"]),
        "now": now,
    }


def _write_entries(db, entries: list[dict], now: str) -> None:
    for entry in entries:
        db.execute("""INSERT INTO tickets (
            linear_id, linear_uuid, repo, gh_issue, gh_pr, title, description,
            state, linear_state, linear_state_type, cycle_id, cycle_number,
            in_active_cycle, parent_id, is_block, priority, labels_json,
            waiting_decision, content_hash, linear_updated_at, synced_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(linear_id) DO UPDATE SET
            linear_uuid=excluded.linear_uuid,
            repo=excluded.repo,
            gh_issue=coalesce(excluded.gh_issue, tickets.gh_issue),
            gh_pr=coalesce(excluded.gh_pr, tickets.gh_pr),
            title=excluded.title,
            description=excluded.description,
            state=excluded.state,
            linear_state=excluded.linear_state,
            linear_state_type=excluded.linear_state_type,
            cycle_id=excluded.cycle_id,
            cycle_number=excluded.cycle_number,
            in_active_cycle=excluded.in_active_cycle,
            parent_id=excluded.parent_id,
            is_block=excluded.is_block,
            priority=excluded.priority,
            labels_json=excluded.labels_json,
            waiting_decision=excluded.waiting_decision,
            content_hash=excluded.content_hash,
            linear_updated_at=excluded.linear_updated_at,
            synced_at=excluded.synced_at,
            updated_at=excluded.updated_at""", (
            entry["linear_id"], entry["linear_uuid"], entry["repo"],
            entry["gh_issue"], entry["gh_pr"], entry["title"], entry["description"],
            entry["state"], entry["linear_state"], entry["linear_state_type"],
            entry["cycle_id"], entry["cycle_number"], entry["in_active_cycle"],
            entry["parent_id"], entry["is_block"], entry["priority"],
            entry["labels_json"], entry["waiting_decision"], entry["content_hash"],
            entry["linear_updated_at"], now, now,
        ))


def sync(apply: bool = False, *, repo: str | None = None, team: str | None = None,
         cfg: dict | None = None) -> dict:
    """Plan (default dry-run) or apply a Linear -> local state.db sync.

    Never writes to GitHub or Linear: `--apply` only records local links, states and dependencies.
    A dry-run opens the database read-only (no file, no migration). Creating a GitHub issue is the
    explicit, per-ticket `push`.
    """
    cfg = cfg if cfg is not None else config.load()
    if repo is not None and repo not in cfg["repos"]:
        raise BridgeError(f"unknown repo: {repo}")
    ctx = _collect(cfg, team=team)

    if apply:
        # Re-derive inside the write transaction so a concurrent answer or spec update is not lost.
        with state.transaction() as db:
            plan = _plan(ctx, _snapshot(db), cfg, repo_filter=repo)
            _write_entries(db, plan["entries"], plan["now"])
            for blocker, blocked in plan["deps_removed"]:
                db.execute("DELETE FROM ticket_dependencies WHERE blocker_id=? AND blocked_id=?",
                           (blocker, blocked))
            for blocker, blocked in plan["deps_added"]:
                db.execute("""INSERT INTO ticket_dependencies (blocker_id, blocked_id, source, updated_at)
                              VALUES (?, ?, 'linear', ?)
                              ON CONFLICT(blocker_id, blocked_id) DO UPDATE SET updated_at=excluded.updated_at""",
                           (blocker, blocked, plan["now"]))
    else:
        with state.readonly() as db:
            plan = _plan(ctx, _snapshot(db), cfg, repo_filter=repo)

    return {
        "mode": "apply" if apply else "dry-run",
        "tickets_seen": len(plan["entries"]),
        "actions": plan["actions"],
        "skipped": plan["skipped"],
        "unlinked": plan["unlinked"],
        "dependencies": {
            "added": [list(edge) for edge in plan["deps_added"]],
            "removed": [list(edge) for edge in plan["deps_removed"]],
        },
    }


def push(ticket_id: str, *, repo: str | None = None, apply: bool = False,
         team: str | None = None, cfg: dict | None = None) -> dict:
    """Create the missing GitHub issue for ONE ticket (never edits an existing issue).

    Without `apply` it only prints the plan. A GitHub issue that already carries the ticket's
    `ah:linear` marker (an earlier push that died before the local write) is linked, not duplicated.
    """
    lin_id = normalize_ticket_id(ticket_id)
    cfg = cfg if cfg is not None else config.load()
    if repo is not None and repo not in cfg["repos"]:
        raise BridgeError(f"unknown repo: {repo}")
    ctx = _collect(cfg, team=team)
    if lin_id not in ctx["synced_ids"]:
        raise BridgeError(f"{lin_id} not found in Linear")
    with state.readonly() as db:
        snap = _snapshot(db)
    plan = _plan(ctx, snap, cfg, only=lin_id, repo_override=repo)
    if plan["skipped"]:
        raise BridgeError(f"{lin_id} skipped: {plan['skipped'][0]['reason']}")
    entry = plan["entries"][0]
    if repo is not None and entry["repo"] != repo:
        raise BridgeError(f"{lin_id} is tied to {entry['repo']}, not {repo}")
    prev = snap["rows"].get(lin_id)
    if entry["gh_issue"] is not None and prev is not None and prev["gh_issue"] is not None:
        raise BridgeError(f"{lin_id} is already linked to {entry['repo']}#{entry['gh_issue']}")
    if entry["state"] == "canceled":
        raise BridgeError(f"{lin_id} is canceled; not creating a GitHub issue")

    result = {"mode": "apply" if apply else "dry-run", "ticket": lin_id, "repo": entry["repo"],
              "title": entry["title"]}
    if entry["gh_issue"] is not None:
        result.update(action="link_existing", gh_issue=entry["gh_issue"])
    else:
        if entry["repo"] in ctx["truncated"]:
            raise BridgeError(f"gh issue list for {entry['repo']} hit its limit; cannot rule out a duplicate")
        gh_numbers = {tid: r["gh_issue"] for tid, r in snap["rows"].items() if r["gh_issue"] is not None}
        body = _compose_gh_body(entry["description"], lin_id, entry["state"],
                                entry["blockers"], entry["blocks"], gh_numbers)
        result.update(action="create_gh_issue", gh_issue=None, body=body)
    if not apply:
        return result

    if result["action"] == "create_gh_issue":
        slug = cfg["repos"][entry["repo"]]["github"]
        out = gh_run(entry["repo"], ["issue", "create", "-R", slug,
                                     "--title", entry["title"], "--body", result["body"]], cfg=cfg)
        number = _parse_created_issue_number(out)
        # The created issue carries the marker, so the plan below discovers it like any link.
        ctx["gh_by_repo"][entry["repo"]][number] = {
            "number": number, "title": entry["title"], "body": result["body"], "state": "OPEN"}
        result["gh_issue"] = number
    with state.transaction() as db:
        final = _plan(ctx, _snapshot(db), cfg, only=lin_id, repo_override=repo)
        if final["skipped"]:
            raise BridgeError(f"{lin_id} skipped: {final['skipped'][0]['reason']}")
        _write_entries(db, final["entries"], final["now"])
    return result


def _decode_ticket(row) -> dict:
    item = dict(row)
    item["labels"] = json.loads(item.pop("labels_json", "[]") or "[]")
    item["in_active_cycle"] = bool(item["in_active_cycle"])
    item["is_block"] = bool(item["is_block"])
    item["waiting_decision"] = bool(item["waiting_decision"])
    return item


def get_ticket(ticket_id: str) -> dict | None:
    lin_id = normalize_ticket_id(ticket_id)
    with state.transaction() as db:
        row = db.execute("SELECT * FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        if row is None:
            return None
        ticket = _decode_ticket(row)
        ticket["blocked_by"] = [
            r[0] for r in db.execute(
                "SELECT blocker_id FROM ticket_dependencies WHERE blocked_id=? ORDER BY blocker_id",
                (lin_id,)).fetchall()
        ]
        ticket["blocks"] = [
            r[0] for r in db.execute(
                "SELECT blocked_id FROM ticket_dependencies WHERE blocker_id=? ORDER BY blocked_id",
                (lin_id,)).fetchall()
        ]
        return ticket


def list_tickets(*, state_filter: str | None = None, repo: str | None = None) -> list[dict]:
    if state_filter is not None and state_filter not in TICKET_STATES:
        raise ValueError(f"invalid ticket state: {state_filter}")
    query = "SELECT * FROM tickets WHERE (? IS NULL OR state=?) AND (? IS NULL OR repo=?) ORDER BY linear_id"
    with state.transaction() as db:
        rows = db.execute(query, (state_filter, state_filter, repo, repo)).fetchall()
        return [_decode_ticket(row) for row in rows]


def link_ticket(ticket_id: str, repo: str, gh_issue: int, *, gh_pr: int | None = None,
                title: str = "", ticket_state: str = "idea",
                cfg: dict | None = None) -> dict:
    lin_id = normalize_ticket_id(ticket_id)
    cfg = cfg if cfg is not None else config.load()
    _repo_settings(repo, cfg)
    if type(gh_issue) is not int or gh_issue <= 0:
        raise ValueError("gh_issue must be a positive integer")
    if ticket_state not in TICKET_STATES:
        raise ValueError(f"invalid ticket state: {ticket_state}")
    now = state.now()
    with state.transaction() as db:
        db.execute("""INSERT INTO tickets (linear_id, repo, gh_issue, gh_pr, title, state, updated_at)
                      VALUES (?,?,?,?,?,?,?)
                      ON CONFLICT(linear_id) DO UPDATE SET
                        repo=excluded.repo,
                        gh_issue=excluded.gh_issue,
                        gh_pr=coalesce(excluded.gh_pr, tickets.gh_pr),
                        title=CASE WHEN excluded.title != '' THEN excluded.title ELSE tickets.title END,
                        updated_at=excluded.updated_at""",
                   (lin_id, repo, gh_issue, gh_pr, title, ticket_state, now))
    return get_ticket(lin_id)


def set_ticket_state(ticket_id: str, new_state: str, *, waiting_decision: bool | None = None,
                     spec_sha: str | None = None, qa_head: str | None = None,
                     repo: str | None = None, cfg: dict | None = None) -> dict:
    lin_id = normalize_ticket_id(ticket_id)
    if new_state not in TICKET_STATES:
        raise ValueError(f"invalid ticket state: {new_state}")
    cfg = cfg if cfg is not None else config.load()
    default_repo = repo or bridge_config(cfg)["default_repo"]
    _repo_settings(default_repo, cfg)
    now = state.now()
    wait_int = None if waiting_decision is None else (1 if waiting_decision else 0)
    with state.transaction() as db:
        exists = db.execute("SELECT 1 FROM tickets WHERE linear_id=?", (lin_id,)).fetchone()
        if exists:
            db.execute("""UPDATE tickets
                          SET state=?,
                              waiting_decision=coalesce(?, waiting_decision),
                              spec_sha=coalesce(?, spec_sha),
                              qa_head=coalesce(?, qa_head),
                              updated_at=?
                          WHERE linear_id=?""",
                       (new_state, wait_int, spec_sha, qa_head, now, lin_id))
        else:
            db.execute("""INSERT INTO tickets (linear_id, repo, state, waiting_decision,
                                               spec_sha, qa_head, updated_at)
                          VALUES (?,?,?,?,?,?,?)""",
                       (lin_id, default_repo, new_state, wait_int or 0, spec_sha, qa_head, now))
    return get_ticket(lin_id)


def defer_ticket(ticket_id: str, until: str, reason: str = "") -> dict:
    lin_id = normalize_ticket_id(ticket_id)
    if not isinstance(until, str) or not until.strip():
        raise ValueError("deferral timestamp --until is required")
    now = state.now()
    with state.transaction() as db:
        cur = db.execute("""UPDATE tickets SET deferred_until=?, defer_reason=?, updated_at=?
                            WHERE linear_id=?""", (until.strip(), reason.strip(), now, lin_id))
        if cur.rowcount == 0:
            raise ValueError(f"unknown ticket: {lin_id}")
    return get_ticket(lin_id)


def undefer_ticket(ticket_id: str) -> dict:
    lin_id = normalize_ticket_id(ticket_id)
    now = state.now()
    with state.transaction() as db:
        cur = db.execute("""UPDATE tickets SET deferred_until=NULL, defer_reason=NULL, updated_at=?
                            WHERE linear_id=?""", (now, lin_id))
        if cur.rowcount == 0:
            raise ValueError(f"unknown ticket: {lin_id}")
    return get_ticket(lin_id)


def _handle(args):
    if args.action == "sync":
        result = sync(apply=args.apply, repo=args.repo, team=args.team)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(f"bridge sync ({result['mode']}): {result['tickets_seen']} tickets, "
                  f"{len(result['actions'])} actions")
            for act in result["actions"]:
                print(f"  - [{act['action']}] {act['linear_id']}: {act['details']}")
            for item in result["skipped"]:
                print(f"  - [skipped] {item['linear_id']}: {item['reason']}")
            if result["dependencies"]["added"] or result["dependencies"]["removed"]:
                print(f"  deps: +{len(result['dependencies']['added'])} "
                      f"-{len(result['dependencies']['removed'])}")
            if result["unlinked"]:
                print(f"  {len(result['unlinked'])} ticket(s) without a GitHub issue "
                      "(create one with `ah bridge push LIN-n --apply`)")
        return 0
    if args.action == "push":
        result = push(args.ticket, repo=args.repo, apply=args.apply, team=args.team)
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            target = f"{result['repo']}#{result['gh_issue']}" if result["gh_issue"] else result["repo"]
            print(f"bridge push ({result['mode']}): {result['action']} {result['ticket']} -> {target}")
            if result["mode"] == "dry-run":
                print("  nothing written; pass --apply to execute")
        return 0
    if args.action == "show":
        ticket = get_ticket(args.ticket)
        if ticket is None:
            raise ValueError(f"unknown ticket: {args.ticket}")
        print(json.dumps(ticket, indent=2, ensure_ascii=False))
        return 0
    if args.action == "ls":
        items = list_tickets(state_filter=args.state, repo=args.repo)
        if args.json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            print("LINEAR\tREPO\tGH\tSTATE\tCYCLE\tWAITING\tTITLE")
            for t in items:
                gh = f"#{t['gh_issue']}" if t["gh_issue"] is not None else "-"
                cyc = "active" if t["in_active_cycle"] else "-"
                wait = "yes" if t["waiting_decision"] else "-"
                print(t["linear_id"], t["repo"], gh, t["state"], cyc, wait, t["title"], sep="\t")
        return 0
    if args.action == "link":
        ticket = link_ticket(args.ticket, args.repo, args.gh, gh_pr=args.pr,
                             title=args.title or "", ticket_state=args.state)
        print(json.dumps(ticket, indent=2, ensure_ascii=False))
        return 0
    if args.action == "state":
        ticket = set_ticket_state(args.ticket, args.new_state, repo=args.repo)
        print(json.dumps(ticket, indent=2, ensure_ascii=False))
        return 0
    if args.action == "defer":
        ticket = defer_ticket(args.ticket, args.until, args.reason or "")
        print(json.dumps(ticket, indent=2, ensure_ascii=False))
        return 0
    ticket = undefer_ticket(args.ticket)
    print(json.dumps(ticket, indent=2, ensure_ascii=False))
    return 0


def register(subparsers):
    parser = subparsers.add_parser("bridge", help="Linear <-> GitHub bridge and ticket links")
    parser.set_defaults(func=_handle)
    commands = parser.add_subparsers(dest="action", required=True)

    p_sync = commands.add_parser("sync", help="plan or apply a Linear -> local state.db sync")
    mode = p_sync.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True,
                      help="print planned changes without writing (default)")
    mode.add_argument("--apply", action="store_true",
                      help="record links, states and dependencies in the local state.db only "
                           "(never writes to GitHub or Linear)")
    p_sync.add_argument("--repo")
    p_sync.add_argument("--team")
    p_sync.add_argument("--json", action="store_true")

    p_push = commands.add_parser(
        "push", help="create the missing GitHub issue for one ticket (explicit GitHub write)")
    p_push.add_argument("ticket", metavar="LIN_ID")
    p_push.add_argument("--repo")
    p_push.add_argument("--team")
    p_push.add_argument("--apply", action="store_true", help="create the issue (default: show the plan)")
    p_push.add_argument("--json", action="store_true")

    p_show = commands.add_parser("show", help="show one synced ticket")
    p_show.add_argument("ticket", metavar="LIN_ID")

    p_ls = commands.add_parser("ls", help="list synced tickets")
    p_ls.add_argument("--state", choices=TICKET_STATES)
    p_ls.add_argument("--repo")
    p_ls.add_argument("--json", action="store_true")

    p_link = commands.add_parser("link", help="persist a durable LIN <-> GH# link")
    p_link.add_argument("ticket", metavar="LIN_ID")
    p_link.add_argument("--repo", required=True)
    p_link.add_argument("--gh", type=int, required=True)
    p_link.add_argument("--pr", type=int)
    p_link.add_argument("--title")
    p_link.add_argument("--state", choices=TICKET_STATES, default="idea")

    p_state = commands.add_parser("state", help="set local ticket state")
    p_state.add_argument("ticket", metavar="LIN_ID")
    p_state.add_argument("new_state", choices=TICKET_STATES)
    p_state.add_argument("--repo")

    p_defer = commands.add_parser("defer", help="defer a ticket until an ISO UTC timestamp")
    p_defer.add_argument("ticket", metavar="LIN_ID")
    p_defer.add_argument("--until", required=True)
    p_defer.add_argument("--reason")

    p_undefer = commands.add_parser("undefer", help="clear a ticket deferral")
    p_undefer.add_argument("ticket", metavar="LIN_ID")
