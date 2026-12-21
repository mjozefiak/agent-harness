"""Daily pace allowance for weekly and monthly quota windows.

Each local day (Europe/Warsaw by default) starts with a snapshot of `used_at_day_start`
per account and window. The day's allowance is what is left under the window cap spread
over the days to its reset; one day may burst to `pace_burst` times that. Five-hour
windows are not paced, and neither is the last stretch before a reset.
"""
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import state
from .meters.common import Meter, Window, format_iso, parse_iso

PACED_WINDOWS = ("week", "fable", "month")
DEFAULT_ZONE = "Europe/Warsaw"


def _zone(policy):
    return ZoneInfo(policy.get("pace_timezone", DEFAULT_ZONE))


def local_day(now: datetime, policy) -> str:
    return now.astimezone(_zone(policy)).date().isoformat()


def next_day_start(now: datetime, policy) -> datetime:
    zone = _zone(policy)
    local = now.astimezone(zone)
    # Midnight of the next local date; wall-clock arithmetic is DST-safe through ZoneInfo.
    tomorrow = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    return tomorrow.astimezone(now.tzinfo)


def used_at_day_start(account, window, used, resets_at, now, policy) -> float:
    return state.day_start_snapshot(account, window, local_day(now, policy), float(used), resets_at)


def allowance(cap: float, used_start: float, resets_at, now: datetime) -> float:
    """Points per day still available under `cap` when the day started."""
    reset = parse_iso(resets_at)
    days = max(1.0, (reset - now).total_seconds() / 86400.0) if reset else 1.0
    return (cap - used_start) / days


def evaluate(*, cap, used_now, used_start, held, est, resets_at, now, policy):
    """Return (daily capacity before holds or None, reason, resume_at). The window cap itself is checked by the caller."""
    reset = parse_iso(resets_at)
    relax = float(policy["pace_relax_hours"])
    if reset is None or (reset - now).total_seconds() <= relax * 3600.0:
        return None, "", None
    burst = float(policy["pace_burst"])
    day_allowance = allowance(cap, used_start, resets_at, now)
    spent_today = used_now - used_start + held + est
    limit = day_allowance * burst
    if spent_today <= limit + 1e-9:
        return round(limit - (used_now - used_start), 10), "", None
    if day_allowance <= 0:
        resume = reset
    else:
        resume = min(next_day_start(now, policy), reset - timedelta(hours=relax), reset)
    reason = (f"daily pace: {spent_today:.2f} points today (since {used_start:.1f}% at day start, "
              f"held {held:.1f} + est {est:.1f}) > {limit:.2f} = allowance {day_allowance:.2f}/day x "
              f"burst {burst:g}")
    return None, reason, format_iso(resume)


def effective_meter(meter: Meter, policy: dict, now_dt: datetime) -> Meter:
    """Adjust an old Codex sample instead of refusing it (Amendments 2, point 2).

    A window whose reset time has passed is assumed to have reset (0%, `assumed_reset`).
    The week window keeps the sampled value plus `codex_stale_margin` points per 24 h of
    reading age, because other clients may have used the plan since.
    """
    if not meter.ok or meter.source != "codex_rollout":
        return meter
    read_dt = parse_iso(meter.read_at)
    if read_dt is None:
        return meter
    age_days = max(0.0, (now_dt - read_dt).total_seconds() / 86400.0)
    margin = float(policy["codex_stale_margin"]) * age_days
    windows: dict[str, Window] = {}
    assumed: list[str] = []
    for name, win in meter.windows.items():
        reset = parse_iso(win.resets_at)
        if reset is not None and reset <= now_dt:
            assumed.append(name)
            since = (now_dt - reset).total_seconds() / 86400.0
            used = 0.0 if name == "5h" else min(100.0, float(policy["codex_stale_margin"]) * max(1.0, since))
            windows[name] = Window(used_percent=used, resets_at=win.resets_at)
        elif name == "week":
            windows[name] = Window(used_percent=min(100.0, win.used_percent + margin), resets_at=win.resets_at)
        else:
            windows[name] = win
    meta = dict(meter.meta)
    reached = meta.get("rate_limit_reached_type")
    if reached in ("primary", "secondary"):
        limited = meta.get("limited_window") or ("5h" if reached == "primary" else "week")
        if limited in assumed:
            meta["rate_limit_reached_type"] = None
    meta["assumed_reset"] = assumed
    meta["stale_margin_points"] = round(margin, 2)
    return Meter(windows=windows, source=meter.source, read_at=meter.read_at, ok=meter.ok,
                 error=meter.error, meta=meta)


def snapshot(account, meter, policy, now):
    """Record effective usage for each paced window. Missing baselines deny starts."""
    result = {}
    for window, win in meter.windows.items():
        if window in PACED_WINDOWS and win.resets_at:
            try:
                result[window] = used_at_day_start(account, window, win.used_percent, win.resets_at, now, policy)
            except (OSError, ValueError, sqlite3.Error):
                result[window] = None
    return result


def record_day_start(meters, policy, now: datetime) -> None:
    for account, meter in meters.items():
        if meter.ok:
            snapshot(account, effective_meter(meter, policy, now), policy, now)
