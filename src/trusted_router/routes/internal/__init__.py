"""Internal routes — Stripe webhook, attested-gateway authorize/settle/
refund, and the Sentry-test synthetic. Each concern lives in its own
module under this package; this __init__ wires them all together
under one register_internal_routes call."""

from __future__ import annotations

from fastapi import APIRouter

from . import admin as admin
from . import adyen as adyen
from . import auction as auction
from . import broadcast_queue as broadcast_queue
from . import chat_browser_key as chat_browser_key
from . import designs as designs
from . import fastpath_snapshot as fastpath_snapshot
from . import federation as federation
from . import fetch_image as fetch_image
from . import gateway as gateway
from . import growth_attempts as growth_attempts
from . import paypal as paypal
from . import reconcile as reconcile
from . import routable as routable
from . import sentry as sentry
from . import speculation as speculation
from . import synthetic as synthetic
from . import veriff as veriff
from . import video_jobs as video_jobs
from . import webhook as webhook


def register_external_webhook_routes(router: APIRouter) -> None:
    """Register signed callbacks that must remain reachable from providers."""
    webhook.register(router)
    paypal.register(router)
    adyen.register(router)
    veriff.register(router)
    routable.register(router)


def register_control_internal_routes(router: APIRouter) -> None:
    """Register private helpers owned by the authenticated control surface."""
    chat_browser_key.register(router)


def register_gateway_internal_routes(router: APIRouter) -> None:
    """Register token-authenticated billing and federation authority routes."""
    gateway.register(router)
    growth_attempts.register(router)
    speculation.register(router)
    video_jobs.register(router)
    designs.register(router)
    auction.register(router)
    fetch_image.register(router)
    reconcile.register(router)
    federation.register(router)


def register_routing_snapshot_routes(router: APIRouter) -> None:
    """Register the fast path's routing snapshot poll; only when publishing is on."""
    fastpath_snapshot.register(router)


def register_edge_policy_routes(router: APIRouter) -> None:
    """Register the fast path's edge policy poll; only when publishing is on.

    Imported here, not above: off, the route module is never loaded.
    """
    from . import fastpath_edge_policy

    fastpath_edge_policy.register(router)


def register_edge_async_ticket_routes(router: APIRouter) -> None:
    """Import and register the sign-only route only while its switch is on."""
    from . import fastpath_async_ticket

    fastpath_async_ticket.register(router)


def register_operator_internal_routes(router: APIRouter) -> None:
    """Register operator controls only when their dedicated token is configured."""
    admin.register(router)


def register_observer_internal_routes(router: APIRouter) -> None:
    """Register synthetic-monitor and observability-only internal routes."""
    synthetic.register(router)
    sentry.register(router)


def register_internal_routes(router: APIRouter) -> None:
    """Legacy local/test composite containing every internal route group."""
    register_external_webhook_routes(router)
    register_control_internal_routes(router)
    register_gateway_internal_routes(router)
    register_observer_internal_routes(router)
    # The current combined control plane retains the existing gateway-token
    # worker route. The split internal surface never mounts or receives it.
    broadcast_queue.register(router)


__all__ = [
    "register_control_internal_routes",
    "register_edge_async_ticket_routes",
    "register_edge_policy_routes",
    "register_external_webhook_routes",
    "register_gateway_internal_routes",
    "register_internal_routes",
    "register_observer_internal_routes",
    "register_operator_internal_routes",
    "register_routing_snapshot_routes",
]
