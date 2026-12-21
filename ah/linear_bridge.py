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
    cfg = cfg if cfg is not None else config.load()
    if existing_repo and existing_repo in cfg["repos"]:
        return existing_repo
    bcfg = bridge_config(cfg)
    label_set = set(labels)
    for label, repo in bcfg["repo_labels"].items():
        if label in label_set and repo in cfg["repos"]:
            return repo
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


def fetch_gh_issues(repo: str, *, cfg: dict | None = None,
                    token: str | None = None) -> dict[int, dict]:
    cfg = cfg if cfg is not None else config.load()
    slug = _repo_settings(repo, cfg)["github"]
    raw = gh_run(repo, [
        "issue", "list", "-R", slug, "--state", "all", "--limit", "500",
        "--json", "number,title,body,state,labels,url",
    ], cfg=cfg, token=token)
    try:
        items = json.loads(raw or "[]")
    except ValueError as exc:
        raise BridgeError(f"gh issue list returned invalid JSON for {repo}") from exc
    if not isinstance(items, list):
        raise BridgeError(f"gh issue list returned unexpected shape for {repo}")
    return {int(item["number"]): item for item in items if "number" in item}


def _discover_github_links(issue: dict, repo_by_slug: dict[str, str],
                           gh_by_repo: dict[str, dict[int, dict]]) -> tuple[str | None, int | None, int | None]:
    """Find an existing GitHub issue/PR link from Linear attachments or GH body markers."""
    lin_id = normalize_ticket_id(issue["identifier"])
    found_repo = None
    found_issue = None
    found_pr = None
    attachments = ((issue.get("attachments") or {}).get("nodes") or [])
    for att in attachments:
        url = (att or {}).get("url") or ""
        m_issue = _GH_ISSUE_URL_RE.search(url)
        if m_issue and m_issue.group(1) in repo_by_slug and found_issue is None:
            found_repo = repo_by_slug[m_issue.group(1)]
            found_issue = int(m_issue.group(2))
        m_pr = _GH_PR_URL_RE.search(url)
        if m_pr and m_pr.group(1) in repo_by_slug and found_pr is None:
            found_pr = int(m_pr.group(2))
            if found_repo is None:
                found_repo = repo_by_slug[m_pr.group(1)]
    if found_issue is None:
        for repo_key, gh_map in gh_by_repo.items():
            for num, gh_item in gh_map.items():
                match = _LINEAR_MARKER_RE.search(gh_item.get("body") or "")
                if match and match.group(1).upper() == lin_id:
                    found_repo = repo_key
                    found_issue = num
                    break
            if found_issue is not None:
                break
    return found_repo, found_issue, found_pr


def _parse_created_issue_number(stdout: str) -> int:
    match = _GH_ISSUE_URL_RE.search(stdout or "")
    if match:
        return int(match.group(2))
    digits = re.search(r"\b(\d+)\b", (stdout or "").strip())
    if digits:
        return int(digits.group(1))
    raise BridgeError("could not parse created GitHub issue number")


