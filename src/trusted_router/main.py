"""TrustedRouter app factory + non-inference route registration.

main.py is intentionally short. It owns:
  * `create_app()` — the FastAPI factory
  * exception handler wiring
  * non-inference route registration (auth, billing, console, ...)

Heavy logic lives elsewhere:
  * `middleware.py` — request_id, rate_limit, security_headers
  * `routes/inference.py` — chat/messages/responses/embeddings
  * each `routes/*.py` module owns one feature surface
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import sys
from typing import TYPE_CHECKING, Any
from uuid import UUID

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from trusted_router.analytics_sink import create_analytics_sink
from trusted_router.authorize_refusal_log import note_refusal, raise_site, schema_site
from trusted_router.axiom_config import init_axiom
from trusted_router.catalog import validate_auto_model_order
from trusted_router.catalog_ingest import report_refused_manifest_rows
from trusted_router.config import Settings, get_settings, in_v2_cohort
from trusted_router.dashboard import public_not_found_html, public_not_found_markdown
from trusted_router.domains import request_hostname, subdomain_signin_origin
from trusted_router.errors import error_response
from trusted_router.gateway_timing import gateway_error_timing_fields
from trusted_router.markdown_negotiation import (
    MARKDOWN_CONTENT_TYPE,
    is_public_page_path,
    prefers_markdown,
)
from trusted_router.middleware import register_http_middleware
from trusted_router.post_commit import close_post_commit
from trusted_router.public_openapi import (
    document_router_server,
    install_operation_servers,
    load_public_openapi_payload,
    public_openapi_response,
)
from trusted_router.routes.acquisition import register_acquisition_routes
from trusted_router.routes.activity import register_activity_routes
from trusted_router.routes.auth import register_auth_routes
from trusted_router.routes.bedrock_group_buy import (
    register_bedrock_group_buy_control_routes,
    register_bedrock_group_buy_public_routes,
)
from trusted_router.routes.billing import register_billing_routes
from trusted_router.routes.broadcast import register_broadcast_routes
from trusted_router.routes.byok import register_byok_routes
from trusted_router.routes.catalog import (
    register_authenticated_catalog_routes,
    register_catalog_routes,
)
from trusted_router.routes.chat_proxy import register_chat_proxy_routes
from trusted_router.routes.client_events import register_client_events_routes
from trusted_router.routes.compat import (
    register_compat_stub_routes,
    register_gateway_compat_stub_routes,
    register_versioned_compat_stub_routes,
)
from trusted_router.routes.console import register_console_routes
from trusted_router.routes.credit_transfers import register_credit_transfer_routes
from trusted_router.routes.earnings import register_earnings_routes
from trusted_router.routes.email_verify import register_email_verify_routes
from trusted_router.routes.identity_verify import register_identity_verify_routes
from trusted_router.routes.inference import register_inference_routes
from trusted_router.routes.internal import (
    register_control_internal_routes,
    register_edge_async_ticket_routes,
    register_edge_policy_routes,
    register_external_webhook_routes,
    register_gateway_internal_routes,
    register_internal_routes,
    register_observer_internal_routes,
    register_operator_internal_routes,
    register_routing_snapshot_routes,
)
from trusted_router.routes.internal.gateway import (
    register_fal_primary_402_route,
    register_managed_key_funding_routes,
)
from trusted_router.routes.keys import register_key_routes
from trusted_router.routes.mcp import register_mcp_routes
from trusted_router.routes.mcp_advisor import register_advisor_mcp_routes
from trusted_router.routes.notify import register_notify_public_routes, register_notify_routes
from trusted_router.routes.oauth import register_oauth_routes
from trusted_router.routes.oauth_apps import register_oauth_app_routes
from trusted_router.routes.oauth_authorized_apps import register_oauth_authorized_app_routes
from trusted_router.routes.oauth_keys import register_oauth_key_routes
from trusted_router.routes.payouts import register_payout_routes
from trusted_router.routes.pool_orders import register_pool_orders_routes
from trusted_router.routes.pool_prices import register_pool_prices
from trusted_router.routes.provider_portal import register_provider_portal_routes
from trusted_router.routes.public import (
    register_control_plane_evidence,
    register_public_action_routes,
    register_public_routes,
)
from trusted_router.routes.ses_notifications import register_ses_notification_routes
from trusted_router.routes.settlements import register_settlement_routes
from trusted_router.routes.signup import register_signup_routes
from trusted_router.routes.token_exchange_not_found import (
    register as register_exchange_not_found,
)
from trusted_router.routes.verification_status import register_verification_status_routes
from trusted_router.routes.wallet_oauth import register_wallet_oauth_routes
from trusted_router.routes.workspaces import register_workspace_routes
from trusted_router.sentry_config import (
    SENSITIVE_STRING_FRAGMENTS,
    SENSITIVE_STRING_PREFIXES,
    init_sentry,
)
from trusted_router.stage_d_policy import StageDPolicyResolver, StorePolicyWatermark
from trusted_router.storage import (
    STORE,
    configure_analytics_sink,
    configure_store,
    create_store,
)
from trusted_router.storage_errors import (
    conflict_store_error_types,
    transient_store_error_types,
)
from trusted_router.types import ErrorType

if TYPE_CHECKING:
    from trusted_router.services.batch_mount import BatchBindings

# Storage-level 503s leave no other trace: the request log shows a bare 503.
_storage_error_logger = logging.getLogger(__name__)

_APP_CONSOLE_HANDLER_MARKER = "_trusted_router_app_console"
_ACQUISITION_CLOUD_FIELDS = (
    "stripe_session_id", "stripe_customer_id", "lots", "per_lot_cents",
    "list_price_cents", "discount_bps", "index_as_of", "usable_from",
    "usable_until", "refund_window_days", "purchase_completed_at", "refund_deadline_at", "terms_version",
    "position_id", "transfer_policy", "resale_fee_bps", "resale_priority",
    "resale_payout_method", "resale_payout_cap",
    "anonymous_fingerprint",
    "account_fingerprint",
    "workspace_fingerprint",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "creative_id",
    "first_creative_id",
    "landing_path",
    "page_path",
    "catalog_model_id", "catalog_provider_id", "catalog_pick", "catalog_filter", "catalog_sort",
    "device_category",
    "reward_action",
    "cta", "position", "form", "destination_host", "unit", "underlying_kind", "grade",
    "click_section", "click_kind", "click_element", "destination_path",
    "reward_placement",
    "observation_id",
    "site_domain",
    "requester_domain",
    "website_client_ip",
    "experiment_id",
    "experiment_cell_id",
    "has_gclid",
    "has_gbraid",
    "has_wbraid",
    "has_twclid",
    "attempt_id",
    "flow",
    "http_status",
    "elapsed_ms",
    "failure_reason",
    "finish_reason",
    # Token Exchange funnel fields: the referring site, the market, and the hashed exchange visitor
    # that joins exchange visits to trustedrouter.com sign-ups and purchases.
    "referer_host",
    "market",
    "exchange_market",
    "exchange_visitor_fingerprint",
    "amount_microdollars",
    # First touch: where an account's visitor first came from, kept apart from the last
    # touch above so a sign-up spike can be traced to the site that started it. Only
    # normalised labels are logged (see _first_touch_log_value); the campaign text and
    # landing path stay in the stored attribution record, not in Cloud Logging.
    "first_utm_source",
    "first_utm_medium",
    "first_referrer_domain",
    "first_touch_basis",
    "signup_provider",
)
_FIRST_TOUCH_LOG_FIELDS = frozenset({
    "first_utm_source", "first_utm_medium", "first_referrer_domain", "first_touch_basis", "signup_provider",
})
_FIRST_TOUCH_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Identifiers a campaign label or host name never needs: a run of five digits (phone
# and account numbers), sixteen hex characters (opaque tokens), or a UUID.
_FIRST_TOUCH_IDENTIFIER_RE = re.compile(
    r"[0-9]{5}|[0-9a-f]{16}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
# Credential words, as scripts/axiom_growth/model.SECRET_RE, after removing our own
# public "token exchange" names (nytokenexchange.com, londontoken.exchange, ...).
_FIRST_TOUCH_CREDENTIAL_RE = re.compile(
    r"passw|secret|bearer|token|authoriz|credential|sk[-_]|xaat-|xapt-|xox[a-z]-"
)
_PUBLIC_TOKEN_PHRASES_RE = re.compile(r"token[-.]?exchange")
# The exclusions of scripts/axiom_growth/model.domain (which exports these fields), plus
# the reserved home network (RFC 8375 home.arpa, and reverse-DNS .arpa) and common
# private LAN suffixes.
_NONPUBLIC_HOST_SUFFIXES = (
    ".local", ".internal", ".localhost", ".invalid", ".test",
    ".arpa", ".lan", ".home", ".corp", ".intranet", ".localdomain", ".private",
)
_SECRET_MARKERS = tuple(
    marker.lower() for marker in (*SENSITIVE_STRING_PREFIXES, *SENSITIVE_STRING_FRAGMENTS)
)
_FIRST_TOUCH_FIXED_VALUES = {
    "first_touch_basis": frozenset({"stored_cookie", "missing_pre_auth_touch"}),
}


def _identifier_free(text: str) -> bool:
    # Seven digits in all catch a grouped phone number such as 415-555-0137.
    return (
        any(c.isalpha() for c in text)
        and not _FIRST_TOUCH_IDENTIFIER_RE.search(text)
        and sum(c.isdigit() for c in text) < 7
    )


def _credential_free(text: str) -> bool:
    public = _PUBLIC_TOKEN_PHRASES_RE.sub("", text)
    return not _FIRST_TOUCH_CREDENTIAL_RE.search(public) and not any(
        marker in text for marker in _SECRET_MARKERS
    )


def _referrer_host(host: str) -> str:
    """A well-formed public host name (gemini.google.com stays apart from
    www.google.com). A real IP address becomes "ip-address". A single-label
    (intranet) host, a host with an identifier-like part, or anything that is
    not a host name becomes "other"."""
    host = host.strip().lower()
    host = host[:-1] if host.endswith(".") else host
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return "ip-address"
    # acquisition._external_referer_host cuts hosts at 128 characters, so a host that
    # long may have lost the suffix that marks it private.
    if len(host) >= 127 or host.endswith(_NONPUBLIC_HOST_SUFFIXES):
        return "other"
    labels = host.split(".")
    if not 2 <= len(labels) <= 6 or not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return "other"
    if (
        not _credential_free(host)
        or sum(c.isdigit() for c in host) >= 7
        or not all(_identifier_free(label) for label in labels)
    ):
        return "other"
    return host


def _first_touch_log_value(field: str, value: object, *, referrer: object = None) -> object:
    """Allowlist, not redaction: a first touch can be months older than the last touch
    that used to replace it in the log, so only plain labels and host names are written."""
    if value is None:
        return None
    if not isinstance(value, str):
        return "other"
    if field in _FIRST_TOUCH_FIXED_VALUES:
        return value if value in _FIRST_TOUCH_FIXED_VALUES[field] else "other"
    # With no utm_source, acquisition._touch_from_request uses the referring host as
    # the source, so such a source gets exactly the referrer's host checks.
    label = value.strip().lower()
    # A host-shaped label (the referrer, a source copied from it when there was no
    # utm_source, or any value with a dot) gets every host check, IPs included.
    same_as_referrer = (
        field == "first_utm_source"
        and isinstance(referrer, str)
        and label.removesuffix(".") == referrer.strip().lower().removesuffix(".")
    )
    if field == "first_referrer_domain" or same_as_referrer or "." in label or ":" in label:
        return _referrer_host(value)
    if _FIRST_TOUCH_LABEL_RE.fullmatch(label) and _identifier_free(label) and _credential_free(label):
        return label
    return "other"


class _ApplicationConsoleFormatter(logging.Formatter):
    """Emit acquisition metadata as Cloud Logging JSON, and other logs as text."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "event", "")
        if (
            record.name == "trusted_router.acquisition"
            and isinstance(event, str)
            and event.startswith("acquisition.")
        ):
            payload: dict[str, object] = {
                "severity": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "event": event,
            }
            for field in _ACQUISITION_CLOUD_FIELDS:
                value = getattr(record, field, None)
                if field in {"account_fingerprint", "workspace_fingerprint"} and not (
                    isinstance(value, str) and len(value) == 64
                    and all(character in "0123456789abcdef" for character in value)
                ):
                    continue
                if field in _FIRST_TOUCH_LOG_FIELDS:
                    value = _first_touch_log_value(
                        field, value, referrer=getattr(record, "first_referrer_domain", None)
                    )
                if value is not None:
                    payload[field] = value
            return json.dumps(payload, separators=(",", ":"), sort_keys=True)
        return super().format(record)


