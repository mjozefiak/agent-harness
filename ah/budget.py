"""Quota pace regulator, billing guard, and atomic reservation planner.

`budget.check` is strictly read-only: it never writes to SQLite or local state.
Callers pass Decision.reservation unchanged to `state.record_intent`.
"""
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import sqlite3
from statistics import median
from typing import Any, Mapping

from . import account, config, ledger, models, pace, paths, state, usage
from .meters.common import Meter, Window, format_iso, format_iso_us, parse_iso, utc_now

__all__ = [
    "Decision",
    "billing_guard",
    "check",
    "estimate_points",
    "peak_window_end",
    "register",
]

STRICT_EPS = Decimal("0.0001")
DEFAULT_METER_MAX_AGE_SECONDS = 300.0
# A finished Codex turn writes its rollout shortly before `ah done` releases the reservation.
CODEX_ROLLOUT_FLUSH_SECONDS = 120.0

# 2026-12-20 calibration defaults when [budget.default_reservation.<provider>] is not yet in policy.toml.
DEFAULT_RESERVATIONS: dict[str, dict[str, float]] = {
    "anthropic": {"5h": 5.0, "week": 1.0, "fable": 5.0},
    "codex": {"5h": 10.0, "week": 2.0},
    "google": {"5h": 15.0, "week": 4.0},
    "go": {"5h": 5.0, "week": 2.0, "month": 1.0},
}


@dataclass
class Decision:
    allowed: bool
    reason: str
    reservation: tuple[state.Reservation, ...]
    meter_before: dict[str, Any] | None = None
    resume_at: str | None = None


def default_agy_settings_path() -> Path:
    override = os.environ.get("AH_AGY_SETTINGS_PATH")
    if override:
        return Path(override).expanduser()
    return Path("~/.gemini/antigravity-cli/settings.json").expanduser()