def sync(apply: bool = False, *, repo: str | None = None, team: str | None = None,
         cfg: dict | None = None) -> dict:
    """Plan (default dry-run) or apply Linear <-> GitHub sync and persist in state.db."""
    cfg = cfg if cfg is not None else config.load()
    if repo is not None and repo not in cfg["repos"]:
        raise BridgeError(f"unknown repo: {repo}")
    active_cycle_id, linear_issues = fetch_linear_issues(team=team, cfg=cfg)

    with state.transaction() as db:
        existing_rows = {
            row["linear_id"]: dict(row)
            for row in db.execute("SELECT * FROM tickets").fetchall()
        }
        existing_deps = {
            (row["blocker_id"], row["blocked_id"])
            for row in db.execute("SELECT blocker_id, blocked_id FROM ticket_dependencies").fetchall()
        }
        open_q_tickets = {
            row["ticket_id"]
            for row in db.execute("SELECT DISTINCT ticket_id FROM ticket_questions WHERE status='open'").fetchall()
        }
        valid_decision_tickets = {
            row["ticket_id"]
            for row in db.execute("""SELECT DISTINCT ticket_id FROM decision_records
                                     WHERE superseded_at IS NULL AND invalid_reason IS NULL""").fetchall()
        }

    repo_by_slug = {settings["github"]: name for name, settings in cfg["repos"].items()}

    # First pass: collect dependencies and determine target repos.
    parsed: list[dict] = []
    blockers_map: dict[str, set[str]] = {}
    blocks_map: dict[str, set[str]] = {}
    all_new_deps: set[tuple[str, str]] = set()
    synced_ids: set[str] = set()

    for raw in linear_issues:
        lin_id = normalize_ticket_id(raw["identifier"])
        synced_ids.add(lin_id)
        for rel in (raw.get("relations") or {}).get("nodes") or []:
            if (rel or {}).get("type") == "blocks":
                target = ((rel.get("relatedIssue") or {}).get("identifier") or "").strip()
                if target and _TICKET_RE.fullmatch(target.upper()):
                    t_id = target.upper()
                    all_new_deps.add((lin_id, t_id))
                    blocks_map.setdefault(lin_id, set()).add(t_id)
                    blockers_map.setdefault(t_id, set()).add(lin_id)
        for rel in (raw.get("inverseRelations") or {}).get("nodes") or []:
            if (rel or {}).get("type") == "blocks":
                source = ((rel.get("issue") or {}).get("identifier") or "").strip()
                if source and _TICKET_RE.fullmatch(source.upper()):
                    s_id = source.upper()
                    all_new_deps.add((s_id, lin_id))
                    blocks_map.setdefault(s_id, set()).add(lin_id)
                    blockers_map.setdefault(lin_id, set()).add(s_id)

    # Decide which repos we need to query on GitHub.
    repos_needed: set[str] = set()
    preliminary_repos: dict[str, str] = {}
    for raw in linear_issues:
        lin_id = normalize_ticket_id(raw["identifier"])
        labels = [n["name"] for n in ((raw.get("labels") or {}).get("nodes") or []) if n and n.get("name")]
        prev = existing_rows.get(lin_id)
        # Check attachment repo hint before falling back to label mapping.
        att_repo = None
        for att in (raw.get("attachments") or {}).get("nodes") or []:
            url = (att or {}).get("url") or ""
            m = _GH_ISSUE_URL_RE.search(url) or _GH_PR_URL_RE.search(url)
            if m and m.group(1) in repo_by_slug:
                att_repo = repo_by_slug[m.group(1)]
                break
        target_repo = resolve_repo(labels, existing_repo=(prev["repo"] if prev else att_repo), cfg=cfg)
        preliminary_repos[lin_id] = target_repo
        if repo is None or target_repo == repo:
            repos_needed.add(target_repo)

    tokens: dict[str, str] = {}
    gh_by_repo: dict[str, dict[int, dict]] = {}
    for repo_key in sorted(repos_needed):
        tokens[repo_key] = gh_token(repo_key, cfg=cfg)
        gh_by_repo[repo_key] = fetch_gh_issues(repo_key, cfg=cfg, token=tokens[repo_key])

    # Known GH numbers across synced and existing tickets (for rendering dependency refs).
    gh_numbers: dict[str, int] = {
        tid: row["gh_issue"] for tid, row in existing_rows.items() if row.get("gh_issue") is not None
    }
    discovered: dict[str, tuple[str | None, int | None, int | None]] = {}
    for raw in linear_issues:
        lin_id = normalize_ticket_id(raw["identifier"])
        target_repo = preliminary_repos[lin_id]
        if repo is not None and target_repo != repo:
            continue
        prev = existing_rows.get(lin_id)
        att_repo, att_issue, att_pr = _discover_github_links(raw, repo_by_slug, gh_by_repo)
        discovered[lin_id] = (att_repo, att_issue, att_pr)
        gh_num = (prev["gh_issue"] if prev and prev.get("gh_issue") is not None else att_issue)
        if gh_num is not None:
            gh_numbers[lin_id] = gh_num

    actions: list[dict] = []
    now = state.now()

    for raw in linear_issues:
        lin_id = normalize_ticket_id(raw["identifier"])
        target_repo = preliminary_repos[lin_id]
        if repo is not None and target_repo != repo:
            continue
        prev = existing_rows.get(lin_id)
        att_repo, att_issue, att_pr = discovered[lin_id]
        if prev is None and att_repo and (repo is None or att_repo == repo):
            target_repo = att_repo
        labels = [n["name"] for n in ((raw.get("labels") or {}).get("nodes") or []) if n and n.get("name")]
        st = raw.get("state") or {}
        linear_state = st.get("name") or ""
        linear_state_type = st.get("type") or ""
        cycle = raw.get("cycle") or {}
        cycle_id = cycle.get("id")
        cycle_number = cycle.get("number")
        in_active_cycle = 1 if (active_cycle_id and cycle_id == active_cycle_id) else 0
        parent_id = (raw.get("parent") or {}).get("identifier")
        if parent_id:
            parent_id = normalize_ticket_id(parent_id)
        children_nodes = (raw.get("children") or {}).get("nodes") or []
        is_block = 1 if (children_nodes or (raw.get("title") or "").startswith("Blok")) else 0
        waiting = 1 if (lin_id in open_q_tickets or (prev and prev["waiting_decision"])
                        or linear_state.strip().lower() == "needs decision") else 0
        # If Linear explicitly moved to completed/canceled, waiting_decision clears.
        if linear_state_type.lower() in ("completed", "canceled", "duplicate"):
            waiting = 0
        ticket_state = derive_state(
            linear_state=linear_state,
            linear_state_type=linear_state_type,
            existing_state=prev["state"] if prev else None,
            waiting_decision=bool(waiting),
            has_valid_decision=lin_id in valid_decision_tickets,
        )
        title = (raw.get("title") or "").strip()
        description = raw.get("description") or ""
        blockers = sorted(blockers_map.get(lin_id, ()))
        blocks = sorted(blocks_map.get(lin_id, ()))
        desired_body = _compose_gh_body(description, lin_id, ticket_state, blockers, blocks, gh_numbers)
        chash = _content_hash(title, desired_body, ticket_state, blockers, blocks)

        gh_issue = prev["gh_issue"] if prev and prev.get("gh_issue") is not None else att_issue
        gh_pr = att_pr if att_pr is not None else (prev["gh_pr"] if prev else None)
        gh_item = gh_by_repo.get(target_repo, {}).get(gh_issue) if gh_issue is not None else None
        gh_state = ((gh_item or {}).get("state") or "").upper()

        item_actions = []
        if prev is None or prev.get("gh_issue") is None:
            if gh_issue is not None:
                item_actions.append({
                    "action": "link_existing", "linear_id": lin_id, "repo": target_repo,
                    "gh_issue": gh_issue, "details": f"link {lin_id} <-> {target_repo}#{gh_issue}",
                })
            elif ticket_state != "canceled":
                item_actions.append({
                    "action": "create_gh_issue", "linear_id": lin_id, "repo": target_repo,
                    "gh_issue": None, "details": f"create GH issue for {lin_id}: {title}",
                })

        if gh_issue is not None and gh_item is not None:
            if ticket_state in TERMINAL_STATES and gh_state == "OPEN":
                reason = "not planned" if ticket_state == "canceled" else "completed"
                item_actions.append({
                    "action": "close_gh_issue", "linear_id": lin_id, "repo": target_repo,
                    "gh_issue": gh_issue, "reason": reason,
                    "details": f"close {target_repo}#{gh_issue} ({reason})",
                })
            elif ticket_state not in TERMINAL_STATES and gh_state == "CLOSED":
                item_actions.append({
                    "action": "reopen_gh_issue", "linear_id": lin_id, "repo": target_repo,
                    "gh_issue": gh_issue, "details": f"reopen {target_repo}#{gh_issue}",
                })
            current_title = (gh_item.get("title") or "").strip()
            current_body = (gh_item.get("body") or "").strip()
            if current_title != title or current_body != desired_body.strip():
                item_actions.append({
                    "action": "update_gh_issue", "linear_id": lin_id, "repo": target_repo,
                    "gh_issue": gh_issue, "details": f"update {target_repo}#{gh_issue} title/body/deps",
                })

        state_changed = (
            prev is None
            or prev["state"] != ticket_state
            or prev["content_hash"] != chash
            or prev["gh_issue"] != gh_issue
            or prev["gh_pr"] != gh_pr
            or prev["in_active_cycle"] != in_active_cycle
            or prev["priority"] != (raw.get("priority") or 0)
            or prev["parent_id"] != parent_id
            or prev["waiting_decision"] != waiting
        )
        if state_changed and not item_actions:
            item_actions.append({
                "action": "update_state", "linear_id": lin_id, "repo": target_repo,
                "gh_issue": gh_issue, "details": f"update local state for {lin_id} -> {ticket_state}",
            })

        actions.extend(item_actions)
        parsed.append({
            "linear_id": lin_id,
            "linear_uuid": raw.get("id"),
            "repo": target_repo,
            "gh_issue": gh_issue,
            "gh_pr": gh_pr,
            "title": title,
            "description": description,
            "state": ticket_state,
            "linear_state": linear_state,
            "linear_state_type": linear_state_type,
            "cycle_id": cycle_id,
            "cycle_number": cycle_number,
            "in_active_cycle": in_active_cycle,
            "parent_id": parent_id,
            "is_block": is_block,
            "priority": int(raw.get("priority") or 0),
            "labels_json": json.dumps(sorted(labels), ensure_ascii=False),
            "waiting_decision": waiting,
            "content_hash": chash,
            "linear_updated_at": raw.get("updatedAt"),
            "desired_body": desired_body,
            "blockers": blockers,
            "blocks": blocks,
            "actions": item_actions,
        })

    # Compute dependency diff scoped to synced tickets.
    relevant_existing_deps = {
        edge for edge in existing_deps
        if edge[0] in synced_ids or edge[1] in synced_ids
    }
    deps_added = sorted(all_new_deps - relevant_existing_deps)
    deps_removed = sorted(relevant_existing_deps - all_new_deps)

    if apply:
        # Pass 1: create new GitHub issues first so all newly assigned #N numbers are known
        # before rendering cross-ticket dependency blocks.
        for entry in parsed:
            slug = cfg["repos"][entry["repo"]]["github"]
            tok = tokens[entry["repo"]]
            for act in entry["actions"]:
                if act["action"] == "create_gh_issue":
                    entry["desired_body"] = _compose_gh_body(
                        entry["description"], entry["linear_id"], entry["state"],
                        entry["blockers"], entry["blocks"], gh_numbers,
                    )
                    out = gh_run(entry["repo"], [
                        "issue", "create", "-R", slug,
                        "--title", entry["title"],
                        "--body", entry["desired_body"],
                    ], cfg=cfg, token=tok)
                    created_num = _parse_created_issue_number(out)
                    entry["gh_issue"] = created_num
                    act["gh_issue"] = created_num
                    gh_numbers[entry["linear_id"]] = created_num

        # Pass 2: refresh bodies with final GH issue numbers and apply edits/reopens/closes.
        for entry in parsed:
            slug = cfg["repos"][entry["repo"]]["github"]
            tok = tokens[entry["repo"]]
            final_body = _compose_gh_body(
                entry["description"], entry["linear_id"], entry["state"],
                entry["blockers"], entry["blocks"], gh_numbers,
            )
            body_changed_after_create = (
                any(act["action"] == "create_gh_issue" for act in entry["actions"])
                and final_body != entry["desired_body"]
            )
            entry["desired_body"] = final_body
            entry["content_hash"] = _content_hash(
                entry["title"], entry["desired_body"], entry["state"],
                entry["blockers"], entry["blocks"],
            )
            for act in entry["actions"]:
                kind = act["action"]
                if kind == "reopen_gh_issue":
                    gh_run(entry["repo"], [
                        "issue", "reopen", str(entry["gh_issue"]), "-R", slug,
                    ], cfg=cfg, token=tok)
                elif kind == "update_gh_issue":
                    gh_run(entry["repo"], [
                        "issue", "edit", str(entry["gh_issue"]), "-R", slug,
                        "--title", entry["title"],
                        "--body", entry["desired_body"],
                    ], cfg=cfg, token=tok)
                elif kind == "close_gh_issue":
                    cmd = ["issue", "close", str(entry["gh_issue"]), "-R", slug]
                    if act.get("reason"):
                        cmd += ["--reason", act["reason"]]
                    gh_run(entry["repo"], cmd, cfg=cfg, token=tok)
            if body_changed_after_create and entry["gh_issue"] is not None:
                gh_run(entry["repo"], [
                    "issue", "edit", str(entry["gh_issue"]), "-R", slug,
                    "--title", entry["title"],
                    "--body", entry["desired_body"],
                ], cfg=cfg, token=tok)

        with state.transaction() as db:
            for entry in parsed:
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
            for blocker, blocked in deps_removed:
                db.execute("DELETE FROM ticket_dependencies WHERE blocker_id=? AND blocked_id=?",
                           (blocker, blocked))
            for blocker, blocked in deps_added:
                db.execute("""INSERT INTO ticket_dependencies (blocker_id, blocked_id, source, updated_at)
                              VALUES (?, ?, 'linear', ?)
                              ON CONFLICT(blocker_id, blocked_id) DO UPDATE SET updated_at=excluded.updated_at""",
                           (blocker, blocked, now))

    return {
        "mode": "apply" if apply else "dry-run",
        "tickets_seen": len(parsed),
        "actions": actions,
        "dependencies": {
            "added": [list(edge) for edge in deps_added],
            "removed": [list(edge) for edge in deps_removed],
        },
    }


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
            if result["dependencies"]["added"] or result["dependencies"]["removed"]:
                print(f"  deps: +{len(result['dependencies']['added'])} "
                      f"-{len(result['dependencies']['removed'])}")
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

    p_sync = commands.add_parser("sync", help="plan or apply Linear <-> GitHub sync")
    mode = p_sync.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True,
                      help="print planned changes without writing (default)")
    mode.add_argument("--apply", action="store_true",
                      help="apply planned changes to GitHub and state.db")
    p_sync.add_argument("--repo")
    p_sync.add_argument("--team")
    p_sync.add_argument("--json", action="store_true")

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
