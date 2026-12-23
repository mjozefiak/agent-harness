"""Validate, reserve quota and start an interactive agent under hc."""
import argparse
import json
import errno
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

from . import adapters, budget, config, ledger, manifest, models, paths, reap, state, worktree
from .adapters import trust

_OVERRIDES = {
    "repo", "task_id", "run_id", "parent_terminal", "account", "client", "model",
    "effort", "sandbox", "permission", "est_points", "advisor", "add_dirs", "escalation", "batch",
    "report_dir",
}
_WRITERS = {"worker-app", "worker-web"}
_ADDRESS = re.compile(r"(?:[a-zA-Z0-9._-]+/)?t[0-9a-z]+")


class LaunchError(ValueError):
    pass


@dataclass(frozen=True)
class Route:
    model: str
    effort: str | None
    provider: str
    account: str
    client: str
    command: adapters.Command
    estimates: dict[str, float] | None
    batch: bool


def _directory(value):
    directory = Path(value).expanduser().resolve()
    if not directory.is_dir():
        raise LaunchError(f"directory does not exist: {directory}")
    return directory


def _validate(cfg, role, name, brief, cwd, overrides):
    if set(overrides) - _OVERRIDES:
        raise LaunchError("unsupported launch override")
    for key in _OVERRIDES - {"est_points", "add_dirs", "escalation", "batch"}:
        if key in overrides and (not isinstance(overrides[key], str) or not overrides[key].strip()
                                or any(c in overrides[key] for c in ("\x00", "\r", "\n"))):
            raise LaunchError(f"invalid {key} override")
    for key in ("escalation", "batch"):
        if key in overrides and type(overrides[key]) is not bool:
            raise LaunchError(f"invalid {key} override")
    profile = cfg["roles"].get(role, role)
    if profile not in cfg["profiles"]:
        raise LaunchError("unknown role or profile")
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
        raise LaunchError("name must have 1–32 characters from a-z, 0-9, _ or -")
    if not brief.is_file():
        raise LaunchError(f"brief is not a file: {brief}")
    if worktree.protected(cfg, cwd):
        raise LaunchError("cwd is inside a protected checkout")
    _check_stop()

    current_parent = os.getenv("HC_TERMINAL_ID")
    parent = overrides.get("parent_terminal", current_parent)
    if parent and (not _ADDRESS.fullmatch(parent) or current_parent not in (None, "", parent)):
        raise LaunchError("invalid parent terminal for this caller")
    account = overrides.get("account")
    if account is not None:
        if account not in cfg["accounts"]:
            raise LaunchError("unknown account")
        if not cfg["accounts"][account]["enabled"]:
            raise LaunchError(f"account is disabled: {account}")
    if "client" in overrides:
        adapters.get(overrides["client"], cfg=cfg)

    extra = overrides.get("add_dirs", ())
    if not isinstance(extra, (list, tuple)) or not all(isinstance(p, (str, Path)) for p in extra):
        raise LaunchError("add_dirs must be a sequence of directories")
    add_dirs = tuple(_directory(p) for p in extra)
    if any(worktree.protected(cfg, path, include_parents=True) for path in add_dirs):
        raise LaunchError("add-dir overlaps a protected checkout")
    if profile == "research" and add_dirs:
        raise LaunchError("research cannot expand sandbox writable directories")

    estimates = overrides.get("est_points")
    windows = {win for account in cfg["accounts"].values() for win in account["windows"]}
    windows.update(model["required_window"] for model in cfg["models"].values() if "required_window" in model)
    if estimates is not None and (not isinstance(estimates, dict) or estimates.keys() - windows or any(
        type(points) not in (int, float) or not 0 < points <= 100 for points in estimates.values()
    )):
        raise LaunchError("estimates must be positive percentage points keyed by budget window")
    return profile, parent or None, add_dirs, estimates


def _registered_worktrees(cwd):
    """(worktrees that contain `cwd`, every other registered worktree): the attempt's own and the rest."""
    try:
        with reap._read_state() as db:
            rows = [] if db is None else db.execute("SELECT path FROM worktrees WHERE removed IS NULL").fetchall()
    except sqlite3.Error:
        raise LaunchError("cannot read the registered worktrees to check the writable directories") from None
    registered = [Path(row["path"]) for row in rows]
    own = [path for path in registered if worktree.contains(path, cwd)]
    return own, [path for path in registered if path not in own]


