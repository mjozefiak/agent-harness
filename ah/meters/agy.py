"""Antigravity (agy) usage meter reading only the Gemini Models quota group."""
import json
import subprocess
from typing import Any

from .. import config
from .common import (
    Meter,
    MeterError,
    Window,
    format_iso_us,
    normalize_iso,
    parse_percent,
    utc_now,
)

GEMINI_GROUP_NAME = "Gemini Models"
_WINDOW_MAP = {"5h": "5h", "weekly": "week"}


def parse_response(data: dict[str, Any], *, read_at: str) -> Meter:
    command = data.get("command")
    if not isinstance(command, dict):
        raise MeterError("missing command object in agy usage output")
    inner = command.get("data")
    if not isinstance(inner, dict):
        raise MeterError("missing command.data in agy usage output")
    groups = inner.get("groups")
    if not isinstance(groups, list):
        raise MeterError("missing groups in agy usage output")

    gemini_group = None
    for group in groups:
        if isinstance(group, dict) and group.get("name") == GEMINI_GROUP_NAME:
            gemini_group = group
            break
    if gemini_group is None:
        raise MeterError("Gemini Models group not found in agy usage output")

    buckets = gemini_group.get("buckets")
    if not isinstance(buckets, list):
        raise MeterError("Gemini Models buckets missing")

    windows: dict[str, Window] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        win_key = _WINDOW_MAP.get(str(bucket.get("window") or "").lower())
        if not win_key:
            continue
        remaining = bucket.get("remaining_fraction")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            raise MeterError(f"invalid remaining_fraction for {win_key}")
        rem = float(remaining)
        if not (-1e-6 <= rem <= 1.0 + 1e-6):
            raise MeterError(f"remaining_fraction out of range for {win_key}")
        used = parse_percent(100.0 * (1.0 - rem))
        if used is None:
            raise MeterError(f"invalid used_percent for {win_key}")
        resets = normalize_iso(bucket.get("reset_time")) or ""
        windows[win_key] = Window(used_percent=used, resets_at=resets)

    if "5h" not in windows or "week" not in windows:
        raise MeterError("Gemini Models missing required 5h or week bucket")

    return Meter(
        windows=windows,
        source="agy_usage",
        read_at=read_at,
        ok=True,
        error=None,
        meta={"group": GEMINI_GROUP_NAME},
    )


def _decode_agy_json(stdout: str, stderr: str) -> dict[str, Any]:
    for text in (stdout, stderr):
        candidate = (text or "").strip()
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            # Handle any leading diagnostic lines before JSON object.
            brace = candidate.find("{")
            if brace != -1:
                try:
                    obj = json.loads(candidate[brace:])
                    if isinstance(obj, dict):
                        return obj
                except ValueError:
                    pass
    raise MeterError("invalid JSON from agy usage --json")


def read(*, timeout: float = 25.0) -> Meter:
    now_iso = format_iso_us(utc_now())
    try:
        # The configured agy, not whichever one the caller's PATH has (launchd's PATH has none).
        proc = subprocess.run(
            [config.client_path("agy"), "usage", "--json"],
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return Meter(windows={}, source="agy_usage", read_at=now_iso, ok=False, error="agy usage timed out")
    except (OSError, ValueError) as exc:
        return Meter(
            windows={},
            source="agy_usage",
            read_at=now_iso,
            ok=False,
            error=f"agy unavailable ({type(exc).__name__})",
        )
    if proc.returncode != 0:
        return Meter(
            windows={},
            source="agy_usage",
            read_at=now_iso,
            ok=False,
            error=f"agy usage failed (exit {proc.returncode})",
        )
    try:
        data = _decode_agy_json(proc.stdout, proc.stderr)
        return parse_response(data, read_at=now_iso)
    except MeterError as exc:
        return Meter(windows={}, source="agy_usage", read_at=now_iso, ok=False, error=str(exc))
