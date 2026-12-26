"""Shared types and sanitized I/O helpers for quota meters. No I/O at import time."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import subprocess
from typing import Any
import urllib.error
import urllib.request


@dataclass
class Window:
    used_percent: float
    resets_at: str | None  # None only for an Anthropic five-hour window that has not started (0%).


@dataclass
class Meter:
    windows: dict[str, Window]
    source: str
    read_at: str
    ok: bool
    error: str | None
    meta: dict[str, Any] = field(default_factory=dict)


class MeterError(ValueError):
    """Sanitized error from a meter read; never contains credentials."""

    def __init__(self, message: str, *, http_status: int | None = None):
        super().__init__(message)
        self.http_status = http_status


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def format_iso_us(dt: datetime) -> str:
    """Like format_iso but keeps microseconds: reading times are compared with reservation releases."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return None
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_iso(value: Any) -> str | None:
    dt = parse_iso(value)
    return format_iso(dt) if dt is not None else None


def parse_percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    if -1e-6 <= num < 0.0:
        num = 0.0
    elif 100.0 < num <= 100.0 + 1e-6:
        num = 100.0
    if not (0.0 <= num <= 100.0):
        return None
    return round(num, 4)


def read_keychain(service: str, *, timeout: float = 15.0) -> str:
    """Read a macOS Keychain generic password without exposing secret content in errors."""
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise MeterError("keychain lookup timed out") from exc
    except OSError as exc:
        raise MeterError(f"keychain lookup unavailable ({type(exc).__name__})") from exc
    if proc.returncode != 0:
        raise MeterError(f"keychain entry missing ({service})")
    secret = proc.stdout.strip()
    if not secret:
        raise MeterError(f"keychain entry empty ({service})")
    return secret


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it would forward the Authorization header to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get_json(url: str, headers: dict[str, str], *, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch JSON over HTTPS, translating errors into sanitized MeterError."""
    request = urllib.request.Request(url, headers=headers)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise MeterError(f"HTTP {exc.code}", http_status=exc.code) from exc
    except urllib.error.URLError as exc:
        reason = type(exc.reason).__name__ if exc.reason else "URLError"
        raise MeterError(f"network error ({reason})") from exc
    except (OSError, TimeoutError) as exc:
        raise MeterError(f"network error ({type(exc).__name__})") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise MeterError("invalid JSON response") from exc
    if not isinstance(data, dict):
        raise MeterError("unexpected non-object JSON response")
    return data