def _linked_gitdir(path):
    """The Git directory a linked worktree's `.git` file points to, if it is one."""
    try:
        text = (path / ".git").read_text(encoding="utf-8", errors="replace") if (path / ".git").is_file() else ""
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text[len("gitdir:"):].strip())
    return (path / target if not target.is_absolute() else target).resolve()


def _check_write_dirs(cfg, cwd, report_dir, add_dirs, *, cwd_writable):
    """A sandboxed agent may write `--cwd` (if the sandbox is not read-only), `--add-dir`, the report
    directory and its own inbox, which the launcher creates. None of them may contain or lie inside
    (the test is made in both directions) another attempt's worktree or its Git directory, a
    protected checkout, the state directory (the agent's own `inbox/<id>` is the only part of it
    that is granted; `<state dir>/reports` is where the default report directory lives), the
    configuration directory or the checkout `ah` itself runs from. Inside its own worktree an
    agent may write, but not above it."""
    own, others = _registered_worktrees(cwd)
    state_dir = paths.state_dir()
    reports = state_dir / "reports"
    # The one granted part of the state directory is a real `reports` directory: when it is a link
    # (to the state directory, say) nothing inside it counts as reports.
    reports_real = (not reports.is_symlink() and reports.is_dir()
                    and Path(os.path.realpath(reports)) == reports)
    forbidden = [(f"the worktree of another attempt ({path})", path) for path in others]
    forbidden += [(f"the Git directory of another attempt's worktree ({git})", git)
                  for git in map(_linked_gitdir, others) if git is not None]
    forbidden += [(f"the Git directory of the attempt's own worktree ({git})", git)
                  for git in map(_linked_gitdir, own) if git is not None]
    forbidden += [(f"the harness state directory ({state_dir})", state_dir),
                  (f"the harness configuration directory ({paths.config_dir()})", paths.config_dir()),
                  (f"the harness checkout ({paths.ROOT})", paths.ROOT)]
    wanted = [("--report-dir", report_dir), *(("--add-dir", Path(path)) for path in add_dirs)]
    if cwd_writable:
        wanted.insert(0, ("--cwd", cwd))
    for option, directory in wanted:
        directory = Path(directory)
        if worktree.protected(cfg, directory, include_parents=True):
            raise LaunchError(f"writable directory {directory} ({option}) overlaps a protected checkout")
        for what, item in forbidden:
            if (item == state_dir and reports_real and directory.is_relative_to(reports)
                    and Path(os.path.realpath(directory)) == directory):
                continue
            if worktree.overlaps(directory, item):
                raise LaunchError(f"writable directory {directory} ({option}) overlaps {what}; "
                                  "choose another --report-dir, --add-dir or --cwd")
        for path in own:
            if worktree.contains(directory, path) and not worktree.contains(path, directory):
                raise LaunchError(f"writable directory {directory} ({option}) contains the attempt's "
                                  f"worktree {path} and whatever else lies beside it")
        for repo in cfg["repos"].values():
            if worktree.contains(directory, Path(repo["worktree_base"]).expanduser().resolve()):
                raise LaunchError(f"writable directory {directory} ({option}) contains a worktree base")


def _check_stop():
    if any(os.path.lexists(root / "STOP") for root in {paths.state_dir(), Path.home() / ".lintel-agents"}):
        raise LaunchError("STOP is present")


def _agent_path(cfg, repo):
    clients = cfg["clients"]
    directories = [Path(clients["ah"]).expanduser().parent, Path(repo["node_bin"]).expanduser(),
                   Path(clients["hc"]).expanduser().parent]
    directories.extend(Path(path).expanduser().parent for path in clients.values())
    directories.extend(cfg["policy"]["agent_path"])
    return os.pathsep.join(dict.fromkeys(map(str, directories)))


