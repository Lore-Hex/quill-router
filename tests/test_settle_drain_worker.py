"""Process lifecycle, real-fake progress/cadence, and frozen-main inventories."""
# ruff: noqa: F811, F401 - reuse the established Spanner fixture
from __future__ import annotations

import ast
import concurrent.futures
import datetime as dt
import hashlib
import inspect
import json
import logging
import math
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests import drain_pass_clock
from tests.drain_pass_clock import PassClock, injected_pass_time
from tests.route_inventory import effective_routes
from tests.test_async_settle_drain import seed
from tests.test_service_surface_secret_isolation import _SENSITIVE_TEST_VALUES
from tests.test_settle_outbox_drain import fake_store
from trusted_router.config import SERVICE_SURFACE_SECRET_OWNERS, Settings
from trusted_router.main import create_app
from trusted_router.services import settle_outbox_drain as drain
from trusted_router.services import settle_outbox_worker as worker
from trusted_router.services.async_settle import Admission, AdmissionCache
from trusted_router.services.settle_outbox_apply import ApplyOutcome
from trusted_router.storage_gcp_async_admission import read_health
from trusted_router.storage_gcp_settle_outbox import SpannerSettleOutbox

PINS = dict(settle_outbox_poll_interval_seconds=1, settle_outbox_pass_budget_seconds=2,
            settle_outbox_lease_seconds=30, settle_outbox_worker_concurrency=4,
            settle_outbox_claim_batch=4, settle_outbox_health_publish_interval_seconds=1)


@pytest.fixture(autouse=True)
def leases_and_reads_stand_still(monkeypatch, deadline_clock):
    """A row's lease is written and checked by the UTC clock, and a health read
    has 500 ms of the store's clock. In this file only a test moves either: a
    slow runner ends neither. The test's own monkeypatch, so that what a test
    sets over these is undone before they are."""
    from trusted_router import storage_gcp_settle_outbox as adapter

    began = dt.datetime.now(dt.UTC)

    class DateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return began

    stamp = began.replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    monkeypatch.setattr(worker, 'dt', SimpleNamespace(datetime=DateTime, UTC=dt.UTC))
    monkeypatch.setattr(adapter, '_iso_now', lambda: stamp)


def config(**overrides):
    return Settings(**dict(dict(environment="test", service_surface="settle-drain",
                               settle_outbox_fast_drain_enabled=True), **dict(PINS, **overrides)))


def production_config(**overrides):
    return config(**dict(dict(environment="production", storage_backend="spanner-clickhouse",
        spanner_instance_id="test-instance", spanner_database_id="test-database",
        async_settle_protection=True, settle_outbox_enabled=True,
        generation_records_enabled=True, request_record_write_mode="typed",
        analytics_outbox_enabled=True, operational_analytics_outbox_enabled=True,
        operational_analytics_sink="outbox", sentry_dsn="https://public@example.com/1"), **overrides))


def inventory_settings(surface, enabled):
    # model_copy avoids unrelated secret/signer validation; no startup is run.
    cfg = Settings(environment="test", service_surface=surface)
    return cfg.model_copy(update=dict(
        environment="canary", allow_deployed_combined_surface=surface == "combined",
        speculative_provider_shadow_enabled=enabled,
        routing_snapshot_publish_enabled=enabled, edge_policy_publish_enabled=enabled,
        federation_deferred_settlement_enabled=enabled,
        federation_settlement_home_token="inventory-only" if enabled else "",
        federation_home_base_url="https://example.com" if enabled else "",
        settle_outbox_enabled=enabled, activation_reminder_interval_seconds=60 if enabled else 0,
        retirement_notices_mode="observe" if enabled else "off",
        synthetic_scheduler_interval_seconds=60 if enabled else 0,
        remediator_mode="observe" if enabled else "off", remediator_in_process_enabled=enabled,
    ))