# create_app includes the API router twice: at "/" and under this prefix.
_API_VERSION_PREFIX = "/v1"


def matched_route_template(scope: Any) -> str | None:
    """The template of the route that served a request, with every prefix.

    Logged instead of the concrete path, which can carry a key hash. FastAPI
    0.141 stopped copying an included router's routes under the include
    prefix: ``scope["route"]`` is now the router's own route, so a request to
    ``/v1/internal/gateway/authorize`` reports ``/internal/gateway/authorize``,
    the same as the unprefixed route. Earlier versions reported the prefixed
    copy. The ``/v1`` prefix is restored when the route matches only with it
    removed, so one request logs one template on either layout, and a route
    whose own template already accepts the full path is left alone.
    """
    route = scope.get("route")
    own = getattr(route, "path", None)
    if not isinstance(own, str) or not own:
        return None
    # Routes under a mounted sub-app carry the mount in root_path.
    root_path = scope.get("root_path") or ""
    path = scope.get("path")
    path_regex = getattr(route, "path_regex", None)
    if isinstance(path, str) and path_regex is not None:
        routed = _route_path(path, root_path)
        if (
            routed.startswith(_API_VERSION_PREFIX + "/")
            and path_regex.match(routed) is None
            and path_regex.match(routed[len(_API_VERSION_PREFIX) :]) is not None
        ):
            return f"{root_path}{_API_VERSION_PREFIX}{own}"
    return f"{root_path}{own}"


