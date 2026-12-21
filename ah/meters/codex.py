"""Codex rollout meter reading latest rate_limits by event timestamp across all files."""
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any

from .common import (
    Meter,
    MeterError,
    Window,
    format_iso_us,
    normalize_iso,
    parse_iso,
    parse_percent,
    utc_now,
)


def default_sessions_dir() -> Path:
    override = os.environ.get("AH_CODEX_SESSIONS_DIR")
    if override:
        return Path(override).expanduser()
    return Path("~/.codex/sessions").expanduser()


def _parse_codex_windows(rate_limits: dict[str, Any]) -> dict[str, Window]:
    windows: dict[str, Window] = {}
    for key, default_name in (("primary", "5h"), ("secondary", "week")):
        bucket = rate_limits.get(key)
        if not isinstance(bucket, dict):
            continue
        pct = parse_percent(bucket.get("used_percent"))
        resets = normalize_iso(bucket.get("resets_at"))
        if pct is None or resets is None:
            continue
        win_min = bucket.get("window_minutes")
        if win_min == 300:
            name = "5h"
        elif win_min == 10080:
            name = "week"
        else:
            name = default_name
        windows[name] = Window(used_percent=pct, resets_at=resets)
    if "5h" not in windows or "week" not in windows:
        raise MeterError("codex rate_limits missing 5h or week window")
    return windows


def read(sessions_dir: Path | None = None, *, now: datetime | None = None) -> Meter:
    now_dt = now or utc_now()
    now_iso = format_iso_us(now_dt)
    root = sessions_dir if sessions_dir is not None else default_sessions_dir()
    if not root.is_dir():
        return Meter(
            windows={},
            source="codex_rollout",
            read_at=now_iso,
            ok=False,
            error="codex sessions directory not found",
        )

    best_dt: datetime | None = None
    best_limits: dict[str, Any] | None = None
    best_file: str | None = None

    for path in root.rglob("rollout-*.jsonl"):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                for raw_line in fh:
                    if b"rate_limits" not in raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    payload = obj.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    rate_limits = payload.get("rate_limits")
                    if not isinstance(rate_limits, dict):
                        continue
                    ts = parse_iso(obj.get("timestamp"))
                    if ts is None:
                        continue
                    if best_dt is None or ts > best_dt:
                        best_dt = ts
                        best_limits = rate_limits
                        best_file = path.name
        except OSError:
            continue

    if best_dt is None or best_limits is None:
        return Meter(
            windows={},
            source="codex_rollout",
            read_at=now_iso,
            ok=False,
            error="no codex rollout rate_limits found",
        )

    event_iso = format_iso_us(best_dt)
    age_seconds = max(0, int((now_dt - best_dt).total_seconds()))
    try:
        windows = _parse_codex_windows(best_limits)
    except MeterError as exc:
        return Meter(
            windows={},
            source="codex_rollout",
            read_at=event_iso,
            ok=False,
            error=str(exc),
            meta={"age_seconds": age_seconds, "source_file": best_file},
        )

    credits = best_limits.get("credits") if isinstance(best_limits.get("credits"), dict) else {}
    has_credits = credits.get("has_credits") if isinstance(credits.get("has_credits"), bool) else None
    unlimited = credits.get("unlimited") if isinstance(credits.get("unlimited"), bool) else None
    balance = credits.get("balance")
    reached = best_limits.get("rate_limit_reached_type")
    limited = None
    if reached in ("primary", "secondary"):
        minutes = best_limits[reached].get("window_minutes")
        limited = "5h" if minutes == 300 else "week" if minutes == 10080 else None
    meta: dict[str, Any] = {
        "limited_window": limited,
        "has_credits": has_credits,
        "unlimited": unlimited,
        "balance": balance,
        "plan_type": best_limits.get("plan_type"),
        "rate_limit_reached_type": reached,
        "age_seconds": age_seconds,
        "source_file": best_file,
    }
    return Meter(
        windows=windows,
        source="codex_rollout",
        read_at=event_iso,
        ok=True,
        error=None,
        meta=meta,
    )