def inventory(app, retired_route_delta=None, *, abliterated_page=False, management_key=False, console_support=False,
              wallet_email_verify=False, routing_evidence=False, request_billing=False, pool_orders=False,
              byok_docs=False, notes=False, activity_tags=False, rerank_catalog=False, rerank_gateway=False,
              evidence_surface=None):
    routes = sorted([path, sorted(getattr(route, "methods", []) or []),
                     getattr(getattr(route, "endpoint", None), "__qualname__", "")]
                    for path, route in effective_routes(app))
    # The original /encrypted-ai remains in the frozen baseline. Pin the
    # new GET/HEAD routes and their slash aliases to public surfaces only.
    for path, handler in (
        ("/apps/{slug}", "app_profile"),
        ("/app-rankings", "app_rankings"),
        ("/app-rankings/models", "app_rankings"),
        ("/gift-cards", "gift_cards"),
        ("/encrypted-ai/models", "app_rankings"),
    ):
        for suffix in ("", "/"):
            entry = [path + suffix, ["GET", "HEAD"], f"register_public_routes.<locals>.{handler}"]
            published = evidence_surface in {"combined", "public", "observer"}
            assert routes.count(entry) == int(published)
            if published:
                routes.remove(entry)
    catalog = ["/gift-cards/catalog.json", ["GET", "HEAD"], "register_public_routes.<locals>.gift_catalog"]
    published = evidence_surface in {"combined", "public", "observer"}
    assert routes.count(catalog) == int(published)
    if published:
        routes.remove(catalog)
    # The public listing never grants access to private payment or bearer-code handlers.
    for suffix, method, handler in (
        ("", "GET", "gift_page"),
        ("/checkout", "POST", "buy_gift"),
        ("/reveal", "POST", "reveal_gift"),
        ("/redeem", "POST", "redeem_gift"),
    ):
        gift = ["/console/gift-cards" + suffix, [method], f"register.<locals>.{handler}"]
        private = evidence_surface in {"combined", "control"}
        assert routes.count(gift) == int(private)
        if private:
            routes.remove(gift)
    for path in ("/digitalocean-vs-openrouter", "/digitalocean-vs-openrouter/"):
        comparison = [path, ["GET", "HEAD"], "register_public_routes.<locals>.seo_digitalocean_vs_openrouter"]
        published = evidence_surface in {"combined", "public", "observer"}
        assert routes.count(comparison) == int(published)
        if published:
            routes.remove(comparison)
    # Pin both latency ranking paths to the public surfaces only.
    for path in ("/ultra-low-latency-llm-api", "/ultra-low-latency-llm-api/"):
        ranking = [path, ["GET", "HEAD"], "register_public_routes.<locals>.seo_ultra_low_latency"]
        published = evidence_surface in {"combined", "public", "observer"}
        assert routes.count(ranking) == int(published)
        if published:
            routes.remove(ranking)
    # The public directory and its slash alias must never be registered on
    # the internal, control, actions or isolated settlement surfaces.
    for path in ("/providers/featherless/models", "/providers/featherless/models/"):
        directory = [path, ["GET", "HEAD"], "register_public_routes.<locals>.featherless_directory"]
        published = evidence_surface in {"combined", "public", "observer"}
        assert routes.count(directory) == int(published)
        if published:
            routes.remove(directory)
    for path, methods, handler in (
        ("/leaderboard/ultrafast", ["GET", "HEAD"], "ultrafast_page"),
        ("/leaderboard/ultrafast/", ["GET", "HEAD"], "ultrafast_page"),
        ("/leaderboard/ultrafast/nominees.json", ["GET"], "ultrafast_nominees"),
    ):
        benchmark = [path, methods, f"register_public_routes.<locals>.{handler}"]
        published = evidence_surface in {"combined", "public", "observer"}
        assert routes.count(benchmark) == int(published)
        if published:
            routes.remove(benchmark)
    # Pin these two public-document redirects to the observer only; all
    # remaining routes must still match the complete frozen inventory.
    for path in ("/openapi.json", "/bedrock-group-buy"):
        redirect = [path, ["GET", "HEAD"], "register_public_routes.<locals>.observer_public_document"]
        expected = evidence_surface == "observer"
        assert routes.count(redirect) == int(expected)
        if expected:
            routes.remove(redirect)
    if evidence_surface:
        evidence = ["/trust/control-plane.json", ["GET"], "register_control_plane_evidence.<locals>.trust_control_plane"]
        exists = evidence_surface in {"control", "public", "observer", "combined"}
        assert routes.count(evidence) == int(exists)
        if exists:
            routes.remove(evidence)
        if evidence_surface in {"public", "observer", "combined"}:
            routes.append([evidence[0], evidence[1], "register_public_routes.<locals>.trust_control_plane"])
    for prefix in ("", "/v1"):
        growth = [prefix + "/internal/gateway/growth-attempts", ["POST"], "register.<locals>.growth_attempts"]
        has_receiver = evidence_surface in {"combined", "internal"}
        assert routes.count(growth) == int(has_receiver)
        if has_receiver:
            routes.remove(growth)
        for suffix, handler in (("prepare", "prepare"), ("claim", "claim"),
                                ("{job_id}/lookup", "lookup"), ("{job_id}/receipt", "record"),
                                ("{job_id}/rejected", "rejected")):
            design = [f"{prefix}/internal/gateway/designs/{suffix}", ["POST"], f"register.<locals>.{handler}"]
            assert routes.count(design) == int(has_receiver)
            if has_receiver:
                routes.remove(design)
        # Pool's gateway-facing routes, beside the gateway's other internal ones.
        for suffix, handler in (("orders/register", "register_order"), ("orders/ready", "ready_orders"),
                                ("orders/status", "order_status"), ("orders/cancel", "cancel_order"),
                                ("grants/claim", "claim_grants"), ("grants/renew", "renew_grant"),
                                ("grants/settle", "settle_grant"), ("grants/overload", "overload_grant")):
            pool_route = [f"{prefix}/internal/gateway/auction/{suffix}", ["POST"], f"register.<locals>.{handler}"]
            assert routes.count(pool_route) == int(has_receiver)
            if has_receiver:
                routes.remove(pool_route)
        catalog_route = [f"{prefix}/rerank/models", ["GET"],
                         "register_catalog_routes.<locals>.rerank_models"]
        assert routes.count(catalog_route) == int(rerank_catalog)
        if rerank_catalog:
            routes.remove(catalog_route)
        gateway_route = [f"{prefix}/rerank", ["POST"],
                         "register_gateway_compat_stub_routes.<locals>.rerank"]
        assert routes.count(gateway_route) == int(rerank_gateway)
        if rerank_gateway:
            routes.remove(gateway_route)
            routes.append([f"{prefix}/rerank", ["POST"], "register_compat_stub_routes.<locals>.rerank"])
    routes.sort()
    # Pin each new control-plane API alias and its absence elsewhere. Keep
    # the frozen lifecycle and all other route identities unchanged.
    for prefix in ("", "/v1"):
        disable_route = [f"{prefix}/keys/self/disable", ["POST"],
                         "register_key_routes.<locals>.disable_current_key"]
        assert routes.count(disable_route) == int(management_key)
        if management_key:
            routes.remove(disable_route)
        billing_route = [f"{prefix}/requests/{{gateway_request_id}}/billing", ["GET"],
                         "register_activity_routes.<locals>.request_billing"]
        assert routes.count(billing_route) == int(request_billing)
        if request_billing:
            routes.remove(billing_route)
        pool_orders_route = [f"{prefix}/pool/orders", ["GET"],
                             "register_pool_orders_routes.<locals>.list_pool_orders"]
        assert routes.count(pool_orders_route) == int(pool_orders)
        if pool_orders:
            routes.remove(pool_orders_route)
    tape_route = ["/v1/pool/prices", ["GET"], "register_pool_prices.<locals>.pool_prices"]
    assert routes.count(tape_route) == int(pool_orders)
    if pool_orders:
        routes.remove(tape_route)
    # The BYOK documentation page and its slash alias are public HTML only.
    # Pin their identities and absence on other surfaces; retain every frozen
    # API, lifecycle, and state assertion below.
    # The data-access, simple-start, OpenAI migration and free LLM API pages follow the same rule.
    for base, handler in (("/docs/byok", "byok_docs_page"),
                          ("/docs/routing", "legacy_routing_guide"),
                          ("/who-can-see-your-data", "who_can_see_your_data"),
                          ("/docs/simple-start", "simple_start_docs"),
                          ("/docs/opencode", "opencode_docs"),
                          ("/docs/claude-code", "claude_code_docs"),
                          ("/docs/opencode-deepseek", "opencode_deepseek_docs"),
                          ("/docs/deepseek-harness", "deepseek_harness_docs"),
                          ("/docs/gomodel", "gomodel_docs"),
                          ("/docs/agentrun", "agentrun_docs"),
                          ("/docs/term-llm", "term_llm_docs"),
                          ("/docs/freefall", "freefall_docs"),
                          ("/docs/open-multi-agent", "open_multi_agent_docs"),
                          ("/docs/capy", "capy_docs"),
                          ("/docs/cline", "cline_docs"),
                          ("/docs/factory-droid", "factory_droid_docs"),
                          ("/docs/conductor", "conductor_docs"),
                          ("/docs/linear", "linear_docs"),
                          ("/docs/amp", "amp_docs"),
                          ("/docs/strix", "strix_docs"),
                          ("/docs/coder", "coder_docs"),
                          ("/docs/sonarqube", "sonarqube_docs"),
                          ("/docs/claude-desktop", "claude_desktop_docs"),
                          ("/docs/cut-llm-api-costs", "cut_llm_api_costs_docs"),
                          ("/llm-gateway-pricing", "llm_gateway_pricing"),
                          ("/api/docs", "legacy_api_reference"),
                          ("/docs/api", "legacy_api_reference"),
                          ("/docs/api-reference", "legacy_api_reference"),
                          ("/api-docs", "legacy_api_reference"),
                          ("/api-reference", "legacy_api_reference"),
                          ("/reference", "legacy_api_reference"),
                          ("/swagger", "legacy_api_reference"),
                          ("/docs/reference", "legacy_api_reference"),
                          ("/docs/openapi", "legacy_openapi_spec"),
                          ("/openapi.yaml", "legacy_openapi_spec"),
                          ("/docs/migrate-from-openai", "migrate_from_openai"),
                          ("/free-llm-api", "free_llm_api"),
                          ("/claude-vs-chatgpt", "seo_claude_vs_chatgpt"),
                          ("/gpt-vs-gemini", "seo_gpt_vs_gemini"),
                          ("/gemini-vs-claude", "seo_gemini_vs_claude"),
                          ("/best-llm-for-coding", "seo_best_llm_for_coding"),
                          ("/coding-agent-api-keys", "seo_coding_agent_api_keys"),
                          ("/uncensored-ai-models", "seo_uncensored_ai_models")):
        for path in (base, base + "/"):
            docs_route = [path, ["GET", "HEAD"],
                          f"register_public_routes.<locals>.{handler}"]
            assert routes.count(docs_route) == int(byok_docs)
            if byok_docs:
                routes.remove(docs_route)
    for path, handler in (("/openrouter", "openrouter_notice"), ("/notes", "notes_archive"), ("/notes/{slug}", "note"),
                          ("/sitemap-notes.xml", "notes_sitemap")):
        note_route = [path, ["GET", "HEAD"], f"register_notes.<locals>.{handler}"]
        assert routes.count(note_route) == int(notes)
        if notes:
            routes.remove(note_route)
    evidence_route = ["/routing-evidence.json", ["GET"],
                      "register_public_routes.<locals>.model_routing_evidence"]
    assert routes.count(evidence_route) == int(routing_evidence)
    if routing_evidence:
        routes.remove(evidence_route)
    # The unserved-route evidence the price refresh reads is served wherever
    # the routing evidence is (the public route registry).
    unserved_route = ["/route-health/unserved.json", ["GET"],
                      "register_public_routes.<locals>.unserved_routes_json"]
    assert routes.count(unserved_route) == int(routing_evidence)
    if routing_evidence:
        routes.remove(unserved_route)
    price_feed = ["/pricing/transcription.json", ["GET", "HEAD"],
                  "register_public_routes.<locals>.transcription_price_feed"]
    public_prices = evidence_surface in {"combined", "public", "observer"}
    assert routes.count(price_feed) == int(public_prices)
    if public_prices:
        routes.remove(price_feed)
    # New York Token Exchange's 404, relayed for the load balancer
    # (routes/token_exchange_not_found.py), on the public surfaces only.
    relay = ["/token-exchange/new-york-not-found", ["GET", "HEAD"], "register.<locals>.new_york_not_found"]
    relays = evidence_surface in {"combined", "public"}
    assert routes.count(relay) == int(relays)
    if relays:
        routes.remove(relay)
    # Pin the provider-neutral verifier and its wallet-only aliases to the control
    # surface. Map the two moved wallet form handlers back to the frozen names.
    for prefix in ("", "/v1"):
        for path, method, fn in (
            ("/auth/wallet/email/verify", "GET", "wallet_email_legacy_link"),
            ("/auth/wallet/email/verify", "POST", "confirm_email_code"),
            ("/auth/verify-email", "POST", "confirm_email_code"),
            ("/auth/verify-email/request", "POST", "request_email_code"),
            ("/auth/wallet/email", "POST", "request_email_code"),
            ("/auth/wallet/email", "GET", "wallet_email_form"),
        ):
            route = [prefix + path, [method], f"register_email_verify_routes.<locals>.{fn}"]
            assert routes.count(route) == int(wallet_email_verify)
            if wallet_email_verify:
                routes.remove(route)
                if path == "/auth/wallet/email":
                    old = "wallet_email_form" if method == "GET" else "wallet_email_submit"
                    routes.append([prefix + path, [method], f"register_wallet_oauth_routes.<locals>.{old}"])
    routes.sort()
    # Account for exactly the sign-in pages for a coding agent's key (on the
    # sign-in surfaces) and the page that tells agents about them.
    for prefix in ("", "/v1"):
        for path, handler in (("/auth/agent", "agent_authorize_page"), ("/auth/agent/done", "agent_authorize_done")):
            agent_route = [prefix + path, ["GET"], f"register_oauth_key_routes.<locals>.{handler}"]
            assert routes.count(agent_route) == int(wallet_email_verify)
            if wallet_email_verify:
                routes.remove(agent_route)
    agent_guide = ["/auth.md", ["GET", "HEAD"], "register_public_routes.<locals>.agent_auth_markdown"]
    assert routes.count(agent_guide) == int(byok_docs)
    if byok_docs:
        routes.remove(agent_guide)
    # Account for exactly the new guarded console POST, only on console surfaces.
    # All other routes, lifecycle hooks and state remain pinned to the baseline.
    management_route = ["/console/api-keys/management", ["POST"],
                        "register.<locals>.console_create_management_key"]
    assert routes.count(management_route) == int(management_key)
    if management_key:
        routes.remove(management_route)
    support_route = ["/console/support/inquiry", ["POST"], "register.<locals>.support_inquiry"]
    assert routes.count(support_route) == int(console_support)
    if console_support:
        routes.remove(support_route)
    # Adding members by email is now a 501 stub on the same path and method.
    # Map exactly that stub back to the frozen handler name on control surfaces.
    for prefix in ("", "/v1"):
        path = f"{prefix}/workspaces/{{id}}/members/add"
        stub = [path, ["POST"], "_add_current_openrouter_stubs.<locals>.stub"]
        assert routes.count(stub) == int(management_key)
        if management_key:
            routes.remove(stub)
            routes.append([path, ["POST"], "register_workspace_routes.<locals>.add_workspace_members"])
    routes.sort()
    # Account for exactly the two request-tag reads of the Observability page,
    # only on console surfaces and absent everywhere else.
    for path, handler in (("/console/activity/tags.json", "console_activity_tags"),
                          ("/console/activity/requests.json", "console_activity_tagged_requests")):
        tag_route = [path, ["POST"], f"register.<locals>.{handler}"]
        assert routes.count(tag_route) == int(activity_tags)
        if activity_tags:
            routes.remove(tag_route)
    if abliterated_page:
        # Account for exactly the reviewed landing page and its slash alias.
        # Keep the frozen inventory's other routes and lifecycle pins intact.
        for path in ("/abliterated-deepseek", "/abliterated-deepseek/"):
            added = [path, ["GET", "HEAD"],
                     "register_public_routes.<locals>.seo_abliterated_deepseek"]
            assert routes.count(added) == 1
            routes.remove(added)
    if retired_route_delta is not None:
        # Reconstruct the unchanged baseline using only the reviewed creator
        # removal and earnings extraction. Keep lifecycle/state pins untouched.
        for added in retired_route_delta["added"]:
            assert added in routes
            assert added[0].removeprefix("/v1") in {
                "/earnings", "/earnings/transfer", "/user-models/earnings", "/user-models/earnings/transfer",
            }
            routes.remove(added)
        for removed in retired_route_delta["removed"]:
            assert removed not in routes
            assert removed[0].removeprefix("/v1").startswith((
                "/console/custom-models", "/console/user-models", "/custom-models", "/user-models",
                "/docs/custom-models", "/docs/user-models", "/user-chat", "/models/user-provided",
                "/internal/gateway/resolve-custom-model",
            ))
            routes.append(removed)
        routes.sort()
    # Account for the reviewed shape_counts startup hook on counting surfaces only.
    startup = [f.__qualname__ for f in app.router.on_startup]
    shape_counts_hook = "create_app.<locals>._start_shape_counts"
    counts_surface = evidence_surface in {"combined", "internal"}
    assert startup.count(shape_counts_hook) == int(counts_surface)
    if counts_surface:
        startup.remove(shape_counts_hook)
    return dict(routes_sha256=hashlib.sha256(json.dumps(routes).encode()).hexdigest(),
                route_count=len(routes), startup=startup,
                shutdown=[f.__qualname__ for f in app.router.on_shutdown],
                state=sorted(vars(app.state)["_state"]))


