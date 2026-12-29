"""Live provider-state checks skip what a reviewed hold keeps dark on purpose.

The holds live in trusted_router.provider_contracts; nothing here names a
provider. A hold is a decision, not drift, so a freshness report must not
fail on it, and the hold is cleared only through its own reviewed process.

The hourly price refresh places a hold of its own, without review: a listed
route whose provider refuses every request is held as provider-route-unserved
(scripts/pricing/unserved_route_holds.py) on whichever routable row the
evidence names, and the shared manifest writers carry it forward until that
step lifts it. The refresh publishes only if this suite passes on the snapshot
that hold is in, so a release test that expects a committed row to route says
"routes, or row_on_unserved_route_hold". On 2026-11-26 one Cloudflare row was
held and a test that listed the states a row may be in, without this one,
failed the refresh's own snapshot.
"""

from __future__ import annotations

import json
import re
import warnings
from datetime import UTC, date, datetime, timedelta
from typing import Any

from trusted_router.catalog_ingest import (
    _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS,
    _PROVIDER_MODELS_DIR,
)
from trusted_router.provider_contracts import provider_route_reviewed_hold
from trusted_router.provider_manifest_policy import (
    _CANARY_QUARANTINE_REASONS,
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
    UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD,
)
from trusted_router.unserved_route_hold_plan import (
    MAX_CLOCK_SKEW,
    _hold_count,
    _parse_time,
    unserved_hold_hours,
)


def manifest_rows(provider: str) -> list[dict[str, Any]]:
    path = _PROVIDER_MODELS_DIR / f"{provider}.json"
    if not path.exists():
        return []
    rows = json.loads(path.read_text(encoding="utf-8")).get("models", [])
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]


def row_on_reviewed_hold(provider: str, row: dict[str, Any]) -> bool:
    upstream = row.get("upstream_id")
    return provider_route_reviewed_hold(
        provider, row["id"], upstream if isinstance(upstream, str) else None
    )


def row_on_unserved_route_hold(row: dict[str, Any]) -> bool:
    """The refresh's own hold, exactly as its step writes it: unroutable, with
    that step's reason and the time it was held. A row that is unroutable for
    any other reason (a failed canary, a delisting, a missing price, an
    operator hold) is not on this hold."""
    return (
        row.get("routable") is False
        and row.get("routable_reason") == UNSERVED_ROUTE_HOLD_REASON
        and bool(row.get(UNSERVED_ROUTE_HELD_AT_FIELD))
    )


def provider_fully_on_reviewed_hold(provider: str) -> bool:
    """Every row the provider still lists is held by a reviewed decision."""
    listed = [row for row in manifest_rows(provider) if row.get("routable") is not False]
    return bool(listed) and all(row_on_reviewed_hold(provider, row) for row in listed)


def vendor_prefixes_on_reviewed_hold() -> set[str]:
    """Vendor prefixes with a manifest row that a reviewed hold keeps dark."""
    prefixes: set[str] = set()
    for path in _PROVIDER_MODELS_DIR.glob("*.json"):
        raw = json.loads(path.read_text(encoding="utf-8"))
        provider = raw.get("provider") if isinstance(raw, dict) else None
        if not isinstance(provider, str):
            continue
        prefixes.update(
            row["id"].split("/")[0]
            for row in manifest_rows(path.stem)
            if "/" in row["id"] and row_on_reviewed_hold(provider, row)
        )
    return prefixes


# What scripts/pricing/base.py reconcile_manifest_tombstones writes on a
# provider's second miss: the row stays listed, unroutable, with the day it
# went missing.
DELISTED_REASON = "delisted-upstream"
# What a reader writes when a provider's own list no longer confirms which
# weights stand behind a dated model: Tinfoil moved the name it served 1017
# under to 1214. The reader frees the row again once the list confirms it.
REVISION_UNCONFIRMED_REASON = "upstream-revision-unconfirmed"
_DATED_REASONS = frozenset({DELISTED_REASON, REVISION_UNCONFIRMED_REASON})


def row_delisted_by_refresh(row: dict[str, Any]) -> bool:
    """The refresh's tombstone for a model the provider stopped listing."""
    return (
        row.get("routable") is False
        and row.get("routable_reason") == DELISTED_REASON
        and bool(row.get("missing_since"))
    )


def row_taken_down_by_refresh(row: dict[str, Any]) -> bool:
    """Every state the hourly refresh can put a routable row in on its own,
    with no review: delisted, held as unserved, held because the provider no
    longer confirms the dated weights, or quarantined after a failed
    canary (the reasons provider_manifest_policy accepts for a quarantine).
    A release test that expects a committed row to route accepts these; a row
    unroutable for any other reason (an operator hold, a missing price) still
    fails it."""
    return (
        row_on_unserved_route_hold(row)
        or row_delisted_by_refresh(row)
        or (row.get("routable") is False and row.get("routable_reason") == REVISION_UNCONFIRMED_REASON
            and bool(row.get("missing_since")))
        or (row.get("routable") is False and row.get("routable_reason") in _CANARY_QUARANTINE_REASONS)
    )


def committed_rows(provider: str, model_id: str) -> list[dict[str, Any]]:
    """The provider's committed manifest rows for the model: one, as a rule."""
    return [row for row in manifest_rows(provider) if row["id"] == model_id]


