"""Authorize gives byte-identical results before and after the candidate pipeline moved.

tests/fakes/authorize_candidates_main_gateway.py.txt is the gateway route
module exactly as it was before ``trusted_router.authorize_candidates``
existed (main at bb855bdfa, pinned by hash below). It is loaded as a separate
module over the same live dependencies, and every request of a generated
matrix runs through both, each on a freshly seeded store with the same
clock, the same ids and a fresh process-local routing state. The responses,
the refusals (status, body and headers), the stored authorization and the
log lines must be identical, except for the explicitly checked reservation
guidance and diagnostic added in #1926, and the idempotency-key-source
observation line added in E4 R1 (exactly once, with its exact text, on every
request that resolved its idempotency key; never otherwise), the
authorize affinity measurement line (exactly once, with its exact text, on
every 200; never otherwise), and the typed store's X-TR-Credit-Refusal-Read
on its insufficient_credits 402 (the only header, held to the reserve
call's hold; never on the memory store's). The frozen leg's
chat candidate hook applies an independent specification of the subsequently approved model
and host context limits. Its provider hook independently requires an explicit upgraded origin
for the new native adapters. Its quote hook independently enforces #3401's
single-square image budget before any hold. Reservation quotes are compared
too, without changing the frozen file.

The frozen leg also applies an independent search-processor privacy contract:
Trusted, NYTE aliases, suffixes and fallback lists cannot authorize search.
It accepts a hosted-tool reservation on the Messages route, for Claude's own
web search. And it calls the fast path's pilot_reason through a stand-in that supplies the
three edge reasons the frozen route predates, each false, as that route had them.
"""

from __future__ import annotations

import datetime as real_dt
import hashlib
import itertools
import json
import logging
import random
import re
import secrets
import sys
import types
import uuid
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from tests.gateway_origin_contract import CREDENTIAL_REGIONS, reviewed_regions
from tests.lifecycle_clock import CATALOG_CLOCK, catalog_predates
from tests.pinned_manifests import serve_committed_route, serve_manifest_rows
from tests.settle_budget_clock import pin_settle_handler_budgets
from tests.test_gateway_authorize_spanner_operations import _seed_typed_gateway_store
from trusted_router import catalog, config
from trusted_router.catalog import META_MODEL_IDS, MODELS, NAMED_DECISION_MODEL_PROVIDERS
from trusted_router.catalog_data import PRIVATE_PROXY_MODEL_TARGETS
from trusted_router.config import Settings
from trusted_router.credit_refusal_read import CREDIT_REFUSAL_READ_HEADER
from trusted_router.errors import api_error
from trusted_router.provider_lifecycle import MAPLE_INKLING_UNCENSORED_RETIREMENT_AT
from trusted_router.routes.internal import gateway
from trusted_router.routing import (
    NormalizedRoutingInputs,
    RoutingCandidates,
    normalize_routing_inputs,
)
from trusted_router.routing_state import RoutingState
from trusted_router.schemas import GatewayAuthorizeRequest
from trusted_router.storage import InMemoryStore, configure_store
from trusted_router.web_fetch import FETCH_ROUTE_TYPE

FROZEN = Path(__file__).parent / "fakes" / "authorize_candidates_main_gateway.py.txt"
FROZEN_SHA256 = "58df13a794c5b22f7aa02daa89168f0bcb688b1db56119d5bfaeade9c89ca0ec"
FROZEN_NAME = "tests_frozen_authorize_candidates_main_gateway"
# Both legs run at the lifecycle clock's instant (tests/lifecycle_clock.py):
# authorization prices lock at authorization time, which in production is the
# lifecycle clock's now. A fixed date apart from it priced GPT-5.6 Sol's Fast
# tier in the promotion on one leg and Standard on the other once the clock
# was past 2026-12-01 (the 2026-11-27 08:24Z price refresh, post-cutover).
INSTANT = CATALOG_CLOCK.astimezone(real_dt.UTC)
DURATIONS = frozenset({"key_lookup_ms", "routing_ms", "store_ms", "post_commit_ms", "total_ms"})
GATEWAY_LOGGERS = ("trusted_router.routes.internal.gateway", FROZEN_NAME)
# Independent of the implementation's provider table, including when the
# seeded matrix samples a different set of models after a catalog refresh.
SINGLE_SQUARE_IMAGES = {"google/gemini-3-pro-image", "google/gemini-3.1-flash-lite-image"}


def _load_frozen() -> types.ModuleType:
    source = FROZEN.read_bytes()
    assert hashlib.sha256(source).hexdigest() == FROZEN_SHA256, "the frozen route changed"
    module = types.ModuleType(FROZEN_NAME)
    module.__file__ = str(FROZEN)
    sys.modules[FROZEN_NAME] = module
    # The frozen route imports the membership test of the settlement shadow,
    # removed on 2026-12-25, and calls it for every request. No workspace is a
    # member of an empty list, which is what the matrix's settings hold.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "in_v2_cohort", lambda *args, **kwargs: False, raising=False)
        exec(compile(source, str(FROZEN), "exec"), module.__dict__)  # noqa: S102 - pinned copy of main
    return module


FROZEN_GATEWAY = _load_frozen()

# Independent reference: the measured gateway's table, verbatim, not the
# control-plane implementation. A catalog refresh may not extend this ceiling.
_GATEWAY_TABLE = (FROZEN.parent / "confidential_routes_45bbea43.go.txt").read_bytes()
assert hashlib.sha256(_GATEWAY_TABLE).hexdigest() == "45bbea438b18772c1f8deb01f11495b2fb471effb945e792b8e5ddb826cc13ae"
_PRIVATE_IDENTITIES = {
    (provider, model, upstream, usage)
    for provider, model, upstream, byok in re.findall(
        r'^\s*\{"([^"]+)", "([^"]+)", "([^"]+)"\}:\s*(true|false),', _GATEWAY_TABLE.decode(), re.M,
    )
    for usage in (("Credits", "BYOK") if byok == "true" else ("Credits",))
}
# The multi-provider builds register one additional managed-only identity
# outside the unchanged base table. Pin the exact QCP #1153 source too.
_MULTI_REGISTRATION = (FROZEN.parent / "confidential_ai_multi_4ae66c8e.go.txt").read_bytes()
assert hashlib.sha256(_MULTI_REGISTRATION).hexdigest() == "883c779e0607ae38313250af211e7903b6516f8c66b096e73bcaa03a8d7670ba"
(_managed_identity,) = re.findall(
    r'confidentialRoutes\[\[3\]string\{"([^"]+)", "([^"]+)", "([^"]+)"\}\] = false',
    _MULTI_REGISTRATION.decode(),
)
_PRIVATE_IDENTITIES.add((*_managed_identity, "Credits"))