@pytest.mark.parametrize("surface", ["combined", "public", "actions", "control", "internal", "observer"])
@pytest.mark.parametrize("enabled", [False, True])
def test_existing_surfaces_match_main_inventory(surface, enabled):
    frozen = json.loads((Path(__file__).parent / "fixtures/settle_drain_surface_inventory.json").read_text())
    assert frozen["revision"] == "ddfbd1e62"
    delta = json.loads((Path(__file__).parent / "fixtures/retired_creator_route_delta.json").read_text())
    assert delta["base_revision"] == "43f8cf6e73c999bc2140147e854f2ff96b2f124b"
    app = create_app(inventory_settings(surface, enabled), configure_store_arg=False, init_observability=False)
    # The settlement shadow's startup latch was removed with it (2026-12-25).
    pinned = frozen[f"{surface}/{enabled}"]
    for name in ("async_settle_shadow_startup", "async_settle_shadow_startup_begin"):
        pinned["state"].remove(name)
    # The public feed is retired; compare the actual routes without substituting a stub.
    assert frozen["removed_public_routes"] == ["/ai-iq/models.json"]
    assert all(path not in frozen["removed_public_routes"] for path, _ in effective_routes(app))
    assert inventory(app, delta["surfaces"][surface],
                     evidence_surface=surface,
                     rerank_catalog=surface in {"combined", "public", "observer"},
                     rerank_gateway=surface in {"combined", "control"},
                     abliterated_page=surface in {"combined", "public", "observer"},
                     byok_docs=surface in {"combined", "public", "observer"},
                     notes=surface in {"combined", "public", "observer"},
                     routing_evidence=surface in {"combined", "public", "observer"},
                     management_key=surface in {"combined", "control"},
                     console_support=surface in {"combined", "control"},
                     activity_tags=surface in {"combined", "control"},
                     request_billing=surface in {"combined", "control"},
                     pool_orders=surface in {"combined", "control"},
                     wallet_email_verify=surface in {"combined", "control"}) == pinned


def test_worker_surface_excludes_every_other_starter(monkeypatch):
    # Trap every installer create_app can delegate to, even when flags are ON.
    def forbidden(*args, **kwargs):
        raise AssertionError("unrelated worker initialization")
    for module in ["speculation_shadow", "routing_snapshot_publisher", "edge_policy_publisher",
                   "async_settle_admission_refresh", "async_settle_memory"]:
        monkeypatch.setattr(f"trusted_router.services.{module}.install", forbidden)
    for name in ["init_sentry", "init_axiom", "create_analytics_sink", "report_refused_manifest_rows",
                 "validate_auto_model_order", "register_http_middleware", "StageDPolicyResolver"]:
        monkeypatch.setattr(f"trusted_router.main.{name}", forbidden)
    app = create_app(inventory_settings("settle-drain", True).model_copy(
        update={"async_settle_admission_refresh_enabled": True, "async_settle_handoff_mode": "memory"}), configure_store_arg=False)
    assert [r.path for r in app.routes] == ["/health"]
    assert [f.__name__ for f in app.router.on_startup] == ["_start_settle_drain"]
    assert [f.__name__ for f in app.router.on_shutdown] == ["_stop_settle_drain"]
    assert sorted(vars(app.state)["_state"]) == ["settings"]
    assert not app.user_middleware


def test_worker_production_pins_need_only_alerting_secret():
    cfg = production_config()
    assert cfg.settle_outbox_pass_budget_seconds < cfg.settle_outbox_lease_seconds
    assert {name for name, owners in SERVICE_SURFACE_SECRET_OWNERS.items() if "settle-drain" in owners} == {"sentry_dsn"}


@pytest.mark.parametrize("name,value", [(k, v) for k, v in _SENSITIVE_TEST_VALUES.items() if k != "sentry_dsn"])
def test_worker_rejects_other_surface_credentials(name, value):
    with pytest.raises(ValueError):
        production_config(**{name: value})


@pytest.mark.parametrize("overrides", [dict(settle_outbox_poll_interval_seconds=300),
    dict(settle_outbox_lease_seconds=60), dict(settle_outbox_health_publish_interval_seconds=5),
    dict(settle_outbox_stall_seconds=25), dict(settle_outbox_stall_seconds=31),
    dict(settle_outbox_pass_budget_seconds=30), dict(settle_outbox_pass_budget_seconds=31)])
def test_worker_rejects_incompatible_pins(overrides):
    with pytest.raises(ValueError):
        config(**overrides)