def _route_path(path: str, root_path: str) -> str:
    """The path the router matched: Starlette's rule, which strips root_path
    only when it ends at a segment boundary of the concrete path."""
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    return path[len(root_path) :] if path[len(root_path)] == "/" else path


def _configure_application_logging() -> None:
    """Make app logs visible to the container runtime, exactly once.

    Uvicorn configures handlers for its own logger names, not for the root
    logger.  In production ``init_axiom`` then adds a queue handler to root.
    That root handler is enough to suppress ``logging.lastResort`` even though
    it has no stderr/stdout destination, so every ``trusted_router.*`` record
    otherwise bypasses Cloud Run's container-log collector.

    Own the console destination on the package logger instead of changing root
    or uvicorn's loggers.  Propagation remains enabled so Axiom and Sentry keep
    receiving the same records.  The marker makes repeated app factories and
    in-process reloads idempotent.
    """
    app_logger = logging.getLogger("trusted_router")
    app_logger.disabled = False
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = True
    if not any(
        getattr(handler, _APP_CONSOLE_HANDLER_MARKER, False)
        for handler in app_logger.handlers
    ):
        handler = logging.StreamHandler(sys.stderr)
        handler.setLevel(logging.INFO)
        handler.setFormatter(
            _ApplicationConsoleFormatter("%(levelname)s %(name)s %(message)s")
        )
        setattr(handler, _APP_CONSOLE_HANDLER_MARKER, True)
        app_logger.addHandler(handler)


def _v2_install_hook(app: Any, settings: Settings, backend: Any, workspace: str) -> None:
    if not in_v2_cohort(settings.regional_async_settle_shadow_policy(), workspace,
                        settings.async_settle_enabled, settings.async_settle_shadow_workspace_ids):
        return None
    from trusted_router.services.async_settle_shadow_cohort_runtime import install
    install(app, settings, backend)
    from trusted_router.services.async_settle_shadow_startup_harness import (
        install as install_startup,
    )
    install_startup(app, settings, getattr(app.state, "async_settle_shadow_cohort", None))


