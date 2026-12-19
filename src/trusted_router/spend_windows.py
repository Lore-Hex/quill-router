"""Fixed UTC calendar spend windows for per-key daily/weekly/monthly limits.

The windows are deliberately FIXED and LAZY (docs/design: key window limits):
- daily   = UTC midnight to midnight
- weekly  = ISO week, Monday 00:00 UTC
- monthly = 1st of the month 00:00 UTC

Counters live on the hot `tr_key_limit` row and are reset lazily: the settle
UPDATE (release_key) and the authorize check both compare the stored window
start against the current floor and treat an older window as zero. No cron, no
background jobs, no scans — approximate by design (in-flight holds are not
counted; a window boundary mid-request books to the window the settle lands in).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from dataclasses import dataclass
from typing import Any

# Window names, in the order they appear everywhere (columns, API fields).
WINDOWS = ("daily", "weekly", "monthly")

# Suggested per-window budgets, OFFERED (not applied) in the console when a user
# opts into spend limits. Anchored to the $200/mo plan; the ratios keep the
# windows coherent: weekly ~= half the monthly, daily ~= a fifth of the weekly.
# These are hints only — a key has no window limits unless the user sets them.
SUGGESTED_MONTHLY_MICRODOLLARS = 200_000_000  # $200/mo — matches the plan


def suggested_window_limits() -> dict[str, int]:
    """Suggested {window: microdollars} anchored to the monthly plan amount:
    weekly = monthly // 2, daily = weekly // 5 (=> $200 / $100 / $20)."""
    monthly = SUGGESTED_MONTHLY_MICRODOLLARS
    weekly = monthly // 2
    daily = weekly // 5
    return {"daily": daily, "weekly": weekly, "monthly": monthly}


SPEND_WINDOW_DECISION_STATE = "spend_window_rate_limit_decision"


@dataclass(frozen=True)
class KeyWindowLimitDecision:
    """The authoritative result of one per-key spend-window check.

    ``remaining`` is the settled spend headroom observed by the check. In-flight
    holds are intentionally absent because the limiter itself is approximate and
    does not count them. Keeping the response metadata on this object prevents a
    later counter read from disagreeing with the allow/deny decision.
    """

    window: str
    limit: int
    remaining: int
    resets_at: dt.datetime
    reset_seconds: int
    allowed: bool
    # The read timestamp of the one snapshot the check evaluated, Unix
    # nanoseconds: every row it summed is as of this instant. None where no
    # single snapshot was read (the strict path's read-write transaction, the
    # in-memory store). Metadata only, so it takes no part in equality.
    read_timestamp_ns: int | None = dataclasses.field(default=None, compare=False)


@dataclass(frozen=True)
class KeyLimitReserveResult:
    """One key-cap admission result, including the hold actually taken.

    ``reserved_microdollars`` is deliberately separate from the requested
    estimate. An uncapped or BYOK-excluded request takes no lifetime-cap hold,
    and settlement must preserve that authorize-time fact even if the key's
    configuration changes while the request is in flight.
    """

    window_decision: KeyWindowLimitDecision | None
    reserved_microdollars: int


class KeyWindowLimitExceeded(ValueError):
    """A per-window key spend limit blocked the request."""

    def __init__(self, decision: KeyWindowLimitDecision) -> None:
        super().__init__(f"key {decision.window} spend limit exceeded")
        self.decision = decision
        self.window = decision.window


class KeyLimitExceeded(ValueError):
    """The lifetime key cap blocked after an optional window check passed."""

    def __init__(self, decision: KeyWindowLimitDecision | None = None) -> None:
        super().__init__("key limit exceeded")
        self.decision = decision


# How far ahead of this clock the clock of another process that books usage can be.
# Those are milliseconds apart, so a window that starts further ahead is no clock's
# (clocksApart in fastpath/internal/store/keyusage.go).
CLOCKS_APART = dt.timedelta(minutes=1)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)

# ApiKey JSON config field per window (mirrored to tr_key_limit *_limit_micro).
LIMIT_FIELDS = {
    "daily": "limit_daily_microdollars",
    "weekly": "limit_weekly_microdollars",
    "monthly": "limit_monthly_microdollars",
}