def test_the_worker_writes_its_held_back_totals_from_its_start():
    """The worker writes most leased settles' records. A size's gate reads the
    last of a process's totals lines before the size's end
    (scripts/fastpath/close_off.py), so the worker writes them from its first
    minute, as the routers do, and not only once it has counted one."""
    source = ast.parse(inspect.getsource(worker))
    start, = [n for n in ast.walk(source) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_start_settle_drain"]
    said = [ast.unparse(statement) for statement in start.body]
    at = said.index("shape_counts.start()")
    assert said[at - 1] == "shape_counts.start_held_back(settings)"
    # After the idle worker has returned: one that drains nothing counts nothing.
    assert any("settle_outbox_fast_drain_enabled" in statement for statement in said[:at - 1])


def test_fast_off_is_idle_healthy_and_logs_once(monkeypatch, caplog):
    def forbidden(*args, **kwargs):
        raise AssertionError("idle worker touched the outbox")
    monkeypatch.setattr(drain, "spanner_settle_outbox", forbidden)
    monkeypatch.setattr("trusted_router.main.create_store", forbidden)
    with caplog.at_level(logging.INFO), TestClient(create_app(config(settle_outbox_fast_drain_enabled=False),
            init_observability=False)) as client:
        for _ in range(3):
            assert client.get("/health").json() == {"status": "idle"}
    assert sum("async_drain.idle" in r.message for r in caplog.records) == 1


def test_worker_runs_publishes_and_shutdown_is_prompt(fake_store, monkeypatch):
    monkeypatch.setattr(worker, "_STARTED_WORKERS", [])
    published, loop_waiting = threading.Event(), threading.Event()
    events, woken, loop_threads, monitor_threads, sleeps = [], [], [], [], []
    joins = []
    original = worker.publish_health

    def publish(db):
        result = original(db)
        published.set()
        return result

    class TrackedEvent(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread().name == "settle-drain-loop" and published.is_set():
                loop_waiting.set()
            result = threading.Event.wait(self, 120)
            if threading.current_thread().name == "settle-drain-loop":
                woken.append(result)
            return result

    class TrackedThread(threading.Thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.name == "settle-drain-loop":
                loop_threads.append(self)
            elif self.name == "settle-drain-monitor":
                monitor_threads.append(self)

        def join(self, timeout=None):
            # The first event the app makes is the one that stops both threads.
            joins.append((self.name, events[0].is_set(), timeout))
            super().join(120)

    def make_event():
        event = TrackedEvent()
        events.append(event)
        return event

    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(worker, "publish_health", publish)
    monkeypatch.setattr(worker, "SHUTDOWN_JOIN_SECONDS", 120.0)
    monkeypatch.setattr(worker, "threading", SimpleNamespace(
        Event=make_event, Lock=threading.Lock, Thread=TrackedThread,
    ))
    before = time.time()
    try:
        with injected_pass_time(monkeypatch):
            with TestClient(create_app(config(), configure_store_arg=False, init_observability=False)) as client:
                assert published.wait(120)
                after = time.time()
                assert before <= read_health(fake_store[1])["observed_at"] <= after
                assert client.get("/health").status_code == 200
                assert loop_waiting.wait(120)
                assert joins == [] and woken.count(True) == 0
        # Both were told to stop before either was waited for, and that woke
        # the loop from its poll.
        assert joins == [("settle-drain-monitor", True, worker.MONITOR_INTERVAL_SECONDS * 2),
                         ("settle-drain-loop", True, 120.0)]
        assert len(loop_threads) == 1 and not loop_threads[0].is_alive()
        assert woken and woken[-1] is True
    finally:
        for event in events:
            event.set()
        for thread in loop_threads + monitor_threads:
            threading.Thread.join(thread, 120)
    assert sleeps == []  # A stop ends the loop's event waits, not a sleep.


@pytest.mark.parametrize(
    ("took", "waits"), [(0.3, 0.7), (1.0, 0.0), (2.5, 0.0)], ids=["short", "whole", "longer"],
)
def test_a_pass_spends_the_poll_interval(monkeypatch, took, waits):
    """The next pass begins an interval after this one began, not after it ended."""
    now, waited = [100.53125], []

    def one_pass(*_args, **_kwargs):
        now[0] += took

    class Stop(threading.Event):
        def wait(self, timeout=None):
            waited.append(timeout)
            now[0] += timeout
            if len(waited) == 2:
                self.set()
            return self.is_set()

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    monkeypatch.setattr(worker, "drain_pass", one_pass)
    worker.run_worker(config(settle_outbox_poll_interval_seconds=1.0), Stop())
    assert waited == pytest.approx([waits, waits])


class InstantStop(threading.Event):
    """A stop event whose wait between two passes takes no real time."""

    def wait(self, timeout=None):
        assert timeout is not None and timeout >= 0
        return self.is_set()


def test_failed_pass_recovers_without_publishing_failure(fake_store, monkeypatch):
    stop = InstantStop()
    calls = []
    original = worker.drain_pass
    def run(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            assert read_health(fake_store[1]) is None
            raise TimeoutError
        result = original(*args, **kwargs)
        stop.set()
        return result
    monkeypatch.setattr(worker, "drain_pass", run)
    with injected_pass_time(monkeypatch):
        worker.run_worker(config(settle_outbox_poll_interval_seconds=.01), stop)
    assert len(calls) == 2
    assert read_health(fake_store[1]) is not None


def test_busy_pass_publishes_without_hiding_backlog(fake_store, monkeypatch):
    seed(fake_store[0], 32)
    for row in fake_store[1].settle_outbox.values():
        row["created_at"] = "2020-01-01T00:00:00Z"
    original = worker.publish_health
    ticks = [0.0]
    observations = []
    def publish(db):
        value = original(db)
        observations.append((ticks[0], value))
        return value
    class ProgressClock(worker.WorkerCadence):
        def progressed(self, database, settings, stop):
            ticks[0] += 1 / 32
            super().progressed(database, settings, stop)
    # The pass advances on completed work, not CPU scheduling. Distributed
    # cadence arbitration has separate tests; this witness covers local cadence
    # and the real health projection while a busy pass still has a backlog.
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: ticks[0], time=time.time))
    monkeypatch.setattr(worker, "claim_health_publish", lambda *_: True)
    monkeypatch.setattr(worker, "publish_health", publish)
    monkeypatch.setattr(drain, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    result = worker.drain_pass(32, settings=config(settle_outbox_health_publish_interval_seconds=1 / 16,
                                                  settle_outbox_pass_budget_seconds=10),
                               cadence=ProgressClock(progress_at=0))
    assert result["claimed"] == 32
    assert len(observations) >= 16
    assert [observed for observed, _ in observations] == [1 / 32 + i / 16 for i in range(len(observations))]
    assert observations[0][1]["p95_age_seconds"] > 5
    assert observations[0][1]["backlog_count"] > 0


def test_stalled_apply_stops_publication_and_bounded_shutdown(fake_store, monkeypatch):
    monkeypatch.setattr(worker, "_STARTED_WORKERS", [])
    seed(fake_store[0], 2)
    for i, row in enumerate(fake_store[1].settle_outbox.values()):
        row["queue_shard"] = i
    started = 100.53125
    clock = [started]
    entered, release = threading.Event(), threading.Event()
    calls, joins, loop_threads = [], [], []

    def apply(row):
        calls.append(row)
        if len(calls) == 2:
            entered.set()
            assert release.wait(120)
        return ApplyOutcome.SETTLED_NOW

    class TrackedThread(threading.Thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.name == "settle-drain-loop":
                loop_threads.append(self)

        def join(self, timeout=None):
            if self.name == "settle-drain-loop":
                joins.append(timeout)
                if timeout is not None and not release.is_set():
                    return
            super().join(120 if timeout is None else timeout)

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(worker, "threading", SimpleNamespace(
        Event=threading.Event, Lock=threading.Lock, Thread=TrackedThread,
    ))
    monkeypatch.setattr(drain, "apply_frozen_settle", apply)
    monkeypatch.setattr(worker, "SHUTDOWN_JOIN_SECONDS", .05)
    monkeypatch.setattr(worker, "monitor_worker", lambda *args: None)
    app = create_app(config(settle_outbox_worker_concurrency=1).model_copy(update={"settle_outbox_stall_seconds": .1}), configure_store_arg=False, init_observability=False)
    try:
        with TestClient(app) as client:
            assert entered.wait(120)
            before = read_health(fake_store[1])
            assert before is not None
            clock[0] = started + .09  # The stall bound is .1.
            assert client.get("/health").status_code == 200
            clock[0] = started + .15
            assert read_health(fake_store[1]) == before
            assert client.get("/health").status_code == 503
            cache = AdmissionCache(lambda ws: Admission(0, 2),
                health_read=lambda: read_health(fake_store[1]), wall_clock=lambda: before["observed_at"] + 5)
            assert not cache.eligible("test", 0)
        assert not release.is_set()
        assert joins == [.05]
        assert loop_threads and loop_threads[0].is_alive()
    finally:
        release.set()
        # Let the actual fenced apply/resolve finish before fixture teardown.
        for thread in loop_threads:
            threading.Thread.join(thread, 120)
            assert not thread.is_alive()
    assert len(calls) == 2
    assert all(r["status"] == "done" for r in fake_store[1].settle_outbox.values())


def test_local_cadence_avoids_transactions_when_not_due(fake_store, monkeypatch, caplog):
    ticks = [0.]
    monkeypatch.setattr(worker.time, "monotonic", lambda: ticks[0])
    health = []
    def forbidden(*a, **kw):
        raise AssertionError("worker ran housekeeping")
    monkeypatch.setattr(drain, "housekeeping", forbidden)
    monkeypatch.setattr(SpannerSettleOutbox, "purge_done", forbidden)
    monkeypatch.setattr(worker, "claim_health_publish", lambda *a: health.append(ticks[0]) or False)
    cadence = worker.WorkerCadence()
    with caplog.at_level(logging.INFO):
        for tick in range(21):
            ticks[0] = tick / 10
            worker.drain_pass(1, settings=config(), cadence=cadence)
    assert health == [0., 1., 2.]
    queries = fake_store[1].snapshot_sql_params
    assert sum("shard" in params for params in queries) == 21 * 16
    assert not any("async_drain.pass " in r.message for r in caplog.records)
    assert sum("async_drain.summary" in r.message for r in caplog.records) == 1


def test_legacy_watchdog_never_leases_async_rows_even_without_health(fake_store):
    box = seed(fake_store[0], 2)
    db = fake_store[1]
    db.settle_outbox[("fast-0", "settle")]["async_version"] = 1
    db.settle_outbox[("fast-0", "settle")]["queue_shard"] = 0
    assert read_health(db) is None
    assert [row.authorization_id for row in box.claim(limit=500, lease_seconds=300)] == ["fast-1"]
    assert db.settle_outbox[("fast-0", "settle")]["leased_until"] is None
    [row] = box.claim_shard(shard=0, lease_seconds=30)
    assert row.authorization_id == "fast-0"


def test_worker_skips_router_sigterm_delay():
    from trusted_router.serve import drain_seconds_from_env
    assert drain_seconds_from_env({"TR_SERVICE_SURFACE": "settle-drain"}) == 0


@pytest.mark.parametrize("field", ["async_settle_ticket_private_key_file", "routing_snapshot_private_key_file",
                                   "speculation_shadow_private_key_file"])
def test_worker_rejects_signing_keys(field):
    with pytest.raises(ValueError, match=f"unset TR_{field.upper()}"):
        production_config(**{field: "/not-mounted/key.pem"})


def test_stopped_claim_is_reclaimable_at_worker_lease_expiry(fake_store, monkeypatch):
    from trusted_router import storage_gcp_settle_outbox as adapter
    box = seed(fake_store[0], 1)
    fake_store[1].settle_outbox[("fast-0", "settle")]["queue_shard"] = 0
    stamp = [dt.datetime.now(dt.UTC)]
    monkeypatch.setattr(adapter, "_iso_now", lambda: stamp[0].replace(microsecond=0).isoformat().replace("+00:00", "Z"))
    stop = threading.Event()
    original = SpannerSettleOutbox.claim_candidates
    def claim(self, candidates, **kwargs):
        result = original(self, candidates, **kwargs)
        stop.set()
        return result
    with monkeypatch.context() as patch, injected_pass_time(monkeypatch) as clock:
        patch.setattr(SpannerSettleOutbox, "claim_candidates", claim)
        assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2, stop) == (1, "deferred", 0)
    [pending] = list(fake_store[1].settle_outbox.values())
    assert pending["status"] == "pending"
    assert box.claim_shard(shard=0, lease_seconds=30) == []
    stamp[0] += dt.timedelta(seconds=31)
    [reclaimed] = box.claim_shard(shard=0, lease_seconds=30)
    assert reclaimed.authorization_id == "fast-0"


def test_claim_past_the_pass_budget_is_released_and_reclaimable_at_once(fake_store, monkeypatch, caplog):
    # Production 2026-11-05 06:53Z: a claim that crossed the 2 s budget held its
    # row for the whole 30 s lease, and the row's age closed async admission.
    from trusted_router import storage_gcp_settle_outbox as adapter
    box = seed(fake_store[0], 1)
    fake_store[1].settle_outbox[("fast-0", "settle")]["queue_shard"] = 0
    stamp = [dt.datetime.now(dt.UTC)]
    monkeypatch.setattr(adapter, "_iso_now", lambda: stamp[0].replace(microsecond=0).isoformat().replace("+00:00", "Z"))
    clock = [0.]
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    original = SpannerSettleOutbox.claim_candidates
    applied = []
    def claim(self, candidates, **kwargs):
        result = original(self, candidates, **kwargs)
        clock[0] = 2.5  # the claim itself runs past the pass budget
        return result
    monkeypatch.setattr(drain, "apply_frozen_settle", lambda row: applied.append(row) or ApplyOutcome.SETTLED_NOW)
    with monkeypatch.context() as patch, caplog.at_level(logging.INFO):
        patch.setattr(SpannerSettleOutbox, "claim_candidates", claim)
        assert worker._apply_slot(box, 0, 30, 2., threading.Event()) == (1, "deferred", 0)
    assert applied == []
    [deferred] = [r.getMessage() for r in caplog.records if "async_drain.deferred" in r.getMessage()]
    assert deferred.endswith(" reason=deadline released=1")
    [pending] = list(fake_store[1].settle_outbox.values())
    assert pending["status"] == "pending"
    assert pending["lease_owner"] is None and pending["leased_until"] is None
    # Due again at once: no lease to wait out, unlike a claim deferred at stop.
    [reclaimed] = box.claim_shard(shard=0, lease_seconds=30)
    assert reclaimed.authorization_id == "fast-0"


REMOVED_SHADOW_INSTALLS = '''
if settings.effective_async_settle_shadow_policy() == "shadow-v2" and settings.async_settle_shadow_workspace_ids and not settings.async_settle_enabled:
    from trusted_router.services.async_settle_shadow_health import install as install_shadow_health
    install_shadow_health(app, settings, typed_billing_store(STORE))
    _v2_install_hook(app, settings, typed_billing_store(STORE), next(iter(settings.async_settle_shadow_workspace_ids)))
elif settings.async_settle_shadow_workspace_ids and not settings.async_settle_shadow_policy:
    from trusted_router.services.async_settle_shadow import install as install_settle_shadow
    install_settle_shadow(app, settings, typed_billing_store(STORE))
from trusted_router.services.async_settle_shadow_startup_harness import install as install_startup_harness
install_startup_harness(app, settings)
'''


def test_existing_factory_code_matches_frozen_main_below_worker_branch():
    # Covers every combination of gated installers, beyond the concrete on/off
    # inventories. Only the early worker branch differs from the pinned main
    # factory; no existing surface code moved.
    frozen = json.loads((Path(__file__).parent / "fixtures/settle_drain_surface_inventory.json").read_text())
    node = ast.parse(inspect.getsource(create_app)).body[0]
    node.body = [statement for statement in node.body if not (
        isinstance(statement, ast.If) and ast.unparse(statement.test) == "surface == 'settle-drain'")]
    # Remove only this exact reviewed addition; hash every other factory node
    # against the original fixture, including the public registration branch.
    branch, = [s for s in node.body if isinstance(s, ast.If)
               and ast.unparse(s.test) == "surface in {'combined', 'public', 'observer'}"
               and ast.unparse(s.body[0]) == "register_public_routes(app, settings)"]
    extra, = branch.orelse
    assert ast.dump(extra) == ast.dump(ast.parse(
        "if surface == 'control': register_control_plane_evidence(app, settings)").body[0])
    branch.orelse.clear()
    # The same for Pool's signed-in pages, registered only while Pool is on.
    console, = [s for s in node.body if isinstance(s, ast.If)
                and ast.unparse(s.test) == "surface in {'combined', 'control'}"
                and ast.unparse(s.body[0]) == "register_oauth_routes(app, api)"]
    tape, = [s for s in console.body if ast.unparse(s) == "register_pool_prices(app, settings)"]
    console.body.remove(tape)
    pool, = [s for s in console.body if isinstance(s, ast.If)
             and ast.unparse(s.test) == "settings.auction_enabled"]
    assert ast.dump(pool) == ast.dump(ast.parse(
        "if settings.auction_enabled:\n"
        "    from trusted_router.routes.console.pool import register as register_console_pool_routes\n"
        "    from trusted_router.routes.provider_pool import register_provider_pool_routes\n"
        "    register_provider_pool_routes(app)\n"
        "    register_console_pool_routes(app)\n").body[0])
    console.body.remove(pool)
    # And the auto-refill follow-up pass (services/refill_followups), started
    # only where payments are owned.
    follow_ups, = [s for s in node.body if isinstance(s, ast.If)
                   and ast.unparse(s.test) == "surface in {'combined', 'control'} and settings.stripe_secret_key"]
    started, = follow_ups.body
    assert isinstance(started, ast.AsyncFunctionDef) and started.name == "_start_refill_follow_ups"
    assert [ast.unparse(d) for d in started.decorator_list] == ["app.on_event('startup')"]
    assert not follow_ups.orelse
    node.body.remove(follow_ups)
    # And the settle follow-up pass (services/settle_followups), started
    # only where budget emails are sent.
    settle_follow_ups, = [s for s in node.body if isinstance(s, ast.If)
                          and ast.unparse(s.test) == "surface in {'combined', 'control'} and settings.ses_enabled"]
    settle_started, = settle_follow_ups.body
    assert isinstance(settle_started, ast.AsyncFunctionDef) and settle_started.name == "_start_settle_follow_ups"
    assert [ast.unparse(d) for d in settle_started.decorator_list] == ["app.on_event('startup')"]
    assert not settle_follow_ups.orelse
    node.body.remove(settle_follow_ups)
    # And the drain of the checks an auditor asked for (services/settle_followup_drain),
    # started only where they are made and only while it is switched on, and whose
    # heartbeat every process with the switch reads.
    heartbeat, = [s for s in node.body if isinstance(s, ast.If)
                  and ast.unparse(s.test) == "settings.fastpath_settle_followups"]
    assert [ast.unparse(s) for s in heartbeat.body] == [
        "from trusted_router.synthetic.fleet import SETTLE_FOLLOWUPS_HEARTBEAT, register_heartbeat_target",
        "register_heartbeat_target(SETTLE_FOLLOWUPS_HEARTBEAT, expected=True)"]
    assert not heartbeat.orelse
    node.body.remove(heartbeat)
    drain, = [s for s in node.body if isinstance(s, ast.If) and ast.unparse(s.test)
              == "surface in {'combined', 'control'} and settings.fastpath_settle_followups"]
    drain_started, = drain.body
    assert isinstance(drain_started, ast.AsyncFunctionDef) and drain_started.name == "_start_settle_followup_drain"
    assert [ast.unparse(d) for d in drain_started.decorator_list] == ["app.on_event('startup')"]
    assert not drain.orelse
    node.body.remove(drain)
    # And the minute shape counts flusher (services/shape_counts), started in
    # the serving lifecycle on counting surfaces only.
    shape_counts_start, = [s for s in node.body if isinstance(s, ast.If)
                           and ast.unparse(s.test) == "surface in {'combined', 'internal'}"
                           and len(s.body) == 1
                           and isinstance(s.body[0], ast.AsyncFunctionDef)
                           and s.body[0].name == "_start_shape_counts"]
    assert ast.dump(shape_counts_start) == ast.dump(ast.parse(
        "if surface in {'combined', 'internal'}:\n"
        "    @app.on_event('startup')\n"
        "    async def _start_shape_counts() -> None:\n"
        "        from trusted_router.services import shape_counts\n"
        "        shape_counts.HEARTBEAT_RULES.on = settings.fastpath_heartbeat_rules\n"
        "        shape_counts.start_held_back(settings)\n"
        "        shape_counts.start()\n").body[0])
    node.body.remove(shape_counts_start)
    # And New York Token Exchange's 404 relay, on the public surfaces only.
    public_only, = [s for s in node.body if isinstance(s, ast.If)
                    and ast.unparse(s.test) == "surface in {'combined', 'public'}"
                    and "register_exchange_not_found(app)" in [ast.unparse(b) for b in s.body]]
    relay, = [s for s in public_only.body if ast.unparse(s) == "register_exchange_not_found(app)"]
    public_only.body.remove(relay)
    # And the retirement-notice loop's hourly passes (#3828): only its import
    # and the timing of its loop differ from main's daily sleep.
    notices_loop, = [s for s in node.body if isinstance(s, ast.If) and ast.unparse(s.test)
                     == "surface in {'combined', 'control'} and settings.retirement_notices_mode != 'off'"]
    notices_started, = notices_loop.body
    assert ast.unparse(notices_started.body[3]) == (
        "from trusted_router.services.retirement_notices import "
        "PASS_OFFSET_SECONDS, pass_now, run_retirement_notice_pass, seconds_to_next_pass")
    notices_started.body[3] = ast.parse(
        "from trusted_router.services.retirement_notices import run_retirement_notice_pass").body[0]
    loop_body = notices_started.body[4].body
    assert len(loop_body) == 3
    assert ast.unparse(loop_body[1]) == "offset = _random.uniform(*PASS_OFFSET_SECONDS)"
    del loop_body[1]
    forever = loop_body[1]
    assert isinstance(forever, ast.While) and len(forever.body) == 3
    assert ast.unparse(forever.body[0]) == "started = pass_now()"
    assert isinstance(forever.body[1], ast.Try)
    assert ast.unparse(forever.body[2]) == (
        "await _asyncio.sleep(seconds_to_next_pass(started, pass_now(), offset))")
    daily, = ast.parse("async def loop():\n    await _asyncio.sleep(24 * 60 * 60)\n").body[0].body
    forever.body = [forever.body[1], daily]
    # And the authorize refusal log: the two exception handlers note a 400 for
    # the line written if it is the answer sent; nothing else in them moved.
    http_handler, = [s for s in node.body if isinstance(s, ast.AsyncFunctionDef)
                     and s.name == "http_exception_handler"]
    at = [ast.unparse(s) for s in http_handler.body].index("detail = exc.detail")
    assert [ast.unparse(s) for s in http_handler.body[at:at + 3]] == [
        "detail = exc.detail",
        "enveloped = isinstance(detail, dict) and 'error' in detail",
        "error = detail.get('error') if isinstance(detail, dict) else None",
    ]
    assert ast.unparse(http_handler.body[at + 3]) == (
        "note_refusal(request, exc.status_code, (error.get('type') if isinstance(error, dict) else None) "
        "if enveloped else ErrorType.HTTP_ERROR, lambda: raise_site(exc))")
    enveloped = http_handler.body[at + 4]
    assert isinstance(enveloped, ast.If) and ast.unparse(enveloped.test) == "enveloped"
    enveloped.test = ast.parse("isinstance(exc.detail, dict) and 'error' in exc.detail").body[0].value
    del http_handler.body[at:at + 4]
    validation, = [s for s in node.body if isinstance(s, ast.AsyncFunctionDef)
                   and s.name == "validation_exception_handler"]
    assert validation.args.args[0].arg == "request"
    validation.args.args[0].arg = "_request"
    noted, = [s for s in validation.body if ast.unparse(s)
              == "note_refusal(request, 400, ErrorType.BAD_REQUEST, lambda: schema_site(first))"]
    validation.body.remove(noted)
    # And the settlement shadow's installs, removed on 2026-12-25: put back where
    # they were, they give the pinned factory, so nothing else went with them.
    serving, = [s for s in node.body if isinstance(s, ast.If)
                and any("install_admission_refresh(app, settings)" in ast.unparse(b) for b in s.body)]
    assert ast.unparse(serving.body[-1]) == "install_admission_refresh(app, settings)"
    observers, latch, install_latch = ast.parse(REMOVED_SHADOW_INSTALLS).body
    serving.body.append(observers)
    after = node.body.index(serving) + 1
    node.body[after:after] = [latch, install_latch]
    assert hashlib.sha256(ast.dump(node).encode()).hexdigest() == frozen["factory_ast_sha256"]


@pytest.mark.parametrize("outcome", [ApplyOutcome.SETTLED_NOW, ApplyOutcome.INVALID_ROW,
                                   ApplyOutcome.ERROR, ApplyOutcome.RESERVATION_MISSING])
def test_worker_primitive_logs_have_no_identifiers(fake_store, monkeypatch, caplog, outcome):
    box = seed(fake_store[0], 1)
    fake_store[1].settle_outbox[("fast-0", "settle")]["queue_shard"] = 0
    def apply(row):
        # Exercise both helper logging and the actual resolver, including
        # alert/exception paths; exception text must not leak identifiers.
        try:
            raise RuntimeError("private-key private-workspace")
        except RuntimeError:
            drain.logger.exception("authorization_id=%s", row.authorization_id)
        return outcome
    monkeypatch.setattr(drain, "apply_frozen_settle", apply)
    factory = logging.getLogRecordFactory()
    from trusted_router.services.settle_drain_observability import install_logging
    cleanup = install_logging()
    with caplog.at_level(logging.INFO), injected_pass_time(monkeypatch) as clock:
        assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2)[0] == 1
    cleanup()
    assert logging.getLogRecordFactory() is factory
    assert caplog.records
    assert not any(value in caplog.text for value in ["fast-0", "private-key", "private-workspace"])
    assert all(record.exc_info is None for record in caplog.records)
    caplog.clear()
    drain.logger.warning("legacy watchdog diagnostic remains unchanged")
    assert "legacy watchdog diagnostic remains unchanged" in caplog.text




def test_stall_across_multiple_intervals_never_publishes(fake_store, monkeypatch):
    seed(fake_store[0], 1)
    next(iter(fake_store[1].settle_outbox.values()))['queue_shard'] = 0
    clock = [100.53125]
    entered, release, stop = threading.Event(), threading.Event(), threading.Event()
    watched = threading.Event()
    submitted, timed_waits = [], []
    worker.publish_health(fake_store[1])
    before = read_health(fake_store[1])
    publishes = []
    original_publish = worker.publish_health

    class Pool(worker.ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            submitted.append(future)
            return future

    original_wait = threading.Condition.wait

    def wait(condition, timeout=None):
        """The loop's waits, of any kind, once it has handed the row to a slot.
        One with a limit runs into it at once, in the clock's time, and wakes
        a moment past it, as a wait does: the loop looks up as often as it
        ever would while the apply is held, and what it waits with
        (as_completed) finds the limit passed on the same clock. After
        twelve of them, or in a wait with no limit, the test may look."""
        if threading.current_thread() is not thread or not submitted or release.is_set():
            return original_wait(condition, timeout)
        if timeout is None or len(timed_waits) >= 12:
            watched.set()
            return original_wait(condition, 120)
        timed_waits.append(timeout)
        clock[0] = math.nextafter(clock[0] + max(timeout, 0.0), math.inf)
        return False

    def spy_publish(db):
        publishes.append(clock[0])
        return original_publish(db)

    def apply(row):
        entered.set()
        assert release.wait(120)
        return ApplyOutcome.SETTLED_NOW

    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(concurrent.futures._base, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(worker, 'publish_health', spy_publish)
    monkeypatch.setattr(drain, 'apply_frozen_settle', apply)
    cfg = config(settle_outbox_health_publish_interval_seconds=.03,
                 settle_outbox_poll_interval_seconds=.01, settle_outbox_worker_concurrency=1)
    cadence = worker.WorkerCadence(progress_at=clock[0])
    thread = threading.Thread(target=worker.run_worker, args=(cfg, stop), kwargs={'cadence': cadence})
    monkeypatch.setattr(worker, 'ThreadPoolExecutor', Pool)
    monkeypatch.setattr(threading.Condition, 'wait', wait)
    thread.start()
    try:
        assert entered.wait(120)
        assert watched.wait(120)
        # Six publication intervals, while a real claimed row remains in apply.
        since = clock[0]
        for step in range(1, 7):
            clock[0] = since + step * .03
            assert read_health(fake_store[1]) == before
        assert publishes == []
        assert cadence.stall_age() == pytest.approx(since + .18 - 100.53125)
    finally:
        stop.set()
        release.set()
        thread.join(120)
    assert not thread.is_alive()


def test_repeated_claim_failures_cannot_refresh_durable_health(fake_store, monkeypatch):
    recover, stop = threading.Event(), InstantStop()
    # A claim RPC runs only for a due candidate: every shard has one, so every
    # slot fails its claim instead of completing an empty scan.
    _workspace_rows(fake_store, [f"ws-{i}" for i in range(16)])
    worker.publish_health(fake_store[1])
    before = read_health(fake_store[1])
    original = SpannerSettleOutbox.claim_candidates
    calls = []
    def claim(self, candidates, **kw):
        if not recover.is_set():
            calls.append(1)
            raise TimeoutError('private-reservation')
        return original(self, candidates, **kw)
    monkeypatch.setattr(SpannerSettleOutbox, 'claim_candidates', claim)
    cfg = config(settle_outbox_health_publish_interval_seconds=.03,
                 settle_outbox_poll_interval_seconds=.01, settle_outbox_worker_concurrency=1)
    cadence = worker.WorkerCadence()
    original_pass = worker.drain_pass
    failed_health, pass_errors = [], []
    recovered = []

    def observe_pass(*args, **kwargs):
        # Make publication due on every real pass, independent of CI scheduling.
        # A failed claim must not refresh it even when the interval has elapsed.
        cadence.next_health = 0
        try:
            result = original_pass(*args, **kwargs)
        except TimeoutError:
            failed_health.append(read_health(fake_store[1]))
            if len(failed_health) == 3:
                recover.set()
            elif len(failed_health) > 3:
                stop.set()
            raise
        except Exception as exc:
            pass_errors.append(exc)
            stop.set()
            raise
        recovered.append(recover.is_set())
        stop.set()
        return result

    monkeypatch.setattr(worker, 'drain_pass', observe_pass)
    with injected_pass_time(monkeypatch):
        worker.run_worker(cfg, stop, cadence=cadence)
    assert pass_errors == []
    assert len(calls) == 3
    assert failed_health == [before, before, before]
    assert recovered == [True]
    assert read_health(fake_store[1]) != before


def test_monitor_dumps_all_stacks_then_exits_without_shutdown_delay(monkeypatch):
    calls, waits = [], []
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: 101.0, time=time.time))
    cfg = config().model_copy(update={'settle_outbox_stall_seconds': .02})
    cadence = worker.WorkerCadence(progress_at=100.0)
    monkeypatch.setattr(worker, 'stall_dump_fd', lambda fd: 99)
    monkeypatch.setattr(worker.faulthandler, 'dump_traceback', lambda **kw: calls.append(('stacks', kw)))
    monkeypatch.setattr(worker.os, '_exit', lambda code: calls.append(('exit', code)))
    monkeypatch.setattr(worker, 'MONITOR_INTERVAL_SECONDS', .001)

    class ImmediateStop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return len(waits) >= 3

    worker.monitor_worker(cfg, ImmediateStop(), cadence)
    assert waits == [.001]
    assert calls == [('stacks', {'file': 99, 'all_threads': True}), ('exit', 70)]


def test_rpc_progress_only_updates_liveness_not_fleet_health(fake_store, monkeypatch):
    ticks = [0.]
    monkeypatch.setattr(worker.time, 'monotonic', lambda: ticks[0])
    from trusted_router.storage_gcp_io import _SPANNER_RPC_COUNTER
    cadence = worker.WorkerCadence()
    with cadence.observe_io():
        counter = _SPANNER_RPC_COUNTER.get()
        assert counter is not None
        for tick in (20., 40., 60.):
            ticks[0] = tick
            counter.increment()
            assert cadence.stall_age() == 0
            assert read_health(fake_store[1]) is None
        ticks[0] += 25
        assert cadence.stall_age() == 25


def test_fast_failures_keep_monitor_alive_without_publication(fake_store, monkeypatch):
    monkeypatch.setattr(worker, "_STARTED_WORKERS", [])
    # The worker's clock advances one step per failed pass, so the liveness age
    # the monitor and /health read follows completed passes, not how promptly a
    # loaded runner schedules the loop thread. On real time, a 50 ms window
    # failed CI whenever that thread waited longer than 50 ms for a CPU.
    stall, step, passes_needed = .05, .01, 15
    clock = [0.]
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    exits, passes, threads = [], [], set()
    watched = threading.Event()
    def exit_stalled():
        exits.append(1)
        watched.set()
    monkeypatch.setattr(worker, '_exit_stalled_worker', exit_stalled)
    passed, looked = threading.Semaphore(0), threading.Semaphore(0)
    looking = [False]

    class Turns(threading.Event):
        """The stop event: the monitor looks once after each pass, and the next
        pass begins when it has. Neither waits out an interval of real time."""
        def wait(self, timeout=None):
            assert timeout is not None
            if threading.current_thread().name == 'settle-drain-monitor':
                if looking[0]:
                    looked.release()
                looking[0] = passed.acquire(timeout=120)
            elif threading.current_thread().name == 'settle-drain-loop':
                passed.release()
                looked.acquire(timeout=120)
            return self.is_set()

        def set(self):
            super().set()
            passed.release()
            looked.release()

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(
        Event=Turns, Lock=threading.Lock, Thread=threading.Thread,
    ))
    original_age = worker.WorkerCadence.stall_age
    def stall_age(self):
        done = len(passes)
        age = original_age(self)
        # The monitor's check after this many failed passes reads a clock
        # 3x the window past startup: without the failure path's liveness
        # refresh, it exits.
        if threading.current_thread().name == 'settle-drain-monitor':
            threads.add(threading.current_thread())
            if done >= passes_needed:
                watched.set()
        return age
    monkeypatch.setattr(worker.WorkerCadence, 'stall_age', stall_age)
    original_pass = worker.drain_pass
    def timed_pass(*args, **kwargs):
        threads.add(threading.current_thread())
        try:
            return original_pass(*args, **kwargs)
        finally:
            clock[0] += step
            passes.append(1)
    monkeypatch.setattr(worker, 'drain_pass', timed_pass)
    def fail(*a, **kw):
        raise TimeoutError('private-reservation')
    monkeypatch.setattr(SpannerSettleOutbox, 'claim_candidates', fail)
    # Every shard has a due row, so every slot reaches the failing claim.
    _workspace_rows(fake_store, [f"ws-{i}" for i in range(16)])
    # The poll interval exceeds one pass of worker time, so the loop waits
    # between passes instead of spinning.
    cfg = config(settle_outbox_poll_interval_seconds=2 * step).model_copy(
        update={'settle_outbox_stall_seconds': stall})
    with TestClient(create_app(cfg, configure_store_arg=False, init_observability=False)) as client:
        assert watched.wait(120)
        assert client.get('/health').status_code == 200
        assert exits == []
        assert read_health(fake_store[1]) is None
    # Shutdown waits only briefly for the monitor. Both threads must end before
    # monkeypatch restores the real clock and process exit.
    assert len(threads) == 2
    for thread in threads:
        thread.join(120)
        assert not thread.is_alive()


def _workspace_rows(store, workspaces):
    box = seed(store[0], len(workspaces))
    for i, workspace in enumerate(workspaces):
        row = store[1].settle_outbox[(f"fast-{i}", "settle")]
        row["queue_shard"], row["workspace_id"] = i % 16, workspace
    return box


def test_parallel_slots_apply_one_row_per_workspace_at_a_time(fake_store, monkeypatch):
    # A backlog on one workspace must not run several finalizes against its
    # single credit row at once; other workspaces keep their parallel slots.
    box = _workspace_rows(fake_store, ["hot"] * 8 + ["cold-a", "cold-b"])
    lock, inflight, peak, applied = threading.Lock(), Counter(), Counter(), []
    hot_release = threading.Event()
    held_once = [False]
    workspaces = type(worker._WORKSPACES)()  # Its own, whose enter() ends with it.
    original_enter = workspaces.enter

    def enter(workspace_id, slots=1):
        entered = original_enter(workspace_id, slots)
        if workspace_id == "hot" and not entered:
            hot_release.set()
        return entered

    def apply(row):
        hold = False
        with lock:
            inflight[row.workspace_id] += 1
            peak[row.workspace_id] = max(peak[row.workspace_id], inflight[row.workspace_id])
            if row.workspace_id == "hot":
                if inflight["hot"] > 1:
                    hot_release.set()
                elif not held_once[0]:
                    held_once[0] = True
                    hold = True
        try:
            if hold:
                assert hot_release.wait(120)
        finally:
            with lock:
                inflight[row.workspace_id] -= 1
                applied.append(row.workspace_id)
        return ApplyOutcome.SETTLED_NOW

    workspaces.enter = enter
    monkeypatch.setattr(worker, "_WORKSPACES", workspaces)
    monkeypatch.setattr(drain, "apply_frozen_settle", apply)
    try:
        with injected_pass_time(monkeypatch):
            for _ in range(20):
                if len(applied) == 10:
                    break
                worker.drain_pass(10, settings=config())
    finally:
        hot_release.set()
    assert sorted(applied) == sorted(["hot"] * 8 + ["cold-a", "cold-b"])
    assert peak["hot"] == 1
    assert worker._WORKSPACES._busy == {}
    assert {row["status"] for row in fake_store[1].settle_outbox.values()} == {"done"}
    assert box.claim_shard(shard=0, lease_seconds=30) == []


def test_busy_workspace_rows_stay_unleased_for_the_next_pass(fake_store, monkeypatch):
    # One shard, both rows inside its two-candidate scan.
    box = _workspace_rows(fake_store, ["hot", "cold"])
    for row in fake_store[1].settle_outbox.values():
        row["queue_shard"] = 0
    monkeypatch.setattr(drain, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    assert worker._WORKSPACES.enter("hot")
    with injected_pass_time(monkeypatch) as clock:
        try:
            assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2)[:2] == (1, ApplyOutcome.SETTLED_NOW)
            assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2) == (0, "", 0)
        finally:
            worker._WORKSPACES.leave("hot")
        statuses = {aid: row["status"] for (aid, _), row in fake_store[1].settle_outbox.items()}
        assert statuses == {"fast-0": "pending", "fast-1": "done"}
        # The skipped row was never leased, so the next pass claims it at once.
        assert fake_store[1].settle_outbox[("fast-0", "settle")]["lease_owner"] is None
        assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2)[0] == 1
    assert worker._WORKSPACES._busy == {}