def committed_row(provider: str, model_id: str) -> dict[str, Any] | None:
    """The provider's committed manifest row for the model, if it lists one."""
    return next(iter(committed_rows(provider, model_id)), None)


def committed_route_taken_down(endpoint_id: str) -> bool:
    """The committed row behind a route id ("model@provider/kind") is in a
    state the refresh puts rows in on its own (row_taken_down_by_refresh)."""
    model_id, _, rest = endpoint_id.rpartition("@")
    row = committed_row(rest.split("/", 1)[0], model_id)
    return row is not None and row_taken_down_by_refresh(row)


# A hold ends in the first refresh after its time. The refresh runs every hour
# and may miss a few.
HOLD_OVERRUN = timedelta(hours=6)
ROUTE_ID = re.compile(r"(?P<model>.+)@(?P<provider>[a-z0-9-]+)/(?P<kind>prepaid|byok)")


def why_dark(row: dict[str, Any], *, now: datetime | None = None) -> str | None:
    """Why the refresh itself keeps this row dark, until it brings the row back
    by itself: the provider delisted the model or no longer confirms its dated
    weights, or the route is held as unserved. None when nothing on record explains it, or the hold should have
    ended by now, or it lies on a row that was dark before it and stays so
    after. A failed canary does not count: at some providers only a person may
    lift it. A row that is wrong in any way explains nothing, by the
    same rules as the refresh reads it with
    (trusted_router.unserved_route_hold_plan)."""
    now = now or datetime.now(UTC)
    reason = row.get("routable_reason")
    if row.get("routable") is not False:
        return None
    if isinstance(reason, str) and reason in _DATED_REASONS:
        since = row.get("missing_since")
        try:
            day = date.fromisoformat(since)
        except (TypeError, ValueError):
            return None
        return f"{reason} since {since}" if day.isoformat() == since and day <= now.date() else None
    if reason != UNSERVED_ROUTE_HOLD_REASON or row.get(UNSERVED_ROUTE_PRIOR_ROUTABLE_FIELD) is False:
        return None
    try:
        held_at = _parse_time(row.get(UNSERVED_ROUTE_HELD_AT_FIELD))
    except OverflowError:  # a time of year 1 in another zone
        return None
    if held_at is None or held_at > now + MAX_CLOCK_SKEW:
        return None
    ends = held_at + timedelta(hours=unserved_hold_hours(_hold_count(row)))
    if now > ends + HOLD_OVERRUN:
        return None
    return f"{reason}, held until {ends:%Y-%m-%d %H:%MZ}"


def assert_still_served(endpoint_id: str, *, timed_hold_only: bool = False) -> bool:
    """For a provider_health test that names a route: true when it is served
    now (and not only listed in a file that has expired), false when the
    refresh took it down and says why, which the report shows as a warning.
    Anything else fails.

    A test that wanted the route served whatever happened stayed red from the
    hour a provider dropped the model until someone edited the test. In
    December 2026 the hourly report was red for days over seven such names, and
    a new failure in it would have looked like the old ones.

    timed_hold_only is for a route something else depends on, such as a fixed
    host chain: a hold, which ends by itself, still explains it, and the
    provider dropping the model or its dated weights, which does not, fails."""
    route = ROUTE_ID.fullmatch(endpoint_id)
    assert route, f"{endpoint_id} is no route: model@provider/prepaid or /byok"
    from trusted_router.catalog import endpoints_for_model

    endpoints = {endpoint.id: endpoint for endpoint in endpoints_for_model(route["model"])}
    if endpoint_id in endpoints:
        usage = endpoints[endpoint_id].usage_type
        assert usage == {"prepaid": "Credits", "byok": "BYOK"}[route["kind"]], f"{endpoint_id} is a {usage} route"
        return True
    # A hold takes the prepaid route down. The provider's BYOK route goes with it
    # only where its file decides about every route. Where the model has several
    # rows, each one must be explained: a listed one should have a route.
    rows = committed_rows(route["provider"], route["model"])
    reasons = [
        None if timed_hold_only and row.get("routable_reason") in tuple(_DATED_REASONS) else why_dark(row)
        for row in rows
        if route["kind"] == "prepaid" or row.get("routable_reason") == DELISTED_REASON
        or route["provider"] in _AUTHORITATIVE_PROVIDER_MANIFEST_SLUGS
    ]
    reason = ", ".join(filter(None, reasons)) if len(reasons) == len(rows) and all(reasons) else None
    assert reason, f"{endpoint_id} is not served, and the refresh recorded no reason that still holds"
    warnings.warn(f"{endpoint_id} is not served: {reason}", stacklevel=2)
    return False


def assert_provider_still_serves(model_id: str, provider: str) -> bool:
    """The same for a test that wants the model at the provider, paid either
    way. A hold explains only the prepaid route: the one with the customer's own
    key stays up during it, so where the provider takes such keys, that one must
    be there or have a reason of its own. For models the provider sells both ways."""
    from trusted_router.catalog import PROVIDERS

    served = assert_still_served(f"{model_id}@{provider}/prepaid")
    if not served and PROVIDERS[provider].supports_byok:
        assert_still_served(f"{model_id}@{provider}/byok")
    return served