def window_floors(now: dt.datetime) -> dict[str, dt.datetime]:
    """The current window start (UTC) for each window, given tz-aware `now`."""
    now = now.astimezone(dt.UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - dt.timedelta(days=now.weekday())  # ISO: Monday
    month = day.replace(day=1)
    return {"daily": day, "weekly": week, "monthly": month}


def window_resets_at(window: str, now: dt.datetime) -> dt.datetime:
    """When the given window next resets (UTC): the start of the next window."""
    floors = window_floors(now)
    if window == "daily":
        return floors["daily"] + dt.timedelta(days=1)
    if window == "weekly":
        return floors["weekly"] + dt.timedelta(days=7)
    if window == "monthly":
        start = floors["monthly"]
        return (start + dt.timedelta(days=32)).replace(day=1)
    raise ValueError(f"unknown window {window!r}")


def decide_key_window_limits(
    window_limits: dict[str, int],
    used_by_window: dict[str, int],
    amount_microdollars: int,
    *,
    now: dt.datetime,
) -> KeyWindowLimitDecision | None:
    """Return the window that governs this request, or ``None`` if uncapped.

    A rejecting window wins in the stable daily/weekly/monthly enforcement
    order. When every configured window allows the request, the window with the
    least absolute spend headroom is the useful policy for an agent deciding
    whether it can afford its next call.
    """
    decisions: list[KeyWindowLimitDecision] = []
    for window in WINDOWS:
        configured = window_limits.get(window)
        if configured is None:
            continue
        limit = int(configured)
        used = int(used_by_window.get(window, 0))
        remaining = max(0, limit - used)
        resets_at = window_resets_at(window, now)
        reset_seconds = max(0, math.ceil((resets_at - now).total_seconds()))
        decisions.append(
            KeyWindowLimitDecision(
                window=window,
                limit=limit,
                remaining=remaining,
                resets_at=resets_at,
                reset_seconds=reset_seconds,
                allowed=amount_microdollars <= remaining,
            )
        )
    if not decisions:
        return None
    rejected = next((decision for decision in decisions if not decision.allowed), None)
    if rejected is not None:
        return rejected
    return min(decisions, key=lambda decision: decision.remaining)


def spend_window_headers(
    decision: KeyWindowLimitDecision,
    *,
    retry_after: bool = False,
) -> dict[str, str]:
    """Serialize one spend-window verdict using the public HTTP convention."""
    headers = {
        "RateLimit-Limit": str(decision.limit),
        "RateLimit-Remaining": str(decision.remaining),
        "RateLimit-Reset": str(decision.reset_seconds),
    }
    if retry_after:
        headers["Retry-After"] = str(max(1, decision.reset_seconds))
    return headers


# The internal authorize route's header naming the read timestamp of the
# snapshot its window refusal evaluated (key_window_read_timestamp_headers).
KEY_WINDOW_READ_TIMESTAMP_HEADER = "X-TR-Key-Window-Read-Timestamp"


def key_window_read_timestamp_headers(decision: KeyWindowLimitDecision) -> dict[str, str]:
    """The read timestamp of the snapshot a window decision evaluated, as RFC 3339
    UTC with nine fractional digits, for the INTERNAL gateway authorize route only.

    The fast-path edge's decide shadow re-reads tr_key_limit at exactly this
    instant to tell a settle that landed between its own read and Python's (a
    race) from a parity defect of its own read (docs/design/
    fast-admission-e2-key-windows.md section 8.2 item 3). It carries nothing
    but the instant. Customer-facing routes and the response middleware use
    spend_window_headers alone and never send it. Empty when the decision has
    no single snapshot timestamp.
    """
    if decision.read_timestamp_ns is None:
        return {}
    return {KEY_WINDOW_READ_TIMESTAMP_HEADER: read_timestamp_rfc3339(decision.read_timestamp_ns)}


def read_timestamp_rfc3339(read_timestamp_ns: int) -> str:
    """A snapshot's read timestamp (Unix nanoseconds) as RFC 3339 UTC with
    exactly nine fractional digits and a Z: the one form the fast-path edge's
    shadow accepts for a read timestamp it re-reads at."""
    seconds, nanos = divmod(read_timestamp_ns, 1_000_000_000)
    instant = dt.datetime(1970, 1, 1, tzinfo=dt.UTC) + dt.timedelta(seconds=seconds)
    return f"{instant:%Y-%m-%dT%H:%M:%S}.{nanos:09d}Z"


def remember_spend_window_decision(
    request: Any | None,
    decision: KeyWindowLimitDecision | None,
) -> None:
    """Make a verdict available to response middleware without another read."""
    if request is not None and decision is not None:
        setattr(request.state, SPEND_WINDOW_DECISION_STATE, decision)


def spend_window_limit_error_message(decision: KeyWindowLimitDecision) -> str:
    reset = decision.resets_at.isoformat().replace("+00:00", "Z")
    return f"API key {decision.window} spend limit exceeded; resets at {reset}"


def key_window_limits(key: object) -> dict[str, int]:
    """The window limits CONFIGURED on an ApiKey (micro-dollars), omitting unset
    windows. Empty dict = no window limits. Used for alert-threshold reads AND,
    via enforced_window_limits, for blocking."""
    out: dict[str, int] = {}
    for window, field in LIMIT_FIELDS.items():
        value = getattr(key, field, None)
        if value is not None:
            out[window] = int(value)
    return out


def enforced_window_limits(key: object) -> dict[str, int]:
    """The window limits that BLOCK (429). Empty when the key is in alert mode
    (`budget_alert_only`) — alert-mode budgets never stop a working app; they
    email at settle instead (services/budget_alerts.py). Limit-mode keys enforce
    their configured windows."""
    if getattr(key, "budget_alert_only", False):
        return {}
    return key_window_limits(key)