def test_failed_claim_releases_the_workspace(fake_store, monkeypatch):
    box = _workspace_rows(fake_store, ["hot"])
    def fail(self, candidates, **kwargs):
        raise TimeoutError
    with monkeypatch.context() as patch, injected_pass_time(monkeypatch) as clock:
        patch.setattr(SpannerSettleOutbox, "claim_candidates", fail)
        with pytest.raises(TimeoutError):
            worker._apply_slot(box, 0, 30, clock.monotonic() + 2)
    assert worker._WORKSPACES._busy == {}
    def lost(self, candidates, **kwargs):
        return []
    with monkeypatch.context() as patch, injected_pass_time(monkeypatch) as clock:
        patch.setattr(SpannerSettleOutbox, "claim_candidates", lost)
        assert worker._apply_slot(box, 0, 30, clock.monotonic() + 2) == (0, "", 0)
    assert worker._WORKSPACES._busy == {}


def test_apply_failure_releases_the_workspace(fake_store, monkeypatch):
    box = _workspace_rows(fake_store, ["hot"])
    def resolve(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(drain, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    monkeypatch.setattr(drain, "_resolve_row", resolve)
    with pytest.raises(KeyboardInterrupt), injected_pass_time(monkeypatch) as clock:
        worker._apply_slot(box, 0, 30, clock.monotonic() + 2)
    assert worker._WORKSPACES._busy == {}


@pytest.fixture
def workspace_turns(monkeypatch):
    """Observe actual contention, without a scheduler-dependent sleep."""
    turns = []
    original_state = worker._WorkspaceState

    class Turn:
        def __init__(self):
            self.lock = threading.Lock()
            self.waiting = threading.Event()
            turns.append(self)

        def acquire(self, blocking=True):
            if blocking and self.lock.locked():
                self.waiting.set()
            return self.lock.acquire(blocking=blocking)

        def release(self):
            self.lock.release()

    def state():
        result = original_state()
        result.turn = Turn()
        return result

    monkeypatch.setattr(worker, '_WorkspaceState', state)
    monkeypatch.setattr(worker, '_WORKSPACES', worker._WorkspaceGate())
    yield turns
    assert worker._WORKSPACES._busy == {}
    assert all(not turn.lock.locked() for turn in turns)


def test_two_workspace_slots_overlap_claim_and_resolve_but_serialize_applies(
        fake_store, monkeypatch, workspace_turns):
    from concurrent.futures import ThreadPoolExecutor

    box = _workspace_rows(fake_store, ['hot', 'hot', 'hot', 'cold'])
    first_apply, finish_apply, resolving, second_apply = (threading.Event() for _ in range(4))
    inflight, peak, applied = Counter(), Counter(), []
    lock = threading.Lock()
    original_resolve = drain._resolve_row

    def apply(row):
        with lock:
            inflight[row.workspace_id] += 1
            peak[row.workspace_id] = max(peak[row.workspace_id], inflight[row.workspace_id])
        try:
            if row.authorization_id == 'fast-0':
                first_apply.set()
                assert workspace_turns[0].waiting.wait(120)
                # The other slot has claimed the same workspace while this applies.
                assert fake_store[1].settle_outbox[('fast-1', 'settle')]['lease_owner']
                assert finish_apply.wait(120)
            elif row.authorization_id == 'fast-1':
                second_apply.set()
                assert resolving.wait(120)
            applied.append(row.authorization_id)
            return ApplyOutcome.SETTLED_NOW
        finally:
            with lock:
                inflight[row.workspace_id] -= 1

    def resolve(observed, row, outcome, **kwargs):
        if row.authorization_id == 'fast-0':
            resolving.set()
            # The next apply must start while this row still awaits its done-mark.
            assert second_apply.wait(120)
            assert fake_store[1].settle_outbox[('fast-0', 'settle')]['lease_owner']
        return original_resolve(observed, row, outcome, **kwargs)

    monkeypatch.setattr(drain, 'apply_frozen_settle', apply)
    monkeypatch.setattr(drain, '_resolve_row', resolve)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker._apply_slot, box, 0, 30, float('inf'), None, 2)
        try:
            assert first_apply.wait(120)
            second = pool.submit(worker._apply_slot, box, 1, 30, float('inf'), None, 2)
            assert workspace_turns[0].waiting.wait(120)
            # Both places are held: a third hot row stays unleased, but cold runs.
            assert worker._apply_slot(box, 2, 30, float('inf'), None, 2) == (0, '', 0)
            third = fake_store[1].settle_outbox[('fast-2', 'settle')]
            assert third['status'] == 'pending' and third['lease_owner'] is None
            assert worker._apply_slot(box, 3, 30, float('inf'), None, 2)[1] == ApplyOutcome.SETTLED_NOW
        except BaseException:
            # Only a failed test sets these: the slots' own order is what it checks.
            resolving.set()
            second_apply.set()
            raise
        finally:
            finish_apply.set()
        assert first.result(timeout=120)[1] == second.result(timeout=120)[1] == ApplyOutcome.SETTLED_NOW
    assert peak == {'hot': 1, 'cold': 1}
    assert sorted(applied) == ['fast-0', 'fast-1', 'fast-3']


@pytest.mark.parametrize('reason', ['deadline', 'lease', 'stop'])
def test_workspace_wait_rechecks_before_apply(fake_store, monkeypatch, caplog, workspace_turns, reason):
    from concurrent.futures import ThreadPoolExecutor

    from trusted_router import storage_gcp_settle_outbox as adapter

    box = _workspace_rows(fake_store, ['hot'])
    clock = [0.]
    now = dt.datetime.now(dt.UTC)
    stop = threading.Event()
    applied = []

    class DateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now + dt.timedelta(seconds=clock[0])

    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(worker, 'dt', SimpleNamespace(datetime=DateTime, UTC=dt.UTC))
    # The claim writes its 30 s lease from the same injected UTC clock the
    # apply checks it against. On the real clock, a runner stall of over a
    # second before the claim left that lease unexpired at clock 31.
    monkeypatch.setattr(adapter, '_iso_now', lambda: DateTime.now(dt.UTC).replace(microsecond=0)
                        .isoformat().replace('+00:00', 'Z'))
    monkeypatch.setattr(drain, 'apply_frozen_settle', lambda row: applied.append(row))
    original_release = SpannerSettleOutbox.release_claim

    def release(self, row):
        assert not workspace_turns[0].lock.locked()
        return original_release(self, row)

    monkeypatch.setattr(SpannerSettleOutbox, 'release_claim', release)
    assert worker._WORKSPACES.enter('hot', 2)
    with caplog.at_level(logging.INFO), ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with worker._WORKSPACES.applying('hot'):
                future = pool.submit(worker._apply_slot, box, 0, 30, 2 if reason == 'deadline' else 100, stop, 2)
                assert workspace_turns[0].waiting.wait(120)
                clock[0] = 31.
                if reason == 'stop':
                    stop.set()
            assert future.result(timeout=120) == (1, 'deferred', 0)
        finally:
            worker._WORKSPACES.leave('hot')
    assert not applied
    released = '1' if reason == 'deadline' else 'none'
    assert any(message.endswith(f'reason={reason} released={released}') for message in caplog.messages)
    assert (fake_store[1].settle_outbox[('fast-0', 'settle')]['lease_owner'] is None) == (reason == 'deadline')


@pytest.mark.parametrize('operation', ['apply', 'resolve', 'claim', 'lost_claim'])
@pytest.mark.parametrize('error', [RuntimeError, KeyboardInterrupt])
def test_two_workspace_slots_release_places_and_turns_on_failure(
        fake_store, monkeypatch, workspace_turns, operation, error):
    box = _workspace_rows(fake_store, ['hot'])

    def fail(*args, **kwargs):
        if operation == 'lost_claim':
            return []
        raise error('failure')

    monkeypatch.setattr(drain, 'apply_frozen_settle', lambda row: ApplyOutcome.SETTLED_NOW)
    if operation in {'claim', 'lost_claim'}:
        monkeypatch.setattr(SpannerSettleOutbox, 'claim_candidates', fail)
    else:
        monkeypatch.setattr(drain, 'apply_frozen_settle' if operation == 'apply' else '_resolve_row', fail)
    if operation != 'lost_claim' and (error is KeyboardInterrupt or operation == 'claim'):
        with pytest.raises(error):
            worker._apply_slot(box, 0, 30, float('inf'), None, 2)
    else:
        result = worker._apply_slot(box, 0, 30, float('inf'), None, 2)
        assert result[:2] == {'apply': (1, ApplyOutcome.ERROR), 'resolve': (1, 'resolve_error'),
                             'lost_claim': (0, '')}[operation]
    # Keep the lock objects after the last place leaves: deleting a locked entry
    # would hide a missing finally-release from an emptiness-only assertion.
    assert worker._WORKSPACES._busy == {}
    assert all(not turn.lock.locked() for turn in workspace_turns)


def test_rows_without_workspace_have_no_slot_or_apply_limit(fake_store, monkeypatch, workspace_turns):
    from concurrent.futures import ThreadPoolExecutor

    box = _workspace_rows(fake_store, [None, None])
    together = threading.Barrier(2)

    def apply(row):
        together.wait(timeout=120)
        return ApplyOutcome.SETTLED_NOW

    monkeypatch.setattr(drain, 'apply_frozen_settle', apply)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            futures = [pool.submit(worker._apply_slot, box, shard, 30, float('inf')) for shard in (0, 1)]
            assert [future.result(timeout=120)[1] for future in futures] == [ApplyOutcome.SETTLED_NOW] * 2
        finally:
            together.abort()
    assert workspace_turns == []


def test_workspace_slots_setting_default_and_bounds():
    assert config().settle_outbox_workspace_slots == 1
    for slots in (1, 2, 4):
        assert config(settle_outbox_workspace_slots=slots).settle_outbox_workspace_slots == slots
    for slots in (0, 5):
        with pytest.raises(ValueError):
            config(settle_outbox_workspace_slots=slots)


@pytest.mark.parametrize('slots', [2, 4])
def test_drain_pass_threads_workspace_slots(fake_store, monkeypatch, slots):
    _workspace_rows(fake_store, ['hot'])
    seen = []
    original = worker._apply_slot

    def slot(outbox, shard, lease, deadline, stop=None, workspace_slots=1, surface=''):
        seen.append((workspace_slots, surface))
        return original(outbox, shard, lease, deadline, stop, workspace_slots, surface)

    monkeypatch.setattr(worker, '_apply_slot', slot)
    monkeypatch.setattr(drain, 'apply_frozen_settle', lambda row: ApplyOutcome.SETTLED_NOW)
    with injected_pass_time(monkeypatch):
        assert worker.drain_pass(1, settings=config(settle_outbox_workspace_slots=slots))['claimed'] == 1
    # The surface too, which says whether a row's refill work is made durable.
    assert seen == [(slots, 'settle-drain')]


@pytest.mark.parametrize('elapsed', ['runner', 'injected'])
def test_one_pass_budget_is_spent_only_by_injected_time(fake_store, monkeypatch, elapsed):
    """Runner load cannot end a pinned pass before it claims; injected time can."""
    seed(fake_store[0], 1)
    fake_store[1].settle_outbox[("fast-0", "settle")]["queue_shard"] = 0
    monkeypatch.setattr(drain, "apply_frozen_settle", lambda row: ApplyOutcome.SETTLED_NOW)
    original = worker._apply_slot_inner
    real_clock = [0.]
    injected = [0.]

    def fake_real():
        return real_clock[0]

    def stall(*args):
        if elapsed == 'runner':
            real_clock[0] += 1  # Past the pass budget on the unpatched-clock channel.
        else:
            injected[0] += 1
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(worker, '_apply_slot_inner', stall)
        if elapsed == 'runner':
            patch.setattr(time, 'monotonic', fake_real)
            patch.setattr(drain_pass_clock, 'is_real_monotonic', lambda fn: fn is fake_real)
        else:
            patch.setattr(time, 'monotonic', lambda: injected[0])
        with injected_pass_time(monkeypatch):
            result = worker.drain_pass(1, settings=config(settle_outbox_pass_budget_seconds=.005))
    row = fake_store[1].settle_outbox[("fast-0", "settle")]
    if elapsed == 'runner':
        assert result['outcomes'] == {ApplyOutcome.SETTLED_NOW: 1} and row['status'] == 'done'
        return
    # As in production, the exhausted pass leaves the row to the next one.
    assert result['claimed'] == 0 and result['outcomes'] == {}
    assert row['status'] == 'pending' and row['lease_owner'] is None
    with injected_pass_time(monkeypatch):
        assert worker.drain_pass(1, settings=config())['outcomes'] == {ApplyOutcome.SETTLED_NOW: 1}


def test_pass_clock_never_mistakes_a_clock_patched_at_import_for_the_real_one(monkeypatch):
    import importlib

    import tests.drain_pass_clock as module

    monkeypatch.setattr(time, 'monotonic', lambda: 7.)
    module = importlib.reload(module)  # An import while a test's clock is patched.
    assert module.PassClock().monotonic() == 7.
    monkeypatch.undo()
    assert module.PassClock().monotonic() == module.PassClock.instant


def test_injected_pass_time_keeps_a_worker_clock_the_test_installed(monkeypatch):
    with injected_pass_time(monkeypatch) as clock:
        assert worker.time is clock and clock.monotonic() == PassClock.instant
    assert worker.time is time
    own = SimpleNamespace(monotonic=lambda: 5., time=time.time)
    monkeypatch.setattr(worker, 'time', own)
    with injected_pass_time(monkeypatch) as clock:
        assert clock is own and worker.time is own
    assert worker.time is own


def test_a_worker_clock_patched_inside_the_block_never_outlives_the_test():
    # Stands in for the test's function-scoped monkeypatch, so its teardown
    # can be observed here.
    test_monkeypatch = pytest.MonkeyPatch()
    own = SimpleNamespace(monotonic=lambda: 5., time=time.time)
    try:
        with injected_pass_time(test_monkeypatch) as clock:
            assert worker.time is clock
            # Saves the pin as the value its teardown restores.
            test_monkeypatch.setattr(worker, 'time', own)
        kept = worker.time is own
    finally:
        test_monkeypatch.undo()  # The test's teardown.
        after_teardown = worker.time
        worker.time = time  # A failure here must not leave the pin to later tests.
    assert kept and after_teardown is time, after_teardown


def test_workspace_wait_timing_excludes_wait_and_capacity_parser_accepts_it(
        fake_store, monkeypatch, workspace_turns, caplog):
    from concurrent.futures import ThreadPoolExecutor

    from scripts.async_settle.drain_capacity import parse_lines

    box = _workspace_rows(fake_store, ['hot'])
    clock = [0.]
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 123.))
    original_resolve = drain._resolve_row

    def apply(row):
        clock[0] += .5
        return ApplyOutcome.SETTLED_NOW

    def resolve(*args, **kwargs):
        clock[0] += .125
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(drain, 'apply_frozen_settle', apply)
    monkeypatch.setattr(drain, '_resolve_row', resolve)
    assert worker._WORKSPACES.enter('hot', 2)
    with caplog.at_level(logging.INFO), ThreadPoolExecutor(max_workers=1) as pool:
        try:
            with worker._WORKSPACES.applying('hot'):
                future = pool.submit(worker._apply_slot, box, 0, 30, 100., None, 2)
                assert workspace_turns[0].waiting.wait(120)
                clock[0] = 3.
            assert future.result(timeout=120)[1] == ApplyOutcome.SETTLED_NOW
        finally:
            worker._WORKSPACES.leave('hot')
    [message] = [m for m in caplog.messages if m.startswith('async_drain.timing ')]
    assert message.endswith(' wait_seconds=3.000000')
    [parsed] = parse_lines(message)
    assert parsed['service_seconds'] == .625
    assert parsed['observed_at'] == 123.
    assert parsed['wait_seconds'] == '3.000000'


