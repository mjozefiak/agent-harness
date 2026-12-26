"""Quota pace regulator, billing guard, and atomic reservation planner.

`budget.check` records daily baselines, never attempts or reservations.
Callers pass Decision.reservation unchanged to `state.record_intent`.
"""
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
import os
from pathlib import Path
from statistics import median
from typing import Any, Mapping

from . import account, config, ledger, models, pace, paths, state, usage
from .meters.common import format_iso, format_iso_us, parse_iso, parse_percent, utc_now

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
# Suggested retry time only. Waiting never makes a pre-release reading valid.
CODEX_ROLLOUT_FLUSH_SECONDS = 120.0
# The smallest call that makes Codex write a rollout with current rate limits.
CODEX_REFRESH_COMMAND = 'codex exec --skip-git-repo-check -s read-only -m gpt-6.2-sol "Reply with the single word: ok"'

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


def _reservation_snapshot(provider, account_name, since=None):
    """Return (last release, active points, points released at or after `since`) per window.

    One transaction: a release cannot fall between the freshness check and the sums."""
    if not paths.database().is_file():
        return None, {}, {}
    held, finished = {}, {}
    with state.transaction() as db:
        params = provider, account_name
        released = db.execute("""SELECT MAX(rtrim(released, 'Z')) FROM reservations
                                 WHERE provider=? AND account=?""", params).fetchone()[0]
        for window, points in db.execute("""SELECT window, points FROM reservations
                                           WHERE provider=? AND account=? AND released IS NULL""", params):
            held[window] = held.get(window, Decimal(0)) + Decimal(str(points))
        if since is not None:
            for window, points, at in db.execute("""SELECT window, points, released FROM reservations
                    WHERE provider=? AND account=? AND released IS NOT NULL""", params):
                ended = parse_iso(at)
                if ended is None:
                    raise ValueError("invalid reservation release timestamp")
                if ended >= since:
                    finished[window] = finished.get(window, Decimal(0)) + Decimal(str(points))
    stamp = parse_iso(released)
    if released is not None and stamp is None:
        raise ValueError("invalid reservation release timestamp")
    return stamp, held, finished


def _fable_proved_included(meter: usage.Meter) -> bool:
    """Confirm from a live no-skip_spend Anthropic response that Fable cannot bill credits."""
    allowance = meter.meta.get("fable_allowance_percent")
    return (
        "fable" in meter.windows
        and meter.meta.get("extra_usage_is_enabled") is False
        and meter.meta.get("credits_can_pay") == "no"
        and meter.meta.get("spend_enabled") is False
        and meter.meta.get("spend_can_toggle") is False
        and type(allowance) in (int, float)
        and 0 < allowance <= 100
    )


def paid_usage_accepted(acct_cfg: dict[str, Any], meta: dict[str, Any]) -> tuple[bool, str]:
    """Whether the owner's `paid_usage` ceiling covers an account whose paid usage is switched on.

    The ceiling is the amount already spent when the owner agreed, so any new charge denies the next start."""
    rule = acct_cfg.get("paid_usage")
    if not rule:
        return False, "no owner ceiling (paid_usage)"
    # The spent amount starts from zero with each billing month, so a long-lived ceiling would allow new charges.
    left = parse_iso(rule["until"]) - utc_now()
    if not timedelta(0) < left <= timedelta(days=31):
        return False, f"owner ceiling lapsed or lies more than 31 days ahead ({rule['until']})"
    used, currency = meta.get("spend_used_minor"), meta.get("spend_currency")
    if type(used) is not int or currency != rule["currency"]:
        return False, f"spending unreadable ({used} {currency})"
    if used > rule["max_used_minor"]:
        return False, f"paid usage grew to {used} > ceiling {rule['max_used_minor']} (minor {currency})"
    return True, "ok"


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
        if "paid_usage" in acct_cfg and (extra is True or spend is True):
            accepted, why = paid_usage_accepted(acct_cfg, meter.meta)
            return accepted, why if accepted else f"{canonical}: {why}"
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
                # An older reading would count what other agents used before this start.
                if isinstance(before.get("meta"), dict) and "last_good" in before["meta"]:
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
                    # Before an unstarted 5h window there is no reset to compare: the end reading may show
                    # a later window, and too small a sample would shrink the estimate.
                    if w == "5h" and "resets_at" in b and b["resets_at"] is None:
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
    per_model = budget_cfg.get("model_reservation") if isinstance(budget_cfg.get("model_reservation"), dict) else {}
    # A model measured on its own beats the provider default (`[budget.model_reservation."<model>"]`).
    for table in (cfg_defaults.get(provider), per_model.get(model_name)):
        if isinstance(table, dict):
            for win_key, win_val in table.items():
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
    `pace.effective_meter` (a margin on the week; a window that reset since the reading is
    refused by `check`), not by a maximum age."""
    if source == "codex_rollout":
        return None
    return float(policy.get("meter_max_age_seconds", DEFAULT_METER_MAX_AGE_SECONDS))


def _window_cap_rule(policy: dict[str, Any], provider: str, win_name: str) -> tuple[Decimal, bool]:
    """Return (cap_percent, strict_less_than)."""
    target = Decimal(str(policy["target_percent"]))
    if provider == "anthropic" and win_name in ("5h", "week"):
        reserve = Decimal(str(policy["claude_owner_reserve_percent"]))
        return min(target, Decimal("100") - reserve), False
    if provider == "go" and win_name == "month":
        return Decimal(str(policy["go_month_stop_percent"])), True
    return target, False


def _active_boost(acct_cfg: dict[str, Any], now: datetime) -> Decimal | None:
    """The account's temporary cap while its `boost.until` lies ahead, otherwise None."""
    boost = acct_cfg.get("boost")
    until = parse_iso(boost["until"]) if boost else None
    return Decimal(str(boost["cap_percent"])) if until is not None and now < until else None


