"""Account toggles, legacy marker migration, and explicit billing confirmations.

State lives in `$AH_STATE_DIR/accounts.json` as a flat per-account JSON map:
    {
      "anthropic-company": {"enabled": false, "updated_at": "2026-12-20T20:30:00Z"},
      "go": {"use_balance_confirmed_off": "2026-12-20T20:30:00Z"}
    }
Writes are atomic (temp file + fsync + os.replace) under flock on `accounts.json.lock`.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from . import config, meters, paths
from .meters.common import format_iso, parse_iso, utc_now

ALIASES = {
    "stage24": "anthropic-company",
}

CONFIRMATION_FIELDS = {
    "use-balance-off": ("use_balance_confirmed_off", frozenset({"go"})),
    "use_balance_disabled": ("use_balance_confirmed_off", frozenset({"go"})),
    "use_balance_confirmed_off": ("use_balance_confirmed_off", frozenset({"go"})),
    "fable-included": ("fable_included_confirmed", frozenset({"anthropic-private", "anthropic-company"})),
    "fable_included": ("fable_included_confirmed", frozenset({"anthropic-private", "anthropic-company"})),
    "fable_included_confirmed": ("fable_included_confirmed", frozenset({"anthropic-private", "anthropic-company"})),
}


def accounts_file() -> Path:
    return paths.state_dir() / "accounts.json"


def lock_file() -> Path:
    return paths.state_dir() / "accounts.json.lock"


def resolve_name(name: str, cfg: dict[str, Any] | None = None) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("account name required")
    canonical = ALIASES.get(name.strip(), name.strip())
    loaded = cfg if cfg is not None else config.load()
    if canonical not in loaded["accounts"]:
        raise ValueError(f"unknown account: {name}")
    return canonical


def legacy_disable_markers(canonical: str) -> list[Path]:
    root = paths.state_dir()
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob(f"DISABLE-{canonical}*") if p.exists() or p.is_symlink())


def _normalize_store(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Support flat per-account map (canonical) as well as legacy nested shape."""
    if isinstance(raw.get("accounts"), dict) and set(raw.keys()) <= {"version", "accounts", "confirmations"}:
        result: dict[str, dict[str, Any]] = {}
        for acct, entry in raw["accounts"].items():
            if isinstance(entry, dict):
                result[acct] = dict(entry)
        if isinstance(raw.get("confirmations"), dict):
            for acct, confs in raw["confirmations"].items():
                if not isinstance(confs, dict):
                    continue
                target = result.setdefault(acct, {})
                for key, rec in confs.items():
                    if isinstance(rec, dict) and rec.get("confirmed") is True:
                        field_name = CONFIRMATION_FIELDS.get(key, (key, frozenset()))[0]
                        target[field_name] = rec.get("confirmed_at") or format_iso(utc_now())
        return result
    return {k: dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _read_store() -> dict[str, dict[str, Any]]:
    path = accounts_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"corrupt accounts state {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"corrupt accounts state {path}: expected JSON object")
    return _normalize_store(raw)


def _write_store_atomic(store: dict[str, dict[str, Any]]) -> None:
    root = paths.state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = accounts_file()
    payload = json.dumps(store, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".accounts-", suffix=".tmp", dir=root)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def _locked_store():
    root = paths.state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lpath = lock_file()
    with lpath.open("a+b") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            store = _read_store()
            yield store
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def is_enabled(name: str, cfg: dict[str, Any] | None = None) -> bool:
    loaded = cfg if cfg is not None else config.load()
    canonical = resolve_name(name, loaded)
    store = _read_store()
    entry = store.get(canonical)
    if isinstance(entry, dict) and isinstance(entry.get("enabled"), bool):
        return entry["enabled"]
    if legacy_disable_markers(canonical):
        return False
    return bool(loaded["accounts"][canonical]["enabled"])


def set_enabled(name: str, enabled: bool) -> None:
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a bool")
    cfg = config.load()
    canonical = resolve_name(name, cfg)
    verified_extra = False
    if canonical == "anthropic-company" and enabled:
        acct_cfg = cfg["accounts"][canonical]
        meter = meters.read_meter(acct_cfg)
        cfg_dir = acct_cfg.get("claude_config_dir", "~/.claude-accounts/stage24")
        needs_login = (
            meter.meta.get("http_status") == 401
            or (meter.error or "").startswith(("missing OAuth", "missing claudeAiOauth", "keychain entry"))
        )
        if needs_login:
            detail = "HTTP 401" if meter.meta.get("http_status") == 401 else meter.error
            raise ValueError(
                f"{canonical}: {detail} — zaloguj konto: "
                f"CLAUDE_CONFIG_DIR={cfg_dir} claude /login"
            )
        if not meter.ok:
            raise ValueError(
                f"{canonical}: odmowa włączenia — brak poprawnego odczytu na żywo ({meter.error})"
            )
        if (
            meter.meta.get("extra_usage_is_enabled") is not False
            or meter.meta.get("spend_enabled") is True
        ):
            raise ValueError(
                f"{canonical}: odmowa włączenia — extra_usage.is_enabled nie jest potwierdzone jako false "
                f"(extra_usage={meter.meta.get('extra_usage_is_enabled')}, spend={meter.meta.get('spend_enabled')}); "
                "wyłącz extra usage w claude.ai → Settings → Usage"
            )
        verified_extra = True

    with _locked_store() as store:
        record = dict(store.get(canonical, {}))
        record["enabled"] = enabled
        record["updated_at"] = format_iso(utc_now())
        if verified_extra:
            record["verified_extra_usage_disabled"] = True
        store[canonical] = record
        _write_store_atomic(store)


def _resolve_field(canonical: str, flag: str) -> str:
    spec = CONFIRMATION_FIELDS.get(flag)
    if spec is None:
        raise ValueError(f"unknown confirmation flag: {flag}")
    field_name, allowed_accounts = spec
    if canonical not in allowed_accounts:
        raise ValueError(f"confirmation {flag} is not applicable to {canonical}")
    return field_name


def _is_confirmed_value(value: Any) -> bool:
    if isinstance(value, str):
        return parse_iso(value) is not None
    if isinstance(value, dict):
        return value.get("confirmed") is True
    return False


def confirm(name: str, flag: str, confirmed: bool = True, *, note: str = "") -> None:
    if not isinstance(confirmed, bool):
        raise ValueError("confirmed must be a bool")
    cfg = config.load()
    canonical = resolve_name(name, cfg)
    field_name = _resolve_field(canonical, flag)
    with _locked_store() as store:
        record = dict(store.get(canonical, {}))
        if confirmed:
            record[field_name] = format_iso(utc_now())
            if note.strip():
                record[f"{field_name}_note"] = note.strip()
        else:
            record.pop(field_name, None)
            record.pop(f"{field_name}_note", None)
        if record:
            store[canonical] = record
        else:
            store.pop(canonical, None)
        _write_store_atomic(store)


def confirm_no_balance(name: str = "go", *, confirmed: bool = True, note: str = "") -> None:
    confirm(name, "use_balance_confirmed_off", confirmed, note=note)


def is_confirmed(name: str, flag: str, *, cfg: dict[str, Any] | None = None) -> bool:
    loaded = cfg if cfg is not None else config.load()
    canonical = resolve_name(name, loaded)
    field_name = _resolve_field(canonical, flag)
    # Check accounts.json first, then config overlay (once W1 merges accounts.json into config.load).
    store = _read_store()
    entry = store.get(canonical, {})
    if field_name in entry:
        return _is_confirmed_value(entry[field_name])
    acct_cfg = loaded["accounts"][canonical]
    if field_name in acct_cfg:
        return _is_confirmed_value(acct_cfg[field_name])
    return False


def confirmations(name: str, *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    loaded = cfg if cfg is not None else config.load()
    canonical = resolve_name(name, loaded)
    store = _read_store()
    entry = store.get(canonical, {})
    acct_cfg = loaded["accounts"][canonical]
    out: dict[str, Any] = {}
    for field_name in ("use_balance_confirmed_off", "fable_included_confirmed"):
        val = entry.get(field_name, acct_cfg.get(field_name))
        if _is_confirmed_value(val):
            out[field_name] = val
    return out


def status(name: str, *, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    loaded = cfg if cfg is not None else config.load()
    canonical = resolve_name(name, loaded)
    acct_cfg = loaded["accounts"][canonical]
    store = _read_store()
    entry = store.get(canonical, {})
    markers = [p.name for p in legacy_disable_markers(canonical)]
    if isinstance(entry.get("enabled"), bool):
        enabled = entry["enabled"]
        source = "accounts.json"
        updated_at = entry.get("updated_at")
    elif markers:
        enabled = False
        source = "legacy_marker"
        updated_at = None
    else:
        enabled = bool(acct_cfg["enabled"])
        source = "config"
        updated_at = None
    return {
        "account": canonical,
        "provider": acct_cfg["provider"],
        "enabled": enabled,
        "source": source,
        "default_enabled": bool(acct_cfg["enabled"]),
        "updated_at": updated_at,
        "legacy_markers": markers,
        "confirmations": confirmations(canonical, cfg=loaded),
    }


def _handle(args) -> int:
    if args.action == "on":
        set_enabled(args.name, True)
        canonical = resolve_name(args.name)
        print(f"{canonical}: on")
        return 0
    if args.action == "off":
        set_enabled(args.name, False)
        canonical = resolve_name(args.name)
        print(f"{canonical}: off")
        return 0
    if args.action == "confirm-no-balance":
        confirm_no_balance(args.name, confirmed=True, note=args.note)
        canonical = resolve_name(args.name)
        print(f"{canonical}: confirmed use_balance_confirmed_off")
        return 0
    if args.action == "unconfirm-no-balance":
        confirm_no_balance(args.name, confirmed=False)
        canonical = resolve_name(args.name)
        print(f"{canonical}: cleared use_balance_confirmed_off")
        return 0
    if args.action == "confirm":
        confirm(args.name, args.flag, True, note=args.note)
        canonical = resolve_name(args.name)
        print(f"{canonical}: confirmed {args.flag}")
        return 0
    if args.action == "unconfirm":
        confirm(args.name, args.flag, False)
        canonical = resolve_name(args.name)
        print(f"{canonical}: unconfirmed {args.flag}")
        return 0
    info = status(args.name)
    if args.json:
        print(json.dumps(info, indent=2, ensure_ascii=False))
    else:
        state_str = "on" if info["enabled"] else "off"
        print(f"account: {info['account']} ({info['provider']})")
        print(f"state: {state_str} (source={info['source']}, default={'on' if info['default_enabled'] else 'off'})")
        if info["updated_at"]:
            print(f"updated_at: {info['updated_at']}")
        if info["legacy_markers"]:
            print("legacy_markers: " + ", ".join(info["legacy_markers"]))
        for key, val in sorted(info["confirmations"].items()):
            print(f"confirmed: {key} at {val}")
    return 0


def register(subparsers) -> None:
    parser = subparsers.add_parser("account")
    parser.add_argument("name", help="account ID (e.g. anthropic-company, stage24, go)")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("on")
    sub.add_parser("off")
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    cnb = sub.add_parser("confirm-no-balance", help="confirm Go Use balance is off in Console")
    cnb.add_argument("--note", default="")
    sub.add_parser("unconfirm-no-balance", help="clear Go Use balance confirmation")
    cf = sub.add_parser("confirm")
    cf.add_argument("flag", choices=("use-balance-off", "fable-included"))
    cf.add_argument("--note", default="")
    uc = sub.add_parser("unconfirm")
    uc.add_argument("flag", choices=("use-balance-off", "fable-included"))
    parser.set_defaults(func=_handle)