def test_worker_registry_tracks_alive_finished_restart_and_start_failure(monkeypatch):
    from trusted_router.services import settle_drain_observability as obs

    monkeypatch.setattr(worker, '_STARTED_WORKERS', [])
    monkeypatch.setattr(worker, 'SHUTDOWN_JOIN_SECONDS', 120.0)
    monkeypatch.setattr(obs, 'install_logging', lambda: (lambda: None))
    monkeypatch.setattr(obs, 'init_alerting', lambda _settings: (lambda: None))
    monkeypatch.setattr(worker, 'monitor_worker', lambda *args: None)
    monkeypatch.setattr(worker, 'run_worker', lambda _settings, stop, **_kw: stop.wait(120))

    pre_start_checks: list[bool] = []
    fail_start = False
    real_start = threading.Thread.start

    def intercepted_start(self: threading.Thread) -> None:
        if self.name == 'settle-drain-loop':
            pre_start_checks.append(worker.all_workers_finished())
            if fail_start:
                raise RuntimeError('cannot start worker')
        real_start(self)

    monkeypatch.setattr(threading.Thread, 'start', intercepted_start)
    app = worker.create_worker_app(config())

    # Cycle 1: before start() runs, thread is not alive and finished is unset.
    with TestClient(app):
        pass
    assert worker.all_workers_finished() is True

    # Cycle 2 on the same app: worker_finished.clear() resets the event before append,
    # and a start() failure re-raises and removes the failed entry.
    fail_start = True
    with pytest.raises(RuntimeError, match='cannot start worker'), TestClient(app):
        pass
    assert pre_start_checks == [False, False]
    assert worker.all_workers_finished() is True