# Separate GCP embedding-only registry, not an auction/chat route.
_PHALA_REGISTRATION = (FROZEN.parent / "phala_multi_dd08b893.go.txt").read_bytes()
assert hashlib.sha256(_PHALA_REGISTRATION).hexdigest() == "dd08b893f5ab3472eb67c20649f1315b8f7eebdb0eb0fceba62dce8eceead8f6"
(_phala_identity,) = re.findall(
    r'confidentialEmbeddingRoutes\[\[3\]string\{"([^"]+)", "([^"]+)", "([^"]+)"\}\] = false',
    _PHALA_REGISTRATION.decode(),
)
_PRIVATE_IDENTITIES.add((*_phala_identity, "Credits"))

# QCP #1221 keeps the attested decision identities out of its chat auction registry.
_DECISION_TABLE = (FROZEN.parent / "tinfoil_decisions_e33d8f76.go.txt").read_bytes()
assert hashlib.sha256(_DECISION_TABLE).hexdigest() == "e33d8f76836cd226cdd5f9f9549db9c79038e5ad5897175532e7f7c21945790d"
for _model, _upstream in re.findall(r'^\s*"(tinfoil/decision-[a-z]+)":\s+"(decision-[a-z]+)",', _DECISION_TABLE.decode(), re.M):
    _PRIVATE_IDENTITIES.add(("tinfoil", _model, _upstream, "Credits"))


def test_router_admission_table_matches_the_pinned_gateway() -> None:
    from trusted_router.gateway_confidential_routes import _GATEWAY_ROUTES

    assert {
        (*identity, usage)
        for identity, byok in _GATEWAY_ROUTES.items()
        for usage in (("Credits", "BYOK") if byok else ("Credits",))
    } == _PRIVATE_IDENTITIES


def _reference_private_candidates(candidates: Any) -> Any:
    prefs = candidates.effective_preferences
    if not prefs.measured_privacy_pool:
        return candidates
    allowed = [
        (m, e) for m, e in candidates
        if (e.provider, m.id, e.upstream_id or m.id, e.usage_type) in _PRIVATE_IDENTITIES
    ]
    if candidates and not allowed:
        raise api_error(503, "No verified route is available for the requested privacy floor.", "service_unavailable")
    return RoutingCandidates(allowed, prefs)


def _fixed_clock() -> types.SimpleNamespace:
    class _Clock(real_dt.datetime):
        @classmethod
        def now(cls, tz: real_dt.tzinfo | None = None) -> real_dt.datetime:  # type: ignore[override]
            return INSTANT if tz is None else INSTANT.astimezone(tz)

    clock = types.SimpleNamespace(
        **{name: getattr(real_dt, name) for name in dir(real_dt) if not name.startswith("__")}
    )
    clock.datetime = _Clock
    return clock


def _model_spellings() -> list[str]:
    chat = sorted(m.id for m in MODELS.values() if m.supports_chat and m.id not in META_MODEL_IDS)
    rng = random.Random(1913)  # noqa: S311 - reproducible matrix, not a secret
    plain = rng.sample(chat, 60)
    embeddings = sorted(m.id for m in MODELS.values() if m.supports_embeddings and not m.supports_chat)[:6]
    decide = sorted(m.id for m in MODELS.values() if m.supports_decide and not m.supports_chat)[:4]
    meta = sorted(META_MODEL_IDS & set(MODELS))
    spellings = [
        *plain, *embeddings, *decide, *meta, *NAMED_DECISION_MODEL_PROVIDERS,
        *PRIVATE_PROXY_MODEL_TARGETS,
        "gpt-4.1", "gpt-4.1-2025-04-14", "openai/gpt-4.1-2025-04-14", "gpt-4o-mini",
        "nyte/auto", "trustedrouter/auto-routing", "trustedrouter/auto:nitro",
        "trustedrouter/confidential-2025-04-14", "nope/unknown-model", "typesafe/jev-1.13", "typesafe-ai/jev:nitro",
        f"{plain[0]}:nitro", f"{plain[1]}:floor", f"{plain[2]}-2026-01-01",
        f"{next(iter(NAMED_DECISION_MODEL_PROVIDERS))}:nitro",
    ]
    return list(dict.fromkeys(spellings))


PROVIDERS_FOR_FILTERS = ["openai", "anthropic", "google-ai-studio", "deepseek", "together",
                         "deepinfra", "cerebras", "fireworks", "mistral", "venice", "tinfoil"]
PROVIDER_OPTIONS: list[dict[str, Any] | None] = [
    None, {}, {"order": ["deepinfra", "together"]}, {"only": ["openai", "anthropic"]},
    {"ignore": ["deepinfra"]}, {"sort": "price"}, {"sort": "latency"}, {"sort": "throughput"},
    {"sort": {"by": "price", "partition": "none"}}, {"allow_fallbacks": False},
    {"allow_fallbacks": False, "order": ["together"]}, {"data_collection": "deny"},
    {"zdr": True}, {"min_privacy": "zdr"}, {"min_privacy": "confidential"},
    {"usage": "byok"}, {"usage": "credits"}, {"jurisdiction": "us"},
    {"max_price": {"prompt": 1, "completion": 1}}, {"require_parameters": True},
    {"order": ["openrouter"]}, {"only": ["nope-provider"]}, {"only": "gemini"},
    {"preferred_max_latency": 2}, {"sort": "random"}, {"usage": "bogus"},
]
ROUTE_TYPES = [None, "chat.completions", "responses", "messages", "embeddings", "decide",
               "images", "responses.web_search.planner", "videos", "audio.speech",
               "audio.transcriptions", FETCH_ROUTE_TYPE]
