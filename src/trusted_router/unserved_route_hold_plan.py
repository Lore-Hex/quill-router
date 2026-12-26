"""Which evidenced routes the unserved-route hold will actually hold.

One planner for both sides of the hold. The hourly price refresh
(scripts/pricing/unserved_route_holds.py) uses it to decide what to write into
the provider manifests. The route-health pass uses it on the deployed
manifests to decide which routes' pages a pending hold replaces, so it never
replaces a page with a hold that the caps would refuse.

Repeat holds escalate. A route that qualifies again within REQUALIFY_WINDOW of
its previous hold lifting is held twice as long as last time (24h, 48h, 96h,
then MAX_HOLD_HOURS), and the route-health alert asks a human to consider a
permanent operator hold. The hold count and the lift time stay on the manifest
row so they survive refreshes; a route that stays out of the hold for the
whole window starts over at 24h.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable, Mapping, Sequence, Set
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from trusted_router import refreshed_data
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_COUNT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
    UNSERVED_ROUTE_LIFTED_AT_FIELD,
    UNSERVED_ROUTE_PRIOR_REASON_FIELD,
    UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
    provider_manifest_row_price_is_valid,
)

PACKAGED_MANIFEST_DIR = refreshed_data.PROVIDER_MODELS
MAX_ROUTES = 25
MAX_PROVIDER_FRACTION = 0.5
HOLD_HOURS = 24
# A route that re-qualifies within this long after its hold lifted is the same
# problem again, so its next hold doubles, up to MAX_HOLD_HOURS. The window
# must cover a lift reaching production (a refresh plus a snapshot rollout,
# see route_health.ROUTE_HOLD_APPLY_DEADLINE), the route's return to the probe
# rotation, the six-hour outage rule and its re-hold. Routes that stayed down
# in December 2026 re-qualified 31 to 67 hours after their lifts, so a 24-hour
# window made every one of those a first 24-hour hold: the escalation and its
# route-hold-repeat alert never fired, and each lift sent customers back to a
# broken route for a day. A test pins that.
REQUALIFY_WINDOW = timedelta(hours=96)
MAX_HOLD_HOURS = 7 * 24
# Hold stamps and evidence timestamps tolerate this much clock skew.
MAX_CLOCK_SKEW = timedelta(minutes=5)

Route = tuple[str, str]


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _hold_count(row: Any) -> int:
    """The row's hold count; 1 for a missing or malformed one."""
    count = row.get(UNSERVED_ROUTE_HOLD_COUNT_FIELD) if isinstance(row, dict) else None
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 1 else 1


def unserved_hold_hours(count: int) -> int:
    """Length of the count-th consecutive hold: 24h doubling, capped."""
    if count <= 1:
        return HOLD_HOURS
    return min(HOLD_HOURS << min(count - 1, 16), MAX_HOLD_HOURS)


def next_unserved_hold_count(row: Any, *, now: datetime) -> int:
    """The count a hold placed on this row now would carry.

    One more than the last hold when that hold lifted within REQUALIFY_WINDOW;
    otherwise 1. A missing, malformed or future-dated lift stamp starts over,
    so a bad stamp can only shorten a hold, never lengthen it.
    """
    if not isinstance(row, dict) or UNSERVED_ROUTE_HOLD_COUNT_FIELD not in row:
        return 1
    lifted_at = _parse_time(row.get(UNSERVED_ROUTE_LIFTED_AT_FIELD))
    if lifted_at is None or not -MAX_CLOCK_SKEW <= now - lifted_at <= REQUALIFY_WINDOW:
        return 1
    return _hold_count(row) + 1


def _forget_stale_hold_history(row: dict[str, Any], now: datetime) -> None:
    """Clear the repeat-hold record of a row that stayed out of the hold for
    the whole window (or whose record cannot be read)."""
    if UNSERVED_ROUTE_HOLD_COUNT_FIELD not in row and UNSERVED_ROUTE_LIFTED_AT_FIELD not in row:
        return
    if next_unserved_hold_count(row, now=now) == 1:
        row.pop(UNSERVED_ROUTE_HOLD_COUNT_FIELD, None)
        row.pop(UNSERVED_ROUTE_LIFTED_AT_FIELD, None)


