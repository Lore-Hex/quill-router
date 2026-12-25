"""Hold listed provider routes that the provider refuses to serve.

A provider can keep a model in its /models list while answering every request
for it with "model not found" or "not available". Discovery sees the listing,
so the route stays routable, and customer requests try it first and fail over.
The per-provider refresh canaries cannot catch this: they probe only new routes
and routes already held by a failed canary (``models_requiring_canary``), and
several providers have no inference credential in the refresh at all.

The control plane already observes the failure: configured-route probes
classify the responses as ``unsupported_route``. ``/route-health/unserved.json``
publishes the routes whose newest probes form a long model-not-served streak,
or have failed every probe for six hours (a sustained per-route outage, such
as Chutes answering 502 for one model while serving the rest), see
``trusted_router.synthetic.route_health.evaluate_unserved_routes``. This
step, run after the provider refresh, applies that evidence to the committed
manifests:

* each listed route that is routable in its provider's manifest is held with
  ``routable_reason: provider-route-unserved`` and ``unserved_held_at``;
* a first hold expires after ``HOLD_HOURS``. The route becomes routable again,
  the configured-route probes resume on the real serving path, and if the
  provider still refuses it the next streak holds it again. A route that
  recovered stays lifted. Expiry runs even when evidence is unavailable,
  because lifting only restores what discovery published;
* a repeat hold escalates: a route held again within ``REQUALIFY_WINDOW`` of
  its last hold lifting is held twice as long as last time (24h, 48h, 96h,
  capped at ``MAX_HOLD_HOURS``). The row keeps ``unserved_hold_count`` and
  ``unserved_lifted_at`` after a lift so the count survives refreshes; a route
  that stays out of the hold for the whole window starts over at 24h. The
  route-health alert asks a human to consider a permanent operator hold;
* a route whose last hold lifted within ``REQUALIFY_WINDOW`` is on trial: the
  evidence lists it after fewer failures (``TRIAL_MIN_SAMPLES``), as long as
  every probe since the lift failed. One success ends the trial. The evidence
  names that lift (``trial_lifted_at``), and the route is held only when the row
  being written shows the same one (unserved_route_hold_plan.drop_unproven_trials);
* when the evidence cannot be read, is malformed or stale, nothing is held;
* a row is not held again on failures that all predate its last lift (from
  an earlier run): the evidence's ``last_failure_at`` must be later than the
  row's ``unserved_lifted_at`` (unserved_route_hold_plan.
  drop_failures_predating_lift, which route health's pending-hold view applies
  too). The next probe decides: a success clears the streak, and a new failure
  holds it again (escalated);
* a provider is never held wholesale: a run that would leave more than half
  of the routes a provider serves held by this step (counting earlier holds),
  or would hold the last route it serves, holds none of that provider's
  rows. A provider's routes are the ones the catalog serves on our own key
  and the route probes watch, not every row its manifest lists; a row past
  its scheduled retirement is not one of them. A run
  listing more than ``MAX_ROUTES`` routes holds nothing, and no new hold is
  placed while it would leave more than ``MAX_ROUTES`` rows held in total;
* an expired hold on a row discovery has since delisted or left unpriced
  becomes ``delisted-upstream`` or ``price-unavailable``, never routable;
* a hold records the row's routability (``unserved_prior_routable``) and the
  lift restores it with an explicit ``routable`` value: ``true`` for a row
  that was routable, and never routable for one that was not.

Holds use a reason the shared writers treat as an operator hold. For Cloudflare,
expiry only permits its fresh discovery writer to restore the account's explicit
route state; the generic timer pass cannot infer funding from a cached price.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Set
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from scripts.pricing.checkout import require_own_data
from trusted_router import refreshed_data
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HELD_AT_FIELD,
    UNSERVED_ROUTE_HOLD_COUNT_FIELD,
    UNSERVED_ROUTE_HOLD_REASON,
    UNSERVED_ROUTE_LIFTED_AT_FIELD,
)
from trusted_router.unserved_route_hold_plan import (
    HOLD_HOURS,
    MAX_CLOCK_SKEW,
    MAX_HOLD_HOURS,
    MAX_PROVIDER_FRACTION,
    MAX_ROUTES,
    REQUALIFY_WINDOW,
    drop_failures_predating_lift,
    drop_unproven_trials,
    lift_expired_unserved_holds,
    next_unserved_hold_count,
    plan_unserved_route_holds,
    record_routability_before_hold,
    served_with_lifted,
    unserved_hold_hours,
)

SOURCE = "https://trustedrouter.com/route-health/unserved.json"
MANIFEST_DIR = refreshed_data.PROVIDER_MODELS
HELD_AT_FIELD = UNSERVED_ROUTE_HELD_AT_FIELD
HOLD_COUNT_FIELD = UNSERVED_ROUTE_HOLD_COUNT_FIELD
LIFTED_AT_FIELD = UNSERVED_ROUTE_LIFTED_AT_FIELD
MAX_EVIDENCE_AGE = timedelta(hours=2)
__all__ = [
    "HOLD_HOURS", "MAX_CLOCK_SKEW", "MAX_HOLD_HOURS", "MAX_PROVIDER_FRACTION", "MAX_ROUTES",
    "REQUALIFY_WINDOW",
    "apply_unserved_route_holds", "evidence_last_failures", "evidence_trials", "parse_evidence",
]

Route = tuple[str, str]


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_evidence(payload: Any, *, now: datetime) -> set[Route]:
    """Validate the published evidence. Raises ValueError on anything doubtful."""
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("unsupported unserved-route evidence")
    generated = _parse_time(payload.get("generated_at"))
    if generated is None or not -MAX_CLOCK_SKEW <= now - generated <= MAX_EVIDENCE_AGE:
        raise ValueError("unserved-route evidence is stale or future-dated")
    rows = payload.get("routes")
    if not isinstance(rows, list):
        raise ValueError("unserved-route evidence has no routes list")
    routes: set[Route] = set()
    for row in rows:
        provider = row.get("provider") if isinstance(row, dict) else None
        model = row.get("model") if isinstance(row, dict) else None
        if not isinstance(provider, str) or not provider or "/" in provider or not isinstance(model, str) or not model:
            raise ValueError("malformed unserved-route evidence row")
        routes.add((provider, model))
    return routes


def evidence_last_failures(payload: Any) -> dict[Route, datetime]:
    """Each evidenced route's newest failure, where the evidence states it.
    A route without a readable ``last_failure_at`` is simply absent, so no
    lift can excuse it (see apply_unserved_route_holds)."""
    rows = payload.get("routes") if isinstance(payload, dict) else None
    failures: dict[Route, datetime] = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        provider, model = row.get("provider"), row.get("model")
        when = _parse_time(row.get("last_failure_at"))
        if isinstance(provider, str) and isinstance(model, str) and when is not None:
            failures[(provider, model)] = when
    return failures


def evidence_trials(payload: Any) -> dict[Route, datetime | None]:
    """The routes evidenced only by the trial rule, with the lift it was judged
    on. An unreadable lift is None, which no manifest can confirm."""
    rows = payload.get("routes") if isinstance(payload, dict) else None
    return {
        (row["provider"], row["model"]): _parse_time(row["trial_lifted_at"])
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict) and row.get("trial_lifted_at") is not None
        and isinstance(row.get("provider"), str) and isinstance(row.get("model"), str)
    }


def fetch_evidence(
    source: str,
) -> tuple[set[Route], dict[Route, datetime], dict[Route, datetime | None]]:
    response = httpx.get(source, timeout=30.0, follow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    # Judge freshness after the response: a cache miss builds the evidence
    # while the request is in flight.
    return (
        parse_evidence(payload, now=datetime.now(UTC)),
        evidence_last_failures(payload),
        evidence_trials(payload),
    )


def _load(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) and isinstance(raw.get("models"), list) else None


def apply_unserved_route_holds(
    evidence: set[Route] | None,
    *,
    manifest_dir: Path = MANIFEST_DIR,
    now: datetime | None = None,
    frozen: frozenset[str] = frozenset(),
    served: Set[Route] | None = None,
    last_failures: dict[Route, datetime] | None = None,
    trials: dict[Route, datetime | None] | None = None,
) -> list[str]:
    """Lift expired holds, then hold the evidenced routes. Returns notes.

    ``last_failures`` is each evidenced route's newest failure
    (evidence_last_failures). A route whose newest failure is no later than
    its row's last lift is not held on that evidence. ``trials``
    (evidence_trials) are held only when the row shows the lift they rest on.

    ``frozen`` names manifests (by file stem) this step must leave byte for
    byte: a quarantined provider's committed manifest (scripts/pricing/
    quarantine.py). Lifting an expired hold there would re-enable a route
    the quarantine is keeping exactly as published.

    ``served`` is the planner's: the routes the catalog built from these
    manifests serves and probes. Only they are held or counted. ``None``
    counts every live row (a caller with no catalog for ``manifest_dir``).
    """
    now = now or datetime.now(UTC)
    notes: list[str] = []
    manifest_stems = [path.stem for path in manifest_dir.glob("*.json")]
    manifests: list[tuple[Path, dict[str, Any], bool]] = []
    lifted_this_run: set[Route] = set()
    frozen_held = 0
    for path in sorted(manifest_dir.glob("*.json")):
        raw = _load(path)
        if path.stem in frozen:
            notes.append(f"{path.stem}: quarantined; manifest left as published")
            # Its holds still count against the global route cap.
            frozen_held += sum(
                1 for row in (raw or {}).get("models", [])
                if isinstance(row, dict) and row.get("routable_reason") == UNSERVED_ROUTE_HOLD_REASON
            )
            continue
        if raw is None:
            continue
        before = json.dumps(raw["models"], sort_keys=True)
        lifted = lift_expired_unserved_holds(raw["models"], now=now, provider=path.stem)
        lifted_this_run.update((path.stem, model) for model in lifted)
        served = served_with_lifted(served, path.stem, lifted)
        if lifted:
            notes.append(f"{path.stem}: lifted expired unserved-route hold on {', '.join(sorted(lifted))}")
        # A lift, or clearing a stale repeat-hold record, changes the file.
        manifests.append((path, raw, json.dumps(raw["models"], sort_keys=True) != before))

    if evidence and last_failures:
        evidence, lift_notes = drop_failures_predating_lift(
            evidence, [(path.stem, raw["models"]) for path, raw, _ in manifests], last_failures,
            now=now, lifted_this_run=lifted_this_run,
        )
        notes.extend(lift_notes)
    if evidence and trials:
        evidence, trial_notes = drop_unproven_trials(
            evidence, [(path.stem, raw["models"]) for path, raw, _ in manifests], trials, now=now,
        )
        notes.extend(trial_notes)
    planned, plan_notes = plan_unserved_route_holds(
        evidence,
        [(path.stem, raw["models"]) for path, raw, _ in manifests],
        manifest_stems=manifest_stems,
        extra_held=frozen_held,
        now=now,
        served=served,
    )
    notes.extend(plan_notes)

    changed = {index for index, (_, _, lifted) in enumerate(manifests) if lifted}
    for index, row in planned:
        count = next_unserved_hold_count(row, now=now)
        record_routability_before_hold(row)
        row["routable"] = False
        row["routable_reason"] = UNSERVED_ROUTE_HOLD_REASON
        row[HELD_AT_FIELD] = _iso(now)
        row[HOLD_COUNT_FIELD] = count
        row.pop(LIFTED_AT_FIELD, None)
        changed.add(index)
        note = (
            f"{manifests[index][0].stem}: held {row['id']} ({UNSERVED_ROUTE_HOLD_REASON}) "
            f"for {unserved_hold_hours(count)}h"
        )
        if count > 1:
            note += f" (repeat hold {count}; consider a permanent operator hold)"
        notes.append(note)
    for index in sorted(changed):
        path, raw, _ = manifests[index]
        path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return notes


def quarantined_manifests() -> frozenset[str]:
    """Manifest stems of the providers quarantined for this run."""
    from scripts.pricing.quarantine import quarantined_providers

    stems: set[str] = set()
    for slug in quarantined_providers():
        try:
            module = importlib.import_module(f"scripts.pricing.providers.{slug}")
        except ImportError:
            stems.add(slug)
            continue
        manifest = getattr(module, "MANIFEST_PATH", None)
        stems.add(Path(manifest).stem if manifest is not None else slug)
    return frozenset(stems)


def served_routes() -> frozenset[Route]:
    """The routes the catalog built from this checkout's manifests serves on
    our own key and probes. Built here, in this step's own process, after the
    provider refresh has written the manifests."""
    from trusted_router.probed_routes import probed_routes

    return probed_routes()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", default=SOURCE)
    parser.add_argument("--json", help="Saved evidence payload instead of --source")
    parser.add_argument("--manifest-dir", type=Path, default=MANIFEST_DIR)
    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    evidence: set[Route] | None
    last_failures: dict[Route, datetime] = {}
    trials: dict[Route, datetime | None] = {}
    try:
        if args.json:
            payload = json.loads(Path(args.json).read_text(encoding="utf-8"))
            evidence = parse_evidence(payload, now=now)
            last_failures = evidence_last_failures(payload)
            trials = evidence_trials(payload)
        else:
            evidence, last_failures, trials = fetch_evidence(args.source)
    except Exception as exc:  # noqa: BLE001 - any failure means no evidence, never "all healthy"
        print(f"unserved-route evidence unavailable ({type(exc).__name__})", file=sys.stderr)
        evidence = None
    served: Set[Route] | None = None
    if args.manifest_dir.resolve() == MANIFEST_DIR.resolve():
        try:
            served = served_routes()
        except Exception as exc:  # noqa: BLE001 - no catalog means no count to hold against
            # Without the served routes the per-provider limits cannot be
            # measured, so nothing new is held. Expired holds still lift.
            # Printed where the run's summary reads it, with this cause and
            # not the planner's "evidence unavailable".
            print(f"served routes unavailable ({type(exc).__name__}); holding nothing")
            evidence = set()
    frozen = quarantined_manifests()
    for note in apply_unserved_route_holds(
        evidence, manifest_dir=args.manifest_dir, now=now, frozen=frozen, served=served,
        last_failures=last_failures, trials=trials,
    ):
        print(note)
    return 0


if __name__ == "__main__":
    require_own_data()
    raise SystemExit(main())