def _is_zero_balance(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(value) and float(value) == 0.0
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return True
        try:
            return Decimal(stripped) == Decimal("0")
        except Exception:
            return False
    return False


def _last_release_info(provider: str, canonical_acct: str) -> tuple[datetime | None, datetime | None]:
    """Read-only lookup of the latest reservation release (released_at, created_at) for an account."""
    db_path = paths.database()
    if not db_path.is_file():
        return None, None
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            db.execute("PRAGMA busy_timeout = 5000")
            row = db.execute(
                """SELECT released, created FROM reservations
                   WHERE provider=? AND account=? AND released IS NOT NULL
                   ORDER BY released DESC, id DESC LIMIT 1""",
                (provider, canonical_acct),
            ).fetchone()
    except sqlite3.Error:
        return None, None
    if not row:
        return None, None
    return parse_iso(row[0]), parse_iso(row[1])


def _fable_proved_included(meter: usage.Meter) -> bool:
    """Confirm from a live no-skip_spend Anthropic response that Fable cannot bill credits."""
    allowance = meter.meta.get("fable_allowance_percent")
    return (
        "fable" in meter.windows
        and meter.meta.get("extra_usage_is_enabled") is False
        and meter.meta.get("credits_can_pay") == "no"
        and meter.meta.get("spend_enabled") is False
        and meter.meta.get("spend_can_toggle") is False
        and isinstance(allowance, (int, float))
        and allowance > 0
    )


def billing_guard(
    account_name: str,
    *,
    meter: usage.Meter | None = None,
    cfg: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    agy_settings_path: Path | None = None,
) -> tuple[bool, str]:
    """Fail-closed verification that an account cannot incur extra billing."""
    loaded = cfg if cfg is not None else config.load()
    try:
        canonical = account.resolve_name(account_name, loaded)
    except ValueError as exc:
        return False, str(exc)

    acct_cfg = loaded["accounts"][canonical]
    provider = acct_cfg["provider"]

    if provider == "anthropic":
        if meter is None:
            # Always reads Anthropic OAuth endpoint WITHOUT skip_spend=1; company always forces fresh.
            require_fresh = canonical == "anthropic-company"
            meter = usage.read_account(
                canonical, fresh=require_fresh, cfg=loaded, allow_disabled=True
            )
        if not meter.ok:
            return False, f"{canonical}: live usage unreadable ({meter.error})"
        extra = meter.meta.get("extra_usage_is_enabled")
        spend = meter.meta.get("spend_enabled")
        if extra is not False:
            return (
                False,
                f"{canonical}: extra_usage.is_enabled is not confirmed false ({extra})",
            )
        if spend is True:
            return False, f"{canonical}: spend/usage credits are enabled"
        return True, "ok"

    if provider == "codex":
        if meter is None:
            meter = usage.read_account(canonical, fresh=False, cfg=loaded, allow_disabled=True)
        if not meter.ok:
            return False, f"{canonical}: codex rollout unreadable ({meter.error})"
        if meter.meta.get("has_credits") is not False:
            return (
                False,
                f"{canonical}: has_credits is not confirmed false ({meter.meta.get('has_credits')})",
            )
        if meter.meta.get("unlimited") is True:
            return False, f"{canonical}: unlimited credits enabled"
        if not _is_zero_balance(meter.meta.get("balance")):
            return False, f"{canonical}: non-zero credit balance ({meter.meta.get('balance')})"
        return True, "ok"

    if provider == "google":
        current_env = os.environ if env is None else env
        for var in acct_cfg["billing"].get("forbidden_env", ()):
            val = current_env.get(var)
            if val is not None and str(val).strip() != "":
                return False, f"{canonical}: forbidden environment variable {var} is set"
        settings_path = (
            agy_settings_path if agy_settings_path is not None else default_agy_settings_path()
        )
        if not settings_path.is_file():
            return False, f"{canonical}: agy settings file not found ({settings_path})"
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return False, f"{canonical}: invalid agy settings ({type(exc).__name__})"
        if not isinstance(settings, dict):
            return False, f"{canonical}: agy settings must be a JSON object"
        if "useG1Credits" in settings and settings["useG1Credits"] is not False:
            return False, f"{canonical}: useG1Credits is enabled or invalid in agy settings"
        for key_field in ("apiKey", "geminiApiKey", "googleApiKey"):
            raw_val = settings.get(key_field)
            if isinstance(raw_val, str) and raw_val.strip():
                return False, f"{canonical}: API key configured in agy settings ({key_field})"
        return True, "ok"

    if provider == "go":
        if acct_cfg["billing"].get("opencode_require_model") is not True:
            return False, f"{canonical}: opencode_require_model must be true"
        if meter is None:
            meter = usage.read_account(canonical, fresh=False, cfg=loaded, allow_disabled=True)
        if not meter.ok:
            return False, f"{canonical}: Go usage unreadable ({meter.error})"
        month = meter.windows.get("month")
        if month is None:
            return False, f"{canonical}: missing Go month window"
        stop = Decimal(str(loaded["policy"]["go_month_stop_percent"]))
        if Decimal(str(month.used_percent)) >= stop:
            return (
                False,
                f"{canonical}: month usage {month.used_percent:.1f}% >= hard stop {stop}%",
            )
        if meter.meta.get("rate_limited"):
            return False, f"{canonical}: Go account reports rate-limited status"
        if not account.is_confirmed(canonical, "use_balance_confirmed_off", cfg=loaded):
            return (
                False,
                f"{canonical}: Use balance=off not confirmed — check OpenCode Console and run: "
                "ah account go confirm-no-balance",
            )
        return True, "ok"

    return False, f"{canonical}: unsupported provider {provider}"


def peak_window_end(model_cfg: dict[str, Any], now_dt: datetime) -> str | None:
    """Return ISO UTC end of the active peak interval, or None if not in peak."""
    peak = model_cfg.get("peak")
    if not isinstance(peak, dict):
        return None
    if now_dt.isoweekday() not in peak.get("weekdays_utc", ()):
        return None
    for interval in peak.get("hours_utc", ()):
        if not (isinstance(interval, list) and len(interval) == 2):
            continue
        start_h, end_h = int(interval[0]), int(interval[1])
        if start_h <= now_dt.hour < end_h:
            base = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            end_dt = base + timedelta(hours=end_h)
            return format_iso(end_dt)
    return None


def _historical_estimates(provider: str, model: str, windows: list[str]) -> dict[str, float]:
    if not paths.ledger().is_file():
        return {}
    starts: dict[tuple[str, str, str], dict[str, Any]] = {}
    samples: dict[str, list[float]] = {w: [] for w in windows}
    try:
        for ev in ledger.read():
            if ev.get("v") != 2:
                continue
            key = (str(ev.get("run_id") or ""), str(ev.get("task_id") or ""), str(ev.get("attempt_id") or ""))
            if not all(key):
                continue
            kind = ev.get("ev")
            if kind == "start" and key not in starts:
                if ev.get("provider") == provider and ev.get("model") == model:
                    starts[key] = ev
            elif kind == "end" and key in starts:
                st = starts.pop(key)
                before = st.get("meter_before")
                after = ev.get("meter_after")
                if not (isinstance(before, dict) and isinstance(after, dict)):
                    continue
                bw = before.get("windows") if isinstance(before.get("windows"), dict) else {}
                aw = after.get("windows") if isinstance(after.get("windows"), dict) else {}
                for w in windows:
                    b = bw.get(w)
                    a = aw.get(w)
                    if not (isinstance(b, dict) and isinstance(a, dict)):
                        continue
                    if b.get("resets_at") and a.get("resets_at") and b["resets_at"] != a["resets_at"]:
                        continue
                    bp, ap = b.get("used_percent"), a.get("used_percent")
                    if (
                        isinstance(bp, (int, float))
                        and not isinstance(bp, bool)
                        and isinstance(ap, (int, float))
                        and not isinstance(ap, bool)
                    ):
                        delta = float(ap) - float(bp)
                        if 0.0 < delta <= 100.0:
                            samples[w].append(delta)
    except OSError:
        return {}

    result: dict[str, float] = {}
    for w, vals in samples.items():
        if len(vals) >= 3:
            result[w] = round(min(50.0, max(0.5, float(median(vals)))), 2)
    return result


def estimate_points(
    cfg: dict[str, Any],
    account_name: str,
    model_name: str,
    profile: str,
) -> dict[str, float]:
    """Return default reservation points per window from [budget.*] calibration and ledger v2 history.

    Per contract amendment #2: reads [budget.default_reservation.<provider>] multiplied by
    [budget.profile_factor] (default 1.0), falling back to 2026-12-20 calibration constants.
    Never uses models.toml cost fields as reservation defaults.
    """
    canonical_acct = account.resolve_name(account_name, cfg)
    acct_cfg = cfg["accounts"][canonical_acct]
    provider = acct_cfg["provider"]
    model_cfg = cfg["models"][model_name]
    resolved_profile = cfg["roles"].get(profile, profile)

    required_windows = list(acct_cfg["windows"])
    req_win = model_cfg.get("required_window")
    if req_win and req_win not in required_windows:
        required_windows.append(req_win)

    budget_cfg = cfg.get("budget") if isinstance(cfg.get("budget"), dict) else {}
    cfg_defaults = budget_cfg.get("default_reservation") if isinstance(budget_cfg.get("default_reservation"), dict) else {}
    provider_defaults = dict(DEFAULT_RESERVATIONS.get(provider, {}))
    if isinstance(cfg_defaults.get(provider), dict):
        for win_key, win_val in cfg_defaults[provider].items():
            if isinstance(win_val, (int, float)) and not isinstance(win_val, bool) and win_val > 0:
                provider_defaults[win_key] = float(win_val)

    factors = budget_cfg.get("profile_factor") if isinstance(budget_cfg.get("profile_factor"), dict) else {}
    raw_factor = factors.get(profile, factors.get(resolved_profile, 1.0))
    factor = float(raw_factor) if isinstance(raw_factor, (int, float)) and not isinstance(raw_factor, bool) and raw_factor > 0 else 1.0

    estimates: dict[str, float] = {}
    for w in required_windows:
        base = float(provider_defaults.get(w, 2.0))
        val = round(min(100.0, max(0.01, base * factor)), 4)
        estimates[w] = val

    hist = _historical_estimates(provider, model_name, required_windows)
    estimates.update(hist)
    return estimates


def _max_meter_age(source: str, policy: dict[str, Any]) -> float | None:
    """Codex readings come from rollouts only Codex writes, so their age is handled by
    `_codex_assume_stale` (assumed resets and a margin), not by a refusal."""
    if source == "codex_rollout":
        return None
    return float(policy.get("meter_max_age_seconds", DEFAULT_METER_MAX_AGE_SECONDS))


def _codex_assume_stale(meter: usage.Meter, policy: dict[str, Any], now_dt: datetime) -> usage.Meter:
    """Adjust an old Codex sample instead of refusing it (Amendments 2, point 2).

    A window whose reset time has passed is assumed to have reset (0%, `assumed_reset`).
    The week window keeps the sampled value plus `codex_stale_margin` points per 24 h of
    reading age, because other clients may have used the plan since.
    """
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
    meta["assumed_reset"] = assumed
    meta["stale_margin_points"] = round(margin, 2)
    return Meter(windows=windows, source=meter.source, read_at=meter.read_at, ok=meter.ok,
                 error=meter.error, meta=meta)


def _window_cap_rule(policy: dict[str, Any], provider: str, win_name: str) -> tuple[Decimal, bool]:
    """Return (cap_percent, strict_less_than)."""
    target = Decimal(str(policy["target_percent"]))
    if provider == "anthropic" and win_name in ("5h", "week"):
        reserve = Decimal(str(policy["claude_owner_reserve_percent"]))
        return min(target, Decimal("100") - reserve), False
    if provider == "go" and win_name == "month":
        return Decimal(str(policy["go_month_stop_percent"])), True
    return target, False


def _later_iso(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    da, db = parse_iso(a), parse_iso(b)
    if da is None:
        return b
    if db is None:
        return a
    return a if da >= db else b


def check(
    account_name: str,
    model: str,
    profile: str,
    est_points: dict[str, float] | None = None,
    batch: bool = False,
    *,
    fresh: bool = False,
    now: datetime | None = None,
    meter: usage.Meter | None = None,
    cfg: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    agy_settings_path: Path | None = None,
) -> Decision:
    """Evaluate billing, quota caps, weekly pace and active holds without mutating state."""
    loaded = cfg if cfg is not None else config.load()
    policy = loaded["policy"]
    now_dt = now or utc_now()

    try:
        canonical_acct = account.resolve_name(account_name, loaded)
    except ValueError as exc:
        return Decision(False, str(exc), ())

    acct_cfg = loaded["accounts"][canonical_acct]
    provider = acct_cfg["provider"]

    if not account.is_enabled(canonical_acct, loaded):
        return Decision(False, f"account {canonical_acct} is disabled", ())

    if model not in loaded["models"]:
        return Decision(False, f"unknown canonical model: {model}", ())
    model_cfg = loaded["models"][model]

    if model_cfg["provider"] != provider:
        return Decision(
            False,
            f"model {model} (provider={model_cfg['provider']}) does not match account {canonical_acct} (provider={provider})",
            (),
        )
    if model_cfg.get("dominated"):
        return Decision(False, f"model {model} is dominated and not routable", ())
    if provider == "go" and policy.get("go_forbid_claude") and model.lower().startswith(
        ("claude", "opus", "sonnet", "haiku", "fable")
    ):
        return Decision(False, f"model {model} is forbidden on Go", ())
    if provider == "google" and policy.get("agy_only_gemini") and not model.startswith("gemini-"):
        return Decision(False, f"model {model} is forbidden on google/agy (Gemini only)", ())

    resolved_profile = loaded["roles"].get(profile, profile)
    if resolved_profile not in loaded["profiles"]:
        return Decision(False, f"unknown profile or role: {profile}", ())
    restricted = set(policy.get("anthropic_only", ()))
    if (profile in restricted or resolved_profile in restricted) and provider != "anthropic":
        return Decision(False, f"profile {profile} is restricted to Anthropic", ())

    # Amendment 1 #8 / Amendment 2 #7: the reading must be newer than the account's latest
    # reservation release, and that release is looked up again after the reading, because a
    # release landing during a 1-2 s read leaves its usage out of the numbers.
    last_released, last_released_created = _last_release_info(provider, canonical_acct)

    if meter is None:
        require_fresh = fresh or canonical_acct == "anthropic-company"
        meter = usage.read_account(
            canonical_acct,
            fresh=require_fresh,
            cfg=loaded,
            now=now_dt,
            min_fresh_after=last_released,
        )
        again, again_created = _last_release_info(provider, canonical_acct)
        if again != last_released:
            last_released, last_released_created = again, again_created
            meter = usage.read_account(
                canonical_acct, fresh=True, cfg=loaded, now=now_dt, min_fresh_after=last_released
            )
            final, _ = _last_release_info(provider, canonical_acct)
            if final != last_released:
                return Decision(
                    False,
                    f"{canonical_acct}: a reservation was released while reading the meter; retry",
                    (),
                    meter_before=asdict(meter),
                )

    if meter.ok and meter.source == "codex_rollout":
        meter = _codex_assume_stale(meter, policy, now_dt)

    meter_dict = asdict(meter)

    # Billing guard (fail closed).
    ok_billing, billing_reason = billing_guard(
        canonical_acct,
        meter=meter,
        cfg=loaded,
        env=env,
        agy_settings_path=agy_settings_path,
    )
    if not ok_billing:
        resume = None
        if provider == "go" and "month" in meter.windows:
            month_win = meter.windows["month"]
            if Decimal(str(month_win.used_percent)) >= Decimal(str(policy["go_month_stop_percent"])):
                resume = month_win.resets_at or None
        return Decision(False, billing_reason, (), meter_before=meter_dict, resume_at=resume)

    if not meter.ok:
        return Decision(False, f"{canonical_acct}: meter error ({meter.error})", (), meter_before=meter_dict)

    # Freshness check tied to meter.read_at and last reservation release.
    read_dt = parse_iso(meter.read_at)
    if read_dt is None:
        return Decision(False, f"{canonical_acct}: invalid meter read_at timestamp", (), meter_before=meter_dict)
    age_seconds = (now_dt - read_dt).total_seconds()
    if age_seconds < -60.0:
        return Decision(
            False,
            f"{canonical_acct}: invalid future meter read_at ({meter.read_at})",
            (),
            meter_before=meter_dict,
        )
    max_age = _max_meter_age(meter.source, policy)
    if max_age is not None and age_seconds > max_age:
        return Decision(
            False,
            f"{canonical_acct}: stale meter reading (age {int(age_seconds)}s > max {int(max_age)}s)",
            (),
            meter_before=meter_dict,
        )
    if last_released is not None:
        if meter.source == "codex_rollout":
            cutoff = last_released_created or last_released
            since_release = (now_dt - last_released).total_seconds()
            if read_dt < cutoff and since_release < CODEX_ROLLOUT_FLUSH_SECONDS:
                # The turn just ended and its rollout may not be written yet.
                return Decision(
                    False,
                    f"{canonical_acct}: codex rollout ({meter.read_at}) predates the reservation released "
                    f"{int(since_release)}s ago; retry shortly",
                    (),
                    meter_before=meter_dict,
                    resume_at=format_iso(last_released + timedelta(seconds=CODEX_ROLLOUT_FLUSH_SECONDS)),
                )
        elif read_dt <= last_released:
            return Decision(
                False,
                f"{canonical_acct}: meter reading ({meter.read_at}) is not newer than last reservation release ({format_iso_us(last_released)})",
                (),
                meter_before=meter_dict,
            )

    # Explicit rate-limited flags block launch.
    if meter.meta.get("rate_limited") or meter.meta.get("rate_limit_reached_type"):
        resume = None
        for win in meter.windows.values():
            dt = parse_iso(win.resets_at)
            if dt is not None and dt > now_dt:
                resume = _later_iso(resume, win.resets_at)
        reason = (
            f"{canonical_acct}: rate limit reached ({meter.meta.get('rate_limit_reached_type') or 'rate-limited'})"
        )
        return Decision(False, reason, (), meter_before=meter_dict, resume_at=resume)

    # Required windows for account + model.
    required_windows = list(acct_cfg["windows"])
    req_win = model_cfg.get("required_window")
    if req_win and req_win not in required_windows:
        required_windows.append(req_win)

    for w in required_windows:
        if w not in meter.windows:
            return Decision(
                False,
                f"{canonical_acct}: missing required window {w} (fail closed)",
                (),
                meter_before=meter_dict,
            )

    # Fable plan inclusion check (Amendment #7: live no-skip_spend proof OR explicit confirmation).
    if model_cfg.get("requires_included_plan"):
        if not (_fable_proved_included(meter) or account.is_confirmed(canonical_acct, "fable_included_confirmed", cfg=loaded)):
            return Decision(
                False,
                f"{canonical_acct}/{model}: plan inclusion not confirmed — live endpoint did not prove "
                f"credits_can_pay=no/can_toggle=false with fable allowance; run: ah account {canonical_acct} confirm fable-included",
                (),
                meter_before=meter_dict,
            )

    # Go DeepSeek peak hours (x2): applied ONLY by W3 (Amendments 1 #2, 2 #8).
    # A route marked skip_peak is denied during a peak so the launcher falls through to the
    # next route of the profile; batch work is deferred; anything else pays the multiplier.
    # Batch and skip_peak work cannot be interrupted, so a peak starting within
    # `peak_lookahead_minutes` counts as already started.
    skip_peak = any(
        r["model"] == model and r.get("skip_peak") for r in models.routes(loaded, profile)
    )
    is_batch = batch or resolved_profile == "routine" or skip_peak
    lookahead = timedelta(minutes=float(policy.get("peak_lookahead_minutes", 0)))
    peak_end = peak_window_end(model_cfg, now_dt)
    if peak_end is None and is_batch and lookahead:
        peak_end = peak_window_end(model_cfg, now_dt + lookahead)
    multiplier = Decimal("1")
    if peak_end is not None:
        if is_batch:
            mult = model_cfg["peak"]["multiplier"]
            what = "skipped (next route)" if skip_peak else "deferred"
            return Decision(
                False,
                f"{canonical_acct}/{model}: {what} during {mult}x peak window until {peak_end}",
                (),
                meter_before=meter_dict,
                resume_at=peak_end,
            )
        multiplier = Decimal(str(model_cfg["peak"]["multiplier"]))

    # Resolve per-window estimates (explicit est_points take precedence; fallback to [budget.*]).
    base_estimates = estimate_points(loaded, canonical_acct, model, profile)
    resolved_est: dict[str, Decimal] = {}
    for w in required_windows:
        if est_points is not None and w in est_points:
            raw_pts = est_points[w]
        else:
            raw_pts = base_estimates[w]
        if isinstance(raw_pts, bool) or not isinstance(raw_pts, (int, float)) or not math.isfinite(raw_pts):
            return Decision(False, f"invalid estimate for window {w}: {raw_pts}", (), meter_before=meter_dict)
        pts = Decimal(str(raw_pts)) * multiplier
        if pts <= Decimal("0") or pts > Decimal("100"):
            return Decision(False, f"estimate for window {w} out of (0, 100]: {pts}", (), meter_before=meter_dict)
        resolved_est[w] = pts

    # Read active holds without creating state.db if absent.
    held_by_win: dict[str, Decimal] = {w: Decimal("0") for w in required_windows}
    if paths.database().is_file():
        for row in state.active_reservations(provider, canonical_acct):
            rw = row["window"]
            if rw in held_by_win:
                held_by_win[rw] += Decimal(str(row["points"]))

    reservations: list[state.Reservation] = []
    denials: list[str] = []
    resume_at: str | None = None

    # The day's first reading of every paced window becomes its used_at_day_start, even
    # when this very check is denied by something else.
    day_start: dict[str, float | None] = {}
    for w, win in meter.windows.items():
        if w in pace.PACED_WINDOWS and win.resets_at:
            try:
                day_start[w] = pace.used_at_day_start(
                    canonical_acct, w, win.used_percent, win.resets_at, now_dt, policy)
            except (OSError, ValueError, sqlite3.Error):
                day_start[w] = None

    for w in required_windows:
        win = meter.windows[w]
        used = Decimal(str(win.used_percent))
        held = held_by_win[w]
        est = resolved_est[w]
        projected = used + held + est
        cap, strict = _window_cap_rule(policy, provider, w)

        if strict:
            over_cap = used >= cap or projected >= cap
        else:
            over_cap = projected > cap

        if over_cap:
            op = ">=" if strict else ">"
            denials.append(
                f"{canonical_acct}/{w}: projected {projected:.2f}% (used {used:.1f}% + held {held:.1f}% + est {est:.1f}%) "
                f"{op} cap {cap}%"
            )
            if (strict and (used + est) >= cap) or (not strict and (used + est) > cap):
                if win.resets_at:
                    resume_at = _later_iso(resume_at, win.resets_at)
            continue

        # Daily pace allowance for week, fable and month (Amendments 2 #1); 5h windows use the cap only.
        if w in pace.PACED_WINDOWS and win.resets_at:
            used_start = day_start.get(w)
            if used_start is None:
                denials.append(f"{canonical_acct}/{w}: pace snapshot unavailable")
                continue
            ok_pace, pace_reason, pace_resume = pace.evaluate(
                cap=float(cap), used_now=float(used), used_start=used_start, held=float(held),
                est=float(est), resets_at=win.resets_at, now=now_dt, policy=policy,
            )
            if not ok_pace:
                denials.append(f"{canonical_acct}/{w}: {pace_reason}")
                resume_at = _later_iso(resume_at, pace_resume)
                continue

        headroom = cap - used - (STRICT_EPS if strict else Decimal("0"))
        capacity = max(Decimal("0"), headroom)
        if held + est > capacity:
            denials.append(
                f"{canonical_acct}/{w}: held {held:.2f}% + est {est:.2f}% exceeds capacity {capacity:.4f}%"
            )
            continue
        reservations.append(
            state.Reservation(
                window=w,
                points=float(est),
                capacity=float(capacity),
            )
        )

    if denials:
        return Decision(
            False,
            "; ".join(denials),
            (),
            meter_before=meter_dict,
            resume_at=resume_at,
        )

    return Decision(
        True,
        "ok",
        tuple(reservations),
        meter_before=meter_dict,
        resume_at=None,
    )


def _accounts_for_provider(cfg: dict[str, Any], provider: str, requested_account: str | None) -> list[str]:
    if requested_account is not None:
        return [account.resolve_name(requested_account, cfg)]
    if provider == "anthropic":
        order = ["anthropic-private", "anthropic-company"]
        return [a for a in order if a in cfg["accounts"]] + [
            a for a, c in cfg["accounts"].items() if c["provider"] == "anthropic" and a not in order
        ]
    return [a for a, c in cfg["accounts"].items() if c["provider"] == provider]


def _parse_est_args(items: list[str] | None) -> dict[str, float] | None:
    if not items:
        return None
    result: dict[str, float] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"invalid --est format (expected WINDOW=POINTS): {item}")
        win, raw = item.split("=", 1)
        win = win.strip()
        if not win:
            raise ValueError(f"invalid --est window: {item}")
        try:
            pts = float(raw)
        except ValueError as exc:
            raise ValueError(f"invalid --est points in {item}") from exc
        result[win] = pts
    return result


def _handle(args) -> int:
    cfg = config.load()
    est_points = _parse_est_args(args.est)

    if args.model:
        canonical_model, _ = models.resolve(cfg, args.model)
        if canonical_model not in cfg["models"]:
            raise ValueError(f"unknown model: {args.model}")
        candidate_models = [canonical_model]
    else:
        try:
            routes = models.routes(cfg, args.profile)
        except KeyError as exc:
            raise ValueError(f"unknown profile or role: {args.profile}") from exc
        candidate_models = [r["model"] for r in routes]

    checked: list[dict[str, Any]] = []
    chosen: tuple[str, str, Decision] | None = None

    for candidate_model in candidate_models:
        provider = cfg["models"][candidate_model]["provider"]
        accounts = _accounts_for_provider(cfg, provider, args.account)
        for acct in accounts:
            decision = check(
                acct,
                candidate_model,
                args.profile,
                est_points,
                args.batch,
                fresh=args.fresh,
                cfg=cfg,
            )
            checked.append({
                "account": acct,
                "model": candidate_model,
                "allowed": decision.allowed,
                "reason": decision.reason,
                "reservation": [asdict(r) for r in decision.reservation],
                "resume_at": decision.resume_at,
            })
            if decision.allowed and chosen is None:
                chosen = (acct, candidate_model, decision)
                break
        if chosen is not None:
            break

    if args.json:
        if chosen is not None:
            acct, mdl, dec = chosen
            out = {
                "allowed": True,
                "account": acct,
                "model": mdl,
                "profile": args.profile,
                "reason": dec.reason,
                "reservation": [asdict(r) for r in dec.reservation],
                "resume_at": dec.resume_at,
                "checked": checked,
            }
        else:
            first_resume = next((c["resume_at"] for c in checked if c["resume_at"]), None)
            out = {
                "allowed": False,
                "account": checked[0]["account"] if checked else None,
                "model": checked[0]["model"] if checked else None,
                "profile": args.profile,
                "reason": "; ".join(f"{c['account']}/{c['model']}: {c['reason']}" for c in checked) or "no routes",
                "reservation": [],
                "resume_at": first_resume,
                "checked": checked,
            }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if chosen is not None else 1

    if chosen is not None:
        acct, mdl, dec = chosen
        res_summary = ", ".join(f"{r.window}={r.points:.2f}(cap {r.capacity:.2f})" for r in dec.reservation)
        print(f"ALLOWED\t{acct}\t{mdl}\t{args.profile}\t{res_summary}")
        return 0

    for c in checked:
        extra = f" (resume_at={c['resume_at']})" if c["resume_at"] else ""
        print(f"DENIED\t{c['account']}\t{c['model']}\t{c['reason']}{extra}")
    return 1


def register(subparsers) -> None:
    parser = subparsers.add_parser("budget")
    sub = parser.add_subparsers(dest="action", required=True)
    chk = sub.add_parser("check")
    chk.add_argument("--profile", required=True, help="profile or legacy role name")
    chk.add_argument("--model", help="optional model ID or alias")
    chk.add_argument("--account", help="optional account ID or alias")
    chk.add_argument("--batch", action="store_true", help="treat task as batch (defer during Go 2x peak)")
    chk.add_argument("--fresh", action="store_true", help="bypass usage cache")
    chk.add_argument("--json", action="store_true", help="output decision as JSON")
    chk.add_argument("--est", action="append", metavar="WINDOW=POINTS", help="override per-window estimate")
    parser.set_defaults(func=_handle)