def record_routability_before_hold(row: dict[str, Any]) -> None:
    """Record on ``row`` its routability before an unserved-route hold, for
    lift_expired_unserved_holds to restore. Call before the hold overwrites
    ``routable`` and ``routable_reason``."""
    prior = row.get("routable") is not False
    row[UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD] = prior
    reason = row.get("routable_reason")
    if not prior and isinstance(reason, str) and reason != UNSERVED_ROUTE_HOLD_REASON:
        row[UNSERVED_ROUTE_PRIOR_REASON_FIELD] = reason
    else:
        row.pop(UNSERVED_ROUTE_PRIOR_REASON_FIELD, None)


def _forget_prior_routability(row: dict[str, Any]) -> None:
    row.pop(UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD, None)
    row.pop(UNSERVED_ROUTE_PRIOR_REASON_FIELD, None)


def lift_expired_unserved_holds(
    rows: Iterable[Any], *, now: datetime, provider: str,
    discovered_rows: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Lift eligible expired holds in place; return the lifted model ids.

    A lifted row keeps its hold count and records when it lifted, so a quick
    re-qualification escalates the next hold. Its routability is restored to
    what it was when the hold was placed (record_routability_before_hold):
    ``routable: true`` for a routable row, written explicitly, unless it has
    since been delisted or lost its price; never routable for a row that was
    not. The record of a row that is not
    held is cleared once the re-qualify window has passed.
    """
    explicit = provider == "cloudflare-workers-ai"
    lifted = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("routable_reason") != UNSERVED_ROUTE_HOLD_REASON:
            _forget_stale_hold_history(row, now)
            # Left behind when another hold replaced this one (a failed canary).
            _forget_prior_routability(row)
            continue
        # A missing, malformed or future-dated stamp cannot prove the hold is
        # young; lift it rather than risk a hold that never expires.
        if _hold_is_live(row, now):
            continue
        # Cloudflare explicitly declares account funding, model pricing and
        # (for Clairic) canary status. A timer or a cached price proves none
        # of these. Only the fresh writer can restore that disposition.
        model = row.get("id")
        observed = discovered_rows.get(model, {}) if discovered_rows and isinstance(model, str) else {}
        # A hold placed before the prior state was recorded was placed on a
        # routable row: the planner holds only routable rows (_live).
        prior_routable = row.get(UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD) is not False
        if explicit and prior_routable and not row.get("missing_since"):
            funded = observed.get("routable") is True and observed.get("routable_reason") is None
            denied = observed.get("routable") is False and observed.get("routable_reason") in {
                "account-unfunded", "awaiting-price", "provider-canary-failed",
            }
            if not (funded or denied):
                continue
        row.pop(UNSERVED_ROUTE_HELD_AT_FIELD, None)
        row.pop(UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD, None)
        prior_reason = row.pop(UNSERVED_ROUTE_PRIOR_REASON_FIELD, None)
        row[UNSERVED_ROUTE_HOLD_COUNT_FIELD] = _hold_count(row)
        row[UNSERVED_ROUTE_LIFTED_AT_FIELD] = _iso(now)
        # While held, discovery could not record its own state (the hold
        # outranks it). Never lift into a delisted or unpriced routable row:
        # one such row expires the provider's whole manifest.
        # Judge the price as the row would be published once lifted: some
        # validators accept fields only on a row that is not routable.
        as_lifted = {key: value for key, value in row.items() if key not in {"routable", "routable_reason"}}
        if not prior_routable:
            # The hold never made this row unroutable; the lift must not make
            # it routable.
            row["routable"] = False
            if isinstance(prior_reason, str) and prior_reason:
                row["routable_reason"] = prior_reason
            else:
                row.pop("routable_reason", None)
        elif row.get("missing_since"):
            row["routable"] = False
            row["routable_reason"] = "delisted-upstream"
        elif explicit and observed["routable"] is False:
            row["routable"] = False
            row["routable_reason"] = observed["routable_reason"]
        elif not provider_manifest_row_price_is_valid(as_lifted):
            row["routable"] = False
            row["routable_reason"] = "awaiting-price" if explicit else "price-unavailable"
        else:
            # Explicit, as discovery and the strictest manifest checks write a
            # routable row; popping the key left it ambiguous.
            row["routable"] = True
            row.pop("routable_reason", None)
        lifted.append(str(row.get("id")))
    return lifted


def _routable(row: dict[str, Any]) -> bool:
    return row.get("routable") is not False


def _live(stem: str, row: dict[str, Any], now: datetime) -> bool:
    """A row that is routable in the manifest and not past a scheduled
    retirement at ``now``.

    A scheduled retirement (provider_lifecycle) stops a route without touching
    its manifest row, which stays marked routable. Such a row is not a route
    this step can hold, and it must not count as one the provider still
    serves: a provider whose other rows have all retired would otherwise have
    its last live route held, and the half-of-a-provider limit would be
    measured against rows that serve nothing.

    This is as far as the manifest alone can say. The catalog drops more rows
    than these (routes held by an operator, models a host is not allowed to
    resell, rows outside a host's allowlist), so the planner's callers also
    say which routes are served; see ``served`` on plan_unserved_route_holds.
    """
    return _routable(row) and not provider_model_retired(stem, row["id"], _upstream_id(row), at=now)


def _upstream_id(row: dict[str, Any]) -> str | None:
    upstream = row.get("upstream_id")
    return upstream if isinstance(upstream, str) else None


def live_route_ids(stem: str, rows: Iterable[Any], *, now: datetime) -> list[str]:
    """The provider's routes at ``now``, in manifest order: the rows the
    planner may hold and counts as served."""
    return list(dict.fromkeys(
        row["id"] for row in rows
        if isinstance(row, dict) and isinstance(row.get("id"), str) and _live(stem, row, now)
    ))


def _held(row: Any) -> bool:
    return isinstance(row, dict) and row.get("routable_reason") == UNSERVED_ROUTE_HOLD_REASON


def plan_unserved_route_holds(
    evidence: set[Route] | None,
    manifests: Sequence[tuple[str, list[Any]]],
    *,
    manifest_stems: Iterable[str],
    extra_held: int = 0,
    now: datetime,
    served: Set[Route] | None = None,
) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Return ([(manifest index, row to hold)], notes).

    ``manifests`` are (provider manifest stem, model rows) pairs the caller may
    change; ``manifest_stems`` names every manifest that exists, including
    ones the caller leaves untouched; ``extra_held`` counts holds in those.
    ``now`` is the time the rows are judged at: a row past its scheduled
    retirement is not a route (see _live).

    ``served`` is every route the provider serves on our own key and the
    route probes watch (probed_routes.probed_routes), as (manifest stem, model
    id). Only those can be held, and the per-provider limits count only
    those: a manifest lists many rows the catalog never serves, and counting
    them let "half of the provider" cover every route it does serve. ``None``
    means the caller has no catalog for these manifests (a sweep or a test on
    its own rows) and every live row counts as served.
    """
    notes: list[str] = []
    by_provider: dict[str, set[str]] = {}
    if evidence is None:
        notes.append("unserved-route evidence unavailable; holding nothing")
    elif len(evidence) > MAX_ROUTES:
        notes.append(f"{len(evidence)} unserved routes exceed the {MAX_ROUTES}-route cap; holding nothing")
    else:
        for provider, model in evidence:
            by_provider.setdefault(provider, set()).add(model)
        for provider in sorted(set(by_provider) - set(manifest_stems)):
            notes.append(f"{provider}: no provider manifest; not held")

    planned: list[tuple[int, dict[str, Any]]] = []
    for index, (stem, rows) in enumerate(manifests):
        wanted = by_provider.get(stem, set())
        if not wanted:
            continue
        live_rows = {
            row["id"]: row for row in rows
            if isinstance(row, dict) and isinstance(row.get("id"), str) and _live(stem, row, now)
        }
        routable_rows = {
            model: row for model, row in live_rows.items()
            if served is None or (stem, model) in served
        }
        targets = sorted(wanted & set(routable_rows))
        # A held row past its scheduled retirement is no longer a route on
        # either side of the limits.
        already_held = {
            row.get("id") for row in rows
            if _held(row) and isinstance(row.get("id"), str)
            and not provider_model_retired(stem, row["id"], _upstream_id(row), at=now)
        }
        marked_routable = {
            row["id"] for row in rows
            if isinstance(row, dict) and isinstance(row.get("id"), str) and _routable(row)
        }
        for model in sorted(wanted - set(routable_rows) - already_held):
            if model in marked_routable:
                notes.append(f"{stem}: {model} is not a route this provider serves; not held")
            else:
                notes.append(f"{stem}: {model} is not a routable manifest row; not held")
        # Rows this step already holds count on both sides, so the cap
        # cannot ratchet a provider down one partial run at a time.
        unserved = len(targets) + len(already_held)
        candidates = len(routable_rows) + len(already_held)
        if targets and (
            unserved > MAX_PROVIDER_FRACTION * candidates
            or len(targets) >= len(routable_rows)
        ):
            notes.append(
                f"{stem}: {unserved} of {candidates} routes unserved; "
                "provider-wide problem, holding none"
            )
            targets = []
        planned.extend((index, routable_rows[model]) for model in targets)

    # Held routes stop being probed and drop out of the evidence, so the
    # route cap must count the holds already in place: otherwise it bounds
    # only each hourly run and a rolling problem accumulates without limit.
    held_total = extra_held + sum(1 for _, rows in manifests for row in rows if _held(row))
    if planned and held_total + len(planned) > MAX_ROUTES:
        notes.append(
            f"{held_total} held + {len(planned)} new unserved routes exceed the "
            f"{MAX_ROUTES}-route cap; holding nothing new"
        )
        planned = []
    return planned, notes


def _hold_is_live(row: Any, now: datetime) -> bool:
    if not _held(row):
        return False
    held_at = _parse_time(row.get(UNSERVED_ROUTE_HELD_AT_FIELD))
    hours = unserved_hold_hours(_hold_count(row))
    return held_at is not None and -MAX_CLOCK_SKEW <= now - held_at < timedelta(hours=hours)


def _manifest_rows(manifest_dir: Path | None) -> list[tuple[str, list[Any]]]:
    manifests: list[tuple[str, list[Any]]] = []
    for path in sorted((manifest_dir or PACKAGED_MANIFEST_DIR).glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and isinstance(raw.get("models"), list):
            manifests.append((path.stem, raw["models"]))
    return manifests


def applied_unserved_route_holds(
    *, manifest_dir: Path | None = None, now: datetime | None = None,
) -> set[Route]:
    """The routes the deployed manifests hold now: an unserved-route hold
    whose stamp has not expired (the same test lift_expired_unserved_holds
    applies, so an expired hold is not counted as live)."""
    now = now or datetime.now(UTC)
    return {
        (stem, row["id"])
        for stem, rows in _manifest_rows(manifest_dir)
        for row in rows
        if _hold_is_live(row, now) and isinstance(row.get("id"), str)
    }


def recently_lifted_routes(
    *, manifest_dir: Path | None = None, now: datetime | None = None,
) -> dict[Route, datetime]:
    """When each route's last hold lifted, in the deployed manifests, for the
    routable rows still inside REQUALIFY_WINDOW. A malformed or future-dated
    stamp is left out, so it can never make a hold easier to place. Judged
    like next_unserved_hold_count, so a route held on this is always a repeat."""
    now = now or datetime.now(UTC)
    lifted: dict[Route, datetime] = {}
    for stem, rows in _manifest_rows(manifest_dir):
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not _routable(row):
                continue
            when = _parse_time(row.get(UNSERVED_ROUTE_LIFTED_AT_FIELD))
            if when is not None and when <= now and next_unserved_hold_count(row, now=now) > 1:
                lifted[(stem, row["id"])] = when
    return lifted


def served_with_lifted(served: Set[Route] | None, stem: str, lifted: Iterable[str]) -> Set[Route] | None:
    """``served`` plus the routes whose hold just lifted. A catalog built
    while a route was held does not serve it, and the route is served again
    once the lift is published; it was held as a served route."""
    if served is None:
        return None
    return frozenset(served) | {(stem, model) for model in lifted}


def drop_failures_predating_lift(
    evidence: Set[Route],
    manifests: Iterable[tuple[str, Sequence[Any]]],
    last_failures: Mapping[Route, datetime],
    *,
    now: datetime,
    lifted_this_run: Set[Route] = frozenset(),
) -> tuple[set[Route], list[str]]:
    """The evidence less routes whose newest failure is no later than their
    row's last lift, with a note for each dropped route.

    Probes stop while a route is held, so right after a lift its newest
    samples are still the failures that placed the hold, and they qualify as
    evidence for hours (route_health.UNSERVED_MAX_AGE). The probe-gap rule only
    compares consecutive samples, so it cannot tell. The next probe decides
    instead: a success clears the streak; a new failure is later than the lift
    and holds the route again, escalated.

    Only a lift from an earlier run counts: a hold lifted in this run (it
    expired) was never published as lifted, so its evidence is judged as
    before. A route without a known newest failure, or with a lift stamp from
    the future, is not excused. Evidence over MAX_ROUTES is returned whole, so
    the route cap still measures what route health reported."""
    if len(evidence) > MAX_ROUTES or not last_failures:
        return set(evidence), []
    lifts: dict[Route, datetime] = {}
    for stem, rows in manifests:
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            when = _parse_time(row.get(UNSERVED_ROUTE_LIFTED_AT_FIELD))
            if when is not None and when <= now + MAX_CLOCK_SKEW and (stem, row["id"]) not in lifted_this_run:
                lifts[(stem, row["id"])] = when
    kept: set[Route] = set()
    notes: list[str] = []
    for route in sorted(evidence):
        last, lift = last_failures.get(route), lifts.get(route)
        if last is not None and lift is not None and last <= lift:
            notes.append(f"{route[0]}: {route[1]} not held; its newest failure ({_iso(last)}) "
                         f"predates its lift ({_iso(lift)}), so the next probe decides")
            continue
        kept.add(route)
    return kept, notes


def drop_unproven_trials(
    evidence: Set[Route],
    manifests: Iterable[tuple[str, Sequence[Any]]],
    trials: Mapping[Route, datetime | None],
    *,
    now: datetime,
) -> tuple[set[Route], list[str]]:
    """The evidence less trial routes that these manifests do not confirm.

    ``trials`` are the routes evidenced only by the shorter rule for a
    recently lifted route, with the lift they were judged on. That judgement
    read the deployed manifests, some time ago; the ones written here may
    differ. The trial stands only when this row shows the same lift, still
    inside REQUALIFY_WINDOW, so the hold is a repeat. Otherwise the next
    evidence, or the full rules, decide. Evidence over MAX_ROUTES is returned
    whole, so the route cap still measures what route health reported."""
    if not trials or len(evidence) > MAX_ROUTES:
        return set(evidence), []
    confirmed: set[Route] = set()
    for stem, rows in manifests:
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            judged = trials.get((stem, row["id"]))
            lift = _parse_time(row.get(UNSERVED_ROUTE_LIFTED_AT_FIELD))
            if (
                judged is not None and judged == lift and judged <= now
                and next_unserved_hold_count(row, now=now) > 1
            ):
                confirmed.add((stem, row["id"]))
    dropped = sorted((evidence & trials.keys()) - confirmed)
    return set(evidence) - set(dropped), [
        f"{provider}: {model} not held; its few failures count only after the lift "
        "they were judged on, which this manifest does not show"
        for provider, model in dropped
    ]


def pending_unserved_route_holds(
    evidence: set[Route], *, manifest_dir: Path | None = None, now: datetime | None = None,
    served: Set[Route] | None = None, last_failures: Mapping[Route, datetime] | None = None,
) -> set[Route]:
    """The evidenced routes the next refresh would hold, judged on copies of
    the deployed manifests after the same expiry lift the refresh applies
    first. Quarantine state is not known here."""
    return set(pending_unserved_route_hold_counts(
        evidence, manifest_dir=manifest_dir, now=now, served=served, last_failures=last_failures,
    ))


def pending_unserved_route_hold_counts(
    evidence: set[Route], *, manifest_dir: Path | None = None, now: datetime | None = None,
    served: Set[Route] | None = None, last_failures: Mapping[Route, datetime] | None = None,
    trials: Mapping[Route, datetime | None] | None = None,
) -> dict[Route, int]:
    """pending_unserved_route_holds, with the hold count each would carry
    (above 1 for a repeat hold, see next_unserved_hold_count). ``served`` is
    the planner's: the routes this deployment serves and probes.
    ``last_failures`` is each evidenced route's newest failure; the refresh
    applies drop_failures_predating_lift with it, and so does this.
    ``trials`` goes to drop_unproven_trials, as in the refresh."""
    now = now or datetime.now(UTC)
    manifests: list[tuple[str, list[Any]]] = []
    lifted_this_run: set[Route] = set()
    for stem, raw_rows in _manifest_rows(manifest_dir):
        rows = copy.deepcopy(raw_rows)
        lifted = lift_expired_unserved_holds(rows, now=now, provider=stem)
        lifted_this_run.update((stem, model) for model in lifted)
        served = served_with_lifted(served, stem, lifted)
        manifests.append((stem, rows))
    evidence, _lift_notes = drop_failures_predating_lift(
        evidence, manifests, last_failures or {}, now=now, lifted_this_run=lifted_this_run,
    )
    evidence, _trial_notes = drop_unproven_trials(evidence, manifests, trials or {}, now=now)
    planned, _notes = plan_unserved_route_holds(
        evidence, manifests, manifest_stems=[stem for stem, _ in manifests], now=now, served=served,
    )
    return {
        (manifests[index][0], str(row["id"])): next_unserved_hold_count(row, now=now)
        for index, row in planned
    }
