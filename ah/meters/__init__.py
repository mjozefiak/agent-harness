"""Quota meter dispatcher for all supported subscription families."""
from typing import Any

from . import agy, anthropic, codex, go
from .common import Meter, MeterError, Window, format_iso_us, utc_now

__all__ = ["Meter", "MeterError", "Window", "read_meter", "anthropic", "codex", "agy", "go"]


def read_meter(account_cfg: dict[str, Any]) -> Meter:
    meter_kind = account_cfg.get("meter")
    if meter_kind == "anthropic_oauth":
        return anthropic.read(account_cfg.get("claude_config_dir"))
    if meter_kind == "codex_rollout":
        return codex.read()
    if meter_kind == "agy_usage":
        return agy.read()
    if meter_kind == "go_usage":
        return go.read()
    return Meter(
        windows={},
        source=str(meter_kind or "unknown"),
        read_at=format_iso_us(utc_now()),
        ok=False,
        error=f"unsupported meter: {meter_kind}",
    )
