"""Cached quota readings across all configured accounts and `ah usage` CLI."""
from dataclasses import asdict
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from . import account, config, meters, pace, paths, state
from .meters.common import Meter, Window, format_iso_us, parse_iso, utc_now

__all__ = ["Window", "Meter", "read_all", "read_account", "register", "CACHE_TTL_SECONDS"]

CACHE_TTL_SECONDS = 60.0
# After HTTP 429 nobody asks this account again for a while: each new question prolongs the refusal.
REFUSAL_PAUSE = timedelta(minutes=5)
_WINDOW_DURATIONS = {
    "5h": 5 * 3600.0,
    "week": 7 * 86400.0,
    "fable": 7 * 86400.0,
    "month": 30 * 86400.0,
}


def cache_file() -> Path:
    return paths.state_dir() / "usage-cache.json"


def _lock_file() -> Path:
    return paths.state_dir() / "usage-cache.lock"


def _unstarted(obj: dict[str, Any], window_name: str, window: dict[str, Any]) -> bool:
    """The one cached window that may lack a reset time (see `meters.anthropic`)."""
    return (obj.get("source") == "anthropic_oauth" and window_name == "5h" and window.get("used_percent") == 0
            and "resets_at" in window and window["resets_at"] is None)


def _deserialize_meter(obj: Any) -> Meter | None:
    if not isinstance(obj, dict):
        return None
    raw_windows = obj.get("windows")
    if not isinstance(raw_windows, dict):
        return None
    windows: dict[str, Window] = {}
    for key, w in raw_windows.items():
        if not isinstance(w, dict):
            return None
        pct = w.get("used_percent")
        resets = w.get("resets_at")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            return None
        if not isinstance(resets, str) and not _unstarted(obj, key, w):
            return None
        windows[str(key)] = Window(used_percent=float(pct), resets_at=resets)
    source = obj.get("source")
    read_at = obj.get("read_at")
    ok = obj.get("ok")
    error = obj.get("error")
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
    if not isinstance(source, str) or not isinstance(read_at, str) or not isinstance(ok, bool):
        return None
    if error is not None and not isinstance(error, str):
        return None
    return Meter(windows=windows, source=source, read_at=read_at, ok=ok, error=error, meta=dict(meta))


def _load_cache() -> dict[str, Any]:
    path = cache_file()
    if not path.is_file():
        return {"version": 1, "accounts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "accounts": {}}
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        return {"version": 1, "accounts": {}}
    return data


def _good_entry(entry: Any) -> dict[str, Any] | None:
    """The entry's own reading when it succeeded, otherwise the one kept beside its refusal."""
    if not isinstance(entry, dict):
        return None
    for item in (entry, entry.get("last_good")):
        meter = _deserialize_meter(item.get("meter")) if isinstance(item, dict) else None
        if meter is not None and meter.ok:
            return {"cached_at": item.get("cached_at"), "meter": item["meter"]}
    return None


def last_good(acct_name: str) -> tuple[datetime, Meter] | None:
    """When the account's last successful reading was asked for, and the reading, whatever its age."""
    entry = _good_entry(_load_cache()["accounts"].get(acct_name))
    asked = parse_iso(entry["cached_at"]) if entry else None
    return (asked, _deserialize_meter(entry["meter"])) if asked is not None else None


def _save_cache_entries(entries: dict[str, tuple[str, Meter]]) -> None:
    if not entries:
        return
    root = paths.state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = _lock_file()
    with lock_path.open("a+b") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            cache = _load_cache()
            accounts = dict(cache.get("accounts", {}))
            for acct_name, (cached_at, meter) in entries.items():
                # A reading asked for earlier must not hide a newer one, above all a refusal.
                asked = parse_iso(cached_at)

                def newer(entry):
                    at = parse_iso((entry or {}).get("cached_at"))
                    return at is not None and asked is not None and asked < at <= utc_now()

                old = accounts.get(acct_name)
                new = {"cached_at": cached_at, "meter": asdict(meter)}
                good = _good_entry(old)
                if meter.ok and not newer(good):
                    good = new
                entry = {key: value for key, value in (old if newer(old) else new).items() if key != "last_good"}
                # A refusal keeps the last successful reading beside it (see `last_good`).
                if good is not None and _good_entry(entry) is None:
                    entry["last_good"] = good
                accounts[acct_name] = entry
            payload = json.dumps({"version": 1, "accounts": accounts}, indent=2, ensure_ascii=False) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=".usage-cache-", suffix=".tmp", dir=root)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, cache_file())
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _cache_hit(
    cache: dict[str, Any],
    acct_name: str,
    now_dt: datetime,
    ttl: float,
    *,
    min_fresh_after: datetime | None = None,
) -> Meter | None:
    entry = cache.get("accounts", {}).get(acct_name)
    if not isinstance(entry, dict):
        return None
    cached_dt = parse_iso(entry.get("cached_at"))
    if cached_dt is None:
        return None
    age = (now_dt - cached_dt).total_seconds()
    if age < 0 or age >= ttl:
        return None
    if min_fresh_after is not None and cached_dt <= min_fresh_after:
        return None
    meter = _deserialize_meter(entry.get("meter"))
    if meter is None or not meter.ok:
        return None
    if min_fresh_after is not None:
        sample_dt = parse_iso(meter.read_at)
        if sample_dt is None or sample_dt <= min_fresh_after:
            return None
    # Refresh Codex sample age relative to current wall clock without changing read_at.
    if meter.source == "codex_rollout":
        sample_dt = parse_iso(meter.read_at)
        if sample_dt is not None:
            meter.meta["age_seconds"] = max(0, int((now_dt - sample_dt).total_seconds()))
    return meter


