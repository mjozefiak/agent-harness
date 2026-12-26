"""Anthropic OAuth usage meter (private and company accounts).

Note: api.anthropic.com/api/oauth/usage is an undocumented Claude Code endpoint
requiring a claude-cli User-Agent and oauth-2025-04-20 beta header.
"""
import hashlib
import json
from pathlib import Path
from typing import Any
import unicodedata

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

# Full endpoint without skip_spend=1 so extra_usage, spend and limits[] are returned.
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USER_AGENT = "claude-cli/2.1.353 (external, cli)"
ANTHROPIC_BETA = "oauth-2025-04-20"


def credential_service(claude_config_dir: str | None) -> str:
    if not claude_config_dir:
        return "Claude Code-credentials"
    expanded = str(Path(claude_config_dir).expanduser())
    normalized = unicodedata.normalize("NFC", expanded)
    suffix = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{suffix}"


def _extract_token(raw_secret: str) -> str:
    try:
        payload = json.loads(raw_secret)
    except ValueError as exc:
        raise MeterError("invalid keychain credential JSON") from exc
    if not isinstance(payload, dict):
        raise MeterError("invalid keychain credential structure")
    oauth = payload.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        raise MeterError("missing claudeAiOauth credential")
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        raise MeterError("missing OAuth accessToken")
    return token.strip()


def _parse_window(obj: Any, name: str) -> Window:
    if not isinstance(obj, dict):
        raise MeterError(f"missing {name} window")
    raw_pct = obj.get("utilization")
    if raw_pct is None:
        raw_pct = obj.get("utilization_precise")
    pct = parse_percent(raw_pct)
    if pct is None:
        raise MeterError(f"missing or invalid {name} utilization")
    # Until somebody uses the account, the five-hour window has not started and has no reset time: the
    # endpoint sends exactly utilization 0 with resets_at null. Anything else without one is a read error.
    if (name == "five_hour" and obj.get("utilization") == 0 and obj.get("utilization_precise") in (0, None) and obj.get("utilization_precise") is not False
            and "resets_at" in obj and obj["resets_at"] is None):
        return Window(used_percent=0.0, resets_at=None)
    resets = normalize_iso(obj.get("resets_at"))
    if resets is None:
        raise MeterError(f"missing or invalid {name} resets_at")
    return Window(used_percent=pct, resets_at=resets)


def _extract_fable(data: dict[str, Any], fallback_reset: str) -> tuple[Window | None, float | None]:
    limits = data.get("limits")
    if not isinstance(limits, list):
        return None, None
    shares_by_idx: dict[int, dict[str, Any]] = {}
    shares = data.get("weekly_scoped_shares")
    if isinstance(shares, list):
        for item in shares:
            if isinstance(item, dict) and isinstance(item.get("limit_index"), int):
                shares_by_idx[item["limit_index"]] = item
    for idx, entry in enumerate(limits):
        if not isinstance(entry, dict):
            continue
        scope_key = str(entry.get("scope_key") or "").lower()
        scope = entry.get("scope") if isinstance(entry.get("scope"), dict) else {}
        model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
        display = str(model.get("display_name") or "").lower()
        if scope_key != "fable" and display != "fable":
            continue
        raw_pct = entry.get("percent")
        if raw_pct is None:
            raw_pct = entry.get("percent_precise")
        pct = parse_percent(raw_pct)
        if pct is None:
            continue
        resets = normalize_iso(entry.get("resets_at")) or fallback_reset
        share = shares_by_idx.get(idx, {})
        allowance = share.get("allowance_percent_of_weekly")
        if isinstance(allowance, bool) or not isinstance(allowance, (int, float)):
            allowance = None
        return Window(used_percent=pct, resets_at=resets), (float(allowance) if allowance is not None else None)
    return None, None


def parse_response(data: dict[str, Any], *, read_at: str) -> Meter:
    windows: dict[str, Window] = {}
    # Both 5h and 7d are strictly required — missing seven_day is a read error, NEVER 0.
    windows["5h"] = _parse_window(data.get("five_hour"), "five_hour")
    windows["week"] = _parse_window(data.get("seven_day"), "seven_day")

    fable_window, fable_allowance = _extract_fable(data, windows["week"].resets_at)
    if fable_window is not None:
        windows["fable"] = fable_window

    extra_usage = data.get("extra_usage")
    extra_enabled: bool | None = None
    credits_can_pay: str | None = None
    if isinstance(extra_usage, dict) and isinstance(extra_usage.get("is_enabled"), bool):
        extra_enabled = extra_usage["is_enabled"]
    if isinstance(extra_usage, dict) and isinstance(extra_usage.get("credits_can_pay"), str):
        credits_can_pay = extra_usage["credits_can_pay"]

    spend = data.get("spend")
    spend_enabled: bool | None = None
    spend_can_toggle: bool | None = None
    spend_can_purchase: bool | None = None
    if isinstance(spend, dict):
        if isinstance(spend.get("enabled"), bool):
            spend_enabled = spend["enabled"]
        if isinstance(spend.get("can_toggle"), bool):
            spend_can_toggle = spend["can_toggle"]
        if isinstance(spend.get("can_purchase_credits"), bool):
            spend_can_purchase = spend["can_purchase_credits"]

    meta: dict[str, Any] = {
        "extra_usage_is_enabled": extra_enabled,
        "spend_enabled": spend_enabled,
    }
    used = spend.get("used") if isinstance(spend, dict) else None
    if (isinstance(used, dict) and type(used.get("amount_minor")) is int
            and isinstance(used.get("currency"), str)):
        meta["spend_used_minor"] = used["amount_minor"]
        meta["spend_currency"] = used["currency"]
    if credits_can_pay is not None:
        meta["credits_can_pay"] = credits_can_pay
    if spend_can_toggle is not None:
        meta["spend_can_toggle"] = spend_can_toggle
    if spend_can_purchase is not None:
        meta["spend_can_purchase_credits"] = spend_can_purchase
    if fable_allowance is not None:
        meta["fable_allowance_percent"] = fable_allowance
    return Meter(
        windows=windows,
        source="anthropic_oauth",
        read_at=read_at,
        ok=True,
        error=None,
        meta=meta,
    )


def read(claude_config_dir: str | None = None) -> Meter:
    now_iso = format_iso_us(utc_now())
    try:
        service = credential_service(claude_config_dir)
        token = _extract_token(read_keychain(service))
        data = http_get_json(
            USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": USER_AGENT,
                "anthropic-beta": ANTHROPIC_BETA,
            },
        )
        return parse_response(data, read_at=now_iso)
    except MeterError as exc:
        meta: dict[str, Any] = {}
        if exc.http_status is not None:
            meta["http_status"] = exc.http_status
        return Meter(
            windows={},
            source="anthropic_oauth",
            read_at=now_iso,
            ok=False,
            error=str(exc),
            meta=meta,
        )