def test_worker_cleanup_runs_only_on_shutdown_including_late_exit(monkeypatch):
    from trusted_router.services import settle_drain_observability as obs

    cleaned: list[str] = []
    monkeypatch.setattr(worker, '_STARTED_WORKERS', [])
    monkeypatch.setattr(obs, 'install_logging', lambda: (lambda: cleaned.append('logging')))
    monkeypatch.setattr(obs, 'init_alerting', lambda _settings: (lambda: cleaned.append('alerting')))
    monkeypatch.setattr(worker, 'monitor_worker', lambda *args: None)

    # 1. Early worker exit while stop is unset does not tear down logging/alerting before shutdown.
    early_started = threading.Event()
    early_threads: list[threading.Thread] = []

    def early_exit(_settings, _stop, **_kw):
        early_threads.append(threading.current_thread())
        early_started.set()

    monkeypatch.setattr(worker, 'run_worker', early_exit)
    app_early = worker.create_worker_app(config())
    with TestClient(app_early):
        assert early_started.wait(120)
        early_threads[0].join(120)
        assert not early_threads[0].is_alive()
        assert cleaned == []
    assert cleaned == ['alerting', 'logging']

    # 2. Worker that outlives SHUTDOWN_JOIN_SECONDS runs deferred cleanup on exit.
    cleaned.clear()
    entered, release = threading.Event(), threading.Event()
    late_threads: list[threading.Thread] = []

    def late_exit(_settings, _stop, **_kw):
        late_threads.append(threading.current_thread())
        entered.set()
        assert release.wait(120)

    monkeypatch.setattr(worker, 'run_worker', late_exit)
    monkeypatch.setattr(worker, 'SHUTDOWN_JOIN_SECONDS', 0.0)
    app_late = worker.create_worker_app(config())
    try:
        with TestClient(app_late):
            assert entered.wait(120)
        assert cleaned == []
    finally:
        release.set()
        for t in late_threads:
            t.join(120)
    assert not late_threads[0].is_alive()
    assert cleaned == ['alerting', 'logging']