def _read_live(acct_name: str, acct_cfg: dict[str, Any]) -> Meter:
    """Read the meter unless it refused moments ago, and share the answer at once."""
    entry = _load_cache().get("accounts", {}).get(acct_name)
    asked = utc_now()
    if isinstance(entry, dict):
        refused, at = _deserialize_meter(entry.get("meter")), parse_iso(entry.get("cached_at"))
        if (refused is not None and not refused.ok and refused.error == "HTTP 429"
                and at is not None and timedelta(0) <= asked - at < REFUSAL_PAUSE):
            again = (at + REFUSAL_PAUSE).astimezone().strftime("%H:%M:%S")
            refused.error = f"HTTP 429, not asked again before {again}"
            return refused
    meter = meters.read_meter(acct_cfg)
    if meter.ok or meter.error == "HTTP 429":
        _save_cache_entries({acct_name: (format_iso_us(asked), meter)})
    return meter


def read_account(
    name: str,
    *,
    fresh: bool = False,
    cfg: dict[str, Any] | None = None,
    allow_disabled: bool = False,
    ttl: float = CACHE_TTL_SECONDS,
    now: datetime | None = None,
    min_fresh_after: datetime | None = None,
) -> Meter:
    loaded = cfg if cfg is not None else config.load()
    canonical = account.resolve_name(name, loaded)
    acct_cfg = loaded["accounts"][canonical]
    now_dt = now or utc_now()
    now_iso = format_iso_us(now_dt)

    if not allow_disabled and not account.is_enabled(canonical, loaded):
        return Meter(
            windows={},
            source=acct_cfg["meter"],
            read_at=now_iso,
            ok=False,
            error="account disabled",
            meta={"disabled": True},
        )

    if not fresh:
        cached = _cache_hit(_load_cache(), canonical, now_dt, ttl, min_fresh_after=min_fresh_after)
        if cached is not None:
            return cached

    return _read_live(canonical, acct_cfg)


def read_all(
    fresh: bool = False,
    *,
    cfg: dict[str, Any] | None = None,
    ttl: float = CACHE_TTL_SECONDS,
    now: datetime | None = None,
) -> dict[str, Meter]:
    loaded = cfg if cfg is not None else config.load()
    now_dt = now or utc_now()
    now_iso = format_iso_us(now_dt)
    cache = {} if fresh else _load_cache()
    result: dict[str, Meter] = {}

    for acct_name, acct_cfg in loaded["accounts"].items():
        if not account.is_enabled(acct_name, loaded):
            result[acct_name] = Meter(
                windows={},
                source=acct_cfg["meter"],
                read_at=now_iso,
                ok=False,
                error="account disabled",
                meta={"disabled": True},
            )
            continue
        if not fresh:
            cached = _cache_hit(cache, acct_name, now_dt, ttl)
            if cached is not None:
                result[acct_name] = cached
                continue
        result[acct_name] = _read_live(acct_name, acct_cfg)

    return result


def _window_cap(policy: dict[str, Any], provider: str, window_name: str) -> float:
    target = float(policy["target_percent"])
    if provider == "anthropic" and window_name in ("5h", "week"):
        return min(target, 100.0 - float(policy["claude_owner_reserve_percent"]))
    if provider == "go" and window_name == "month":
        return float(policy["go_month_stop_percent"])
    return target


