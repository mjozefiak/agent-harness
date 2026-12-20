"""Daily pace allowance for weekly and monthly quota windows.

Each local day (Europe/Warsaw by default) starts with a snapshot of `used_at_day_start`
per account and window. The day's allowance is what is left under the window cap spread
over the days to its reset; one day may burst to `pace_burst` times that. Five-hour
windows are not paced, and neither is the last stretch before a reset.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import state
from .meters.common import format_iso, parse_iso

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
    """Return (ok, reason, resume_at). The window cap itself is checked by the caller."""
    reset = parse_iso(resets_at)
    relax = float(policy["pace_relax_hours"])
    if reset is None or (reset - now).total_seconds() <= relax * 3600.0:
        return True, "", None
    burst = float(policy["pace_burst"])
    day_allowance = allowance(cap, used_start, resets_at, now)
    spent_today = used_now - used_start + held + est
    limit = day_allowance * burst
    if spent_today <= limit + 1e-9:
        return True, "", None
    if day_allowance <= 0:
        resume = reset
    else:
        resume = min(next_day_start(now, policy), reset - timedelta(hours=relax), reset)
    reason = (f"daily pace: {spent_today:.2f} points today (since {used_start:.1f}% at day start, "
              f"held {held:.1f} + est {est:.1f}) > {limit:.2f} = allowance {day_allowance:.2f}/day x "
              f"burst {burst:g}")
    return False, reason, format_iso(resume)


def record_day_start(meters, policy, now: datetime) -> None:
    """Snapshot every paced window of the given readings. Best effort: `ah usage` must work
    without a writable state database, and a missed snapshot only makes budget.check stricter."""
    for account, meter in meters.items():
        if not meter.ok:
            continue
        for window, win in meter.windows.items():
            if window in PACED_WINDOWS and win.resets_at:
                try:
                    used_at_day_start(account, window, win.used_percent, win.resets_at, now, policy)
                except Exception:
                    return