def _routes(cfg, repo, role, profile, name, brief, cwd, overrides, add_dirs, estimates, attempt_id,
            report_dir=None):
    explicit_model = overrides.get("model")
    override_effort = overrides.get("effort")
    choices = models.routes(cfg, role)
    embedded_effort = None
    if explicit_model:
        model, embedded_effort = models.resolve(cfg, explicit_model)
        if embedded_effort is not None and override_effort is not None:
            raise LaunchError("model suffix and --effort cannot be combined")
        entry = cfg["models"].get(model)
        if not entry or profile not in entry["roles"] or entry.get("dominated"):
            allowed = sorted(name for name, item in cfg["models"].items()
                             if profile in item["roles"] and not item.get("dominated")
                             and not item.get("escalation_only"))
            raise LaunchError(f"model is not allowed for this role: {explicit_model} (as {model}) "
                              f"for {role}; allowed aliases or IDs: " + ", ".join(allowed))
        if entry.get("escalation_only") and not overrides.get("escalation"):
            raise LaunchError("model requires explicit escalation")
        normal = next((choice for choice in choices if choice["model"] == model), {})
        choices = [{**normal, "model": model}]
    elif overrides.get("escalation"):
        raise LaunchError("escalation requires an explicit model")

    accounts = sorted(cfg["accounts"], key=lambda a: (a != "anthropic-private", a != "anthropic-company"))
    last_error = None
    yielded = False
    for choice in choices:
        model = choice["model"]
        entry = cfg["models"][model]
        provider = entry["provider"]
        if provider != "anthropic" and ({role, profile} & set(cfg["policy"]["anthropic_only"])):
            continue
        batch = overrides.get("batch", profile == "routine" or choice.get("skip_peak", False))
        effort = embedded_effort or override_effort or choice.get("effort")
        if effort is None and entry["effort_mode"] == "config":
            effort = "medium" if "medium" in entry["efforts"] else entry["efforts"][0]
        if effort is not None and effort not in entry["efforts"]:
            continue

        for account in accounts:
            meta = cfg["accounts"][account]
            if (meta["provider"] != provider or not meta["enabled"]
                    or overrides.get("account", account) != account):
                continue
            for client in entry["clients"]:
                if client not in meta["clients"] or overrides.get("client", client) != client:
                    continue
                try:
                    spec = _spec(cfg, client, model, effort, embedded_effort, profile, account,
                                 name, brief, cwd, overrides, add_dirs, attempt_id, report_dir)
                    command = adapters.get(client, cfg=cfg).build(spec)
                except ValueError as exc:
                    last_error = str(exc)
                    continue
                env = {"PATH": _agent_path(cfg, repo),
                       "AH_BIN": str(Path(cfg["clients"]["ah"]).expanduser()),
                       "GH_CONFIG_DIR": str(Path(repo["gh_config_dir"]).expanduser()), **command.env}
                yielded = True
                yield Route(model, effort, provider, account, client, replace(command, env=env), estimates, batch)
                break  # Both Go adapters would check the same account and quota windows.
    if last_error and not yielded:
        raise LaunchError(last_error)


def _today(cfg):
    return datetime.now(ZoneInfo(cfg["policy"]["pace_timezone"])).date().isoformat()


def _link_free(anchor, path, *, include_anchor):
    """Refuse `path` when an existing component of it, from `anchor` down, is a symbolic link."""
    parts = path.relative_to(anchor).parts
    current = anchor
    for part in (None, *parts):
        if part is not None:
            current = current / part
        elif not include_anchor:
            continue
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise LaunchError(f"cannot inspect the report directory {path}: {exc.strerror}") from None
        if stat.S_ISLNK(mode):
            raise LaunchError(f"report directory {path} goes through the symbolic link {current}; "
                              "use a real directory")


def _report_dir(cfg, overrides):
    """Where the agent writes its report, as one resolved path used for the sandbox, the launch
    manifest and the directory itself: `--report-dir` (it must exist), else
    `<policy.reports_root>/<YYYY-MM-DD>`, which `_start` creates. Nothing is derived from the
    path of the brief: that would let a brief outside the reports tree pick the directory.

    The whole path, date included, is built first and refused when any existing component from
    `policy.reports_root` (or from the state directory) down is a symbolic link; only then is it
    resolved. `_check_write_dirs` tests the resolved path in both directions."""
    explicit = overrides.get("report_dir")
    root = Path(cfg["policy"]["reports_root"]).expanduser()
    full = Path(explicit).expanduser() if explicit else root / _today(cfg)
    if not full.is_absolute():
        full = Path.cwd() / full
    if ".." in full.parts:
        raise LaunchError(f"report directory must not contain '..': {full}")
    state_dir = paths.state_dir()
    raw_state = Path(os.environ.get("AH_STATE_DIR") or "~/.lintel-agents").expanduser()
    for anchor, include_anchor in ((root, True), (state_dir, False), (raw_state, False)):
        if anchor.is_absolute() and full.is_relative_to(anchor):
            _link_free(anchor, full, include_anchor=include_anchor)
    resolved = Path(os.path.realpath(full))
    if explicit and not resolved.is_dir():
        raise LaunchError(f"directory does not exist: {resolved}")
    return resolved