def _projected_to_reset(window_name: str, win: Window, now_dt: datetime) -> str:
    duration = _WINDOW_DURATIONS.get(window_name)
    resets_dt = parse_iso(win.resets_at)
    if duration is None or resets_dt is None:
        return "-"
    remaining = (resets_dt - now_dt).total_seconds()
    if remaining <= 0:
        return f"{win.used_percent:.1f}%"
    elapsed = duration - remaining
    if elapsed < 300.0:
        return "-"
    frac = min(1.0, elapsed / duration)
    proj = win.used_percent / frac
    return f"{min(proj, 999.0):.0f}%"


def _format_age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    return f"{hours}h{mins:02d}m"


def _meter_notes(acct_name: str, meter: Meter, win_name: str | None) -> str:
    if not meter.ok:
        return meter.error or "error"
    parts: list[str] = []
    if meter.source == "anthropic_oauth":
        extra = meter.meta.get("extra_usage_is_enabled")
        parts.append(f"extra_usage={'off' if extra is False else extra}")
        if win_name == "fable" and meter.meta.get("fable_allowance_percent") is not None:
            parts.append(f"sublimit={meter.meta['fable_allowance_percent']:.0f}%wk")
    elif meter.source == "codex_rollout":
        if win_name in meter.meta.get("stale_reset", ()):
            parts.append("stale: refresh")
        age = meter.meta.get("age_seconds")
        if isinstance(age, (int, float)):
            parts.append(f"age={_format_age(int(age))}")
        hc = meter.meta.get("has_credits")
        parts.append(f"credits={'no' if hc is False else hc}")
        if meter.meta.get("rate_limit_reached_type"):
            parts.append(f"reached={meter.meta['rate_limit_reached_type']}")
    elif meter.source == "go_usage":
        statuses = meter.meta.get("statuses") or {}
        if win_name and win_name in statuses:
            parts.append(f"status={statuses[win_name]}")
    elif meter.source == "agy_usage":
        parts.append("gemini-only")
    return " ".join(parts) or "-"


def _handle(args) -> int:
    cfg = config.load()
    readings = read_all(fresh=args.fresh, cfg=cfg)
    now_dt = utc_now()
    readings = pace.record_day_start(readings, cfg["policy"], now_dt)
    if args.json:
        payload = {name: asdict(m) for name, m in readings.items()}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    has_db = paths.database().is_file()
    print("ACCOUNT\tWINDOW\tUSED%\tCAP%\tHELD%\tPROJ_RESET\tRESETS_AT\tNOTES")
    for acct_name, meter in readings.items():
        acct_cfg = cfg["accounts"][acct_name]
        provider = acct_cfg["provider"]
        if not meter.ok:
            print(acct_name, "-", "-", "-", "-", "-", "-", _meter_notes(acct_name, meter, None), sep="\t")
            continue
        holds_by_win: dict[str, float] = {}
        if has_db:
            for row in state.active_reservations(provider, acct_name):
                w = row["window"]
                holds_by_win[w] = holds_by_win.get(w, 0.0) + float(row["points"])
        order = list(acct_cfg["windows"]) + [w for w in meter.windows if w not in acct_cfg["windows"]]
        for win_name in order:
            win = meter.windows.get(win_name)
            if win is None:
                print(acct_name, win_name, "MISSING", "-", "-", "-", "-", "missing window", sep="\t")
                continue
            cap = _window_cap(cfg["policy"], provider, win_name)
            boost = acct_cfg.get("boost")
            if boost and utc_now() < parse_iso(boost["until"]):
                cap = boost["cap_percent"]
            held = holds_by_win.get(win_name, 0.0)
            proj = _projected_to_reset(win_name, win, now_dt)
            print(
                acct_name,
                win_name,
                f"{win.used_percent:.1f}%",
                f"{cap:.0f}%",
                f"{held:.1f}%",
                proj,
                win.resets_at or "-",
                _meter_notes(acct_name, meter, win_name),
                sep="\t",
            )
    return 0


def register(subparsers) -> None:
    parser = subparsers.add_parser("usage")
    parser.add_argument("--json", action="store_true", help="output readings as JSON")
    parser.add_argument("--fresh", action="store_true", help="bypass usage cache")
    parser.set_defaults(func=_handle)