def _last_good_reading(
    account_name: str, acct_cfg: dict[str, Any], refusal: str | None, needs_proof: bool, now: datetime,
) -> tuple[usage.Meter | None, datetime | None, str]:
    """The reading that may stand in for an HTTP 429, when it was asked for, and a note for the decision.

    Without the owner's `last_good_meter`, or on any doubt, there is no reading and the refusal stands."""
    rule = acct_cfg.get("last_good_meter")
    refused = refusal == "HTTP 429" or (refusal or "").startswith("HTTP 429, not asked again before ")
    if not rule or not refused or account_name != "anthropic-private":
        return None, None, ""

    def no(why):
        return None, None, f"; last good reading not used: {why}"

    until = parse_iso(rule["until"])
    if until is None or now >= until:
        return no("last_good_meter has lapsed")
    if needs_proof:
        return no("this model needs a live reading")
    stored = usage.last_good(account_name)
    if stored is None:
        return no("none stored")
    asked, meter = stored
    read_dt = parse_iso(meter.read_at)
    if read_dt is None or max(asked, read_dt) > now:
        return no("its time is invalid or in the future")
    asked = min(asked, read_dt)
    age = (now - asked).total_seconds()
    if age > rule["max_age_minutes"] * 60:
        return no(f"{int(age)}s old, more than {rule['max_age_minutes']} min")
    for name, win in meter.windows.items():
        reset = parse_iso(win.resets_at)
        # A window that had not started when read may have started and filled since.
        if win.resets_at is None:
            return no(f"window {name} had not started, so the reading cannot be dated against it")
        if reset is None or reset <= now:
            return no(f"window {name} has reset since")
        if parse_percent(win.used_percent) is None:
            return no(f"window {name} is invalid")
    if meter.meta.get("extra_usage_is_enabled") is not False:
        return no("paid usage is not known to be off")
    meter.meta["last_good"] = {"age_seconds": int(age), "refusal": refusal}
    return meter, asked, f"; used the last good reading, {int(age)}s old ({refusal})"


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
    """Evaluate billing, quota caps, weekly pace and active holds against a consistent reservation snapshot."""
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

    needs_proof = model_cfg.get("requires_included_plan") or model_cfg.get("required_window") == "fable"
    last_released, _, _ = _reservation_snapshot(provider, canonical_acct)
    supplied = meter is not None
    for retry in (False, True):
        if not supplied:
            meter = usage.read_account(
                canonical_acct, fresh=retry or fresh or needs_proof or canonical_acct == "anthropic-company",
                cfg=loaded, now=now_dt, min_fresh_after=last_released,
            )
        base_estimates = estimate_points(loaded, canonical_acct, model, profile)
        latest, held_by_win, _ = _reservation_snapshot(provider, canonical_acct)
        if latest == last_released:
            break
        if supplied or retry:
            return Decision(False, f"{canonical_acct}: a reservation was released while reading the meter; retry",
                            (), meter_before=asdict(meter))
        last_released = latest

    finished: dict[str, Decimal] = {}
    asked, note = None, ""
    if not supplied and not meter.ok:
        older, asked, note = _last_good_reading(
            canonical_acct, acct_cfg, meter.error, needs_proof, now or utc_now())
        if older is not None:
            meter = older
            # Agents that ended after this reading used quota it does not show: keep their points held.
            _, held_by_win, finished = _reservation_snapshot(provider, canonical_acct, since=asked)
            for w, points in finished.items():
                held_by_win[w] = held_by_win.get(w, Decimal(0)) + points

    meter = pace.effective_meter(meter, policy, now_dt)
    meter_dict = asdict(meter)

    if not meter.ok:
        return Decision(False, f"{canonical_acct}: meter error ({meter.error}){note}", (), meter_before=meter_dict)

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
    # `_last_good_reading` has applied its own age limit and counted the releases since.
    if asked is None and max_age is not None and age_seconds > max_age:
        return Decision(
            False,
            f"{canonical_acct}: stale meter reading (age {int(age_seconds)}s > max {int(max_age)}s)",
            (),
            meter_before=meter_dict,
        )
    # A reading taken before a window reset says nothing about the window now running: refuse
    # (fail closed) instead of estimating it, and leave `pace_snapshots` untouched.
    stale_reset = (meter.meta.get("stale_reset") or []) if meter.source == "codex_rollout" else []
    if stale_reset:
        return Decision(
            False,
            f"{canonical_acct}: meter reading ({meter.read_at}) predates the reset of window "
            f"{', '.join(stale_reset)}; refresh the counter with the smallest call: "
            f"{CODEX_REFRESH_COMMAND}",
            (), meter_before=meter_dict,
        )
    if asked is None and last_released is not None and read_dt <= last_released:
        resume = None
        if meter.source == "codex_rollout":
            retry_at = last_released + timedelta(seconds=CODEX_ROLLOUT_FLUSH_SECONDS)
            if retry_at > now_dt:
                resume = format_iso(retry_at)
        return Decision(
            False,
            f"{canonical_acct}: meter reading ({meter.read_at}) is not newer than last reservation release "
            f"({format_iso_us(last_released)})",
            (), meter_before=meter_dict, resume_at=resume,
        )

    # Even a refused route (including skip_peak) sets the day's baseline.
    day_start = pace.snapshot(canonical_acct, meter, policy, now_dt)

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

    if needs_proof and not _fable_proved_included(meter):
        return Decision(False, f"{canonical_acct}/{model}: live meter did not prove plan inclusion",
                        (), meter_before=meter_dict)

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

    reservations: list[state.Reservation] = []
    denials: list[str] = []
    resume_at: str | None = None
    # A boost replaces the cap and switches the daily pace off; billing guards are not affected.
    boost_cap = _active_boost(loaded["accounts"][canonical_acct], now_dt)

    for w in required_windows:
        win = meter.windows[w]
        used = Decimal(str(win.used_percent))
        held = held_by_win.get(w, Decimal(0))
        est = resolved_est[w]
        projected = used + held + est
        cap, strict = _window_cap_rule(policy, provider, w)
        if boost_cap is not None:
            cap = boost_cap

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

        capacity = cap - used - (STRICT_EPS if strict else Decimal("0"))
        # Daily pace allowance for week, fable and month (Amendments 2 #1); 5h windows use the cap only.
        if boost_cap is None and w in pace.PACED_WINDOWS and win.resets_at:
            start = day_start.get(w)
            if start is None:
                denials.append(f"{canonical_acct}/{w}: pace snapshot unavailable")
                continue
            # Spending since the day began is counted from raw readings; the stale margin
            # (already in `used` above) only ever narrows the cap check.
            pace_capacity, pace_reason, pace_resume = pace.evaluate(
                cap=float(cap), used_now=pace.raw_used(meter, w), used_start=start.used, held=float(held),
                est=float(est), resets_at=win.resets_at, now=now_dt, policy=policy,
                stale_margin=start.stale_margin,
            )
            if pace_reason:
                denials.append(f"{canonical_acct}/{w}: {pace_reason}")
                resume_at = _later_iso(resume_at, pace_resume)
                continue

            # record_intent checks this against concurrent holds under its write lock.
            if pace_capacity is not None:
                capacity = min(capacity, Decimal(str(pace_capacity)))
        if held + est > capacity:
            denials.append(
                f"{canonical_acct}/{w}: held {held:.2f}% + est {est:.2f}% exceeds capacity {capacity:.4f}%"
            )
            continue
        reservations.append(
            state.Reservation(
                window=w,
                points=float(est),
                # record_intent subtracts active holds only, so ended ones come off here.
                capacity=float(capacity - finished.get(w, Decimal(0))),
            )
        )

    if denials:
        return Decision(
            False,
            "; ".join(denials) + note,
            (),
            meter_before=meter_dict,
            resume_at=resume_at,
        )

    return Decision(
        True,
        "ok" + note,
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
        print(f"ALLOWED\t{acct}\t{mdl}\t{args.profile}\t{res_summary}{dec.reason.removeprefix('ok')}")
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
