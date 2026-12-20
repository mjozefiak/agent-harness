"""OpenCode Go usage meter reading 5h (rolling), week (weekly), and month (monthly)."""
from typing import Any

from .common import (
    Meter,
    MeterError,
    Window,
    format_iso_us,
    http_get_json,
    normalize_iso,
    parse_percent,
    read_keychain,
    utc_now,
)

GO_USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
GO_KEYCHAIN_SERVICE = "opencode-go"
# Cloudflare blocks default Python-urllib User-Agent with HTTP 403.
GO_USER_AGENT = "curl/8.7.1"
_WINDOW_MAP = (("rolling", "5h"), ("weekly", "week"), ("monthly", "month"))


def parse_response(data: dict[str, Any], *, read_at: str) -> Meter:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise MeterError("missing usage object in Go response")
    windows: dict[str, Window] = {}
    statuses: dict[str, str] = {}
    for api_key, win_name in _WINDOW_MAP:
        entry = usage.get(api_key)
        if not isinstance(entry, dict):
            raise MeterError(f"missing Go {api_key} window")
        pct = parse_percent(entry.get("percent"))
        if pct is None:
            raise MeterError(f"invalid Go {api_key} percent")
        resets = normalize_iso(entry.get("resetsAt"))
        if resets is None:
            raise MeterError(f"invalid Go {api_key} resetsAt")
        status = str(entry.get("status") or "").strip().lower()
        if not status:
            raise MeterError(f"missing Go {api_key} status")
        windows[win_name] = Window(used_percent=pct, resets_at=resets)
        statuses[win_name] = status

    rate_limited = any(s != "ok" for s in statuses.values())
    return Meter(
        windows=windows,
        source="go_usage",
        read_at=read_at,
        ok=True,
        error=None,
        meta={"statuses": statuses, "rate_limited": rate_limited},
    )


def read(*, service: str = GO_KEYCHAIN_SERVICE) -> Meter:
    now_iso = format_iso_us(utc_now())
    try:
        token = read_keychain(service)
        data = http_get_json(
            GO_USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": GO_USER_AGENT,
                "Accept": "application/json",
            },
        )
        return parse_response(data, read_at=now_iso)
    except MeterError as exc:
        meta: dict[str, Any] = {}
        if exc.http_status is not None:
            meta["http_status"] = exc.http_status
        return Meter(
            windows={},
            source="go_usage",
            read_at=now_iso,
            ok=False,
            error=str(exc),
            meta=meta,
        )