def _make_directory(path):
    """Create the resolved `path` (and the missing parents) without ever accepting a link in its place."""
    missing = []
    current = path
    while not os.path.lexists(current):
        missing.append(current)
        current = current.parent
    if missing and Path(os.path.realpath(current)) != current:  # nothing is created beneath a link
        raise OSError(errno.ENOTDIR, "not a real directory", str(current))
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        if not stat.S_ISDIR(os.lstat(directory).st_mode):  # lstat: a link is not a directory here
            raise OSError(errno.ENOTDIR, "not a real directory", str(directory))
    if not stat.S_ISDIR(os.lstat(path).st_mode) or Path(os.path.realpath(path)) != path:
        raise OSError(errno.ENOTDIR, "not a real directory", str(path))


def _spec(cfg, client, model, effort, embedded_effort, profile, account, name, brief, cwd, overrides, add_dirs,
          attempt_id, report_dir=None):
    sandbox = overrides.get("sandbox")
    permission = overrides.get("permission")
    if profile == "research":
        # Research must still write its report and run `ah done`; "do not touch the repo"
        # is a rule of the brief (templates/brief-rules.md), not a sandbox setting.
        if client == "codex":
            if sandbox not in (None, "workspace-write"):
                raise LaunchError("research runs in the workspace-write sandbox")
            sandbox = "workspace-write"
        elif client == "claude":
            if permission not in (None, "read-only"):
                raise LaunchError("research uses the restricted research tool set")
            permission = "read-only"
        elif client == "agy":
            if permission not in (None, "dangerously-skip-permissions"):
                raise LaunchError("research uses the default agy permissions")
        else:
            raise LaunchError("client has no research route")
    if client == "codex":
        # The sandbox lets the agent write its report and its own inbox (where `ah done` leaves
        # the report), never the state directory: `ah` itself records what the inbox holds.
        report_dir = report_dir or _report_dir(cfg, overrides)  # the launcher's own, verified path
        _check_write_dirs(cfg, cwd, report_dir, add_dirs, cwd_writable=sandbox != "read-only")
        add_dirs = tuple(dict.fromkeys((*add_dirs, report_dir, paths.inbox() / attempt_id)))
    if client == "agy" and embedded_effort:
        model, effort = f"{model}-{embedded_effort}", None

    rules = paths.ROOT / "templates/brief-rules.md"
    prompt = f"Przeczytaj {shlex.quote(str(rules))} i wykonaj brief {shlex.quote(str(brief))}"
    executable = shlex.quote(str(Path(cfg["clients"]["ah"]).expanduser()))
    prompt += f". Zgłoś raport przez {executable} done"
    return adapters.Spec(model, effort, prompt, cwd, sandbox, permission, account, name,
                         overrides.get("advisor"), add_dirs, profile == "l0")


def _scope(cfg, cwd, explicit_repo, *, preview):
    owner = None
    if not preview:
        with state.transaction() as db:
            rows = db.execute("SELECT * FROM worktrees WHERE removed IS NULL").fetchall()
        matches = [row for row in rows if worktree.contains(Path(row["path"]), cwd)]
        if len(matches) > 1:
            raise LaunchError("cwd matches multiple worktree owners")
        if matches:
            owner = matches[0]
    repos = cfg["repos"]
    candidates = [key for key, repo in repos.items()
                  if worktree.contains(Path(repo["worktree_base"]).expanduser().resolve(), cwd)]
    if not preview and candidates and owner is None:
        raise LaunchError("worktree under a configured base has no active owner")
    selected = explicit_repo or (owner["repo"] if owner else None)
    if selected is None:
        if len(candidates) == 1:
            selected = candidates[0]
        else:
            selected = "lintel" if "lintel" in repos else next(iter(repos))
    if selected not in repos or (owner and selected != owner["repo"]):
        raise LaunchError("repository does not match the worktree owner")
    return selected, owner


