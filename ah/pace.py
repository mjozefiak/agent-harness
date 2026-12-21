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
# Windows whose length is known, so an assumed reset can be rolled forward to the window now running.
WINDOW_PERIODS = {"5h": timedelta(hours=5), "week": timedelta(days=7)}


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


def raw_used(meter: Meter, window: str) -> float:
    """What the meter measured, before `effective_meter` widened a stale reading."""
    raw = meter.meta.get("raw_used")
    if isinstance(raw, dict) and window in raw:
        return float(raw[window])
    return float(meter.windows[window].used_percent)


def stale_margin(meter: Meter, window: str) -> float:
    """Points `effective_meter` added to the raw reading. They count against the cap only."""
    margin = meter.meta.get("stale_margin")
    return float(margin.get(window, 0.0)) if isinstance(margin, dict) else 0.0


def used_at_day_start(account, window, used, resets_at, now, policy, margin=0.0) -> state.DayStart:
    return state.day_start_snapshot(account, window, local_day(now, policy), float(used), resets_at,
                                    float(margin))


def allowance(cap: float, used_start: float, resets_at, now: datetime) -> float:
    """Points per day still available under `cap` when the day started."""
    reset = parse_iso(resets_at)
    days = max(1.0, (reset - now).total_seconds() / 86400.0) if reset else 1.0
    return (cap - used_start) / days


def evaluate(*, cap, used_now, used_start, held, est, resets_at, now, policy, stale_margin=0.0):
    """Return (daily capacity before holds or None, reason, resume_at). The window cap itself is checked by the caller.

    `used_now` and `used_start` are raw readings: today's spending is their difference.
    A stale reading's margin (`stale_margin`, only named in the reason) belongs to the cap check."""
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
    margin = f" (+{stale_margin:.1f} stale margin, cap only)" if stale_margin else ""
    reason = (f"daily pace: {spent_today:.2f} points today (since {used_start:.1f}%{margin} at day start, "
              f"held {held:.1f} + est {est:.1f}) > {limit:.2f} = allowance {day_allowance:.2f}/day x "
              f"burst {burst:g}")
    return None, reason, format_iso(resume)


def effective_meter(meter: Meter, policy: dict, now_dt: datetime) -> Meter:
    """Adjust an old Codex sample instead of refusing it (Amendments 2, point 2).

    A window whose reset time has passed is assumed to have reset (0%, `assumed_reset`). Its
    `resets_at` moves to the first reset after `now` (the old one plus whole periods), so the
    daily pace and `pace_snapshots` work in the window that is running; the reset that was
    sampled stays in `meta["assumed_reset_from"]`, because a reservation released before it
    belongs to the old window.
    The week window keeps the sampled value plus `codex_stale_margin` points per 24 h of
    reading age, because other clients may have used the plan since.

    The windows carry the widened value, which is what the cap is checked against. The raw
    value and the margin stay in `meta["raw_used"]` and `meta["stale_margin"]`, so the daily
    pace can count spending from raw readings: a fresh rollout that drops the margin must not
    look like a reset of the day's baseline.
    """
    if not meter.ok or meter.source != "codex_rollout":
        return meter
    read_dt = parse_iso(meter.read_at)
    if read_dt is None:
        return meter
    age_days = max(0.0, (now_dt - read_dt).total_seconds() / 86400.0)
    margin = float(policy["codex_stale_margin"]) * age_days
    windows: dict[str, Window] = {}
    raw: dict[str, float] = {}
    added: dict[str, float] = {}
    assumed: list[str] = []
    assumed_from: dict[str, str] = {}
    for name, win in meter.windows.items():
        reset = parse_iso(win.resets_at)
        measured, widened = float(win.used_percent), float(win.used_percent)
        resets_at = win.resets_at
        if reset is not None and read_dt < reset <= now_dt:
            assumed.append(name)
            assumed_from[name] = win.resets_at
            measured = widened = 0.0
            period = WINDOW_PERIODS.get(name)
            if period is not None:
                resets_at = format_iso(reset + ((now_dt - reset) // period + 1) * period)
        elif name == "week":
            widened = min(100.0, measured + margin)
        raw[name] = measured
        added[name] = round(widened - measured, 6)
        if widened != win.used_percent or resets_at != win.resets_at:
            windows[name] = Window(used_percent=widened, resets_at=resets_at)
        else:
            windows[name] = win
    meta = dict(meter.meta)
    reached = meta.get("rate_limit_reached_type")
    if reached in ("primary", "secondary"):
        limited = meta.get("limited_window") or ("5h" if reached == "primary" else "week")
        if limited in assumed:
            meta["rate_limit_reached_type"] = None
    meta["assumed_reset"] = assumed
    meta["assumed_reset_from"] = assumed_from
    meta["stale_margin_points"] = round(added.get("week", 0.0), 2)
    meta["raw_used"] = raw
    meta["stale_margin"] = added
    return Meter(windows=windows, source=meter.source, read_at=meter.read_at, ok=meter.ok,
                 error=meter.error, meta=meta)


def snapshot(account, meter, policy, now):
    """Record each paced window's raw reading for the day. Missing baselines deny starts."""
    result = {}
    for window, win in meter.windows.items():
        if window in PACED_WINDOWS and win.resets_at:
            try:
                result[window] = used_at_day_start(account, window, raw_used(meter, window), win.resets_at,
                                                   now, policy, stale_margin(meter, window))
            except (OSError, ValueError, sqlite3.Error):
                result[window] = None
    return result


def record_day_start(meters, policy, now: datetime) -> dict[str, Meter]:
    """Return the same effective readings used for the snapshots."""
    readings = {name: effective_meter(m, policy, now) for name, m in meters.items()}
    for account, meter in readings.items():
        if meter.ok:
            snapshot(account, meter, policy, now)
    return readings