REGIONS = [None, "us-central1", "europe-west4", "us-west1", "unknown-region"]
BYOK_SETS = [(), ("openai",), ("anthropic", "google-ai-studio"), ("deepseek", "mistral", "gemini"),
             tuple(PROVIDERS_FOR_FILTERS)]
SERVICE_TIERS = [None, "default", "auto", "priority", " Priority ", "flex"]
SETTINGS = [
    Settings(environment="test"),
    Settings(environment="test", stage_d_eligibility_enabled=True, stage_d_pilot_workspace_ids=""),
    Settings(environment="test", auto_model_order="anthropic/claude-haiku-4.5,openai/gpt-4.1-mini"),
    Settings(environment="test", regions="us-central1,us-east4", primary_region="us-east4"),
]


def _cases(count: int, seed: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)  # noqa: S311 - reproducible matrix, not a secret
    models = _model_spellings()
    decide = {m.id for m in MODELS.values() if m.supports_decide and not m.supports_chat}
    decide |= set(NAMED_DECISION_MODEL_PROVIDERS)
    # Every spelling at least once on its natural route, with no options.
    cases: list[dict[str, Any]] = [
        {"model": model, "route_type": "decide" if model in decide else None} for model in models
    ]
    while len(cases) < count:
        case: dict[str, Any] = {"model": rng.choice(models), "route_type": rng.choice(ROUTE_TYPES)}
        if rng.random() < 0.15:
            case["models"] = rng.sample(models, rng.randint(1, 3))
        provider = rng.choice(PROVIDER_OPTIONS)
        if provider is not None:
            case["provider"] = provider
            if provider.get("require_parameters"):
                case["requested_parameters"] = rng.choice([["tools"], ["response_format", "reasoning"]])
        if rng.random() < 0.2:
            case["input_modalities"] = rng.choice([["text"], ["text", "image"], ["audio"]])
        case["region"] = rng.choice(REGIONS)
        case["service_tier"] = rng.choice(SERVICE_TIERS) if rng.random() < 0.3 else None
        case["estimated_input_tokens"] = rng.choice([0, 1, 1_000, 300_000, 2_000_000_000])
        case["max_tokens"] = rng.choice([None, 1, 4_096])
        case["inference_receipt"] = rng.random() < 0.15
        case["stream"] = rng.choice([None, True])
        if rng.random() < 0.1:
            case["additional_cost_reservation_microdollars"] = 1_000
        case["byok"] = rng.choice(BYOK_SETS)
        case["settings"] = rng.randrange(len(SETTINGS))
        cases.append(case)
    return cases


