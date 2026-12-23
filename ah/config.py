"""Read and validate the registry and local overrides without probing clients."""
import json
import math
import os
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import models, paths


class ConfigError(ValueError):
    pass


def _read(path):
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _merge(base, patch):
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _keep_legacy(legacy):
    """Take the migrated file out of the way without ever replacing an earlier copy: the first goes
    to `.migrated`, later ones to `.migrated.<UTC time>`. A file that cannot be moved stays."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    names = [legacy.name + ".migrated"]
    names += [legacy.name + f".migrated.{stamp}" + (f"-{n}" if n else "") for n in range(1000)]
    for name in names:
        try:
            os.link(legacy, legacy.with_name(name))  # fails, never replaces, if the name is taken
        except FileExistsError:
            continue
        except OSError:
            return
        try:
            legacy.unlink()
        except OSError:
            pass
        return


def _migrate_local():
    """Move a legacy `<state dir>/ah-local.toml` to the owner-only config directory.

    The state directory contains places a sandboxed agent may be allowed to write to, and
    everything `ah` reads as configuration must stay out of its reach. The legacy file is
    copied once, never overwritten, and kept as `ah-local.toml.migrated` for reference (an
    earlier `.migrated` is never replaced: the next copy is `.migrated.<UTC time>`)."""
    legacy, current = paths.legacy_local_config(), paths.local_config()
    if not legacy.is_file() or legacy.is_symlink():
        return
    if current.exists():
        print(f"ah: warning: ignoring {legacy}: local overrides are read only from {current}",
              file=sys.stderr)
        return
    current.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = current.with_name(current.name + f".{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            target.write(legacy.read_bytes())
        os.link(temporary, current)  # fails, never replaces, if another process migrated first
    except FileExistsError:
        pass
    except OSError as exc:
        raise ConfigError(f"cannot migrate {legacy} to {current}: {exc.strerror}") from exc
    finally:
        temporary.unlink(missing_ok=True)
    _keep_legacy(legacy)
    print(f"ah: warning: moved {legacy} to {current}; local overrides are no longer read from "
          "the state directory", file=sys.stderr)


def _local():
    _migrate_local()
    try:
        return _read(paths.local_config())
    except FileNotFoundError:
        return {}


def load(root: Path = paths.CONFIG) -> dict:
    cfg = {"repos": {p.stem: _read(p) for p in sorted((root / "repos").glob("*.toml"))}}
    for name in ("providers", "models", "policy"):
        _merge(cfg, _read(root / f"{name}.toml"))
    local = _local()
    policy = local.get("policy", {})
    if isinstance(policy, dict):
        for old, new in (("max_review_rounds", "review_rounds_max"),
                         ("retries_per_ticket", "retry_budget_per_ticket")):
            if old in policy:
                _check(new not in policy, f"policy.{new} (also set as {old})")
                policy[new] = policy.pop(old)
    _merge(cfg, local)
    _default_ah(cfg.get("clients"))
    _account_overrides(cfg.get("accounts"))
    validate(cfg)
    return cfg


def _default_ah(clients):
    if isinstance(clients, dict):
        clients.setdefault("ah", str(paths.ROOT / "bin/ah"))


def client_path(name: str, cfg: dict | None = None) -> str:
    """Absolute path of a configured client: the only way `ah` itself finds `hc`, `agy`, an
    agent client or `ah` (the agent's `PATH` is built from the same table).

    Without `cfg` only `[clients]` is read, so an unrelated problem in the rest of the
    configuration cannot stop `hc` calls in the middle of a wait or a cleanup."""
    if cfg is not None:
        clients = cfg["clients"]
    else:
        clients = _read(paths.CONFIG / "providers.toml").get("clients", {})
        local = _local().get("clients", {})
        _check(isinstance(clients, dict) and isinstance(local, dict), "clients")
        _merge(clients, local)
        _default_ah(clients)
        _clients(clients)
    location = clients.get(name)
    _check(isinstance(location, str), f"clients.{name}")
    path = Path(location).expanduser()
    if not path.is_absolute():
        raise ConfigError(f"{name}: executable path must be absolute")
    return str(path)


def _check(condition, where):
    if not condition:
        raise ConfigError(f"invalid or missing {where}")


def _fields(obj, where, required, optional=None):
    _check(isinstance(obj, dict), where)
    schema = {**required, **(optional or {})}
    for key in obj.keys() - schema.keys():
        raise ConfigError(f"unknown field {where}.{key}")
    for key, kind in schema.items():
        if key in required or key in obj:
            value = obj.get(key)
            types = kind if isinstance(kind, tuple) else (kind,)
            _check(type(value) in types and (kind != str or value.strip()), f"{where}.{key}")


_CONFIRMATIONS = {"use_balance_confirmed_off": "go", "fable_included_confirmed": "anthropic"}


def _account_overrides(accounts):
    _check(isinstance(accounts, dict), "accounts")
    for account in accounts.values():
        _check(isinstance(account, dict) and _CONFIRMATIONS.keys().isdisjoint(account),
               "account (owner confirmations belong in accounts.json)")
    path = paths.state_dir() / "accounts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except ValueError as exc:
        raise ConfigError(f"accounts.json is unreadable ({path}): fix it or restore the file; "
                          "nothing can start until it parses") from exc

    # W3 atomically replaces the whole file. Only project switch and confirmation
    # values, never billing rules, paths or account definitions.
    _check(isinstance(data, dict), "accounts.json")
    fields = {"enabled": bool, **dict.fromkeys(_CONFIRMATIONS, str)}
    metadata = {"updated_at": str, "verified_extra_usage_disabled": bool,
                **{f"{key}_note": str for key in _CONFIRMATIONS}}
    for name, entry in data.items():
        _check(name in accounts, "accounts.json account")
        _fields(entry, "accounts.json account", {}, fields | metadata)
        for key in fields.keys() & entry.keys():
            accounts[name][key] = entry[key]


def _strings(items, where, allow_empty=False):
    _check(isinstance(items, list) and (items or allow_empty)
           and all(isinstance(s, str) and s.strip() for s in items)
           and len(items) == len(set(items)), where)


# Invariants for the four supported subscription families.
_CLIENTS = {"anthropic": {"claude"}, "go": {"claude-go", "opencode"},
            "codex": {"codex"}, "google": {"agy"}}
_METERS = {"anthropic": "anthropic_oauth", "go": "go_usage",
           "codex": "codex_rollout", "google": "agy_usage"}
_BILLING = {"anthropic": {"extra_usage_enabled": False},
            "codex": {"has_credits": False},
            "go": {"opencode_require_model": True, "requires_owner_confirmation": "use_balance_off"},
            "google": {"useG1Credits": False, "forbidden_env": ["GEMINI_API_KEY"]}}


def _windows(provider):
    return {"5h", "week", "month"} if provider == "go" else {"5h", "week"}


def _until(table, where):
    _check(table["until"].endswith("Z"), where + ".until")
    try:
        datetime.fromisoformat(table["until"])
    except ValueError as exc:
        raise ConfigError(f"invalid {where}.until") from exc


def _account(name, a):
    where = f"accounts.{name}"
    _fields(a, where, dict(provider=str, enabled=bool, clients=list, windows=list,
                           meter=str, billing=dict),
            dict(claude_config_dir=str, boost=dict, last_good_meter=dict, paid_usage=dict)
            | dict.fromkeys(_CONFIRMATIONS, str))
    provider = a["provider"]
    _check(provider in _CLIENTS, where + ".provider")
    if "boost" in a:
        # A temporary, owner-approved cap for one subscription; it lapses by itself at `until`.
        _fields(a["boost"], where + ".boost", dict(cap_percent=int, until=str))
        _check(0 < a["boost"]["cap_percent"] < 100, where + ".boost.cap_percent")
        _until(a["boost"], where + ".boost")
    if "last_good_meter" in a:
        # After HTTP 429 a start may be decided from the last successful reading (budget.check).
        # Never for the company account: its paid usage must be read fresh before each start.
        _check(name == "anthropic-private", where + ".last_good_meter")
        _fields(a["last_good_meter"], where + ".last_good_meter", dict(max_age_minutes=int, until=str))
        _check(1 <= a["last_good_meter"]["max_age_minutes"] <= 15, where + ".last_good_meter.max_age_minutes")
        _until(a["last_good_meter"], where + ".last_good_meter")
    for key in _CONFIRMATIONS.keys() & a.keys():
        stamp = a[key]
        _check(provider == _CONFIRMATIONS[key] and stamp.endswith("Z"), f"{where}.{key}")
        try:
            datetime.fromisoformat(stamp)
        except ValueError as exc:
            raise ConfigError(f"invalid {where}.{key}") from exc
    if "paid_usage" in a:
        # The owner accepts that paid usage is switched on, as long as the spending stays at the ceiling.
        # Only the company account is always read fresh before a start (budget.check).
        _check(name == "anthropic-company", where + ".paid_usage")
        _fields(a["paid_usage"], where + ".paid_usage", dict(max_used_minor=int, currency=str, until=str))
        _until(a["paid_usage"], where + ".paid_usage")
        _check(a["paid_usage"]["max_used_minor"] >= 0 and a["paid_usage"]["currency"], where + ".paid_usage")
    _check(a["meter"] == _METERS[provider], where + ".meter")
    for key in ("clients", "windows"):
        _strings(a[key], where + "." + key)
    _check(set(a["clients"]) <= _CLIENTS[provider], where + ".clients")
    _check(set(a["windows"]) == _windows(provider), where + ".windows")
    guards = _BILLING[provider]
    _fields(a["billing"], where + ".billing", {k: type(v) for k, v in guards.items()})
    _check(a["billing"] == guards, where + ".billing")
    if "claude-go" in a["clients"] or name == "anthropic-company":
        _check("claude_config_dir" in a, where + ".claude_config_dir")
    if name == "anthropic-private":
        _check("claude_config_dir" not in a, where + ".claude_config_dir")


def _positive(value):
    return type(value) in (float, int) and 0 < value < math.inf


def _model(cfg, name, m):
    where = f"models.{name}"
    _fields(m, where, dict(provider=str, clients=list, efforts=list, effort_mode=str,
                           cost=dict, roles=list),
            dict(dominated=bool, peak=dict, requires_included_plan=bool,
                 required_window=str, escalation_only=bool))
    for key in ("roles", "efforts", "clients"):
        _strings(m[key], where + "." + key, allow_empty=key != "clients")
    _check(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name), where)
    _check(set(m["roles"]) <= cfg["profiles"].keys(), where + ".roles")
    provider = m["provider"]
    # The registry lists what a model supports; accounts decide which clients may be used
    # (opencode can be switched off per account), so one permitted client is enough.
    _check(set(m["clients"]) <= _CLIENTS.get(provider, set()), where + ".clients/provider")
    _check(any(a["provider"] == provider and set(m["clients"]) & set(a["clients"])
               for a in cfg["accounts"].values()), where + ".clients/provider")
    if provider == "anthropic" and name.startswith(("claude-fable", "fable")):
        _check(m.get("required_window") == "fable" and m.get("requires_included_plan"),
               where + ".fable sublimit")
    if provider == "go":
        _check(not name.lower().startswith(("claude", "opus", "sonnet", "haiku", "fable")), where)
    if provider == "google":
        _check(name.startswith("gemini-"), where)
    modes = {"anthropic": "flag", "go": "none", "codex": "config", "google": "suffix_or_flag"}
    mode = m["effort_mode"]
    _check(mode == modes[provider] or (provider == "google" and mode == "none"), where + ".effort_mode")
    levels = {"low", "medium", "high", "xhigh"}
    if provider in ("codex", "anthropic"):
        levels.add("max")
    if provider == "codex":
        levels.update(("ultra", "persistent"))
    _check(bool(m["efforts"]) == (mode != "none") and set(m["efforts"]) <= levels,
           where + ".efforts")
    if mode == "suffix_or_flag":
        _check(name.split("-")[-1] not in levels, where + " requires a base model ID")
    cost = m["cost"]
    value = cost.get("value")
    _fields(cost, where + ".cost", dict(source=str, unit=str, value=type(value)))
    _check(value == "unknown" or _positive(value) or
           (isinstance(value, list) and len(value) == 2 and all(map(_positive, value))
            and value[0] <= value[1]), where + ".cost.value")
    if "peak" in m:
        peak = m["peak"]
        _fields(peak, where + ".peak", dict(weekdays_utc=list, hours_utc=list, multiplier=int))
        _check(peak["multiplier"] > 1 and peak["weekdays_utc"] and peak["hours_utc"]
               and all(type(d) is int and 1 <= d <= 7 for d in peak["weekdays_utc"])
               and all(isinstance(h, list) and len(h) == 2 and all(type(i) is int for i in h)
                       and 0 <= h[0] < h[1] <= 24 for h in peak["hours_utc"]), where + ".peak")


def _choices(cfg, key, profile, choices):
    _check(isinstance(choices, list) and choices, key)
    for route in choices:
        _fields(route, key, dict(model=str), dict(effort=str, skip_peak=bool))
        try:
            name, effort = models.resolve(cfg, route["model"], route.get("effort"))
        except ValueError as exc:
            raise ConfigError(f"{key}: {exc}") from exc
        m = cfg["models"].get(name)
        _check(m and profile in m["roles"] and not m.get("dominated")
               and not m.get("escalation_only"), f"{key} model {name}")
        _check(effort is None or effort in m["efforts"], f"{key} effort for {name}")
        _check(not route.get("skip_peak") or "peak" in m, f"{key} peak for {name}")


def _budget(cfg):
    budget = cfg["budget"]
    _fields(budget, "budget", dict(default_reservation=dict, profile_factor=dict), dict(model_reservation=dict))
    defaults = budget["default_reservation"]
    _fields(defaults, "budget.default_reservation", dict.fromkeys(_CLIENTS, dict))
    for provider, points in defaults.items():
        where = "budget.default_reservation." + provider
        _check(points.keys() == _windows(provider), where)
        for window, value in points.items():
            _check(_positive(value) and value <= 100, f"{where}.{window}")
    for profile, factor in budget["profile_factor"].items():
        _check(profile in cfg["profiles"] and _positive(factor), f"budget.profile_factor.{profile}")
    for model, points in budget.get("model_reservation", {}).items():
        where = "budget.model_reservation." + model
        _check(model in cfg["models"] and isinstance(points, dict) and points, where)
        _check(points.keys() <= _windows(cfg["models"][model].get("provider")), where)
        for window, value in points.items():
            _check(_positive(value) and value <= 100, f"{where}.{window}")


def _clients(clients):
    _fields(clients, "clients", dict.fromkeys(("claude", "codex", "agy", "opencode", "ah", "hc", "gh"), str))
    for name, location in clients.items():
        _check(location.startswith(("/", "~/")) and ":" not in location, f"clients.{name}")
        if name in ("ah", "hc", "gh"):
            _check(Path(location).name == name, f"clients.{name}")


_COAUTHOR = re.compile(r"[^<>\r\n\x00]+ <[^<>\s@]+@[^<>\s@]+>")


def _commit(cfg):
    section = cfg.get("commit", {})
    _fields(section, "commit", {}, dict(coauthors=dict))
    for model, trailer in section.get("coauthors", {}).items():
        _check(model in cfg["models"], f"commit.coauthors.{model}")
        _check(isinstance(trailer, str) and _COAUTHOR.fullmatch(trailer),
               f"commit.coauthors.{model} (use \"Name <address>\")")


def _bridge(cfg):
    section = cfg.get("bridge")
    if section is None:
        return
    _fields(section, "bridge", {}, dict(
        linear_cli=str, linear_team=str, default_repo=str,
        repo_labels=dict, digest_hours=list))
    if "linear_cli" in section:
        path = section["linear_cli"]
        _check(path.startswith(("/", "~/")) and ":" not in path, "bridge.linear_cli")
    if "default_repo" in section:
        _check(section["default_repo"] in cfg["repos"], "bridge.default_repo")
    for label, repo in section.get("repo_labels", {}).items():
        _check(isinstance(label, str) and label.strip() and repo in cfg["repos"],
               f"bridge.repo_labels.{label}")
    if "digest_hours" in section:
        hours = section["digest_hours"]
        _check(bool(hours) and all(type(h) is int and 0 <= h <= 23 for h in hours)
               and len(hours) == len(set(hours)), "bridge.digest_hours")


def valid_preview_url(value):
    if not isinstance(value, str) or not re.fullmatch(r"https://[^\s\x00-\x1f\x7f<>\\]+", value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(parsed.hostname and parsed.username is None and parsed.port != 0 and "![" not in value)
    except ValueError:
        return False


def _pkg(cfg):
    section = cfg.get("pkg", {})
    _fields(section, "pkg", {}, dict(app_repo=str, app_script=str, lock_timeout=(int, float),
                                     smoke=bool, smoke_quit_after=int, preview_url=(str,)))
    if "app_repo" in section:
        _check(section["app_repo"] in cfg["repos"], "pkg.app_repo")
    if "app_script" in section:
        parts = section["app_script"].split("/")
        _check(not section["app_script"].startswith("/") and ".." not in parts and "\x00" not in section["app_script"],
               "pkg.app_script")
    if "lock_timeout" in section:
        _check(0 <= section["lock_timeout"] < math.inf, "pkg.lock_timeout")
    if "smoke_quit_after" in section:
        _check(1 <= section["smoke_quit_after"] <= 120, "pkg.smoke_quit_after")
    if "preview_url" in section:
        _check(section["preview_url"] == "" or valid_preview_url(section["preview_url"]),
               "pkg.preview_url")


def validate(cfg: dict) -> None:
    keys = "accounts clients models aliases policy budget profiles roles role_routes repos".split()
    _fields(cfg, "config", dict.fromkeys(keys, dict), dict(commit=dict, bridge=dict, pkg=dict))
    for key in keys:
        _check(cfg[key] or key == "role_routes", key)
    for name, a in cfg["accounts"].items():
        _account(name, a)
    _clients(cfg["clients"])
    for name, m in cfg["models"].items():
        _check(isinstance(m, dict), f"models.{name}")
    _budget(cfg)
    for name, m in cfg["models"].items():
        _model(cfg, name, m)
    _commit(cfg)
    _bridge(cfg)
    _pkg(cfg)
    for alias, name in cfg["aliases"].items():
        _check(isinstance(name, str) and name in cfg["models"] and alias not in cfg["models"],
               f"aliases.{alias}")
    policy = cfg["policy"]
    percentages = ["target_percent", "claude_owner_reserve_percent", "go_month_stop_percent"]
    _fields(policy, "policy", dict.fromkeys(percentages, int) | dict(
        pace_burst=(int, float), pace_relax_hours=(int, float), pace_timezone=str,
        codex_stale_margin=(int, float), confirmation_valid_days=int, agent_path=list,
        peak_lookahead_minutes=int, trash_retention_days=int, reports_root=str,
        disk_min_free_gb=int, notify_blocking_per_day=int, reported_terminal_grace_seconds=int,
        review_rounds_max=int, retry_budget_per_ticket=int, anthropic_only=list,
        go_forbid_claude=bool, agy_only_gemini=bool))
    for key in percentages:
        _check(0 < policy[key] <= 100, "policy." + key)
    _check(1 <= policy["pace_burst"] <= 10, "policy.pace_burst")
    _check(0 <= policy["codex_stale_margin"] <= 100, "policy.codex_stale_margin")
    _check(policy["confirmation_valid_days"] > 0, "policy.confirmation_valid_days")
    _check(policy["trash_retention_days"] > 0, "policy.trash_retention_days")
    _check(policy["reports_root"].startswith(("/", "~/")) and "\x00" not in policy["reports_root"],
           "policy.reports_root")
    _check(0 <= policy["peak_lookahead_minutes"] <= 240, "policy.peak_lookahead_minutes")
    try:
        ZoneInfo(policy["pace_timezone"])
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError("invalid or missing policy.pace_timezone") from None
    _strings(policy["agent_path"], "policy.agent_path")
    _check(all(p.startswith("/") for p in policy["agent_path"]), "policy.agent_path")
    _check(0 <= policy["pace_relax_hours"] < math.inf, "policy.pace_relax_hours")
    for key in ("disk_min_free_gb", "review_rounds_max"):
        _check(policy[key] > 0, "policy." + key)
    for key in ("notify_blocking_per_day", "retry_budget_per_ticket", "reported_terminal_grace_seconds"):
        _check(policy[key] >= 0, "policy." + key)
    _check(policy["go_forbid_claude"] and policy["agy_only_gemini"], "policy guards")
    _strings(policy["anthropic_only"], "policy.anthropic_only")
    _check(set(policy["anthropic_only"]) <= cfg["roles"].keys() | cfg["profiles"].keys(),
           "policy.anthropic_only")
    for role, profile in cfg["roles"].items():
        _check(isinstance(profile, str) and profile in cfg["profiles"], f"roles.{role}")
    for profile, choices in cfg["profiles"].items():
        _choices(cfg, "profiles." + profile, profile, choices)
    for role, choices in cfg["role_routes"].items():
        _check(role in cfg["roles"], "role_routes." + role)
        _choices(cfg, "role_routes." + role, cfg["roles"][role], choices)
    for role in cfg["roles"].keys() | cfg["profiles"].keys():
        _check(models.routes(cfg, role), f"no permitted route for {role}")
    for name, repo in cfg["repos"].items():
        where = "repos." + name
        _fields(repo, where, dict(checkout=str, protected=bool, worktree_base=str, github=str,
                gh_config_dir=str, node_bin=str, build_slots=int, writer_slots=int,
                submodules=bool, validation=list, qa=dict))
        _strings(repo["validation"], where + ".validation")
        _check(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo["github"]), where + ".github")
        for key in ("checkout", "worktree_base", "gh_config_dir", "node_bin"):
            _check(repo[key].startswith(("/", "~/")), f"{where}.{key}")
        _check(repo["protected"] and repo["build_slots"] > 0 and repo["writer_slots"] > 0, where)
        _fields(repo["qa"], where + ".qa", dict(require_unlocked_screen=bool, lock=str))