def create_app(
    settings: Settings | None = None,
    *,
    configure_store_arg: bool = True,
    init_observability: bool = True,
) -> FastAPI:
    settings = settings or get_settings()
    surface = settings.service_surface
    if (
        surface == "combined"
        and settings.environment.lower() not in {"local", "test"}
        and not settings.allow_deployed_combined_surface
    ):
        raise ValueError(
            "TR_SERVICE_SURFACE=combined is restricted to local/test unless the "
            "temporary TR_ALLOW_DEPLOYED_COMBINED_SURFACE=true migration bridge is "
            "explicitly enabled"
        )
    if surface == "settle-drain":
        # Deliberately before ALL normal app initialization/installers. The
        # worker needs the billing store, not analytics readers or publishers.
        from trusted_router.services.settle_outbox_worker import create_worker_app
        if configure_store_arg and settings.settle_outbox_fast_drain_enabled:
            configure_store(create_store(settings))
        _configure_application_logging()
        return create_worker_app(settings)
    validate_auto_model_order(settings.auto_model_order)
    if configure_store_arg:
        configure_store(create_store(settings))
        # No-op unless TR_CLICKHOUSE_URL is set; the store stays authoritative.
        configure_analytics_sink(create_analytics_sink(settings))
    if init_observability:
        init_sentry(settings)
        init_axiom(settings)
    # Trust admission populates its fail-closed global cache lazily on requests.
    _configure_application_logging()
    # The catalog was ingested at import, before Sentry started.
    report_refused_manifest_rows()
    # Swagger UI moves to /api/reference so the public docs hub can own
    # /docs (the marketing nav points "Docs" there). ReDoc stays at /redoc.
    app = FastAPI(
        # Named and described here so the dynamic schema and the pre-serialized
        # public asset agree. An agent that fetches openapi.json by name gets
        # this document and nothing else, so the info block is the only place
        # it can learn what the product is or which base URL to call.
        title="TrustedRouter API",
        summary="OpenAI-compatible AI router with an attested prompt path.",
        description=(
            "TrustedRouter is an OpenAI-compatible API for hundreds of models across "
            "many providers, with provider fallback, zero-retention routing, and an "
            "attested gateway whose running source commit and image digest can be "
            "verified.\n\n"
            "Inference base URL: https://api.trustedrouter.com/v1\n"
            "Account and key management base URL: https://trustedrouter.com/v1\n"
            "Management calls to the inference host return 404. "
            "GET /v1/key is available on both hosts.\n"
            "Authentication: `Authorization: Bearer <api key>`\n\n"
            "Further machine-readable entry points: "
            "https://trustedrouter.com/llms.txt (index), "
            "https://trustedrouter.com/sitemap.xml (all URLs), "
            "https://trustedrouter.com/docs (documentation), "
            "https://trustedrouter.com/docs/mcp (MCP server)."
        ),
        servers=[
            {"url": "https://api.trustedrouter.com/v1", "description": "Global"},
            {"url": "https://api-europe-west4.quillrouter.com/v1", "description": "EU regional"},
        ],
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # A combined local/test app keeps FastAPI's dynamic schema. The public
        # service installs a pre-serialized, comprehensive customer schema
        # after route registration; protected and regional observer services
        # expose no local schema endpoint.
        openapi_url="/openapi.json" if surface == "combined" else None,
    )
    # Optional mirrors must be discarded before interpreter / log shutdown.
    @app.on_event("shutdown")
    async def _close_post_commit() -> None:
        close_post_commit()

    if surface in {"combined", "internal"}:

        @app.on_event("startup")
        async def _start_shape_counts() -> None:
            from trusted_router.services import shape_counts

            # One that compares says so each minute, and when it has drained,
            # though no heartbeat reached it.
            shape_counts.HEARTBEAT_RULES.on = settings.fastpath_heartbeat_rules
            # And one that can hold a settle back: a size's gate reads the last
            # of its lines before the size's end, so it writes them from its start.
            shape_counts.HELD_BACK.on = settings.fastpath_marked_settles
            shape_counts.start()

    if surface in {"combined", "internal"} and settings.speculative_provider_shadow_enabled:
        from trusted_router.services.speculation_shadow import install
        install(app, settings)
    if surface in {"combined", "internal"} and settings.routing_snapshot_publish_enabled:
        # E2 publish dark: off by default, and off means neither snapshot
        # module is imported (tests/test_routing_snapshot.py).
        from trusted_router.services.routing_snapshot_publisher import (
            install as install_routing_snapshot,
        )
        install_routing_snapshot(app, settings)
    if surface in {"combined", "internal"} and settings.edge_policy_publish_enabled:
        # E2 P2 publish dark: off means no edge-policy module is imported
        # (tests/test_edge_policy_publish.py).
        from trusted_router.services.edge_policy_publisher import (
            install as install_edge_policy,
        )
        install_edge_policy(app, settings)
    if surface in {"combined", "internal"}:
        from trusted_router.services.async_settle import load_runtime
        from trusted_router.storage import typed_billing_store
        app.state.async_settle = load_runtime(settings, typed_billing_store(STORE))
        from trusted_router.services.async_settle_admission_refresh import (
            install as install_admission_refresh,
        )
        install_admission_refresh(app, settings)
        # An expired or region-excluded v2 canary installs neither v2 nor v1,
        # because v1 still requires the raw policy pin to be empty.
        if settings.effective_async_settle_shadow_policy() == "shadow-v2" and settings.async_settle_shadow_workspace_ids and not settings.async_settle_enabled:
            from trusted_router.services.async_settle_shadow_health import (
                install as install_shadow_health,
            )
            install_shadow_health(app, settings, typed_billing_store(STORE))
            _v2_install_hook(app, settings, typed_billing_store(STORE),
                next(iter(settings.async_settle_shadow_workspace_ids)))
        elif settings.async_settle_shadow_workspace_ids and not settings.async_settle_shadow_policy:
            from trusted_router.services.async_settle_shadow import install as install_settle_shadow
            install_settle_shadow(app, settings, typed_billing_store(STORE))
    from trusted_router.services.async_settle_shadow_startup_harness import (
        install as install_startup_harness,
    )
    install_startup_harness(app, settings)
    app.state.settings = settings
    stage_d_policy_resolver = StageDPolicyResolver(
        settings,
        StorePolicyWatermark(STORE),
    )
    app.state.stage_d_policy_resolver = stage_d_policy_resolver

    # Test apps use httpx transport mocks that are scoped to individual tests;
    # letting a daemon outlive one test would make its trust-page GET leak into
    # the next test. Resolver behavior and kick wiring are covered directly,
    # while every deployed environment still receives the startup warm.
    if surface in {"combined", "internal"} and settings.environment != "test":

        @app.on_event("startup")
        async def _warm_stage_d_policy() -> None:  # pragma: no cover - thread wiring
            # The request path also kicks due refreshes. Startup merely removes
            # the cold-instance delay; it never waits on trust-page or Spanner IO.
            stage_d_policy_resolver.kick()

    # Deferred settlement's forwarder + reaper. In-process, gated on the peer
    # config actually being set — no external scheduler is a hard dependency
    # on a plane whose entire purpose is fewer dependencies. Jittered so a
    # fleet of instances doesn't synchronize; single-flight inside the
    # forwarder collapses overlaps; daemon threads die with the process.
    if (
        surface in {"combined", "internal"}
        and settings.federation_deferred_settlement_enabled
        and settings.federation_settlement_home_token
    ):

        @app.on_event("startup")
        async def _start_home_settlement_loop() -> None:  # pragma: no cover - thread wiring
            import logging as _logging
            import random  # noqa: S311 - jitter, not cryptography
            import threading
            import time

            from trusted_router.services.home_settlement import drain_home_settlements
            from trusted_router.storage import STORE

            def loop() -> None:
                from trusted_router.synthetic.fleet import record_heartbeat

                passes = 0
                while True:
                    time.sleep(random.uniform(20, 45))  # noqa: S311
                    try:
                        drain_home_settlements(settings, limit=50)
                    except Exception:
                        _logging.getLogger(__name__).exception("home settlement pass failed")
                    # Liveness, not success: the heartbeat says the loop is
                    # running; a failing pass already logs its own exception.
                    record_heartbeat("scheduler:home-settlement", settings=settings)
                    passes += 1
                    # Reap roughly every tenth pass (~5 min): abandoned
                    # authorizations accumulate on deploy restarts, not
                    # per-second, so this cadence is generous.
                    if passes % 10 == 0:
                        reap = getattr(STORE, "reap_expired_deferred_authorizations", None)
                        if reap is not None:
                            try:
                                reap(limit=100)
                            except Exception:
                                _logging.getLogger(__name__).exception("deferred reap failed")

            threading.Thread(target=loop, name="home-settlement", daemon=True).start()

    # Split-surface auto-refill handoff. The internal settle path durably
    # attaches a request to its settle-outbox row but owns no Stripe secret;
    # only a payment-owning process claims that work. Today's control plane is
    # still the legacy combined surface; it both preserves its historical
    # in-process trigger and drains requests emitted by split internal nodes.
    if surface in {"combined", "control"} and settings.settle_outbox_enabled:

        @app.on_event("startup")
        async def _start_auto_refill_outbox_loop() -> None:  # pragma: no cover - task wiring
            import asyncio as _asyncio
            import logging as _logging
            import random as _random

            from trusted_router.services.auto_refill_outbox_drain import (
                AutoRefillDrainPass,
            )
            from trusted_router.synthetic.fleet import record_heartbeat

            async def loop() -> None:
                drain_pass = AutoRefillDrainPass()
                await _asyncio.sleep(_random.uniform(5, 30))  # noqa: S311
                while True:
                    try:
                        await _asyncio.to_thread(
                            drain_pass.run,
                            settings,
                            limit=100,
                        )
                    except Exception:
                        _logging.getLogger(__name__).exception(
                            "auto-refill outbox pass failed"
                        )
                    await _asyncio.to_thread(
                        record_heartbeat,
                        "scheduler:auto-refill-outbox",
                        settings=settings,
                    )
                    await _asyncio.sleep(30)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    # Auto-refill checks for settles booked after their answer (leased and
    # async-v1 settles, services/refill_followups): the settle path notes
    # them in memory and this pass checks each once its charge is booked.
    # Only where payments are owned, with the Stripe credential; elsewhere
    # a note does nothing.
    if surface in {"combined", "control"} and settings.stripe_secret_key:

        @app.on_event("startup")
        async def _start_refill_follow_ups() -> None:
            import asyncio as _asyncio
            import logging as _logging

            from trusted_router.services.refill_followups import FOLLOW_UPS, PASS_INTERVAL_SECONDS

            FOLLOW_UPS.enable()

            async def loop() -> None:
                while True:
                    try:
                        await _asyncio.to_thread(FOLLOW_UPS.run_pass, settings)
                    except Exception:
                        _logging.getLogger(__name__).exception("auto-refill follow-up pass failed")
                    await _asyncio.sleep(PASS_INTERVAL_SECONDS)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    # Milestones and budget alerts for async-v1 settles once booked
    # (services/settle_followups): the settle path notes them in memory, and
    # this pass claims and checks once a settle's charge is booked. Only
    # where budget emails are sent, which production's async settles reach.
    if surface in {"combined", "control"} and settings.ses_enabled:

        @app.on_event("startup")
        async def _start_settle_follow_ups() -> None:
            import asyncio as _asyncio
            import logging as _logging

            from trusted_router.services.settle_followups import (
                PASS_INTERVAL_SECONDS,
                SETTLE_FOLLOW_UPS,
            )

            SETTLE_FOLLOW_UPS.enable()

            async def loop() -> None:
                while True:
                    try:
                        await _asyncio.to_thread(SETTLE_FOLLOW_UPS.run_pass, settings)
                    except Exception:
                        _logging.getLogger(__name__).exception("settle follow-up pass failed")
                    await _asyncio.sleep(PASS_INTERVAL_SECONDS)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    # The same checks for settles that a lease's auditor wrote, which asked for
    # them as rows (services/settle_followup_drain). Where the drain does not run,
    # the fleet page and the remediator read its heartbeat.
    if settings.fastpath_settle_followups:
        from trusted_router.synthetic.fleet import (
            SETTLE_FOLLOWUPS_HEARTBEAT,
            register_heartbeat_target,
        )

        register_heartbeat_target(SETTLE_FOLLOWUPS_HEARTBEAT, expected=True)
    if surface in {"combined", "control"} and settings.fastpath_settle_followups:

        @app.on_event("startup")
        async def _start_settle_followup_drain() -> None:
            import asyncio as _asyncio
            import logging as _logging

            from trusted_router.services.settle_followup_drain import (
                PASS_INTERVAL_SECONDS,
                SettleFollowupDrainPass,
            )
            from trusted_router.synthetic.fleet import record_heartbeat

            async def loop() -> None:
                drain_pass = SettleFollowupDrainPass()
                while True:
                    try:
                        if await _asyncio.to_thread(drain_pass.run, settings) is not None:
                            await _asyncio.to_thread(record_heartbeat, SETTLE_FOLLOWUPS_HEARTBEAT, settings=settings)
                    except Exception:
                        _logging.getLogger(__name__).exception("settle follow-up drain pass failed")
                    await _asyncio.sleep(PASS_INTERVAL_SECONDS)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    if (
        surface in {"combined", "control"}
        and settings.activation_reminder_interval_seconds > 0
    ):

        @app.on_event("startup")
        async def _start_activation_reminder_loop() -> None:  # pragma: no cover - thread wiring
            import asyncio as _asyncio
            import logging as _logging
            import random as _random

            from trusted_router.services.activation_reminders import (
                run_activation_reminder_pass,
            )

            interval = max(30, settings.activation_reminder_interval_seconds)
            log = _logging.getLogger(__name__)

            async def loop() -> None:
                await _asyncio.sleep(_random.uniform(5, min(30, interval)))  # noqa: S311
                while True:
                    try:
                        await _asyncio.to_thread(
                            run_activation_reminder_pass,
                            settings,
                            limit=200,
                        )
                    except Exception:
                        log.exception("activation reminder pass failed")
                    await _asyncio.sleep(interval)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    if surface in {"combined", "control"} and settings.retirement_notices_mode != "off":

        @app.on_event("startup")
        async def _start_retirement_notice_loop() -> None:  # pragma: no cover - thread wiring
            import asyncio as _asyncio
            import logging as _logging
            import random as _random

            from trusted_router.services.retirement_notices import (
                PASS_OFFSET_SECONDS,
                pass_now,
                run_retirement_notice_pass,
                seconds_to_next_pass,
            )

            async def loop() -> None:
                await _asyncio.sleep(_random.uniform(5, 30))  # noqa: S311
                # This instance's time in every UTC hour, so that its passes
                # keep to the hours however long each takes.
                offset = _random.uniform(*PASS_OFFSET_SECONDS)  # noqa: S311
                while True:
                    started = pass_now()
                    try:
                        await _asyncio.to_thread(run_retirement_notice_pass, settings)
                    except Exception:
                        _logging.getLogger(__name__).exception("retirement notice pass failed")
                    await _asyncio.sleep(seconds_to_next_pass(started, pass_now(), offset))

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    # In-process synthetic monitor. See the settings docstring for why the
    # trigger lives here rather than in each cloud's own scheduler. Deployments
    # that use this observer owner must pin the service to one replica; the AWS
    # observer instead disables it and uses its existing EventBridge rule.
    if (
        surface in {"combined", "internal", "observer"}
        and settings.synthetic_scheduler_interval_seconds > 0
    ):

        @app.on_event("startup")
        async def _start_synthetic_loop() -> None:  # pragma: no cover - thread wiring
            import asyncio as _asyncio
            import logging as _logging
            import random as _random

            from trusted_router.routes.internal.synthetic import run_synthetic_pass
            from trusted_router.synthetic.fleet import record_heartbeat

            interval = max(60, settings.synthetic_scheduler_interval_seconds)
            log = _logging.getLogger(__name__)

            async def loop() -> None:
                # Jitter the FIRST tick only: several replicas starting from
                # one deploy would otherwise probe in lockstep forever, and
                # simultaneous passes multiply the inference spend without
                # improving coverage.
                await _asyncio.sleep(_random.uniform(5, min(60, interval)))  # noqa: S311
                while True:
                    try:
                        await run_synthetic_pass(
                            settings,
                            rotation_count=settings.synthetic_scheduler_rotation_count,
                        )
                    except Exception:
                        # A failed pass must never kill the loop: the status
                        # page going permanently stale is a worse outcome than
                        # one bad sample, and staleness is exactly the failure
                        # that hides an outage.
                        log.exception("synthetic pass failed")
                    # Liveness, not success: a dead loop is the failure shape
                    # this heartbeat exists to expose on /fleet.
                    await _asyncio.to_thread(
                        record_heartbeat, "scheduler:synthetic", settings=settings
                    )
                    await _asyncio.sleep(interval)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    # The standing remediator (command-center Inc 3): detect -> decide ->
    # record on a fixed cadence, on every control plane, outside deploy
    # windows. Observe mode by default; see synthetic/remediator.py. As with
    # the synthetic loop, an observer deployment that retains this owner must
    # be pinned to one replica.
    if (
        surface in {"combined", "internal", "observer"}
        and settings.remediator_mode != "off"
        and settings.remediator_in_process_enabled
    ):

        @app.on_event("startup")
        async def _start_remediator_loop() -> None:  # pragma: no cover - thread wiring
            import asyncio as _asyncio
            import logging as _logging
            import random as _random

            from trusted_router.synthetic.fleet import record_heartbeat
            from trusted_router.synthetic.remediator import run_remediator_pass

            interval = max(60, settings.remediator_interval_seconds)
            log = _logging.getLogger(__name__)

            async def loop() -> None:
                await _asyncio.sleep(_random.uniform(5, min(60, interval)))  # noqa: S311
                while True:
                    # Publish liveness before reading the eventually
                    # consistent analytics copy. During a rolling deploy a
                    # fresh instance must not page on the retired instance's
                    # heartbeat before announcing itself.
                    await _asyncio.to_thread(
                        record_heartbeat, "scheduler:remediator", settings=settings
                    )
                    try:
                        await _asyncio.to_thread(run_remediator_pass, settings)
                    except Exception:
                        # The watcher must be the last thing to die quietly.
                        log.exception("remediator pass failed")
                    # A pass can cross a five-minute heartbeat bucket. The
                    # completion write records that progress without adding a
                    # duplicate row when it stayed in the same bucket.
                    await _asyncio.to_thread(
                        record_heartbeat, "scheduler:remediator", settings=settings
                    )
                    await _asyncio.sleep(interval)

            _asyncio.create_task(loop())  # noqa: RUF006 - lifetime is the process

    register_http_middleware(app, settings)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> Response:
        # Redirect-shaped HTTPExceptions (e.g. console gating raising 302
        # to /?reason=signin) need to stay redirects, not become JSON
        # error envelopes.
        if exc.status_code in {301, 302, 303, 307, 308}:
            location = (exc.headers or {}).get("Location")
            if location:
                return RedirectResponse(url=location, status_code=exc.status_code)
        detail = exc.detail
        enveloped = isinstance(detail, dict) and "error" in detail
        error = detail.get("error") if isinstance(detail, dict) else None
        note_refusal(
            request,
            exc.status_code,
            (error.get("type") if isinstance(error, dict) else None) if enveloped else ErrorType.HTTP_ERROR,
            lambda: raise_site(exc),
        )
        if enveloped:
            return JSONResponse(exc.detail, status_code=exc.status_code, headers=exc.headers)
        if exc.status_code == 404 and _is_public_html_request(request):
            headers = dict(exc.headers or {})
            headers["vary"] = "Accept"
            return HTMLResponse(
                public_not_found_html(
                    settings,
                    request.scope["path"],
                    signin_origin=subdomain_signin_origin(settings, request_hostname(request)),
                ),
                status_code=404,
                headers=headers,
            )
        if exc.status_code == 404 and _is_public_agent_request(request):
            # An agent that just got a 404 needs somewhere to go next. JSON here
            # is a dead end: `{"error": {"code": 404}}` says the guess was wrong
            # and nothing about where the real content is, so the usual recovery
            # is to guess more paths. The markdown body names llms.txt,
            # sitemap.xml and openapi.json instead.
            headers = dict(exc.headers or {})
            headers["vary"] = "Accept"
            return Response(
                public_not_found_markdown(settings, request.url.path),
                status_code=404,
                headers=headers,
                media_type=MARKDOWN_CONTENT_TYPE,
            )
        response = error_response(
            exc.status_code,
            str(exc.detail),
            ErrorType.HTTP_ERROR,
        )
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", []) if part != "body") or "body"
        message = first.get("msg") or "Invalid request body"
        note_refusal(request, 400, ErrorType.BAD_REQUEST, lambda: schema_site(first))
        return error_response(400, f"{loc}: {message}", ErrorType.BAD_REQUEST)

    def _log_storage_503(request: Request, exc: Exception, event: str) -> None:
        # The console formatter keeps only the message, so the attribution
        # fields go INTO the message rather than ``extra``. Only the error
        # CLASS is logged: a backend message can name rows, and a key hash,
        # prompt, or body must never reach a log line. That is also why this
        # logs the matched ROUTE TEMPLATE and not the concrete path: several
        # routes carry a key or lookup hash as a path segment.
        template = matched_route_template(request.scope)
        workspace_id = getattr(request.state, "billing_workspace_id", None)
        try:
            workspace_id = str(UUID(workspace_id)) if isinstance(workspace_id, str) else "unknown"
        except ValueError:
            workspace_id = "unknown"
        from trusted_router.storage_gcp_io import spanner_failure_fields

        fields = {**gateway_error_timing_fields(exc), **spanner_failure_fields(exc)}
        timing = " ".join(f"{name}={value}" for name, value in fields.items())
        _storage_error_logger.warning(
            "%s method=%s route=%s request_id=%s error_class=%s workspace_id=%s%s",
            event,
            request.method,
            template or "<unmatched>",
            getattr(request.state, "request_id", None),
            type(exc).__name__,
            workspace_id,
            f" {timing}" if timing else "",
        )

    async def aborted_exception_handler(request: Request, exc: Exception) -> Response:
        # A storage transaction exhausted its retry budget under contention.
        # This is transient, so signal the caller to retry rather than
        # surfacing a 500.
        _log_storage_503(request, exc, "storage.transaction_aborted")
        response = error_response(
            503,
            "The request was aborted due to transient database contention; retry.",
            ErrorType.SERVICE_UNAVAILABLE,
            data=getattr(exc, "gateway_timing_data", None),
        )
        response.headers["Retry-After"] = "1"
        return response

    # Registered per concrete type rather than via a decorator: Starlette
    # dispatches exception handlers by class, and which classes represent
    # "a concurrent writer won" is backend-specific (Spanner's Aborted today,
    # a serialization failure on a SQL backend). storage_errors owns that
    # mapping so this module never imports a cloud SDK.
    for conflict_type in conflict_store_error_types():
        app.add_exception_handler(conflict_type, aborted_exception_handler)

    async def unavailable_exception_handler(request: Request, exc: Exception) -> Response:
        from trusted_router.strict_budget import StrictBudgetBusy

        strict_busy = isinstance(exc, StrictBudgetBusy)
        _log_storage_503(
            request, exc, "billing.strict_budget_busy" if strict_busy else "storage.unavailable"
        )
        response = error_response(
            503,
            "Strict budget authorization is busy; retry with backoff."
            if strict_busy
            else "Persistent storage is temporarily unavailable; retry.",
            ErrorType.SERVICE_UNAVAILABLE,
            data=getattr(exc, "gateway_timing_data", None),
        )
        response.headers["Retry-After"] = "1"
        return response

    conflict_types = set(conflict_store_error_types())
    for transient_type in transient_store_error_types():
        if transient_type not in conflict_types:
            app.add_exception_handler(transient_type, unavailable_exception_handler)

    if surface in {"combined", "public", "observer"}:
        register_public_routes(app, settings)
    elif surface == "control":
        register_control_plane_evidence(app, settings)
    if surface in {"combined", "public"}:
        register_bedrock_group_buy_public_routes(app, settings)
        register_advisor_mcp_routes(app, settings)
        register_exchange_not_found(app)
    if surface in {"combined", "actions"}:
        register_public_action_routes(app, settings)
    if surface in {"combined", "control"}:
        from trusted_router.routes.resale import register as register_resale

        register_resale(app, settings)
        register_bedrock_group_buy_control_routes(app, settings)
    api = _make_api_router(settings, surface)
    if surface in {"combined", "control"}:
        register_oauth_routes(app, api)
        register_pool_prices(app, settings)
        register_console_routes(app)
        register_provider_portal_routes(app)
        if settings.auction_enabled:
            from trusted_router.routes.console.pool import register as register_console_pool_routes
            from trusted_router.routes.provider_pool import register_provider_pool_routes

            register_provider_pool_routes(app)
            register_console_pool_routes(app)
        register_mcp_routes(app, settings)
        # Same-origin streaming pipe for the authenticated chat playground.
        # It is deliberately absent from anonymous and billing processes.
        register_chat_proxy_routes(app)
    app.include_router(api)
    app.include_router(api, prefix="/v1")
    if surface in {"combined", "control"}:
        versioned_compat = APIRouter()
        register_versioned_compat_stub_routes(versioned_compat)
        app.include_router(versioned_compat, prefix="/v1")
    if surface == "public":
        # The reference lives with the anonymous site, while account and API
        # routes live on the protected control service. Load deterministic,
        # pre-serialized bytes so a cold-start flood cannot make every public
        # instance construct the protected route inventory or serialize a
        # multi-megabyte schema per request.
        payload = load_public_openapi_payload()

        async def public_openapi(request: Request) -> Response:
            return public_openapi_response(request, payload)

        # Use a Starlette Route rather than an APIRoute: this transport endpoint
        # serves the already-built contract and is not itself part of that
        # contract or the application surface-ownership inventory.
        app.add_route(
            "/openapi.json",
            public_openapi,
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
    install_operation_servers(app, api)
    return app


def create_internal_batch_app(
    settings: Settings,
    *,
    batch_bindings: BatchBindings,
    configure_store_arg: bool = True,
    init_observability: bool = True,
) -> FastAPI:
    """Create an internal FastAPI application with signed batch routes mounted."""
    if type(settings) is not Settings:
        raise ValueError("invalid batch settings")

    from trusted_router.services.batch_mount import mount_batch_routes, validate_batch_startup

    validate_batch_startup(
        surface=settings.service_surface,
        service=settings.internal_gateway_token,
        bindings=batch_bindings,
    )
    app = create_app(
        settings,
        configure_store_arg=configure_store_arg,
        init_observability=init_observability,
    )
    mount_batch_routes(
        app.router,
        surface=settings.service_surface,
        bindings=batch_bindings,
    )
    return app


def _is_public_html_request(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    if "text/html" not in request.headers.get("accept", "").lower():
        return False
    return is_public_page_path(request.url.path)


def _is_public_agent_request(request: Request) -> bool:
    """A non-browser GET of a public path that has not demanded another format.

    Three groups reach a public 404: browsers (handled above by the HTML
    branch), clients that explicitly asked for JSON or another concrete type,
    and everything else — `Accept: */*` from curl and most SDKs, `text/markdown`
    from an agent, or no Accept header at all. Only that third group is
    rerouted to markdown, so a caller that named `application/json` still gets
    the JSON envelope it asked for and existing integrations are unaffected.
    """
    if request.method not in {"GET", "HEAD"}:
        return False
    if not is_public_page_path(request.url.path):
        return False
    accept = request.headers.get("accept", "").strip().lower()
    if not accept:
        return True
    if prefers_markdown(accept):
        return True
    # A wildcard-only Accept expresses no preference, so the origin picks.
    return all(
        media.split(";")[0].strip() in {"*/*", "text/*"}
        for media in accept.split(",")
        if media.strip()
    )


def _make_api_router(settings: Settings, surface: str) -> APIRouter:
    router = APIRouter()
    inference_router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        # Cloud Run liveness: keep this handler async and dependency-free;
        # storage checks belong in /ready. HTTP latency still includes loop
        # scheduling and server instrumentation, so allow bounded CPU stalls
        # in the deployment policy. Never reject during SIGTERM listener drain.
        return {"status": "ok"}

    @router.get("/ready")
    def ready() -> Response:
        if surface in {"public", "actions"}:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ready",
                    "checks": {"http_surface": "ready"},
                },
            )
        try:
            STORE.readiness_check()
        except Exception:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "checks": {"billing_store": "unavailable"},
                },
                headers={"Retry-After": "5"},
            )
        return JSONResponse(
            status_code=200,
            content={
                "status": "ready",
                "checks": {"billing_store": "ready"},
            },
        )

    if surface in {"combined", "public", "observer"}:

        @router.get("/coverage/openrouter")
        def coverage() -> dict[str, Any]:
            from trusted_router.openrouter_coverage import ROUTE_COVERAGE

            return {
                "data": [
                    {
                        "path": item.path,
                        "method": item.method,
                        "kind": item.kind,
                        "note": item.note,
                    }
                    for item in ROUTE_COVERAGE
                ]
            }

        register_acquisition_routes(router)
        register_catalog_routes(router)

    if surface in {"combined", "public"}:
        register_notify_public_routes(router)

    if surface in {"combined", "control"}:
        register_authenticated_catalog_routes(router)
        register_auth_routes(router)
        register_byok_routes(router)
        register_billing_routes(router)
        register_earnings_routes(router)
        register_broadcast_routes(router)
        register_key_routes(router)
        register_oauth_app_routes(router)
        register_oauth_authorized_app_routes(router)
        register_oauth_key_routes(router)
        register_payout_routes(router)
        register_pool_orders_routes(router)
        register_activity_routes(router)
        register_settlement_routes(router)
        register_client_events_routes(router)
        register_credit_transfer_routes(router)
        register_workspace_routes(router)
        if _control_plane_inference_enabled(settings):
            register_inference_routes(inference_router)
            document_router_server(inference_router)
            router.include_router(inference_router)
        gateway_compat = APIRouter()
        register_gateway_compat_stub_routes(gateway_compat)
        document_router_server(gateway_compat)
        router.include_router(gateway_compat)
        register_compat_stub_routes(router)
        register_signup_routes(router)
        register_email_verify_routes(router)
        register_verification_status_routes(router)
        register_identity_verify_routes(router)
        register_notify_routes(router)
        register_wallet_oauth_routes(router)
        register_ses_notification_routes(router, settings)

    if surface == "combined":
        register_internal_routes(router)
    elif surface == "control":
        register_external_webhook_routes(router)
        register_control_internal_routes(router)
    elif surface == "internal":
        register_gateway_internal_routes(router)
        register_observer_internal_routes(router)
    elif surface == "observer":
        register_observer_internal_routes(router)
    if surface in {"combined", "internal"} and settings.operator_token:
        register_operator_internal_routes(router)
    if (
        surface in {"combined", "internal"}
        and settings.internal_gateway_token
        and settings.fal_primary_402_enabled
        and settings.managed_key_generations.get("fal")
    ):
        register_fal_primary_402_route(router)
    if (
        surface in {"combined", "internal"}
        and settings.managed_key_generations.get("minimax")
        and settings.managed_key_receipt_public_key
        and settings.managed_key_receipt_audience
        and settings.managed_key_funding_token
    ):
        register_managed_key_funding_routes(router)
    if surface in {"combined", "internal"} and settings.routing_snapshot_publish_enabled:
        register_routing_snapshot_routes(router)
    if surface in {"combined", "internal"} and settings.edge_policy_publish_enabled:
        register_edge_policy_routes(router)
    if surface in {"combined", "internal"} and settings.fastpath_edge_async_tickets_enabled:
        register_edge_async_ticket_routes(router)
    return router


def _control_plane_inference_enabled(settings: Settings) -> bool:
    """Inference handlers run in the *control plane* only in local/test
    environments — production inference goes through the attested
    enclave (api.trustedrouter.com) and never touches this service. This
    gate keeps the local dev loop fast (no enclave dependency) while
    making it impossible to accidentally serve prompts from the non-
    attested control plane in production."""
    return settings.environment.lower() in {"local", "test"}


app = create_app()