def _deterministic_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same ids and key material in both legs: workspace, key, authorization."""
    counter = itertools.count()
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=32: f"test{next(counter):0{n}d}")
    monkeypatch.setattr(secrets, "token_hex", lambda n=32: f"{next(counter):0{2 * n}x}")


def _seed(backend: str, byok: tuple[str, ...]) -> tuple[Any, Any]:
    if backend == "typed":
        store, _database, key = _seed_typed_gateway_store()
        workspace_id = key.workspace_id
    else:
        store = InMemoryStore()
        configure_store(store)
        workspace = store.create_workspace("user-diff", "diff", trial_credit_microdollars=100_000_000_000)
        _raw, key = store.create_api_key(workspace_id=workspace.id, name="diff", creator_user_id="user-diff")
        workspace_id = workspace.id
    for provider in byok:
        store.upsert_byok_provider(
            workspace_id=workspace_id, provider=provider,
            secret_ref="test://byok-reference", key_hint="test",  # noqa: S106 - a reference, not a secret
        )
    return store, key


def _body_fields(case: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in case.items() if k not in {"byok", "settings"} and v is not None}


def _reference_context_candidates(candidates: Any, body: GatewayAuthorizeRequest) -> Any:
    prompt = body.estimated_input_tokens
    completion = body.max_tokens or body.max_completion_tokens or 0
    windows = []
    kept = []
    for model, endpoint in candidates:
        known = [limit for limit in (model.context_length, endpoint.context_length) if limit > 0]
        window = min(known) if known else 0
        windows.append(window)
        if not window or prompt + completion <= window:
            kept.append((model, endpoint))
    if candidates and not kept:
        window = max(windows)
        if completion:
            message = (
                f"This model's maximum context length is {window} tokens. However, you "
                f"requested {prompt + completion} tokens ({prompt} in the messages, "
                f"{completion} in the completion). Please reduce the length of the messages or completion."
            )
        else:
            message = (
                f"This model's maximum context length is {window} tokens. However, your "
                f"messages resulted in {prompt} tokens. Please reduce the length of the messages."
            )
        raise api_error(400, message, "context_length_exceeded", extra={"param": "messages"})
    return RoutingCandidates(kept, candidates.effective_preferences)


# Misspellings the matrix sends, each with the one listed model it differs from
# in case and separators alone. A pool has no route of its own and is not named.
NEAR_MISSES: dict[str, str | None] = {
    "openai/gpt-oss-20-b": "openai/gpt-oss-20b",
    "OpenAI/GPT_OSS_20B": "openai/gpt-oss-20b",
    "openai/text-embedding-3.small": "openai/text-embedding-3-small",
    "trustedrouter/Auto_": None,
}


def _unknown_model(model_id: str) -> str:
    meant = NEAR_MISSES.get(model_id)
    hint = f"Did you mean {meant}?" if meant else "GET /v1/models lists the exact IDs"
    return f"Unknown model: {model_id}. {hint}"


def _reference_refusal(model_ids: tuple[str, ...], route_type: str | None) -> HTTPException | None:
    """An independent statement of the approved wording for models chat cannot take.

    It reads the requested IDs and the catalog, never the resolver's answer. A
    name that is no model is called unknown. On route_type "decide" the answer
    also says what a decision takes (with OpenRouter's Jev spelling answered by
    our id), and a known model is named for what it cannot do.
    """
    for model_id in model_ids:
        # The catalog of now, which a test may have replaced.
        model = catalog.MODELS.get(model_id)
        if model is not None and model.supports_chat and not model.supports_rerank:
            continue
        if route_type != "decide":
            if model is not None:
                text = f"Model does not support chat completions: {model_id}"
            else:
                text = _unknown_model(model_id)
        elif model is not None and model.supports_decide:
            text = f"Decision model {model_id} takes no variant suffix or fallback models"
        elif model is not None:
            text = f"Model does not support decisions: {model_id}"
        elif model_id == "typesafe/jev-1.13":
            text = 'Unknown model: typesafe/jev-1.13. Send "model": "typesafe-ai/jev"'
        else:
            text = (
                f"Unknown model: {model_id}. A decision takes a decision model or a chat model "
                "from GET /v1/models"
            )
        return api_error(400, text, "model_not_supported")
    return None


# X-TR-Credit-Refusal-Read as the route writes it; group 1 is the hold.
CREDIT_READ_FORM = re.compile(
    r"read=[a-z_]+(?: read_at=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z)? hold=(\d+) rows=\d+ sum=-?\d+ most=-?\d+"
)


def _run(module: types.ModuleType, case: dict[str, Any], backend: str,
         monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> str:
    _deterministic_ids(monkeypatch)
    store, key = _seed(backend, case.get("byok", ()))
    monkeypatch.setattr(module, "ROUTING_STATE", RoutingState())
    body = GatewayAuthorizeRequest.model_validate({**_body_fields(case), "api_key_hash": key.hash})
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    quotes: list[dict[str, int]] = []
    method = "authorize_gateway_typed" if backend == "typed" else "reserve"
    reserve = getattr(store, method)

    def observe_reservation(_self: Any, *args: Any, **kwargs: Any) -> Any:
        quotes.append({
            "estimate": kwargs["estimate"] if backend == "typed" else args[2],
            "input": kwargs["stage_d_prompt_tokens"] if backend == "typed" else body.estimated_input_tokens,
            "output": body.output_estimate,
        })
        return reserve(*args, **kwargs)

    caplog.clear()
    reached_idempotency_key: list[bool] = []
    with monkeypatch.context() as scope:
        scope.setattr(type(store), method, observe_reservation)
        if module is gateway:
            presented_key = module._gateway_idempotency_key

            def observe_presented_key(*args: Any, **kwargs: Any) -> Any:
                key_value = presented_key(*args, **kwargs)
                reached_idempotency_key.append(True)
                return key_value

            scope.setattr(module, "_gateway_idempotency_key", observe_presented_key)
        if module is FROZEN_GATEWAY:
            def reference_search_model(model: str) -> bool:
                return any(re.match(
                    r"^(?:trustedrouter|nyte)/(?:zdr|e2e|confidential|verified|trusted|eu|green)(?:$|[-/:])",
                    candidate.strip().lower(),
                ) is not None for candidate in [model, *(body.models or [])])

            old_search_provider = module._is_web_search_restricted_provider

            def reference_search_provider(provider: Any) -> bool:
                return old_search_provider(provider) or (
                    isinstance(provider, dict)
                    and str(provider.get("min_privacy") or "").strip().lower() == "trusted"
                )

            # Claude's own web search is reserved on the Messages route since 2026-12-26.
            scope.setattr(module, "_ADDITIONAL_COST_ROUTE_TYPES", module._ADDITIONAL_COST_ROUTE_TYPES | {"messages"})
            scope.setattr(module, "_is_web_search_restricted_model", reference_search_model)
            scope.setattr(module, "_is_web_search_restricted_provider", reference_search_provider)
            old_chat = module.chat_route_endpoint_candidates
            credential_only: set[tuple[str, str]] = set()

            def reference_chat(*args: Any, **kwargs: Any) -> Any:
                # The approved workload contract supplies the gateway's
                # own estimates, independently of resolve_candidates.
                normalized = args[0] if isinstance(args[0], NormalizedRoutingInputs) else normalize_routing_inputs(
                    args[0], args[1] if len(args) > 1 else None,
                )
                normalized = replace(normalized, preferences=replace(
                    normalized.preferences, estimated_input_tokens=body.estimated_input_tokens,
                    estimated_output_tokens=body.output_estimate,
                ))
                refusal = _reference_refusal(tuple(normalized.model_ids), body.route_type)
                if refusal is not None:
                    raise refusal
                candidates = old_chat(normalized, *args[1:], **kwargs)
                admitted = _reference_private_candidates(_reference_context_candidates(candidates, body))
                # The frozen provider-only region predicate cannot distinguish
                # a customer's key from a managed one. Check the raw origin here.
                regional = [
                    (m, e) for m, e in admitted
                    if (e.provider, e.usage_type) not in CREDENTIAL_REGIONS
                    or body.region in CREDENTIAL_REGIONS[e.provider, e.usage_type]
                ]
                if admitted and not regional:
                    # Every host left is a managed credential this origin
                    # lacks (W&B's GCP-only key is Granite 4.2 8B's only host
                    # once DeepInfra's retires). The frozen route would call
                    # that "unsupported" here, before its tier and region
                    # checks; today's gateway reaches those checks first and
                    # drops these hosts at the region check. No BYOK entry
                    # survives to be dropped with them: BYOK is never in
                    # CREDENTIAL_REGIONS, so it would have kept `regional`.
                    credential_only.update((e.provider, e.model_id) for _, e in admitted)
                    return admitted
                return RoutingCandidates(regional, admitted.effective_preferences)

            scope.setattr(module, "chat_route_endpoint_candidates", reference_chat)
            old_available = module.provider_model_available_from_gateway_region

            def reference_available(provider: str, model: str, region: str) -> bool:
                if (provider, model) in credential_only:
                    return False
                if provider == "maple":
                    if model in {
                        "amazon/ergo", "benthecarman/inkling-2-small-uncensored",
                        "deepseek/deepseek-v4.1-flash-1214", "benthecarman/deepseek-v4.1-flash-1214-uncensored",
                    }:
                        # Dedicated GCP-only workers never inherit the 1017 fleets.
                        return body.region in {"us-central1", "us-east4", "us-west1", "europe-west4"}
                    return model == "dealignai/deepseek-v4.1-flash-1017-uncensored" and body.region in {
                        "us-central1", "us-east4", "us-west1", "europe-west4",
                        "aws-eu-west-1", "aws-eu-west-3", "azure-uaenorth", "azure-australiaeast",
                    }
                regions = reviewed_regions(provider, model)
                if regions is not None:
                    return body.region in regions
                return old_available(provider, model, region)

            scope.setattr(module, "provider_model_available_from_gateway_region", reference_available)
            # The frozen gateway quotes its final eligible list in order,
            # before calling either store. The first quote is the selected
            # endpoint. An image request must also cover every fallback.
            old_cost = module._endpoint_cost_microdollars
            first_quote = True

            def reference_cost(endpoint: Any, input_tokens: int, output_tokens: int, **kwargs: Any) -> int:
                nonlocal first_quote
                selected = first_quote
                first_quote = False
                if selected or body.route_type == "images":
                    if body.model in SINGLE_SQUARE_IMAGES or endpoint.model_id in SINGLE_SQUARE_IMAGES:
                        if body.route_type != "images" or output_tokens != 1120:
                            raise api_error(400, "Single 1K image requires exactly 1120 output tokens", "bad_request")
                return old_cost(endpoint, input_tokens, output_tokens, **kwargs)

            scope.setattr(module, "_endpoint_cost_microdollars", reference_cost)
            # The frozen route predates the three edge reasons pilot_reason
            # now requires (federated, async_shadow, monitor_key; widening
            # PR 5): its leg passes them as the frozen route had them, none
            # a reason, through a stand-in for the module it calls, without
            # changing the frozen file.
            live_fastpath = module._fastpath

            def reference_pilot_reason(**kwargs: Any) -> str | None:
                return live_fastpath.pilot_reason(federated=False, async_shadow=False, monitor_key=False, **kwargs)

            reference_fastpath = types.SimpleNamespace(**vars(live_fastpath))
            reference_fastpath.pilot_reason = reference_pilot_reason
            scope.setattr(module, "_fastpath", reference_fastpath)
        try:
            data = module._authorize_gateway_sync(request, body, SETTINGS[case.get("settings", 0)])
        except HTTPException as exc:
            outcome: dict[str, Any] = {"status": exc.status_code, "detail": exc.detail, "headers": exc.headers}
        else:
            authorization = store.get_gateway_authorization(data["data"]["authorization_id"])
            stored = asdict(authorization) if authorization is not None else None
            outcome = {"status": 200, "data": data, "stored": stored}
    outcome["reservation_quotes"] = quotes
    outcome["logs"] = [
        (record.levelname, record.getMessage())
        for record in caplog.records if record.name in GATEWAY_LOGGERS
    ]
    if module is gateway:
        # E4 R1's observation: one line per authorize that resolved its
        # idempotency key, after which nothing about the request differs.
        # These requests carry no idempotency_key_source and no boot header.
        assert body.idempotency_key_source is None
        observation = ("INFO", "gateway.idempotency_key_source source=legacy declared=absent image_digest=-")
        assert outcome["logs"].count(observation) == len(reached_idempotency_key) <= 1, outcome["logs"]
        if reached_idempotency_key:
            outcome["logs"].remove(observation)
        assert not any("idempotency_key_source" in message for _level, message in outcome["logs"])
        # The affinity measurement: one line per fresh 200, never otherwise.
        # The matrix names no cache_affinity_key, so affinity is never consulted.
        affinity = [entry for entry in outcome["logs"] if "authorize_affinity" in entry[1]]
        if outcome["status"] == 200:
            region = outcome["data"]["data"]["region"]
            assert affinity == [
                ("INFO", f"gateway.authorize_affinity affinity=none region={region}")
            ], outcome["logs"]
            outcome["logs"].remove(affinity[0])
        assert outcome["status"] == 200 or not affinity, outcome["logs"]
    error = outcome.get("detail", {}).get("error", {})
    if module is gateway and error.get("type") == "insufficient_credits":
        assert outcome["status"] == 402 and len(quotes) == 1
        quote = quotes[0]
        # Validate the precise approved delta against the ACTUAL reserve call,
        # not against the new message/log or the production error formatter.
        amount = format(Decimal(quote["estimate"]) / 1_000_000, "f")
        if "." in amount:
            amount = amount.rstrip("0").rstrip(".")
        if "." not in amount:
            amount += ".00"
        assert error["message"] == (
            f"Insufficient credits for this request's upfront reservation of ${amount}. "
            "The reservation covers the estimated input, output-token limit, and any additional usage costs; "
            "it is not the final charge. Reduce the output-token limit (max_tokens, max_completion_tokens, "
            "or max_output_tokens) or request size, wait for in-flight requests to finish, or add credits."
        )
        # The quote is the reserve call's amount, the reservation. The
        # matrix's output budgets are at most 4,096, below HOLD_OUTPUT_TOKENS
        # (authorize_candidates.hold_output_tokens), so the estimate the
        # line also carries is the same figure.
        diagnostic = ("INFO", (
            f"billing.insufficient_credits workspace_id={key.workspace_id} key_id={key.hash} request_id=None "
            f"model={body.model} reserved_microdollars={quote['estimate']} "
            f"estimated_microdollars={quote['estimate']} "
            f"estimated_input_tokens={quote['input']} output_token_budget={quote['output']}"
        ))
        assert outcome["logs"].count(diagnostic) == 1
        outcome["logs"].remove(diagnostic)
        error["message"] = "Insufficient credits"
        # The typed store names the read of the credit rows its refusal
        # stands on, for the edge's decide shadow (credit_refusal_read.py):
        # the one header, held to the reserve call's own hold. The memory
        # store reads no snapshot and names none.
        headers = dict(outcome["headers"] or {})
        read = headers.pop(CREDIT_REFUSAL_READ_HEADER, None)
        if backend == "typed":
            match = CREDIT_READ_FORM.fullmatch(read or "")
            assert match and int(match.group(1)) == quote["estimate"], read
        else:
            assert read is None, read
        outcome["headers"] = headers or None
    text = json.dumps(outcome, sort_keys=True, default=str)
    # The store's own clock and random key material differ per seeding.
    for volatile in (key.hash, key.lookup_hash, key.workspace_id):
        text = text.replace(volatile, "<volatile>")
    return text


def _compare(cases: list[dict[str, Any]], backend: str, monkeypatch: pytest.MonkeyPatch,
             caplog: pytest.LogCaptureFixture) -> dict[int, int]:
    clock = _fixed_clock()
    monkeypatch.setattr(gateway, "dt", clock)
    monkeypatch.setattr(FROZEN_GATEWAY, "dt", clock)
    # The typed store's budget is spent by no real time.
    pin_settle_handler_budgets(monkeypatch)
    statuses: dict[int, int] = {}
    messages: set[str] = set()
    mismatches = []
    with caplog.at_level(logging.DEBUG):
        for index, case in enumerate(cases):
            try:
                GatewayAuthorizeRequest.model_validate({**_body_fields(case), "api_key_hash": "h"})
            except ValidationError:
                continue
            old = _strip_store_clock(_run(FROZEN_GATEWAY, case, backend, monkeypatch, caplog))
            new = _without_fingerprints(_strip_store_clock(_run(gateway, case, backend, monkeypatch, caplog)))
            if old != new:
                mismatches.append((index, case, old, new))
            outcome = json.loads(new)
            statuses[outcome["status"]] = statuses.get(outcome["status"], 0) + 1
            if outcome["status"] != 200:
                messages.add(json.dumps(outcome["detail"], sort_keys=True))
    assert not mismatches, f"{len(mismatches)} differences; first: {_first_difference(mismatches[0])}"
    print(f"{backend}: {sum(statuses.values())} compared of {len(cases)}, "
          f"by status {sorted(statuses.items())}, {len(messages)} distinct refusals")
    return statuses


def _first_difference(mismatch: tuple[int, dict[str, Any], str, str]) -> str:
    import difflib

    index, case, old, new = mismatch
    lines = difflib.unified_diff(
        json.dumps(json.loads(old), indent=1, sort_keys=True).splitlines(),
        json.dumps(json.loads(new), indent=1, sort_keys=True).splitlines(),
        "main", "now", lineterm="", n=2,
    )
    return f"case {index} {case}:\n" + "\n".join(list(lines)[:40])


def _strip_store_clock(text: str) -> str:
    outcome = json.loads(text)
    stored = outcome.get("stored")
    if stored:
        # The store stamps these from its own wall clock, not the route's.
        for name in ("updated_at", "expires_at", "reservation_expires_at"):
            stored.pop(name, None)
    return json.dumps(_without_durations(outcome), sort_keys=True)


def _without_fingerprints(text: str) -> str:
    """The frozen route tells no fingerprint of its prices. The route of now tells
    one for each candidate of a request whose prices it does not freeze."""
    outcome = json.loads(text)
    if stored := outcome.get("stored"):
        frozen = stored["pricing_snapshot"] is not None or stored["video_pricing_snapshot"] is not None
        told, stored["candidate_tariffs"] = stored["candidate_tariffs"], None
        if frozen:
            assert told is None, stored
        else:
            assert re.fullmatch("([0-9a-f]{12})+", told)
            assert len(told) == 12 * len(stored["candidate_endpoint_ids"]), stored
    return json.dumps(outcome, sort_keys=True)


def _without_durations(value: Any) -> Any:
    """Phase timings (gateway_timing) are measured wall-clock durations."""
    if isinstance(value, dict):
        return {k: _without_durations(v) for k, v in value.items() if k not in DURATIONS}
    if isinstance(value, list):
        return [_without_durations(v) for v in value]
    return value


def test_the_memory_store_matrix_is_byte_identical(monkeypatch: pytest.MonkeyPatch,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    cases = _cases(20_000, 1)
    # Keep admission coverage high now that oversized prompts fail before billing.
    cases.extend({"model": "anthropic/claude-haiku-4.5", "route_type": "chat.completions",
                  "estimated_input_tokens": size, "max_tokens": 512} for size in range(500))
    cases.extend({"model": model, "route_type": route_type, "estimated_input_tokens": 1000}
                 for model in NEAR_MISSES for route_type in ROUTE_TYPES)
    statuses = _compare(cases, "memory", monkeypatch, caplog)
    # Positive control: the matrix admits and refuses in volume, with several error classes.
    assert statuses.get(200, 0) > 3_000 and sum(v for k, v in statuses.items() if k != 200) > 10_000
    assert {400, 403, 501} <= set(statuses)


@pytest.mark.parametrize("typed", NEAR_MISSES)
@pytest.mark.parametrize("route_type", ["chat.completions", "responses", "messages", "embeddings"])
def test_a_misspelt_name_is_refused_as_it_was_typed(
    typed: str, route_type: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    # The matrix compares requests after both sides resolved the name, so it
    # cannot see a name that begins to resolve. This holds the typed name.
    outcome = json.loads(_run(gateway, {"model": typed, "route_type": route_type, "estimated_input_tokens": 1000},
                              "memory", monkeypatch, caplog))
    error = outcome["detail"]["error"]
    assert (outcome["status"], error["type"], error["message"]) == (
        400, "model_not_supported", _unknown_model(typed),
    )


def test_the_typed_store_matrix_is_byte_identical(monkeypatch: pytest.MonkeyPatch,
                                                  caplog: pytest.LogCaptureFixture) -> None:
    statuses = _compare(_cases(6_000, 2), "typed", monkeypatch, caplog)
    assert statuses.get(200, 0) > 800 and sum(v for k, v in statuses.items() if k != 200) > 3_000
    assert {400, 402, 403, 501} <= set(statuses)


@pytest.mark.parametrize("backend", ["memory", "typed"])
@pytest.mark.parametrize("region,expected", [
    (None, 400), ("", 400), ("unknown-region", 400),
    ("eu-west-1", 400), ("eu-west-3", 400), ("uaenorth", 400), ("australiaeast", 400),
    ("us-central1", 200), ("us-east4", 200), ("us-west1", 200), ("europe-west4", 200),
])
def test_native_decision_origin_contract_is_byte_identical(
    backend, region, expected, monkeypatch, caplog, tmp_path,
) -> None:
    # The decision route is Regolo's committed row, whether or not the hourly
    # refresh has it down this hour.
    serve_committed_route(monkeypatch, tmp_path, "cloudflare/clef-flash@regolo/prepaid")
    case = {"model": "cloudflare/clef-flash", "route_type": "decide", "region": region}
    assert _compare([case], backend, monkeypatch, caplog) == {expected: 1}


@pytest.mark.parametrize("region,extra,expected", [
    (None, {}, 400), ("eu-west-1", {}, 400), ("uaenorth", {}, 400),
    ("us-central1", {}, 200), ("us-east4", {}, 200), ("us-west1", {}, 200), ("europe-west4", {}, 200),
    ("us-central1", {"min_privacy": "zdr"}, 400),
    ("us-central1", {"min_privacy": "confidential"}, 400),
    # The compatibility flag alone is soft; an explicit privacy floor is hard.
    ("us-central1", {"data_collection": "deny"}, 200),
    ("us-central1", {"data_collection": "deny", "min_privacy": "zdr"}, 400),
    ("us-central1", {"data_collection": "deny", "min_privacy": "confidential"}, 400),
    ("us-central1", {"only": ["onton"]}, 400),
    ("us-central1", {"ignore": ["onton"]}, 400),
    ("us-central1", {"usage": "byok"}, 400),
])
def test_onton_neural_pinned_open_credits_only(monkeypatch, caplog, tmp_path, region, extra, expected):
    model = "stealth/eliza-quark"
    serve_committed_route(monkeypatch, tmp_path, f"{model}@stealth/prepaid")
    case = {"model": model, "route_type": "chat.completions", "region": region,
            "provider": {"only": ["stealth"], "allow_fallbacks": False, "usage": "credits", **extra}}
    assert _compare([case], "memory", monkeypatch, caplog) == {expected: 1}


@pytest.mark.parametrize("region,expected", [(None, 400), ("eu-west-1", 400), ("us-central1", 200)])
@pytest.mark.parametrize("model,route", [
    ("moonshotai/kimi-k3.1-pro", "chat.completions"), ("amazon/ergo", "chat.completions"),
    ("deepseek/deepseek-v4-pro-0813", "chat.completions"), ("qwen/qwen3-embedding-8b", "embeddings"),
])
def test_doubleword_zdr_requires_a_qualified_origin(monkeypatch, caplog, tmp_path, region, expected, model, route):
    serve_committed_route(monkeypatch, tmp_path, f"{model}@doubleword/prepaid")
    case = {"model": model, "route_type": route, "region": region,
            "provider": {"only": ["doubleword"], "allow_fallbacks": False, "usage": "credits",
                         "min_privacy": "zdr", "data_collection": "deny"}}
    assert _compare([case], "memory", monkeypatch, caplog) == {expected: 1}


@pytest.mark.parametrize("region,expected", [(None, 400), ("eu-west-1", 400), ("us-central1", 200)])
def test_relic_requires_a_qualified_origin(monkeypatch, caplog, tmp_path, region, expected):
    model = "general-reasoning/relic-y2k-20b-chat"
    serve_committed_route(monkeypatch, tmp_path, f"{model}@general-reasoning/prepaid")
    case = {"model": model, "route_type": "chat.completions", "region": region,
            "provider": {"only": ["general-reasoning"], "allow_fallbacks": False, "usage": "credits"}}
    assert _compare([case], "memory", monkeypatch, caplog) == {expected: 1}


@pytest.mark.parametrize("region,expected", [(None, 400), ("eu-west-1", 400), ("us-central1", 200)])
def test_lyber_ergo_requires_a_qualified_origin(monkeypatch, caplog, tmp_path, region, expected):
    # Exercise origin qualification against the last priced offer. A refresh
    # can withhold Ergo entirely when Lyber's two billing policies conflict.
    model = "lyber/ergo-abliterated"
    serve_manifest_rows(monkeypatch, tmp_path, "lyber", [{
        "id": model, "upstream_id": "ergo-abliterated", "model_type": "chat", "routable": True,
        "context_length": 1048576, "max_output_tokens": 524288, "endpoints": ["chat/completions"],
        "input_modalities": ["text"], "output_modalities": ["text"], "supported_sampling_parameters": ["max_tokens"],
        "input_token_price_per_m": 1100000, "output_token_price_per_m": 3330000, "cached_input_token_price_per_m": 330000,
    }])
    case = {"model": model, "route_type": "chat.completions", "region": region,
            "provider": {"only": ["lyber"], "allow_fallbacks": False, "usage": "credits"}}
    assert _compare([case], "memory", monkeypatch, caplog) == {expected: 1}


@pytest.mark.parametrize("model,allows_tools", [
    *((("benthecarman/inkling-2-small-uncensored", True),) if catalog_predates(MAPLE_INKLING_UNCENSORED_RETIREMENT_AT) else ()),
    ("deepseek/deepseek-v4.1-flash-1214", False),
    ("benthecarman/deepseek-v4.1-flash-1214-uncensored", True),
])
@pytest.mark.parametrize("backend", ["memory", "typed"])
@pytest.mark.parametrize("region,expected", [
    (None, 400), ("unknown-region", 400), ("eu-west-1", 400), ("australiaeast", 400),
    ("aws-eu-west-1", 400), ("azure-uaenorth", 400),
    ("us-central1", 200), ("us-east4", 200), ("us-west1", 200), ("europe-west4", 200),
])
def test_dedicated_maple_origin_contract_is_byte_identical(
    model, allows_tools, backend, region, expected, monkeypatch, caplog, tmp_path,
):
    serve_committed_route(monkeypatch, tmp_path, f"{model}@maple/prepaid")
    case = {"model": model, "route_type": "chat.completions", "region": region,
            "provider": {"only": ["maple"], "allow_fallbacks": False, "usage": "credits",
                         "min_privacy": "confidential", "data_collection": "deny"}}
    assert _compare([case], backend, monkeypatch, caplog) == {expected: 1}
    tools = {**case, "requested_parameters": ["tools", "tool_choice"],
             "provider": {**case["provider"], "require_parameters": True}}
    assert _compare([tools], backend, monkeypatch, caplog) == {(expected if allows_tools else 400): 1}


@pytest.mark.parametrize("region,expected", [
    (None, 400), ("unknown-region", 400), ("aws-eu-west-1", 400), ("azure-uaenorth", 400),
    ("us-central1", 200), ("us-east4", 200), ("us-west1", 200), ("europe-west4", 200),
])
def test_scaledown_requires_the_qualified_gateway_for_toolcall(monkeypatch, caplog, tmp_path, region, expected):
    from scripts.pricing.providers import scaledown_toolcall

    model = "scaledown/toolcall"
    # Region qualification is tested with a priced route, even when the live
    # refresh correctly emits a price-unavailable tombstone without a tariff.
    serve_manifest_rows(monkeypatch, tmp_path, "scaledown_toolcall", [{
        **scaledown_toolcall.row(), "model_type": "chat", "routable": True,
        "input_token_price_per_m": 50_000, "output_token_price_per_m": 0,
    }])
    case = {"model": model, "route_type": "chat.completions", "region": region,
            "provider": {"only": ["scaledown"], "allow_fallbacks": False, "usage": "credits"}}
    assert _compare([case], "memory", monkeypatch, caplog) == {expected: 1}


def test_the_comparison_rejects_missing_native_origin_guard(monkeypatch, caplog, tmp_path) -> None:
    from trusted_router import authorize_candidates

    serve_committed_route(monkeypatch, tmp_path, "cloudflare/clef-flash@regolo/prepaid")

    monkeypatch.setattr(authorize_candidates, "explicit_gateway_regions", lambda *_: None)
    case = {"model": "cloudflare/clef-flash", "route_type": "decide"}
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)


@pytest.mark.parametrize("backend", ["memory", "typed"])
@pytest.mark.parametrize("selection", [
    {"model": "trustedrouter/trusted"},
    {"model": "nyte/trusted:online"},
    {"model": "trustedrouter/auto", "models": ["nyte/trusted"]},
    {"model": "openai/gpt-oss-120b", "provider": {"min_privacy": "trusted"}},
])
def test_trusted_search_is_refused_before_any_reservation(backend, selection, monkeypatch, caplog):
    case = {**selection, "route_type": "chat.completions", "additional_cost_reservation_microdollars": 1000}
    assert _compare([case], backend, monkeypatch, caplog) == {400: 1}
    result = json.loads(_run(gateway, case, backend, monkeypatch, caplog))
    assert result["reservation_quotes"] == []
    assert "stored" not in result
    assert result["detail"]["error"]["message"] == "web_search is not available for this privacy tier"


def test_comparison_detects_a_missing_trusted_search_guard(monkeypatch, caplog):
    monkeypatch.setattr(gateway, "_is_web_search_restricted_model", lambda *args: False)
    case = {"model": "trustedrouter/trusted", "additional_cost_reservation_microdollars": 1000}
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)


@pytest.mark.parametrize("backend", ["memory", "typed"])
@pytest.mark.parametrize("model", [
    "google/gemini-3-pro-image", "google/gemini-3.1-flash-lite-image", "google/gemini-3-pro-image-2026-01-01",
])
def test_single_square_image_authorization_contract(backend, model, monkeypatch, caplog) -> None:
    base = {"model": model, "route_type": "images", "region": "us-central1", "estimated_input_tokens": 0,
            "provider": {"only": ["google-ai-studio"], "allow_fallbacks": False}}
    cases = [dict(base, max_output_tokens=n) for n in (1119, 1120, 1121)]
    assert _compare(cases, backend, monkeypatch, caplog) == {400: 2, 200: 1}


def test_single_square_image_rejects_chat_even_with_a_text_fallback(monkeypatch, caplog) -> None:
    # Price refresh 49033107648, post-cutover case 699. A text candidate
    # must not turn the explicitly requested image into a chat hold.
    case = {"model": "google/gemini-3-pro-image", "models": ["anthropic/claude-haiku-4.5"],
            "estimated_input_tokens": 1, "max_tokens": 1}
    assert _compare([case], "memory", monkeypatch, caplog) == {400: 1}


def test_comparison_rejects_missing_square_image_guard(monkeypatch, caplog) -> None:
    case = {"model": "google/gemini-3-pro-image-2026-01-01", "route_type": "images",
            "region": "us-central1", "max_output_tokens": 1119}
    assert _compare([case], "memory", monkeypatch, caplog) == {400: 1}
    monkeypatch.setattr(gateway._provider_contracts, "GEMINI_1K_IMAGES", ())
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)


def test_the_comparison_sees_a_difference(monkeypatch: pytest.MonkeyPatch,
                                          caplog: pytest.LogCaptureFixture) -> None:
    """Positive control for the harness: a one-microdollar estimate change is caught."""
    from trusted_router import authorize_candidates

    real = authorize_candidates.finish_candidates

    def off_by_one(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        return authorize_candidates.CandidateOutcome(
            outcome.candidates, outcome.service_tier, outcome.model_estimate + 1, outcome.model_reservation + 1,
        )

    monkeypatch.setattr(gateway, "finish_candidates", off_by_one)
    case = {"model": "anthropic/claude-haiku-4.5", "route_type": "chat.completions"}
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)


def test_the_comparison_rejects_incorrect_reservation_guidance(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    original = gateway._insufficient_credits_error

    def off_by_one(*args: Any, **kwargs: Any) -> Exception:
        kwargs["estimate"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(gateway, "_insufficient_credits_error", off_by_one)
    case = {"model": "anthropic/claude-haiku-4.5", "estimated_input_tokens": 1_000,
            "route_type": "responses.web_search.planner",
            "additional_cost_reservation_microdollars": 100_000_000}
    with pytest.raises(AssertionError):
        _compare([case], "typed", monkeypatch, caplog)


def test_the_comparison_rejects_missing_context_filter(monkeypatch, caplog) -> None:
    from trusted_router import authorize_candidates

    monkeypatch.setattr(authorize_candidates, "candidates_fitting_context", lambda rows, **kw: rows)
    case = {"model": "anthropic/claude-haiku-4.5", "estimated_input_tokens": 2_000_000_000}
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)


def test_the_comparison_rejects_ignoring_host_windows(monkeypatch, caplog) -> None:
    from dataclasses import replace

    from trusted_router.catalog import MODEL_ENDPOINTS
    from trusted_router.catalog_data import ModelEndpoint

    model_id = "anthropic/claude-haiku-4.5"
    for endpoint_id, endpoint in list(MODEL_ENDPOINTS.items()):
        if endpoint.model_id == model_id:
            monkeypatch.setitem(MODEL_ENDPOINTS, endpoint_id, replace(endpoint, context_length=10))
    case = {"model": model_id, "estimated_input_tokens": 11}
    _compare([case], "memory", monkeypatch, caplog)
    monkeypatch.setattr(ModelEndpoint, "effective_context_length", lambda self, model: model.context_length)
    with pytest.raises(AssertionError, match="1 differences"):
        _compare([case], "memory", monkeypatch, caplog)