def _verify_ownership(repo, owner, profile, role, name, overrides, *, qa_lock, writer_slots):
    run_id = overrides.get("run_id")
    task_id = overrides.get("task_id")
    if owner:
        if run_id is not None and run_id != owner["run_id"]:
            raise LaunchError("run does not own this worktree")
        run_id = owner["run_id"]
    elif profile in _WRITERS | {"qa"}:
        raise LaunchError("workers and QA require an owned worktree")

    if run_id is not None:
        with state.transaction() as db:
            run = db.execute("SELECT repo, task_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None or run["repo"] != repo or task_id not in (None, run["task_id"]):
            raise LaunchError("run does not match the repository and task")
        task_id = run["task_id"]
    task_id = task_id or name

    attempts = state.active_attempts()
    existing = next((a for a in attempts if a["name"] == name), None)
    if existing is not None:
        raise LaunchError(f"active attempt already exists: {existing['attempt_id']}")
    active = [a for a in attempts if a["status"] != "reported"]
    for a in active:
        same_task = a["repo"] == repo and a["task_id"] == task_id
        if same_task and a["role"] == role:
            raise LaunchError(f"live attempt already exists: {a['attempt_id']}")
        if profile in _WRITERS and a["profile"] in _WRITERS and same_task:
            raise LaunchError(f"task has a live writer: {a['attempt_id']}")

    if profile in _WRITERS:
        used = sum(a["repo"] == repo and a["profile"] in _WRITERS for a in active)
        if used >= writer_slots:
            raise LaunchError("all repository writer slots are in use")
    if profile == "qa":
        # Repositories sharing the configured lock name share one interactive QA slot.
        if any(a["profile"] == "qa" and a["repo"] in qa_lock for a in active):
            raise LaunchError("the interactive QA slot is in use")
    return run_id, task_id


def _hc_argv(route, role, name, parent, attempt_id):
    command = route.command
    argv = _hc("run", "--bg", "--json", "--name", name, "--cwd", str(command.cwd), "--outlive-parent")
    if parent:
        argv += ["--parent", parent]
    for key, value in (("ah.attempt", attempt_id), ("role", role), ("provider", route.provider),
                       ("account", route.account), ("model", route.model), ("effort", route.effort or "none")):
        argv += ["--label", f"{key}={value}"]
    argv += ["--", "/usr/bin/env"]
    for key in command.unset_env:
        argv += ["-u", key]
    env = {**command.env, "AH_ATTEMPT_ID": attempt_id, "AH_STATE_DIR": str(paths.state_dir())}
    argv.extend(f"{key}={value}" for key, value in env.items())
    return argv + command.argv


def _hc(*args):
    """An `hc` command line that starts the configured binary, never one found on PATH."""
    return [config.client_path("hc"), *args]


def _run_hc(argv, timeout=30):
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout)


def _json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _address(value):
    if not isinstance(value, dict):
        return None
    address = value.get("address")
    return address if isinstance(address, str) and _ADDRESS.fullmatch(address) else None


