"""Declare and sync enabled_events on the TrustedRouter Stripe webhook endpoint.

Default mode is a dry run: fetches the enabled endpoint whose URL ends with
``/v1/internal/stripe/webhook`` and prints its current events, the desired
list, and the difference. Pass ``--apply`` to update the endpoint in Stripe.

Reads the API key from ``STRIPE_SECRET_KEY`` and never prints the key or the
endpoint signing secret.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TextIO

WEBHOOK_PATH_SUFFIX = "/v1/internal/stripe/webhook"

# Union of events already handled by routes/internal/webhook.py (including
# resale and reserved-token reconciliation) and the additional events emitted
# to Axiom by services/stripe_outcome_log.py.
ENABLED_EVENTS: tuple[str, ...] = (
    "charge.dispute.closed",
    "charge.dispute.created",
    "charge.dispute.funds_reinstated",
    "charge.dispute.funds_withdrawn",
    "charge.dispute.updated",
    "charge.failed",
    "charge.refund.updated",
    "charge.refunded",
    "charge.succeeded",
    "checkout.session.async_payment_failed",
    "checkout.session.async_payment_succeeded",
    "checkout.session.completed",
    "checkout.session.expired",
    "payment_intent.canceled",
    "payment_intent.payment_failed",
    "payment_intent.processing",
    "payment_intent.requires_action",
    "payment_intent.succeeded",
    "refund.created",
    "refund.failed",
    "refund.updated",
    "setup_intent.succeeded",
)


@dataclass(frozen=True)
class WebhookEventsDiff:
    endpoint_id: str
    endpoint_url: str
    current: tuple[str, ...]
    desired: tuple[str, ...]
    to_add: tuple[str, ...]
    to_remove: tuple[str, ...]

    @property
    def in_sync(self) -> bool:
        return not self.to_add and not self.to_remove


def find_webhook_endpoint(
    client: Any,
    *,
    path_suffix: str = WEBHOOK_PATH_SUFFIX,
) -> Any:
    endpoints = _list_endpoints(client)
    matches = [
        endpoint
        for endpoint in endpoints
        if isinstance(_field(endpoint, "url"), str)
        and str(_field(endpoint, "url")).endswith(path_suffix)
        # A disabled endpoint left from a secret rotation receives nothing.
        and _field(endpoint, "status") != "disabled"
    ]
    if not matches:
        raise RuntimeError(f"No enabled Stripe webhook endpoint found ending with {path_suffix!r}")
    if len(matches) > 1:
        urls = ", ".join(str(_field(endpoint, "url")) for endpoint in matches)
        raise RuntimeError(
            f"Multiple enabled Stripe webhook endpoints end with {path_suffix!r}: {urls}"
        )
    return matches[0]


def compute_diff(
    endpoint: Any,
    desired: Sequence[str] = ENABLED_EVENTS,
) -> WebhookEventsDiff:
    endpoint_id = str(_field(endpoint, "id") or "")
    endpoint_url = str(_field(endpoint, "url") or "")
    raw_current = _field(endpoint, "enabled_events") or ()
    current_sorted = tuple(sorted({str(event) for event in raw_current}))
    desired_sorted = tuple(sorted(set(desired)))
    return WebhookEventsDiff(
        endpoint_id=endpoint_id,
        endpoint_url=endpoint_url,
        current=current_sorted,
        desired=desired_sorted,
        to_add=tuple(sorted(set(desired_sorted) - set(current_sorted))),
        to_remove=tuple(sorted(set(current_sorted) - set(desired_sorted))),
    )


def sync_webhook_events(
    client: Any,
    *,
    apply: bool = False,
    desired: Sequence[str] = ENABLED_EVENTS,
    path_suffix: str = WEBHOOK_PATH_SUFFIX,
) -> tuple[WebhookEventsDiff, bool]:
    endpoint = find_webhook_endpoint(client, path_suffix=path_suffix)
    diff = compute_diff(endpoint, desired=desired)
    if apply and not diff.in_sync:
        client.v1.webhook_endpoints.update(
            diff.endpoint_id,
            {"enabled_events": list(diff.desired)},
        )
        return diff, True
    return diff, False


def format_report(diff: WebhookEventsDiff, *, apply: bool, updated: bool) -> str:
    lines = [
        f"Endpoint: {diff.endpoint_id} ({diff.endpoint_url})",
        "",
        f"Current ({len(diff.current)}):",
        *(f"  {event}" for event in diff.current),
        "",
        f"Desired ({len(diff.desired)}):",
        *(f"  {event}" for event in diff.desired),
        "",
        f"Difference (+{len(diff.to_add)} / -{len(diff.to_remove)}):",
        *(f"  + {event}" for event in diff.to_add),
        *(f"  - {event}" for event in diff.to_remove),
    ]
    if diff.in_sync:
        lines.append("  (none)")
        lines.append("")
        lines.append("Already in sync.")
    elif updated:
        lines.append("")
        lines.append("Updated enabled_events.")
    elif not apply:
        lines.append("")
        lines.append("Dry run: pass --apply to update.")
    return "\n".join(lines) + "\n"


def _list_endpoints(client: Any) -> list[Any]:
    page = client.v1.webhook_endpoints.list({"limit": 100})
    auto_iter = getattr(page, "auto_paging_iter", None)
    if callable(auto_iter):
        return list(auto_iter())
    data = _field(page, "data")
    if isinstance(data, list):
        return data
    return list(page)


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Inspect or sync enabled_events on the Stripe webhook endpoint.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes to Stripe (default is a dry run).",
    )
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    client: Any | None = None,
    env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    args = _parse_args(argv)
    if client is None:
        source_env = env if env is not None else os.environ
        api_key = source_env.get("STRIPE_SECRET_KEY", "").strip()
        if not api_key:
            err.write("STRIPE_SECRET_KEY is required.\n")
            return 2
        import stripe

        client = stripe.StripeClient(api_key)
    try:
        diff, updated = sync_webhook_events(client, apply=args.apply)
    except RuntimeError as exc:
        err.write(f"{exc}\n")
        return 1
    out.write(format_report(diff, apply=args.apply, updated=updated))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