def _spawn(argv, attempt_id):
    """Return (terminal, definite_failure) and use only the unique label for recovery."""
    try:
        result = _run_hc(argv, 45)
    except OSError:
        return None, True
    except subprocess.SubprocessError:
        result = None
    payload = _json(result.stdout) if result else None
    if result and result.returncode == 0 and isinstance(payload, dict):
        terminal = _address(payload) or _address(payload.get("terminal"))
        if terminal:
            return terminal, False
    try:
        lookup = _run_hc(_hc("ls", "--all", "--json", "--label", f"ah.attempt={attempt_id}"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, False
    data = _json(lookup.stdout)
    rows = data.get("terminals") if isinstance(data, dict) else data
    if lookup.returncode or not isinstance(rows, list):
        return None, False
    if len(rows) == 1 and _address(rows[0]):
        return _address(rows[0]), False
    # A timeout, malformed success or disconnected core may have accepted the request.
    if result and not payload:
        payload = _json(result.stderr)
    detail = payload.get("error") if isinstance(payload, dict) else None
    kind = detail.get("kind") if isinstance(detail, dict) else None
    uncertain = {"unavailable", "timeout", "disconnected", "transport"}
    return None, bool(not rows and result and 0 < result.returncode < 124 and kind not in uncertain)


def _status(payload):
    status = payload.get("status") if isinstance(payload, dict) else None
    return status.get("state") if isinstance(status, dict) else status


def _fallback_trust(terminal, client):
    """Answer only the known folder-trust prompt with its visibly selected acceptance."""
    try:
        wait = _run_hc(_hc("wait", terminal, "--json", "--timeout", "20"), 25)
        if _status(_json(wait.stdout)) != "blocked":
            return False
        if client == "agy":
            # agy may briefly report blocked (auth) during initialization.
            time.sleep(15)
            current = _run_hc(_hc("get", terminal, "--json"))
            payload = _json(current.stdout)
            if isinstance(payload, dict) and isinstance(payload.get("terminal"), dict):
                payload = payload["terminal"]
            if current.returncode or _status(payload) != "blocked":
                return False
        screen = _run_hc(_hc("read", terminal, "--lines", "0"))
        if screen.returncode:
            return False
        lines = screen.stdout.splitlines()
        question = next((i for i, line in enumerate(lines)
                         if re.search(r"do you trust (?:this folder|the files in this folder)\?", line, re.I)), None)
        if question is None or not any(
            re.search(r"^\s*[❯›>]\s*(?:1[.)]\s*)?(?:yes,?\s*(?:i )?trust(?: this folder| the files in this folder)?|trust this folder|yes)\s*$",
                      line, re.I)
            for line in lines[question + 1:question + 12]
        ):
            return False
        return _run_hc(_hc("keys", terminal, "enter")).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _probe_screen(repo):
    if not repo["qa"]["require_unlocked_screen"]:
        return
    try:
        screen = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise LaunchError("cannot verify that the QA screen is unlocked") from None
    if screen.returncode or not re.search(r'"IOConsoleLocked"\s*=\s*No\b', screen.stdout):
        raise LaunchError("QA needs a verified unlocked screen")


def _client_version(command):
    env = {"HOME": str(Path.home()), **command.env}
    try:
        result = subprocess.run([command.argv[0], "--version"], env=env, cwd=command.cwd,
                                capture_output=True, text=True, errors="replace", timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    version = re.search(r"(?<![\w.])\d+\.\d+\.\d+(?:[-+][\w.-]+)?\b", result.stdout) if not result.returncode else None
    return version[0] if version else None


def _start(route, role, profile, name, brief, cwd, repo, owner, run_id, task_id, parent, decision,
           *, settings, report_dir, attempt_id):
    """Record the intent, start the terminal and note the launch. Returns (attempt, terminal, trusted).

    The guarded trust prompt (a screen wait of up to ~35 s) is answered by the caller after
    it has released the dispatch lock, since the attempt is already durably recorded.
    """
    _check_stop()
    # Nothing is recorded for a launch that could not start or could not report back.
    # A directory passes X_OK too (it can be entered), so the path must also be a file.
    for tool, executable in (("hc", config.client_path("hc")), ("ah", config.client_path("ah")),
                             (route.client, route.command.argv[0])):
        if not (os.path.isfile(executable) and os.access(executable, os.X_OK)):
            raise LaunchError(f"{tool} executable not found: {executable}")
    try:
        _make_directory(report_dir)
    except OSError as exc:
        raise LaunchError(f"cannot create the report directory {report_dir}: {exc.strerror}") from None
    base_sha = None
    root = Path(owner["path"]) if owner else next(
        (directory for directory in (cwd, *cwd.parents) if (directory / ".git").exists()), None)
    if root is not None:
        base_sha = worktree._git(root, ["rev-parse", "--verify", "HEAD"], "read worktree HEAD")
    identity = {}
    if owner:
        checkout = Path(settings["checkout"]).expanduser().resolve()
        try:
            identity = manifest.capture(Path(owner["path"]), checkout)
        except (ValueError, OSError) as exc:
            raise LaunchError(f"cannot record the worktree's Git identity: {exc}") from None
        if identity["branch"] != owner["branch"].removeprefix("refs/heads/"):
            raise LaunchError("worktree is not on the branch it was registered with")
    try:
        trusted = trust.prepare(route.client, cwd, route.command.env)
    except OSError:
        raise LaunchError("cannot write client trust settings") from None
    _check_stop()
    attempt_id = state.record_intent(
        task_id=task_id, repo=repo, name=name, role=role, profile=profile, provider=route.provider,
        account=route.account, client=route.client, model=route.model, effort=route.effort,
        cwd=str(cwd), run_id=run_id, worktree=owner["path"] if owner else None, base_sha=base_sha,
        brief=str(brief), parent_terminal=parent, meter_before=decision.meter_before,
        reservation=decision.reservation, attempt_id=attempt_id,
    )
    try:
        # Written by `ah` alone, before the agent exists, where the agent cannot write.
        manifest.write(attempt_id, run_id=state.find_attempt(attempt_id)["run_id"], repo=repo,
                       name=name, model=route.model, client=route.client, cwd=cwd,
                       worktree=owner["path"] if owner else None, branch=identity.get("branch"),
                       gitdir=identity.get("gitdir"), head=identity.get("head"),
                       checkout=Path(settings["checkout"]).expanduser().resolve(), report_dir=report_dir)
        if route.client == "codex":
            _make_directory(paths.inbox() / attempt_id)
    except (ValueError, OSError, sqlite3.Error):
        state.mark_status(attempt_id, "failed", outcome="failed")
        raise LaunchError(f"could not prepare the launch manifest or inbox for {attempt_id}") from None
    terminal, failed = _spawn(_hc_argv(route, role, name, parent, attempt_id), attempt_id)
    try:
        if terminal is None and not failed:
            raise LaunchError(f"launch uncertain for {attempt_id}; reconcile by ah.attempt label before retry")
        attempt = state.find_attempt(attempt_id)
        if attempt is None:
            raise state.StateError("launch intent disappeared")
        ids = dict(attempt_id=attempt_id, run_id=attempt["run_id"], task_id=task_id)
        if failed:
            state.mark_status(attempt_id, "failed", outcome="failed")
            ledger.append("end", **ids, status="failed")
            raise LaunchError(f"hc launch failed for {attempt_id}")
        state.mark_launched(attempt_id, terminal)
        ledger.ensure_start(state.find_attempt(attempt_id), cli_version=_client_version(route.command))
    except (ValueError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, LaunchError):
            raise
        raise LaunchError(f"could not persist launch result for {attempt_id}; "
                          "reconcile by ah.attempt label before retry") from None
    return attempt_id, terminal, trusted


def launch(role: str, name: str, brief: Path, cwd: Path, overrides: dict) -> str:
    brief, cwd = Path(brief).expanduser().resolve(), _directory(cwd)
    cfg = config.load()
    profile, parent, add_dirs, estimates = _validate(cfg, role, name, brief, cwd, overrides)
    started = None
    with worktree.dispatch_lock():
        repo, owner = _scope(cfg, cwd, overrides.get("repo"), preview=False)
        settings = cfg["repos"][repo]
        qa_lock = {key for key, item in cfg["repos"].items() if item["qa"]["lock"] == settings["qa"]["lock"]}
        run, task = _verify_ownership(repo, owner, profile, role, name, overrides,
                                      qa_lock=qa_lock, writer_slots=settings["writer_slots"])
        if profile == "qa":
            _probe_screen(settings)
        attempt_id = state.new_attempt_id()
        report_dir = _report_dir(cfg, overrides)
        routes = _routes(cfg, settings, role, profile, name, brief, cwd, overrides, add_dirs, estimates,
                         attempt_id, report_dir)
        denial = None
        for route in routes:
            try:
                decision = budget.check(route.account, route.model, profile,
                                        est_points=route.estimates, batch=route.batch)
            except ValueError as exc:
                # e.g. an unreadable accounts.json: refuse readably, never with a traceback.
                raise LaunchError(f"budget check refused: {exc}") from None
            if not decision.allowed:
                denial = decision.reason
                continue
            try:
                started = _start(route, role, profile, name, brief, cwd, repo, owner, run, task,
                                 parent, decision, settings=settings, report_dir=report_dir,
                                 attempt_id=attempt_id)
                break
            except state.CapacityError:
                # The next invocation must get a fresh budget decision before retrying.
                raise LaunchError("quota reservation changed; recheck the budget before retrying") from None
        else:
            if denial is not None:
                raise LaunchError(f"all compatible routes denied by budget: {denial}")
            raise LaunchError("no compatible route for the requested role, account, model, client and effort")
    attempt_id, terminal, trusted = started
    if not trusted:
        _fallback_trust(terminal, route.client)
    return attempt_id


def _estimates(items):
    result = {}
    for item in items:
        window, equals, points = item.partition("=")
        if not equals or not window or window in result:
            raise ValueError("use one --est-points WINDOW=POINTS per window")
        try:
            result[window] = float(points)
        except ValueError:
            raise ValueError("use numeric --est-points WINDOW=POINTS") from None
    return result


def register(subparsers):
    parser = subparsers.add_parser("launch")
    role = parser.add_mutually_exclusive_group(required=True)
    role.add_argument("--role")
    role.add_argument("--profile")
    parser.add_argument("--name", required=True)
    parser.add_argument("--brief", type=Path, required=True)
    parser.add_argument("--cwd", type=Path, required=True)
    for option in ("model", "effort", "account", "client", "repo", "run-id", "task-id",
                   "sandbox", "permission", "advisor", "report-dir"):
        parser.add_argument("--" + option)
    parser.add_argument("--add-dir", dest="add_dirs", action="append", type=Path)
    parser.add_argument("--est-points", action="append", default=[], metavar="WINDOW=POINTS")
    parser.add_argument("--escalation", action="store_true")
    parser.add_argument("--batch", action="store_true", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.set_defaults(func=handler)


def handler(args) -> int:
    try:
        estimates = _estimates(args.est_points)
    except ValueError as exc:
        print(f"ah launch: {exc}", file=sys.stderr)
        return 2
    overrides = {key: value for key, value in vars(args).items()
                 if key in _OVERRIDES - {"est_points"} and value is not None}
    if args.est_points:
        overrides["est_points"] = estimates
    role = args.profile or args.role
    if args.profile is not None and role not in config.load()["profiles"]:
        raise LaunchError("unknown profile")
    if not args.dry_run:
        print(launch(role, args.name, args.brief, args.cwd, overrides))
        return 0

    brief, cwd = args.brief.expanduser().resolve(), _directory(args.cwd)
    cfg = config.load()
    profile, parent, add_dirs, estimates = _validate(cfg, role, args.name, brief, cwd, overrides)
    repo, _ = _scope(cfg, cwd, overrides.get("repo"), preview=True)
    routes = _routes(cfg, cfg["repos"][repo], role, profile, args.name, brief, cwd,
                     overrides, add_dirs, estimates, "DRY-RUN")
    route = next(routes, None)
    if route is None:
        raise LaunchError("no compatible route for the requested role, account, model, client and effort")
    print(shlex.join(_hc_argv(route, role, args.name, parent, "DRY-RUN")))
    return 0


def compat() -> int:
    """Translate the legacy entry point to the public ah CLI."""
    from . import cli, usage

    parser = argparse.ArgumentParser(prog="lintel-launch-compat")
    for key in ("role", "name", "brief", "model", "effort", "advisor"):
        parser.add_argument("--" + key)
    parser.add_argument("--cwd", default=str(Path.home() / ".lintel-agents"))
    parser.add_argument("--provider", choices=("anthropic", "anthropic-private", "anthropic-company", "go"))
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--usage-json", action="store_true")
    actions.add_argument("--list-roles", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--est-points", action="append", default=[])
    args = parser.parse_args()
    if args.usage_json:
        if not hasattr(usage, "read_all"):
            return cli.main(["usage", "--json"])
        try:
            meters = usage.read_all(fresh=True)
            readings = {}
            for account in ("anthropic-private", "anthropic-company", "go"):
                meter = meters.get(account)
                reading = {"account": account, "ok": bool(meter and meter.ok)}
                if meter is None or not meter.ok:
                    reading["error"] = meter.error if meter else "meter unavailable"
                else:
                    for window, legacy in (("5h", "five_hour"), ("week", "seven_day")):
                        if window in meter.windows:
                            measured = meter.windows[window]
                            reading[legacy] = {"percent": measured.used_percent, "resets_at": measured.resets_at}
                    if account == "go" and "five_hour" in reading:
                        reading["five_hour"]["status"] = "ok"
                readings[account] = reading
            print(json.dumps(readings, ensure_ascii=False))
        except (OSError, ValueError):
            print("lintel-launch-compat: unable to read usage", file=sys.stderr)
            return 1
        return 0
    if args.list_roles:
        try:
            print("\n".join(sorted(config.load()["roles"])))
        except (OSError, ValueError) as exc:
            print(f"lintel-launch-compat: {exc}", file=sys.stderr)
            return 1
        return 0
    if not all((args.role, args.name, args.brief)):
        parser.error("--role, --name and --brief are required")
    argv = ["launch"]
    for key in ("role", "name", "brief", "cwd", "model", "effort", "advisor"):
        value = getattr(args, key)
        if value is not None:
            argv.append(f"--{key}={value}")
    if args.provider == "anthropic":
        argv += ["--client", "claude"]
    elif args.provider:
        argv += ["--account", args.provider]
    if args.dry_run:
        argv.append("--dry-run")
    for estimate in args.est_points:
        argv.append(f"--est-points={estimate}")
    if args.dry_run:
        return cli.main(argv)
    output = StringIO()
    with redirect_stdout(output):
        rc = cli.main(argv)
    if rc:
        return rc
    attempt_id = output.getvalue().strip()
    try:
        attempt = state.find_attempt(attempt_id)
        if attempt:
            print(json.dumps({key: attempt[key] for key in ("terminal", "name", "account", "model")}))
            return 0
    except (OSError, ValueError, sqlite3.Error):
        pass
    print(f"lintel-launch-compat: cannot read launch result for {attempt_id}", file=sys.stderr)
    return 1
