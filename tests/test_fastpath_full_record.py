"""Tests for the router's version-1 leased-settle full record and origin wiring."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import time
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from tests.fakes.spanner import make_fake_store
from tests.test_fastpath_lists import code_of, env_vars_of
from trusted_router import (
    catalog,
    config,
    storage_gcp,
    storage_gcp_authorize,
    storage_gcp_batch_dml,
    storage_models,
)
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.schemas import GatewaySettleRequest
from trusted_router.services import (
    async_settle_handler,
    fastpath_frontdoor,
    fastpath_settle,
    settle_outbox_apply,
)
from trusted_router.storage_gcp_authorize import AuthorizeOutcome
from trusted_router.storage_gcp_request_records import _payload_timestamp
from trusted_router.storage_models import (
    GatewayAuthorization,
    Generation,
    ProviderBenchmarkSample,
)
from trusted_router.types import UsageType

ROOT = Path(__file__).resolve().parents[1]
VECTOR_SCRIPT = ROOT / "scripts" / "fastpath" / "full_record_vectors.py"

OUTER_KEYS = [
    "v",
    "boot",
    "kind",
    "authorization_id",
    "workspace_id",
    "key_hash",
    "reservation_id",
    "charge",
    "estimate",
    "usage_type",
    "finished_at",
    "authorization",
    "generation",
    "activity",
    "benchmark",
    "key_usage",
]
AUTHORIZATION_KEYS = [
    "authorization_id",
    "payload",
    "finalization_outcome",
    "finalized_cost_microdollars",
    "gateway_request_id",
]
GENERATION_KEYS = [
    "generation_id",
    "workspace_id",
    "key_hash",
    "created_at",
    "payload",
]
ACTIVITY_KEYS = ["shard", "event_id", "event_kind", "payload"]
BENCHMARK_KEYS = ["shard", "event_id", "payload"]
KEY_USAGE_KEYS = ["key_hash", "amount", "book_to_byok"]
TABLE_NAMES = (
    "tr_gateway_authorization",
    "tr_generation",
    "tr_operational_analytics_outbox",
    "tr_analytics_outbox",
    "tr_reservation",
    "tr_key_limit",
    "tr_settle_outbox",
)
HEARTBEAT_KEYS = (
    "started_at",
    "heartbeat_seq",
    "heartbeat_at",
    "heartbeat_hash",
    "selected_endpoint_id",
    "delivered_usage",
)

EXPECTED_VECTOR_SHAS = {
    "older_wire_basic": "e6447de9c99411eeff6a8bc8454fd75113dbf095aa0b61844d12e2f7244629f6",
    "drain_from_older_wire": "e6447de9c99411eeff6a8bc8454fd75113dbf095aa0b61844d12e2f7244629f6",
    "sync_wire": "36fa915ce09695857c92206f7004d3f94140219003ac3dfd8f50359f9cd6df27",
    "async_v1_wire": "76bc1dd03b960f6734ed7b02db41ba02487621ab695a706d23a205559bbd90a9",
    "drain_from_async_v1": "76bc1dd03b960f6734ed7b02db41ba02487621ab695a706d23a205559bbd90a9",
    "stream_with_heartbeats": "0213fbd763ce56c7c91eabfb36cd7a9a57fda389cf093aa4a2d356f46b5c346b",
    "byok_zero_lease_charge": "eeb7d11822a59363d55e7ab81e1891ff50acb64ac2aff4dd7c0b0f4fd01f318c",
    "zero_charge_credits": "34d55f0cf0f9d40824d42aa73e9b92645820edcb06ac777092d8b17e7c9ce601",
    "synthetic_request": "6e1f07eab251b4899e7163fbfb247af51cac51f2e3548b75005b6deb377a2ca9",
    "non_ascii_header_and_tag": "0562e7a5f2d98f8b51683c6472e3515c3b8f31a67662225a4d2a09eaf6879a69",
    "tags_and_app_categories": "f5d0916362622ebf236bacecde1972bf0b14391350c496318a9ee7200ffa7d39",
    "cached_and_reasoning_tokens": "136a2b87182a938aa286be4a41acff2e69a5bb7d9eea28810364db602324452a",  # gitleaks:allow (a test vector's sha256)
    "all_optional_fields_absent": "39ec62063455484dc72187b0d3313a082ba35085334eac05118e98831061cfc2",
    "cached_count_below_nought": "564f8b6a763a3e4a5d9f211d9a9366457ce5e71f3a5f39cd1be84db110b75042",
    "a_fetch": "0e76162b8d9e52cfe2f4287df7e4805bdb1315375242c5cb2f16efd516c2e361",
    "estimated_usage": "304e8ad654704f688331e1ba727de0f8b2c7272b471df784e9f74e6fa74b0d1a",
    "speech": "1998882ef6f19b06a26646e89bfd574d3a1b334b38ccf8aabb8c3a81bad5c6fb",
    "a_transcription": "fb99b1c5be951764feb5788c15f5edaeabf06af22036f4c13dd9f362bb55453e",
    "a_quote": "0604ae6120fb4be0ff0bf83fc82b19733d15054d9950229a88f4cbda83dfe66d",
    "a_fallback_model_alone": "68d01c23d70ac36cc2a53b8804c3f8fb323af563e9bc52d8a71b184ab6d38c18",
    "drain_of_a_fallback_model_alone": "68d01c23d70ac36cc2a53b8804c3f8fb323af563e9bc52d8a71b184ab6d38c18",
    "a_fallback_to_the_customers_key": "9487518bef422ff193476a6187756464b4903a793d6fa40991d0035aac671a68",  # gitleaks:allow (a test vector's digest)
    "drain_of_a_fallback_to_the_customers_key": "9487518bef422ff193476a6187756464b4903a793d6fa40991d0035aac671a68",  # gitleaks:allow (a test vector's digest)
    "leased_not_streaming": "17493ab8fd8f9ea2183ec8e8264f3cf88f6801593adae8119bf36d0c2f4f71c7",
    "leased_messages_non_stream": "6b7c28b56019f2a041ff7a7521edbdd37aa594f993bc71f1df2641270824569a",
    "leased_messages_stream": "a2a4e1427dc082d48d3862744918c283ceffe27ceb870c3b0764867ac20d3f79",
}

EXPECTED_OLDER_RECORD = {
    "v": 1,
    "boot": "Ym9vdC12ZWMtMQ==",
    "kind": "settle",
    "authorization_id": "gwa-vec-older",
    "workspace_id": "ws-vec-1",
    "key_hash": "key-vec-1",
    "reservation_id": "res-gwa-vec-older",
    "charge": 200,
    "estimate": 1000,
    "usage_type": "Credits",
    "finished_at": "2026-10-14T12:00:01.500000Z",
    "authorization": {
        "authorization_id": "gwa-vec-older",
        "payload": (
            '{"additional_cost_reservation_microdollars":0,"app_id":"app-vec-1",'
            '"app_markup_basis_points":0,"app_owner_user_id":"",'
            '"candidate_endpoint_ids":["fixture-lab/model-v1@fixture-provider/prepaid"],'
            '"candidate_model_ids":["fixture-lab/model-v1"],"created_at":"2026-10-14T12:00:00Z",'
            '"credit_reservation_id":"res-gwa-vec-older","custom_model_markup_basis_points":0,'
            '"custom_model_owner_user_id":"","endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid",'
            '"estimated_microdollars":1000,"fastpath_end_of_life":"2026-10-14T14:00:00Z",'
            '"fastpath_envelope":"ENVELOPE","finalization_outcome":"settled",'
            '"finalized_cached_input_tokens":0,"finalized_cost_microdollars":200,'
            '"finalized_generation_id":"gen-38c4856c556b561eb76f080bf69d66d6",'
            '"finalized_input_tokens":100,"finalized_model_id":"fixture-lab/model-v1",'
            '"finalized_output_tokens":50,"finalized_provider":"fixture-provider",'
            '"finalized_reasoning_tokens":0,"finalized_region":"us-central1",'
            '"finalized_usage_type":"Credits",'
            '"gateway_request_id":"rlog_0123456789abcdef0123456789abcdef",'
            '"id":"gwa-vec-older","idempotency_fingerprint":'
            '"26a90462eea128db74d73dcb956f52bcf3f9e030d505e54c1d5a483a371ecd61",'
            '"idempotency_key":"idem-gwa-vec-older","invocation_nonce":"nonce-gwa-vec-older",'
            '"key_hash":"key-vec-1","model_id":"fixture-lab/model-v1",'
            '"native_batch_eligible":false,"provider":"fixture-provider",'
            '"receipt_fee_basis_points":0,"region":"us-central1",'
            '"requested_model_id":"fixture-lab/model-v1","settled":true,'
            '"settlement":"local","stage_d_boot_kid":"boot-vec-1",'
            '"usage_type":"Credits","workspace_id":"ws-vec-1"}'
        ),
        "finalization_outcome": "settled",
        "finalized_cost_microdollars": 200,
        "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef",
    },
    "generation": {
        "generation_id": "gen-38c4856c556b561eb76f080bf69d66d6",
        "workspace_id": "ws-vec-1",
        "key_hash": "key-vec-1",
        "created_at": "2026-10-14T12:00:01.500000Z",
        "payload": (
            '{"app":"Example App","app_categories":[],"app_id":"app-vec-1",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":"python",'
            '"client_os":"linux","client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":"tr-py","client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":"tr","client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:01.500000Z","custom_model_id":null,'
            '"custom_model_markup_microdollars":0,"elapsed_milliseconds":1500,'
            '"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":"rlog_0123456789abcdef0123456789abcdef",'
            '"http_referer":"https://app.example.invalid/chat",'
            '"id":"gen-38c4856c556b561eb76f080bf69d66d6","key_hash":"key-vec-1",'
            '"model":"fixture-lab/model-v1","operator_cost_microdollars":null,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"reasoning_tokens":0,"region":"us-central1","request_id":"req-vec-older",'
            '"requested_model":"fixture-lab/model-v1","route_type":"chat.completions",'
            '"session_id":"sess-vec-1","settled_from":null,'
            '"speed_tokens_per_second":33.333333333333336,"status":"success",'
            '"streamed":false,"synthetic":false,"tags":{},"tokens_completion":50,'
            '"tokens_prompt":100,"total_cost_microdollars":200,"ttfb_milliseconds":null,'
            '"usage_estimated":false,"usage_type":"Credits","user":"user-vec-1",'
            '"video_aspect_ratio":null,"video_duration_seconds":null,'
            '"video_generate_audio":null,"video_input_mode":null,'
            '"video_resolution":null,"workspace_id":"ws-vec-1"}'
        ),
    },
    "activity": {
        "shard": 29,
        "event_id": "gen-38c4856c556b561eb76f080bf69d66d6",
        "event_kind": "activity",
        "payload": (
            '{"app":"Example App","app_categories":[],"app_id":"app-vec-1",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":"python",'
            '"client_os":"linux","client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":"tr-py","client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":"tr","client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:01.500000Z","custom_model_markup_microdollars":0,'
            '"elapsed_milliseconds":1500,"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":"rlog_0123456789abcdef0123456789abcdef",'
            '"generation_id":"gen-38c4856c556b561eb76f080bf69d66d6",'
            '"http_referer":"https://app.example.invalid/chat",'
            '"key_id":"7215c94b6992019c9dc51f6634bc4ef7ee4aa3803b32f1cf57564c9a33166fcd",'
            '"model":"fixture-lab/model-v1","provider":"fixture-provider",'
            '"provider_name":"Fixture Provider","reasoning_tokens":0,"region":"us-central1",'
            '"request_id":"req-vec-older","requested_model":"fixture-lab/model-v1",'
            '"session_id":"sess-vec-1","speed_tokens_per_second":33.333333333333336,'
            '"status":"success","streamed":false,"synthetic":false,"tags":{},'
            '"tenant_id":"a9cce34bd00957762c442199ec24f8406351b36177e1fe799b614572ce485a01",'
            '"tokens_completion":50,"tokens_prompt":100,"total_cost_microdollars":200,'
            '"ttfb_milliseconds":null,"usage_estimated":false,"usage_type":"Credits",'
            '"user":"user-vec-1","workspace_id":"ws-vec-1"}'
        ),
    },
    "benchmark": {
        "shard": 14,
        "event_id": "bench-a3a9ed5ad89d53e2b5b3f52924bce833",
        "payload": (
            '{"app":"Example App","created_at":"2026-10-14T12:00:01.500000Z",'
            '"elapsed_milliseconds":1500,"finish_reason":"stop",'
            '"id":"bench-a3a9ed5ad89d53e2b5b3f52924bce833","input_tokens":100,'
            '"model":"fixture-lab/model-v1","output_tokens":50,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"region":"us-central1","route_type":"chat.completions","source":"organic",'
            '"speed_tokens_per_second":33.333333333333336,"status":"success",'
            '"streamed":false,"total_cost_microdollars":200,"usage_type":"Credits",'
            '"workspace_id":"ws-vec-1"}'
        ),
    },
    "key_usage": {
        "key_hash": "key-vec-1",
        "amount": 200,
        "book_to_byok": False,
    },
}

EXPECTED_SYNC_RECORD = {
    "v": 1,
    "boot": "Ym9vdC12ZWMtMQ==",
    "kind": "settle",
    "authorization_id": "gwa-vec-sync",
    "workspace_id": "ws-vec-1",
    "key_hash": "key-vec-1",
    "reservation_id": "res-gwa-vec-sync",
    "charge": 200,
    "estimate": 1000,
    "usage_type": "Credits",
    "finished_at": "2026-10-14T12:00:00Z",
    "authorization": {
        "authorization_id": "gwa-vec-sync",
        "payload": (
            '{"additional_cost_reservation_microdollars":0,"app_id":"app-vec-sync",'
            '"app_markup_basis_points":0,"app_owner_user_id":"",'
            '"candidate_endpoint_ids":["fixture-lab/model-v1@fixture-provider/prepaid"],'
            '"candidate_model_ids":["fixture-lab/model-v1"],"created_at":"2026-10-14T12:00:00Z",'
            '"credit_reservation_id":"res-gwa-vec-sync","custom_model_markup_basis_points":0,'
            '"custom_model_owner_user_id":"","endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid",'
            '"estimated_microdollars":1000,"fastpath_end_of_life":"2026-10-14T14:00:00Z",'
            '"fastpath_envelope":"ENVELOPE","finalization_outcome":"settled",'
            '"finalized_cached_input_tokens":0,"finalized_cost_microdollars":200,'
            '"finalized_generation_id":"gen-9f3b426b1563562a9e36bc2f43cd68e1",'
            '"finalized_input_tokens":100,"finalized_model_id":"fixture-lab/model-v1",'
            '"finalized_output_tokens":50,"finalized_provider":"fixture-provider",'
            '"finalized_reasoning_tokens":0,"finalized_region":"us-central1",'
            '"finalized_usage_type":"Credits","id":"gwa-vec-sync",'
            '"idempotency_fingerprint":"26a90462eea128db74d73dcb956f52bcf3f9e030d505e54c1d5a483a371ecd61",'
            '"idempotency_key":"idem-gwa-vec-sync",'
            '"invocation_nonce":"nonce-gwa-vec-sync","key_hash":"key-vec-1",'
            '"model_id":"fixture-lab/model-v1","native_batch_eligible":false,'
            '"provider":"fixture-provider","receipt_fee_basis_points":0,'
            '"region":"us-central1","requested_model_id":"fixture-lab/model-v1",'
            '"settled":true,"settlement":"local","stage_d_boot_kid":"boot-vec-1",'
            '"usage_type":"Credits","workspace_id":"ws-vec-1"}'
        ),
        "finalization_outcome": "settled",
        "finalized_cost_microdollars": 200,
        "gateway_request_id": None,
    },
    "generation": {
        "generation_id": "gen-9f3b426b1563562a9e36bc2f43cd68e1",
        "workspace_id": "ws-vec-1",
        "key_hash": "key-vec-1",
        "created_at": "2026-10-14T12:00:00Z",
        "payload": (
            '{"app":"TrustedRouter Gateway","app_categories":[],"app_id":"app-vec-sync",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":null,'
            '"client_os":null,"client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":null,"client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":null,"client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:00Z","custom_model_id":null,'
            '"custom_model_markup_microdollars":0,"elapsed_milliseconds":null,'
            '"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":null,"http_referer":null,'
            '"id":"gen-9f3b426b1563562a9e36bc2f43cd68e1","key_hash":"key-vec-1",'
            '"model":"fixture-lab/model-v1","operator_cost_microdollars":null,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"reasoning_tokens":0,"region":"us-central1",'
            '"request_id":"req-93a6448b-ab20-5b2b-b7f5-41ecfdc594a3",'
            '"requested_model":"fixture-lab/model-v1","route_type":"chat.completions",'
            '"session_id":null,"settled_from":null,"speed_tokens_per_second":0.0,'
            '"status":"success","streamed":false,"synthetic":false,"tags":{},'
            '"tokens_completion":50,"tokens_prompt":100,"total_cost_microdollars":200,'
            '"ttfb_milliseconds":null,"usage_estimated":false,"usage_type":"Credits",'
            '"user":null,"video_aspect_ratio":null,"video_duration_seconds":null,'
            '"video_generate_audio":null,"video_input_mode":null,'
            '"video_resolution":null,"workspace_id":"ws-vec-1"}'
        ),
    },
    "activity": {
        "shard": 9,
        "event_id": "gen-9f3b426b1563562a9e36bc2f43cd68e1",
        "event_kind": "activity",
        "payload": (
            '{"app":"TrustedRouter Gateway","app_categories":[],"app_id":"app-vec-sync",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":null,'
            '"client_os":null,"client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":null,"client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":null,"client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:00Z","custom_model_markup_microdollars":0,'
            '"elapsed_milliseconds":null,"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":null,"generation_id":"gen-9f3b426b1563562a9e36bc2f43cd68e1",'
            '"http_referer":null,'
            '"key_id":"7215c94b6992019c9dc51f6634bc4ef7ee4aa3803b32f1cf57564c9a33166fcd",'
            '"model":"fixture-lab/model-v1","provider":"fixture-provider",'
            '"provider_name":"Fixture Provider","reasoning_tokens":0,"region":"us-central1",'
            '"request_id":"req-93a6448b-ab20-5b2b-b7f5-41ecfdc594a3",'
            '"requested_model":"fixture-lab/model-v1","session_id":null,'
            '"speed_tokens_per_second":0.0,"status":"success","streamed":false,'
            '"synthetic":false,"tags":{},'
            '"tenant_id":"a9cce34bd00957762c442199ec24f8406351b36177e1fe799b614572ce485a01",'
            '"tokens_completion":50,"tokens_prompt":100,"total_cost_microdollars":200,'
            '"ttfb_milliseconds":null,"usage_estimated":false,"usage_type":"Credits",'
            '"user":null,"workspace_id":"ws-vec-1"}'
        ),
    },
    "benchmark": {
        "shard": 7,
        "event_id": "bench-92fb9e038f29539facad67365384e789",
        "payload": (
            '{"app":"TrustedRouter Gateway","created_at":"2026-10-14T12:00:00Z",'
            '"finish_reason":"stop","id":"bench-92fb9e038f29539facad67365384e789",'
            '"input_tokens":100,"model":"fixture-lab/model-v1","output_tokens":50,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"region":"us-central1","route_type":"chat.completions","source":"organic",'
            '"status":"success","streamed":false,"total_cost_microdollars":200,'
            '"usage_type":"Credits","workspace_id":"ws-vec-1"}'
        ),
    },
    "key_usage": {
        "key_hash": "key-vec-1",
        "amount": 200,
        "book_to_byok": False,
    },
}

EXPECTED_ASYNC_V1_RECORD = {
    "v": 1,
    "boot": "Ym9vdC12ZWMtMQ==",
    "kind": "settle",
    "authorization_id": "gwa-vec-async",
    "workspace_id": "ws-vec-1",
    "key_hash": "key-vec-1",
    "reservation_id": "res-gwa-vec-async",
    "charge": 200,
    "estimate": 1000,
    "usage_type": "Credits",
    "finished_at": "2026-10-14T12:00:00Z",
    "authorization": {
        "authorization_id": "gwa-vec-async",
        "payload": (
            '{"additional_cost_reservation_microdollars":0,"app_id":"app-vec-async",'
            '"app_markup_basis_points":0,"app_owner_user_id":"",'
            '"candidate_endpoint_ids":["fixture-lab/model-v1@fixture-provider/prepaid"],'
            '"candidate_model_ids":["fixture-lab/model-v1"],"created_at":"2026-10-14T12:00:00Z",'
            '"credit_reservation_id":"res-gwa-vec-async","custom_model_markup_basis_points":0,'
            '"custom_model_owner_user_id":"","endpoint_id":"fixture-lab/model-v1@fixture-provider/prepaid",'
            '"estimated_microdollars":1000,"fastpath_end_of_life":"2026-10-14T14:00:00Z",'
            '"fastpath_envelope":"ENVELOPE","finalization_outcome":"settled",'
            '"finalized_cached_input_tokens":0,"finalized_cost_microdollars":200,'
            '"finalized_generation_id":"gen-6518e122048452ae90d8039d7ea9ea34",'
            '"finalized_input_tokens":100,"finalized_model_id":"fixture-lab/model-v1",'
            '"finalized_output_tokens":50,"finalized_provider":"fixture-provider",'
            '"finalized_reasoning_tokens":0,"finalized_region":"us-central1",'
            '"finalized_usage_type":"Credits","id":"gwa-vec-async",'
            '"idempotency_fingerprint":"26a90462eea128db74d73dcb956f52bcf3f9e030d505e54c1d5a483a371ecd61",'
            '"idempotency_key":"idem-gwa-vec-async",'
            '"invocation_nonce":"nonce-gwa-vec-async","key_hash":"key-vec-1",'
            '"model_id":"fixture-lab/model-v1","native_batch_eligible":false,'
            '"provider":"fixture-provider","receipt_fee_basis_points":0,'
            '"region":"us-central1","requested_model_id":"fixture-lab/model-v1",'
            '"settled":true,"settlement":"local","stage_d_boot_kid":"boot-vec-1",'
            '"usage_type":"Credits","workspace_id":"ws-vec-1"}'
        ),
        "finalization_outcome": "settled",
        "finalized_cost_microdollars": 200,
        "gateway_request_id": None,
    },
    "generation": {
        "generation_id": "gen-6518e122048452ae90d8039d7ea9ea34",
        "workspace_id": "ws-vec-1",
        "key_hash": "key-vec-1",
        "created_at": "2026-10-14T12:00:00Z",
        "payload": (
            '{"app":"TrustedRouter Gateway","app_categories":[],"app_id":"app-vec-async",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":null,'
            '"client_os":null,"client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":null,"client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":null,"client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:00Z","custom_model_id":null,'
            '"custom_model_markup_microdollars":0,"elapsed_milliseconds":null,'
            '"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":null,"http_referer":null,'
            '"id":"gen-6518e122048452ae90d8039d7ea9ea34","key_hash":"key-vec-1",'
            '"model":"fixture-lab/model-v1","operator_cost_microdollars":null,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"reasoning_tokens":0,"region":"us-central1",'
            '"request_id":"req-b715d9a9-b8eb-5c6a-bf9b-636ad052ad91",'
            '"requested_model":"fixture-lab/model-v1","route_type":"chat.completions",'
            '"session_id":null,"settled_from":null,"speed_tokens_per_second":0.0,'
            '"status":"success","streamed":false,"synthetic":false,"tags":{},'
            '"tokens_completion":50,"tokens_prompt":100,"total_cost_microdollars":200,'
            '"ttfb_milliseconds":null,"usage_estimated":false,"usage_type":"Credits",'
            '"user":null,"video_aspect_ratio":null,"video_duration_seconds":null,'
            '"video_generate_audio":null,"video_input_mode":null,'
            '"video_resolution":null,"workspace_id":"ws-vec-1"}'
        ),
    },
    "activity": {
        "shard": 5,
        "event_id": "gen-6518e122048452ae90d8039d7ea9ea34",
        "event_kind": "activity",
        "payload": (
            '{"app":"TrustedRouter Gateway","app_categories":[],"app_id":"app-vec-async",'
            '"app_markup_microdollars":0,"cached_input_tokens":0,"client_arch":null,'
            '"client_attempt":null,"client_failover_used":null,"client_lang":null,'
            '"client_os":null,"client_prev_elapsed_ms":null,"client_prev_error_class":null,'
            '"client_prev_host":null,"client_prev_outcome":null,"client_runtime":null,'
            '"client_sdk":null,"client_sdk_version":null,"client_since_first_ms":null,'
            '"client_source":null,"client_stream":null,"client_timeout_ms":null,'
            '"created_at":"2026-10-14T12:00:00Z","custom_model_markup_microdollars":0,'
            '"elapsed_milliseconds":null,"finish_reason":"stop","first_token_milliseconds":null,'
            '"gateway_request_id":null,"generation_id":"gen-6518e122048452ae90d8039d7ea9ea34",'
            '"http_referer":null,'
            '"key_id":"7215c94b6992019c9dc51f6634bc4ef7ee4aa3803b32f1cf57564c9a33166fcd",'
            '"model":"fixture-lab/model-v1","provider":"fixture-provider",'
            '"provider_name":"Fixture Provider","reasoning_tokens":0,"region":"us-central1",'
            '"request_id":"req-b715d9a9-b8eb-5c6a-bf9b-636ad052ad91",'
            '"requested_model":"fixture-lab/model-v1","session_id":null,'
            '"speed_tokens_per_second":0.0,"status":"success","streamed":false,'
            '"synthetic":false,"tags":{},'
            '"tenant_id":"a9cce34bd00957762c442199ec24f8406351b36177e1fe799b614572ce485a01",'
            '"tokens_completion":50,"tokens_prompt":100,"total_cost_microdollars":200,'
            '"ttfb_milliseconds":null,"usage_estimated":false,"usage_type":"Credits",'
            '"user":null,"workspace_id":"ws-vec-1"}'
        ),
    },
    "benchmark": {
        "shard": 3,
        "event_id": "bench-0e0943269cad555183f8a07f8d614b5a",
        "payload": (
            '{"app":"TrustedRouter Gateway","created_at":"2026-10-14T12:00:00Z",'
            '"finish_reason":"stop","id":"bench-0e0943269cad555183f8a07f8d614b5a",'
            '"input_tokens":100,"model":"fixture-lab/model-v1","output_tokens":50,'
            '"provider":"fixture-provider","provider_name":"Fixture Provider",'
            '"region":"us-central1","route_type":"chat.completions","source":"organic",'
            '"status":"success","streamed":false,"total_cost_microdollars":200,'
            '"usage_type":"Credits","workspace_id":"ws-vec-1"}'
        ),
    },
    "key_usage": {
        "key_hash": "key-vec-1",
        "amount": 200,
        "book_to_byok": False,
    },
}


def _load_vectors_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("full_record_vectors", VECTOR_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VEC = _load_vectors_module()


def _raw_client(
    *,
    status: str = "won",
    kind: str = "settle",
    charge: int = 120,
) -> tuple[fastpath_frontdoor.FrontDoorClient, list[tuple[str, bytes]]]:
    sent: list[tuple[str, bytes]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, request.content))
        answer_kind = "settle" if request.url.path == "/v1/settle" else "refund"
        answer_charge = charge if answer_kind == "settle" else 0
        if kind != "settle":
            answer_kind = kind
        return httpx.Response(
            200,
            json={"Status": status, "Kind": answer_kind, "Charge": answer_charge},
        )

    client = VEC._InlineFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=5.0,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(handle),
    )
    return client, sent


def _off_fixtures() -> tuple[GatewayAuthorization, Generation]:
    auth = GatewayAuthorization(
        id="gwa-off-1",
        workspace_id="ws-off-1",
        key_hash="key-off-1",
        model_id="fixture-lab/model-v1",
        provider="fixture-provider",
        usage_type=UsageType.CREDITS,
        estimated_microdollars=500,
        credit_reservation_id="res-off-1",
        created_at="2026-10-14T12:00:00Z",
        stage_d_boot_kid="boot-off-1",
        fastpath_envelope="ENVELOPE-OFF",
    )
    gen = Generation(
        id="gen-off-1",
        request_id="req-off-1",
        workspace_id="ws-off-1",
        key_hash="key-off-1",
        app="Example App",
        provider_name="Fixture Provider",
        model="fixture-lab/model-v1",
        usage_type=UsageType.CREDITS,
        tokens_prompt=10,
        tokens_completion=5,
        total_cost_microdollars=120,
        finish_reason="stop",
        status="success",
        speed_tokens_per_second=0.0,
        streamed=False,
        created_at="2026-10-14T12:00:00Z",
    )
    return auth, gen


def _assert_record_shape(raw_text: str) -> dict[str, Any]:
    parsed = json.loads(raw_text)
    assert list(parsed.keys()) == OUTER_KEYS
    assert list(parsed["authorization"].keys()) == AUTHORIZATION_KEYS
    if parsed["generation"] is not None:
        assert list(parsed["generation"].keys()) == GENERATION_KEYS
    if parsed["activity"] is not None:
        assert list(parsed["activity"].keys()) == ACTIVITY_KEYS
    if parsed["benchmark"] is not None:
        assert list(parsed["benchmark"].keys()) == BENCHMARK_KEYS
    if parsed["key_usage"] is not None:
        assert list(parsed["key_usage"].keys()) == KEY_USAGE_KEYS
    assert ": " not in raw_text and ", " not in raw_text
    for table in TABLE_NAMES:
        assert table not in raw_text, table
    assert "Origin" not in raw_text
    assert '"origin"' not in raw_text
    return parsed


def _older_basic_body() -> dict[str, Any]:
    return {
        "actual_input_tokens": 100,
        "actual_output_tokens": 50,
        "request_id": "req-vec-older",
        "finish_reason": "stop",
        "status": "success",
        "streamed": False,
        "elapsed_seconds": 1.5,
        "selected_model": VEC.MODEL_ID,
        "selected_endpoint": VEC.ENDPOINT_CREDITS_ID,
        "app": "Example App",
        "user": "user-vec-1",
        "session_id": "sess-vec-1",
        "http_referer": "https://app.example.invalid/chat",
        "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef",
        "route_type": "chat.completions",
        "client": {"v": 1, "source": "tr", "sdk": "tr-py", "lang": "python", "os": "linux"},
    }


def _seed_store_leased(
    store: Any,
    authorization_id: str,
) -> GatewayAuthorization:
    workspace = store.create_workspace(owner_user_id="owner-1", name="ws-store")
    _raw, key = store.create_api_key(
        workspace_id=workspace.id, name="key-store", creator_user_id="owner-1",
    )
    outcome, auth = store.authorize_gateway_typed(
        workspace_id=workspace.id,
        key_hash=key.hash,
        authorization_id=authorization_id,
        estimate=1_000,
        has_credit_candidate=True,
        reservation_usage_type="Credits",
        model_id="fixture-lab/model-v1",
        provider="fixture-provider",
        requested_model_id="fixture-lab/model-v1",
        candidate_model_ids=["fixture-lab/model-v1"],
        region="us-central1",
        endpoint_id="fixture-lab/model-v1@fixture-provider/prepaid",
        candidate_endpoint_ids=["fixture-lab/model-v1@fixture-provider/prepaid"],
        idempotency_key=None,
        idempotency_fingerprint=None,
        skip_key_limit=True,
        stage_d_boot_kid="boot-store-1",
        fastpath_envelope="ENVELOPE-STORE",
        fastpath_end_of_life="2026-10-14T14:00:00Z",
    )
    assert outcome == AuthorizeOutcome.ACCEPTED and auth is not None
    return dataclasses.replace(auth, created_at="2026-10-14T12:00:00Z")


def test_setting_defaults_false_and_rollout_turns_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper() == "TR_FASTPATH_FULL_RECORD":
            monkeypatch.delenv(name)
    assert Settings(_env_file=None, environment="test").fastpath_full_record is False
    monkeypatch.setenv("TR_FASTPATH_FULL_RECORD", "true")
    assert Settings(_env_file=None, environment="test").fastpath_full_record is True
    rollout = (ROOT / "scripts" / "deploy" / "rollout.sh").read_text(encoding="utf-8")
    # One of the variables that every region has, and no comment.
    assert [value for name, value in env_vars_of(rollout) if name == "TR_FASTPATH_FULL_RECORD"] == ["true"]
    assert re.findall("TR_FASTPATH_FULL_RECORD", code_of(rollout), re.I) == ["TR_FASTPATH_FULL_RECORD"]


def test_frontdoor_settle_sends_origin_only_when_given() -> None:
    client, sent = _raw_client(charge=7)
    try:
        client.settle(envelope="E", charge=7, full=b"{}", money={})
        client.settle(envelope="E", charge=7, full=b"{}", money={}, origin="sync")
    finally:
        client.close()
    assert sent == [
        ("/v1/settle", b'{"Envelope":"E","Charge":7,"Full":"e30=","Money":"e30="}'),
        ("/v1/settle", b'{"Envelope":"E","Charge":7,"Full":"e30=","Money":"e30=","Origin":"sync"}'),
    ]


def test_setting_off_sends_exact_legacy_bytes_for_settle_and_refund() -> None:
    auth, gen = _off_fixtures()
    client, sent = _raw_client(charge=120)
    try:
        fastpath_settle.forward_terminal(
            client, auth, success=True, charge=120, generation=gen, origin="older",
        )
        fastpath_settle.forward_terminal(
            client, auth, success=False, charge=0, generation=None, origin="older",
        )
    finally:
        client.close()
    expected_settle = (
        b'{"Envelope":"ENVELOPE-OFF","Charge":120,'
        b'"Full":"eyJib290IjoiWW05dmRDMXZabVl0TVE9PSIsImtpbmQiOiJzZXR0bGUiLCJhdXRob3JpemF0aW9uX2lkIjoiZ3dhLW9mZi0xIiwid29ya3NwYWNlX2lkIjoid3Mtb2ZmLTEiLCJnZW5lcmF0aW9uX2lkIjoiZ2VuLW9mZi0xIiwibW9kZWwiOiJmaXh0dXJlLWxhYi9tb2RlbC12MSIsImNoYXJnZSI6MTIwLCJlc3RpbWF0ZSI6NTAwfQ==",'
        b'"Money":"eyJjaGFyZ2UiOjEyMCwiZXN0aW1hdGUiOjUwMH0="}'
    )
    expected_full = (
        b'{"boot":"Ym9vdC1vZmYtMQ==","kind":"settle","authorization_id":"gwa-off-1",'
        b'"workspace_id":"ws-off-1","generation_id":"gen-off-1",'
        b'"model":"fixture-lab/model-v1","charge":120,"estimate":500}'
    )
    expected_refund = (
        b'{"Envelope":"ENVELOPE-OFF",'
        b'"Money":"eyJib290IjoiWW05dmRDMXZabVl0TVE9PSIsImNoYXJnZSI6MCwiZXN0aW1hdGUiOjUwMH0="}'
    )
    assert sent[0] == ("/v1/settle", expected_settle)
    assert base64.b64decode(json.loads(sent[0][1])["Full"]) == expected_full
    assert sent[1] == ("/v1/refund", expected_refund)


def test_a_full_record_past_the_bound_goes_short_without_origin(caplog: pytest.LogCaptureFixture) -> None:
    auth, gen = _off_fixtures()
    bound = fastpath_settle.FULL_RECORD_MAX_BYTES
    assert bound == 2 << 20
    client, sent = _raw_client(charge=120)
    try:
        for size in (bound, bound + 1):
            fastpath_settle.forward_terminal(
                client, auth, success=True, charge=120, generation=gen, full=b"x" * size, origin="older",
            )
    finally:
        client.close()
    at_bound, past = (json.loads(body) for _path, body in sent)
    assert base64.b64decode(at_bound["Full"]) == b"x" * bound and at_bound["Origin"] == "older"
    assert "Origin" not in past
    assert base64.b64decode(past["Full"]) == fastpath_settle.full_record(auth, generation=gen, charge=120)
    [line] = [r.getMessage() for r in caplog.records if "too large" in r.getMessage()]
    assert line == f"fastpath full record too large, sent short authorization_id=gwa-off-1 bytes={bound + 1}"


def test_an_oversized_settle_goes_short_from_the_route_and_the_drain() -> None:
    auth = VEC._authorization("gwa-vec-huge", app_id="app-vec-1")
    payload = {
        "authorization_id": auth.id,
        **_older_basic_body(),
        "finish_reason": "x" * fastpath_settle.FULL_RECORD_MAX_BYTES,
    }
    cfg = VEC._settings()
    with VEC._patched_env(auth, cfg) as (sent, outbox):
        gateway._settle_gateway_authorization(GatewaySettleRequest.model_validate(payload), success=True, settings=cfg)
        intent = outbox.rows[(auth.id, "settle")]
    with VEC._patched_env(auth, cfg) as (drained, _outbox):
        assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    for call in (*sent, *drained):
        assert "Origin" not in call["body"]
        short = json.loads(base64.b64decode(call["body"]["Full"]))
        assert list(short) == [
            "boot", "kind", "authorization_id", "workspace_id", "generation_id", "model", "charge", "estimate",
        ]
        assert short["authorization_id"] == auth.id
    assert len(sent) == 1 and len(drained) == 1


def test_a_marked_settles_record_is_an_unmarked_ones_but_for_its_mark_on_every_wire() -> None:
    """The golden stream's is one that the Go auditor writes rows from
    (fastpath/internal/auditor), so a marked one's are right too: nothing else writes them.
    What the lease answers to it, and Python then, is in tests/test_fastpath_marked_settle.py
    and tests/test_fastpath_marked_async_settle.py."""
    [golden] = [case for case in json.loads(VEC.OUTPUT.read_text(encoding="utf-8"))
                if case["name"] == "stream_with_heartbeats"]
    auth = VEC._authorization(**{
        "authorization_id": golden["inputs"]["authorization"]["id"], **golden["inputs"]["authorization"],
        "usage_type": UsageType.CREDITS, "lease_mark": "settle", "lease_id": "lease-1"})
    cfg = VEC._settings(fastpath_marked_settles=True)

    def sent_by(row: GatewayAuthorization, settle: Any) -> bytes:
        with VEC._patched_env(row, cfg) as (sent, _outbox), contextlib.suppress(HTTPException):
            settle()
        [call] = sent
        record = base64.b64decode(call["body"]["Full"])
        assert record.count(mark) == (row.lease_mark is not None)
        return record.replace(mark, b"")

    mark = rb'\"lease_mark\":\"settle\",'
    older = GatewaySettleRequest.model_validate(golden["inputs"]["settle_body"])
    assert sent_by(auth, lambda: gateway._settle_gateway_authorization(
        older, success=True, settings=cfg)).decode() == golden["record"]

    ticketed, runtime, _cfg = VEC._async_payload(auth)

    def ticketed_settle(synchronous: bool) -> Any:
        return lambda: VEC.async_settle_handler.handle(
            json.dumps(ticketed).encode(), kind="settle", runtime=runtime, settings=cfg,
            started=0.0, synchronous=synchronous)

    unmarked = sent_by(dataclasses.replace(auth, lease_mark=None), ticketed_settle(True))
    assert json.loads(unmarked)["v"] == 1
    assert [sent_by(auth, ticketed_settle(synchronous)) for synchronous in (True, False)] == [unmarked] * 2


def test_a_record_that_cannot_be_made_holds_no_settle_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """On every wire it goes short, at the same charge, and the line that tells of
    it quotes nothing of the request."""
    auth, cfg = VEC._authorization("gwa-vec-unmade", app_id="app-vec-1"), VEC._settings()
    body = GatewaySettleRequest.model_validate({"authorization_id": auth.id, **_older_basic_body()})
    with VEC._patched_env(auth, cfg) as (whole, _outbox):
        gateway._settle_gateway_authorization(body, success=True, settings=cfg)

    def failing(*_args: Any, **_kwargs: Any) -> bytes:
        raise ValueError("a request's own words")

    monkeypatch.setattr(fastpath_settle, "full_record_v1", failing)
    with VEC._patched_env(auth, cfg) as (sent, outbox):
        data = gateway._settle_gateway_authorization(body, success=True, settings=cfg)["data"]
        intent = outbox.rows[(auth.id, "settle")]
    with VEC._patched_env(auth, cfg) as (drained, _outbox):
        assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    ticketed, runtime, async_cfg = VEC._async_payload(auth)
    with VEC._patched_env(auth, async_cfg) as (synced, _outbox):
        answer = VEC.async_settle_handler.handle(
            json.dumps(ticketed).encode(), kind="settle", runtime=runtime, settings=async_cfg,
            started=VEC.async_settle_handler.time.monotonic(), synchronous=True)
        assert answer.status_code == 200
        assert json.loads(answer.body)["data"]["trusted_router_settlement"]["cost_microdollars"] == 200
    assert data["settled"] is True
    for call in (*sent, *drained, *synced):
        assert "Origin" not in call["body"] and "generation" not in json.loads(base64.b64decode(call["body"]["Full"]))
    assert [call["body"]["Charge"] for call in (*sent, *drained)] == [whole[0]["body"]["Charge"]] * 2
    assert [call["body"]["Charge"] for call in synced] == [200] and "Origin" in whole[0]["body"]
    assert [each.getMessage() for each in caplog.records if "not made" in each.getMessage()] == [
        f"fastpath full record not made, sent short authorization_id={auth.id} error=ValueError"] * 3


def test_an_elapsed_time_no_timestamp_holds_keeps_the_rows_time() -> None:
    auth = VEC._authorization("gwa-vec-long", app_id="app-vec-1")
    case, intent = VEC._older_case("long", auth, {**_older_basic_body(), "elapsed_seconds": 300_000_000_000})
    record = json.loads(case["record"])
    assert record["finished_at"] == "2026-10-14T12:00:00Z"
    assert record["generation"]["created_at"] == "2026-10-14T12:00:00Z"
    with VEC._patched_env(auth, VEC._settings()) as (drained, _outbox):
        assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert base64.b64decode(drained[0]["body"]["Full"]).decode("utf-8") == case["record"]


def test_refund_sends_no_full_record_or_origin_when_setting_on() -> None:
    auth, _gen = _off_fixtures()
    client, sent = _raw_client(charge=0)
    try:
        fastpath_settle.forward_terminal(
            client, auth, success=False, charge=0, generation=None, full=b"{}", origin="older",
        )
    finally:
        client.close()
    assert sent == [
        (
            "/v1/refund",
            b'{"Envelope":"ENVELOPE-OFF",'
            b'"Money":"eyJib290IjoiWW05dmRDMXZabVl0TVE9PSIsImNoYXJnZSI6MCwiZXN0aW1hdGUiOjUwMH0="}',
        ),
    ]

    cfg_on = VEC._settings(fastpath_full_record=True)
    route_auth = VEC._authorization("gwa-refund-route")
    with VEC._patched_env(route_auth, cfg_on) as (route_sent, _outbox):
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate(
                {"authorization_id": route_auth.id, "selected_endpoint": VEC.ENDPOINT_CREDITS_ID}
            ),
            success=False,
            settings=cfg_on,
        )
    assert route_sent == [
        {
            "path": "/v1/refund",
            "body": {
                "Envelope": "ENVELOPE",
                "Money": "eyJib290IjoiWW05dmRDMTJaV010TVE9PSIsImNoYXJnZSI6MCwiZXN0aW1hdGUiOjEwMDB9",
            },
        },
    ]
    assert base64.b64decode(route_sent[0]["body"]["Money"]) == (
        b'{"boot":"Ym9vdC12ZWMtMQ==","charge":0,"estimate":1000}'
    )


def test_route_and_drain_off_mode_send_legacy_settle_bytes() -> None:
    cfg_off = VEC._settings(fastpath_full_record=False)
    auth = VEC._authorization("gwa-vec-older", app_id="app-vec-1")
    with VEC._patched_env(auth, cfg_off) as (sent, outbox):
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate({"authorization_id": auth.id, **_older_basic_body()}),
            success=True,
            settings=cfg_off,
        )
        intent = outbox.rows[(auth.id, "settle")]
    expected_full = (
        b'{"boot":"Ym9vdC12ZWMtMQ==","kind":"settle","authorization_id":"gwa-vec-older",'
        b'"workspace_id":"ws-vec-1","generation_id":"gen-38c4856c556b561eb76f080bf69d66d6",'
        b'"model":"fixture-lab/model-v1","charge":200,"estimate":1000}'
    )
    assert len(sent) == 1
    assert "Origin" not in sent[0]["body"]
    assert base64.b64decode(sent[0]["body"]["Full"]) == expected_full

    with VEC._patched_env(auth, cfg_off) as (drain_sent, _outbox):
        outcome = settle_outbox_apply.apply_frozen_settle(intent)
        assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert drain_sent == sent


def test_older_wire_and_drain_match_literal_record() -> None:
    auth = VEC._authorization("gwa-vec-older", app_id="app-vec-1")
    case, intent = VEC._older_case("older_wire_basic", auth, _older_basic_body())
    assert case["origin"] == "older"
    assert case["sha256"] == EXPECTED_VECTOR_SHAS["older_wire_basic"]
    assert _assert_record_shape(case["record"]) == EXPECTED_OLDER_RECORD

    with VEC._patched_env(auth, VEC._settings()) as (sent, _outbox):
        outcome = settle_outbox_apply.apply_frozen_settle(intent)
        assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert len(sent) == 1
    assert sent[0]["body"]["Origin"] == "drain"
    assert base64.b64decode(sent[0]["body"]["Full"]).decode("utf-8") == case["record"]


def test_route_records_its_own_generation_when_its_intent_cannot_be_rebuilt(monkeypatch: pytest.MonkeyPatch) -> None:
    # The drain refuses such an intent, so there is no other body to agree with.
    monkeypatch.setattr(settle_outbox_apply, "frozen_generation_for_row", lambda _auth, _row: None)
    auth = VEC._authorization("gwa-vec-older", app_id="app-vec-1")
    case, _intent = VEC._older_case("older_wire_basic", auth, _older_basic_body())
    assert json.loads(case["record"]) == EXPECTED_OLDER_RECORD


def test_sync_wire_matches_literal_record() -> None:
    auth = VEC._authorization("gwa-vec-sync", app_id="app-vec-sync")
    body, rt, cfg = VEC._async_payload(auth)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    with VEC._patched_env(auth, cfg) as (sent, _outbox):
        resp = async_settle_handler.handle(
            raw, kind="settle", runtime=rt, settings=cfg, started=0.0, synchronous=True,
        )
        assert resp.status_code == 200
    assert len(sent) == 1
    assert sent[0]["body"]["Origin"] == "sync"
    record_text = base64.b64decode(sent[0]["body"]["Full"]).decode("utf-8")
    assert hashlib.sha256(record_text.encode("utf-8")).hexdigest() == EXPECTED_VECTOR_SHAS["sync_wire"]
    assert _assert_record_shape(record_text) == EXPECTED_SYNC_RECORD
    assert settle_outbox_apply.SETTLE_ORIGIN.get() == "drain"


def test_async_v1_finish_and_drain_match_literal_record() -> None:
    auth = VEC._authorization("gwa-vec-async", app_id="app-vec-async")
    body, rt, cfg = VEC._async_payload(auth)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    parsed = async_settle_handler.parse(raw)
    claims = async_settle_handler.verify(parsed, rt, "settle", VEC.NOW)
    amount = async_settle_handler.price(parsed)
    row = async_settle_handler.intent(parsed, claims, amount)

    with VEC._patched_env(auth, cfg) as (sent, outbox):
        resp = async_settle_handler.finish(
            row, outbox, surface="combined", origin="async_v1",  # type: ignore[arg-type]
        )
        assert resp.status_code == 200
    assert len(sent) == 1
    assert sent[0]["body"]["Origin"] == "async_v1"
    record_text = base64.b64decode(sent[0]["body"]["Full"]).decode("utf-8")
    assert hashlib.sha256(record_text.encode("utf-8")).hexdigest() == EXPECTED_VECTOR_SHAS["async_v1_wire"]
    assert _assert_record_shape(record_text) == EXPECTED_ASYNC_V1_RECORD

    with VEC._patched_env(auth, cfg) as (drain_sent, _outbox):
        outcome = settle_outbox_apply.apply_frozen_settle(row)
        assert outcome == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert len(drain_sent) == 1
    assert drain_sent[0]["body"]["Origin"] == "drain"
    assert base64.b64decode(drain_sent[0]["body"]["Full"]).decode("utf-8") == record_text


def test_async_v1_route_reconcile_passes_async_v1_origin_and_fresh_enqueues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = VEC._authorization("gwa-vec-async", app_id="app-vec-async")
    body, rt, cfg = VEC._async_payload(auth)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    parsed = async_settle_handler.parse(raw)
    claims = async_settle_handler.verify(parsed, rt, "settle", VEC.NOW)
    row = async_settle_handler.intent(parsed, claims, async_settle_handler.price(parsed))

    # Fresh async-v1 settles enqueue and return 202 without calling the front door.
    with VEC._patched_env(auth, cfg) as (fresh_sent, fresh_outbox):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(async_settle_handler, "enqueue", lambda ob, r, _d: ob.enqueue(r))
            fresh_resp = async_settle_handler.handle(
                raw, kind="settle", runtime=rt, settings=cfg, started=0.0, synchronous=False,
            )
            assert fresh_resp.status_code == 202
        stored = fresh_outbox.rows[(auth.id, "settle")]
    assert fresh_sent == []
    # With the full record on, the enqueued intent keeps the provider's name.
    assert cfg.fastpath_full_record
    assert json.loads(stored.settle_body or "")[settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD] == VEC.PROVIDER.name

    # A duplicate async-v1 request for a zero-reaped row triggers reconcile_here -> finish(origin="async_v1").
    reaped_auth = dataclasses.replace(
        auth, settled=True, zero_reap_at="2026-10-14T12:05:00Z", finalized_generation_id=None,
    )
    seen_origins: list[str] = []

    def fake_finish(_row: Any, _outbox: Any, *, surface: str, origin: str = "sync") -> Any:
        seen_origins.append(origin)
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=200, content={"status": "settled"})

    with VEC._patched_env(reaped_auth, cfg) as (sent, outbox):
        outbox.enqueue(row)
        monkeypatch.setattr(async_settle_handler, "finish", fake_finish)
        resp = async_settle_handler.handle(
            raw, kind="settle", runtime=rt, settings=cfg, started=0.0, synchronous=False,
        )
        assert resp.status_code == 200
    assert seen_origins == ["async_v1"]
    assert sent == []


def test_finish_resets_origin_contextvar_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_row: Any, _outbox: Any, *, surface: str) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(async_settle_handler, "_finish", boom)
    assert settle_outbox_apply.SETTLE_ORIGIN.get() == "drain"
    with pytest.raises(RuntimeError, match="boom"):
        async_settle_handler.finish(
            SimpleNamespace(), None, surface="combined", origin="older",  # type: ignore[arg-type]
        )
    assert settle_outbox_apply.SETTLE_ORIGIN.get() == "drain"


def test_record_matches_real_typed_finalize_leased_result_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    auth_no_elapsed = _seed_store_leased(store, "gwa-store-1")
    auth_with_elapsed = _seed_store_leased(store, "gwa-store-2")

    # The writer stamps terminal_at from its own clock before the
    # transaction: pin it, so the statement's time is known exactly.
    committed_at = dt.datetime(2026, 12, 17, 9, 30, 15, 250000, tzinfo=dt.UTC)

    class _PinnedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> _PinnedDatetime:  # type: ignore[override]
            assert tz is dt.UTC
            return cls.fromtimestamp(committed_at.timestamp(), tz)

    pinned_dt = SimpleNamespace(**{name: getattr(dt, name) for name in dir(dt) if not name.startswith("__")})
    pinned_dt.datetime = _PinnedDatetime
    monkeypatch.setattr(storage_gcp, "dt", pinned_dt)

    real_batch = storage_gcp_batch_dml.execute_batch_dml
    real_release = storage_gcp_authorize._release_key_or_skip_deleted
    captured_batches: list[list[tuple[str, dict[str, Any], dict[str, Any]]]] = []
    captured_releases: list[tuple[dict[str, Any], int, bool]] = []

    def spy_batch(txn: Any, statements: Any, counts: Any, **kwargs: Any) -> None:
        captured_batches.append([(sql, dict(params), dict(types)) for sql, params, types in statements])
        real_batch(txn, statements, counts, **kwargs)

    def spy_release(txn: Any, pt: Any, key_release: dict[str, Any], actual: int, *, book_to_byok: bool = False) -> Any:
        captured_releases.append((dict(key_release), int(actual), bool(book_to_byok)))
        return real_release(txn, pt, key_release, actual, book_to_byok=book_to_byok)

    monkeypatch.setattr(storage_gcp_batch_dml, "execute_batch_dml", spy_batch)
    monkeypatch.setattr(storage_gcp_authorize, "_release_key_or_skip_deleted", spy_release)

    def make_gen(auth: GatewayAuthorization, elapsed_ms: int | None) -> Generation:
        return Generation(
            id=f"gen-{auth.id}",
            request_id=f"req-{auth.id}",
            workspace_id=auth.workspace_id,
            key_hash=auth.key_hash,
            app="Example App",
            provider_name="Fixture Provider",
            model="fixture-lab/model-v1",
            usage_type=UsageType.CREDITS,
            tokens_prompt=100,
            tokens_completion=50,
            total_cost_microdollars=200,
            finish_reason="stop",
            status="success",
            speed_tokens_per_second=33.333333333333336 if elapsed_ms else 0.0,
            streamed=False,
            provider="fixture-provider",
            elapsed_milliseconds=elapsed_ms,
            region="us-central1",
            gateway_request_id="rlog_0123456789abcdef0123456789abcdef",
            created_at="2026-10-14T12:00:00Z",
        )

    # Without elapsed time, record strings equal the real statements verbatim.
    gen_none = make_gen(auth_no_elapsed, None)
    auth_before = copy_snapshot = dataclasses.replace(auth_no_elapsed)
    gen_before = dataclasses.replace(gen_none)
    record_none = json.loads(
        fastpath_settle.full_record_v1(
            auth_no_elapsed, generation=gen_none, charge=200, usage_type=UsageType.CREDITS,
        ).decode("utf-8")
    )
    assert auth_no_elapsed == auth_before
    assert gen_none == gen_before
    res, _ = store.typed_finalize_leased_result(
        auth_no_elapsed.id,
        success=True,
        actual_microdollars=200,
        selected_usage_type=UsageType.CREDITS,
        generation=gen_none,
        authorization_snapshot=auth_no_elapsed,
    )
    assert res.finalized is True
    assert auth_no_elapsed == copy_snapshot
    batch = captured_batches[-1]
    assert len(batch) == 5
    _auth_sql, auth_params, _ = batch[0]
    _res_sql, res_params, _ = batch[1]
    _gen_sql, gen_params, _ = batch[2]
    _act_sql, act_params, _ = batch[3]
    _bm_sql, bm_params, _ = batch[4]
    assert record_none["authorization"] == auth_params
    assert res_params == {
        "rid": auth_no_elapsed.credit_reservation_id,
        "sut": "Credits",
        "actual": 0,
        "terminal_at": None,
    }
    assert record_none["reservation_id"] == res_params["rid"]
    assert record_none["usage_type"] == res_params["sut"]
    # Every value the statement binds but terminal_at, the retention time the
    # writer stamps from its own clock, outside the record (fast-admission-terminals.md 4.3).
    assert gen_params["terminal_at"] == committed_at
    bound = {name: value for name, value in gen_params.items() if name != "terminal_at"}
    assert record_none["generation"] == {**bound, "created_at": str(_payload_timestamp(bound["created_at"]))}
    assert record_none["activity"] == act_params
    assert record_none["benchmark"] == bm_params
    rel, rel_amount, rel_byok = captured_releases[-1]
    assert rel["key_reserved_micro"] == 0
    # What the key's counters hold, not only what the release was asked.
    counted = store.typed_key_usage(auth_no_elapsed.key_hash)
    assert counted is not None and counted.pop("window_starts")
    assert counted == {
        "usage": 200, "byok_usage": 0, "reserved": 0, "windows": {"daily": 200, "weekly": 200, "monthly": 200},
    }
    assert record_none["key_usage"] == {
        "key_hash": rel["key_hash"],
        "amount": 200,
        "book_to_byok": False,
    }
    assert (rel_amount, rel_byok) == (200, False)

    # With elapsed_milliseconds=1500, only the created_at timestamp differs (row keeps 12:00:00Z).
    gen_elapsed = make_gen(auth_with_elapsed, 1500)
    record_elapsed = json.loads(
        fastpath_settle.full_record_v1(
            auth_with_elapsed, generation=gen_elapsed, charge=200, usage_type=UsageType.CREDITS,
        ).decode("utf-8")
    )
    assert record_elapsed["finished_at"] == "2026-10-14T12:00:01.500000Z"
    assert gen_elapsed.created_at == "2026-10-14T12:00:00Z"
    store.typed_finalize_leased_result(
        auth_with_elapsed.id,
        success=True,
        actual_microdollars=200,
        selected_usage_type=UsageType.CREDITS,
        generation=gen_elapsed,
        authorization_snapshot=auth_with_elapsed,
    )
    batch2 = captured_batches[-1]
    _, auth_p2, _ = batch2[0]
    _, gen_p2, _ = batch2[2]
    _, act_p2, _ = batch2[3]
    _, bm_p2, _ = batch2[4]
    assert record_elapsed["authorization"] == auth_p2
    assert str(_payload_timestamp(gen_p2["created_at"])) == "2026-10-14T12:00:00Z"
    assert record_elapsed["generation"]["created_at"] == "2026-10-14T12:00:01.500000Z"
    assert record_elapsed["generation"]["payload"].replace(
        '"created_at":"2026-10-14T12:00:01.500000Z"', '"created_at":"2026-10-14T12:00:00Z"'
    ) == gen_p2["payload"]
    assert record_elapsed["activity"]["payload"].replace(
        '"created_at":"2026-10-14T12:00:01.500000Z"', '"created_at":"2026-10-14T12:00:00Z"'
    ) == act_p2["payload"]
    assert record_elapsed["benchmark"]["payload"].replace(
        '"created_at":"2026-10-14T12:00:01.500000Z"', '"created_at":"2026-10-14T12:00:00Z"'
    ) == bm_p2["payload"]


def test_typed_finalize_zero_charge_skips_key_release_and_compose_handles_refund_and_reap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _db = make_fake_store(
        request_record_write_mode="typed",
        operational_analytics_outbox_enabled=True,
        generation_records_enabled=True,
        analytics_outbox_enabled=True,
    )
    auth_byok = _seed_store_leased(store, "gwa-store-byok")
    releases: list[Any] = []
    monkeypatch.setattr(
        storage_gcp_authorize,
        "_release_key_or_skip_deleted",
        lambda *_a, **_kw: releases.append((_a, _kw)) or (1, None),
    )
    res, _ = store.typed_finalize_leased_result(
        auth_byok.id,
        success=True,
        actual_microdollars=0,
        selected_usage_type=UsageType.BYOK,
        generation=None,
        authorization_snapshot=auth_byok,
    )
    assert res.finalized is True
    assert releases == []

    refund_sample = ProviderBenchmarkSample(
        id="bench-refund-1",
        workspace_id=auth_byok.workspace_id,
        app="Example App",
        provider_name="Fixture Provider",
        provider="fixture-provider",
        model="fixture-lab/model-v1",
        usage_type=UsageType.CREDITS,
        input_tokens=0,
        output_tokens=0,
        total_cost_microdollars=0,
        finish_reason="error",
        status="error",
        streamed=False,
        created_at="2026-10-14T12:00:00Z",
    )
    # A refund books nothing on the key, whatever amount its caller names.
    refund_composed = fastpath_settle.compose_leased_finalization(
        auth_byok,
        success=False,
        actual_microdollars=7,
        selected_usage_type=UsageType.CREDITS,
        refund_benchmark=refund_sample,
    )
    assert refund_composed.key_usage == 0
    assert refund_composed.generation is None
    assert refund_composed.benchmark == refund_sample

    # The reap's generation is its caller's, built from the answer's snapshot.
    reaped = Generation.from_settle_body(
        authorization=auth_byok, provider_name="Fixture Provider", model_id=auth_byok.model_id,
        usage_type=UsageType.CREDITS, provider="fixture-provider", body={"streamed": True},
        input_tokens=10, output_tokens=5, actual_cost_microdollars=20, app_markup_microdollars=0,
    )
    reap_composed = fastpath_settle.compose_leased_finalization(
        auth_byok,
        success=True,
        actual_microdollars=20,
        selected_usage_type=UsageType.CREDITS,
        generation=reaped,
        outcome=fastpath_settle.REAPED_SNAPSHOT,
    )
    assert reap_composed.generation == reaped
    assert reap_composed.authorization.finalization_outcome == "reaped_snapshot"
    assert reap_composed.benchmark is None
    assert reap_composed.key_usage == 20


def test_determinism_heartbeats_clock_uuid_dict_order_settings_and_floats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = VEC._authorization("gwa-det-1", tags={"a": "1", "z": "2"})
    body_a = {
        **_older_basic_body(),
        "client": {"v": 1, "source": "tr", "sdk": "tr-py", "lang": "python", "os": "linux"},
    }
    base_case, base_intent = VEC._older_case("base", auth, body_a)

    # Retry with reversed dict order in tags and client metadata.
    auth_rev = dataclasses.replace(auth, tags={"z": "2", "a": "1"})
    body_rev = {
        **_older_basic_body(),
        "client": {"os": "linux", "lang": "python", "sdk": "tr-py", "source": "tr", "v": 1},
    }
    rev_case, _ = VEC._older_case("rev", auth_rev, body_rev)
    assert rev_case["record"] == base_case["record"]

    # Adding all six heartbeat fields and zero_reap_at must not alter record bytes.
    auth_hb = dataclasses.replace(
        auth,
        started_at="2026-10-14T12:00:00.250000Z",
        heartbeat_seq=9,
        heartbeat_at="2026-10-14T12:00:01Z",
        heartbeat_hash="cd" * 32,
        selected_endpoint_id=VEC.ENDPOINT_CREDITS_ID,
        delivered_usage='{"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"input_tokens":10,"output_tokens":5,"price_tier_input_tokens":0,"reasoning_tokens":0}',
        zero_reap_at="2026-10-14T12:01:00Z",
    )
    hb_case, _ = VEC._older_case("hb", auth_hb, body_a)
    assert hb_case["record"] == base_case["record"]
    hb_auth_payload = json.loads(json.loads(hb_case["record"])["authorization"]["payload"])
    for key in (*HEARTBEAT_KEYS, "zero_reap_at"):
        assert key not in hb_auth_payload
    assert "cd" * 32 not in hb_case["record"]

    # Moving clock functions and forbidding clock/uuid/settings inside full_record_v1.
    gen_future = Generation(
        id="gen-det-direct",
        request_id="req-det-direct",
        workspace_id=auth.workspace_id,
        key_hash=auth.key_hash,
        app="Example App",
        provider_name="Fixture Provider",
        model="fixture-lab/model-v1",
        usage_type=UsageType.CREDITS,
        tokens_prompt=10,
        tokens_completion=5,
        total_cost_microdollars=20,
        finish_reason="stop",
        status="success",
        speed_tokens_per_second=3.3333333333333335,
        streamed=False,
        provider="fixture-provider",
        elapsed_milliseconds=1500,
        created_at="2099-12-31T23:59:59Z",
    )
    gen_created = dataclasses.replace(gen_future, created_at="2026-10-14T12:00:00Z")

    def forbid(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("full_record_v1 must not read clock, uuid, or settings")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(storage_models, "iso_now", forbid)
        mp.setattr(storage_models, "utcnow", forbid)
        mp.setattr(time, "time", forbid)
        mp.setattr(uuid, "uuid1", forbid)
        mp.setattr(uuid, "uuid4", forbid)
        mp.setattr(config, "get_settings", forbid)
        mp.setattr(
            fastpath_settle,
            "dt",
            SimpleNamespace(timedelta=dt.timedelta, UTC=dt.UTC, datetime=SimpleNamespace(now=forbid)),
        )

        rec_future = fastpath_settle.full_record_v1(
            auth_hb, generation=gen_future, charge=20, usage_type=UsageType.CREDITS,
        )
        rec_created = fastpath_settle.full_record_v1(
            auth, generation=gen_created, charge=20, usage_type=UsageType.CREDITS,
        )
    assert rec_future == rec_created
    parsed_direct = _assert_record_shape(rec_future.decode("utf-8"))
    assert parsed_direct["finished_at"] == "2026-10-14T12:00:01.500000Z"
    assert parsed_direct["generation"]["created_at"] == "2026-10-14T12:00:01.500000Z"
    assert json.loads(parsed_direct["generation"]["payload"])["created_at"] == "2026-10-14T12:00:01.500000Z"
    assert json.loads(parsed_direct["activity"]["payload"])["created_at"] == "2026-10-14T12:00:01.500000Z"
    assert json.loads(parsed_direct["benchmark"]["payload"])["created_at"] == "2026-10-14T12:00:01.500000Z"

    # Floats: equivalent elapsed_seconds and repeating decimal match across route and drain with no NaN/Inf.
    def reject_constant(token: str) -> Any:
        raise ValueError(f"non-finite JSON constant: {token}")

    for left, right in (
        (1, 1.0),
        (0.1 + 0.2, json.loads(json.dumps(0.1 + 0.2))),
        (0.3, json.loads("0.3")),
        (1 / 3, json.loads(json.dumps(1 / 3))),
    ):
        c_left, intent_left = VEC._older_case("f1", auth, {**body_a, "elapsed_seconds": left})
        c_right, _ = VEC._older_case("f2", auth, {**body_a, "elapsed_seconds": right})
        assert c_left["record"] == c_right["record"]
        parsed_float = json.loads(c_left["record"], parse_constant=reject_constant)
        json.loads(parsed_float["generation"]["payload"], parse_constant=reject_constant)
        json.loads(parsed_float["activity"]["payload"], parse_constant=reject_constant)
        json.loads(parsed_float["benchmark"]["payload"], parse_constant=reject_constant)
        with VEC._patched_env(auth, VEC._settings()) as (drain_sent, _outbox):
            assert settle_outbox_apply.apply_frozen_settle(intent_left) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
        assert base64.b64decode(drain_sent[0]["body"]["Full"]).decode("utf-8") == c_left["record"]

    # Unrelated settings toggled on drain and later clock time still match base_case.
    later_cfg = VEC._settings(
        generation_records_enabled=False,
        analytics_outbox_enabled=False,
        operational_analytics_outbox_enabled=False,
        fastpath_heartbeat_fields=True,
    )
    monkeypatch.setattr(storage_models, "iso_now", lambda: "2030-05-01T00:00:00Z")
    with VEC._patched_env(auth_hb, later_cfg) as (drain_sent, _outbox):
        assert settle_outbox_apply.apply_frozen_settle(base_intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert base64.b64decode(drain_sent[0]["body"]["Full"]).decode("utf-8") == base_case["record"]


def test_drain_matches_after_endpoint_retirement_and_provider_rename() -> None:
    auth = VEC._authorization("gwa-cat-1")
    case, intent = VEC._older_case("cat", auth, _older_basic_body())
    frozen = json.loads(intent.settle_body or "")
    assert frozen[settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD] == VEC.PROVIDER.name

    with VEC._patched_env(auth, VEC._settings()) as (drain_sent, _outbox):
        with pytest.MonkeyPatch.context() as mp:
            mp.delitem(catalog.MODEL_ENDPOINTS, VEC.ENDPOINT_CREDITS_ID)
            assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert base64.b64decode(drain_sent[0]["body"]["Full"]).decode("utf-8") == case["record"]

    # The intent keeps the name it was enqueued with, so a drain after the
    # provider is renamed sends the route's bytes.
    renamed = dataclasses.replace(VEC.PROVIDER, name="Renamed Provider")
    with VEC._patched_env(auth, VEC._settings()) as (renamed_sent, _outbox):
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(catalog.PROVIDERS, VEC.PROVIDER_SLUG, renamed)
            assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert base64.b64decode(renamed_sent[0]["body"]["Full"]).decode("utf-8") == case["record"]


def test_a_rename_never_moves_a_record_across_the_size_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    sized = VEC._authorization("gwa-cut-1")
    sized_case, _ = VEC._older_case("cut", sized, _older_basic_body())
    # One byte too many for the route: a shorter name would bring the drain's
    # record under the bound, were the name not frozen.
    monkeypatch.setattr(fastpath_settle, "FULL_RECORD_MAX_BYTES", len(sized_case["record"].encode("utf-8")) - 1)
    auth = VEC._authorization("gwa-cut-2")
    with VEC._patched_env(auth, VEC._settings()) as (route_sent, outbox):
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate({"authorization_id": auth.id, **_older_basic_body()}),
            success=True,
            settings=VEC._settings(),
        )
        intent = outbox.rows[(auth.id, "settle")]
    renamed = dataclasses.replace(VEC.PROVIDER, name="R")
    with VEC._patched_env(auth, VEC._settings()) as (drain_sent, _outbox):
        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(catalog.PROVIDERS, VEC.PROVIDER_SLUG, renamed)
            assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    [route_call], [drain_call] = route_sent, drain_sent
    assert "Origin" not in route_call["body"] and "Origin" not in drain_call["body"]
    assert route_call["body"]["Full"] == drain_call["body"]["Full"]


def test_async_v1_intent_freezes_the_provider_name_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    # Both intents are made on one clock: a row's times default to now.
    monkeypatch.setattr(storage_models, "utcnow", lambda: dt.datetime(2026, 12, 17, 9, 30, tzinfo=dt.UTC))
    auth = VEC._authorization("gwa-vec-async", app_id="app-vec-async")
    body, rt, cfg = VEC._async_payload(auth)
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
    parsed = async_settle_handler.parse(raw)
    claims = async_settle_handler.verify(parsed, rt, "settle", VEC.NOW)
    amount = async_settle_handler.price(parsed)
    with VEC._patched_env(auth, cfg):
        plain = async_settle_handler.intent(parsed, claims, amount)
        frozen = async_settle_handler.intent(parsed, claims, amount, freeze_provider_name=True)
    assert settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD not in json.loads(plain.settle_body or "")
    assert json.loads(frozen.settle_body or "") == {
        **json.loads(plain.settle_body or ""),
        settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD: VEC.PROVIDER.name,
    }
    assert dataclasses.replace(frozen, settle_body=plain.settle_body) == plain

    renamed = dataclasses.replace(VEC.PROVIDER, name="Renamed Provider")
    records = []
    for row in (plain, frozen):
        with VEC._patched_env(auth, cfg) as (sent, outbox):
            with pytest.MonkeyPatch.context() as mp:
                mp.setitem(catalog.PROVIDERS, VEC.PROVIDER_SLUG, renamed)
                resp = async_settle_handler.finish(row, outbox, surface="combined", origin="async_v1")  # type: ignore[arg-type]
                assert resp.status_code == 200
        records.append(base64.b64decode(sent[0]["body"]["Full"]).decode("utf-8"))
    unfrozen, kept = (json.loads(json.loads(r)["generation"]["payload"])["provider_name"] for r in records)
    assert (unfrozen, kept) == ("Renamed Provider", VEC.PROVIDER.name)
    assert hashlib.sha256(records[1].encode("utf-8")).hexdigest() == EXPECTED_VECTOR_SHAS["async_v1_wire"]


@pytest.mark.parametrize("why", ["it cannot be had", "there is none", "it is no text", "there is no room"])
def test_an_intent_without_its_providers_name_is_the_one_made_with_the_record_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, why: str,
) -> None:
    """On the older wire, and on the wires that carry a ticket. Nothing that only
    the record needs holds a settle up."""
    auth = VEC._authorization("gwa-vec-nameless", app_id="app-vec-1")
    older = GatewaySettleRequest.model_validate({"authorization_id": auth.id, **_older_basic_body()})
    ticketed, runtime, _cfg = VEC._async_payload(auth)
    parsed = async_settle_handler.parse(json.dumps(ticketed).encode("utf-8"))
    claims = async_settle_handler.verify(parsed, runtime, "settle", VEC.NOW)
    names: dict[str, Any] = {"there is none": "", "it is no text": 7}

    def bodies(full_record: bool) -> list[str | None]:
        cfg = VEC._settings(fastpath_full_record=full_record)
        with VEC._patched_env(auth, cfg) as (sent, outbox), pytest.MonkeyPatch.context() as mp:
            if why in names:
                mp.setitem(catalog.PROVIDERS, VEC.PROVIDER_SLUG, dataclasses.replace(VEC.PROVIDER, name=names[why]))
            data = gateway._settle_gateway_authorization(older, success=True, settings=cfg)["data"]
            assert data["settled"] is True and len(sent) == 1
            row = outbox.rows[(auth.id, "settle")]
            assert settle_outbox_apply.frozen_generation_for_row(auth, row) is not None
            ticket = async_settle_handler.intent(parsed, claims, 200, freeze_provider_name=full_record)
        return [row.settle_body, ticket.settle_body]

    plain = bodies(False)
    if why == "it cannot be had":
        find = settle_outbox_apply._frozen_provider
        calls = iter([True, False, False, True])

        def failing(*named: Any) -> tuple[str, str]:
            if next(calls, False):
                raise ValueError("a request's own words")
            return find(*named)

        monkeypatch.setattr(settle_outbox_apply, "_frozen_provider", failing)
    if why == "there is no room":
        monkeypatch.setattr(settle_outbox_apply, "SETTLE_BODY_MAX_CHARACTERS", min(len(body or "") for body in plain))
    assert bodies(True) == plain
    told = [each.getMessage() for each in caplog.records if "name not frozen" in each.getMessage()]
    assert told == ([f"settle outbox provider name not frozen authorization_id={auth.id} error=ValueError"] * 2
                    if why == "it cannot be had" else [])


def test_a_providers_name_is_frozen_while_the_intent_holds_it() -> None:
    assert settle_outbox_apply.SETTLE_BODY_MAX_CHARACTERS == 2_621_440  # A Spanner STRING(MAX).
    with VEC._patched_env(VEC._authorization("gwa-vec-room"), VEC._settings()):
        def body(filler: int) -> str:
            return settle_outbox_apply.settle_body_with_provider_name(
                {"note": "n" * filler}, authorization_id="gwa-vec-room", model_id=VEC.MODEL_ID,
                selected_endpoint_id=VEC.ENDPOINT_CREDITS_ID,
            )
        room = settle_outbox_apply.SETTLE_BODY_MAX_CHARACTERS - len(body(0))
        full, over = body(room), body(room + 1)
    assert len(full) == settle_outbox_apply.SETTLE_BODY_MAX_CHARACTERS
    assert json.loads(full)[settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD] == VEC.PROVIDER.name
    assert json.loads(over) == {"note": "n" * (room + 1)}


def test_a_provider_name_from_the_caller_is_never_frozen() -> None:
    for full_record in (True, False):
        auth = VEC._authorization("gwa-cat-3")
        cfg = VEC._settings(fastpath_full_record=full_record)
        body = {**_older_basic_body(), settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD: "Another Name"}
        with VEC._patched_env(auth, cfg) as (_sent, outbox):
            gateway._settle_gateway_authorization(
                GatewaySettleRequest.model_validate({"authorization_id": auth.id, **body}),
                success=True,
                settings=cfg,
            )
            frozen = json.loads(outbox.rows[(auth.id, "settle")].settle_body or "")
        if full_record:
            assert frozen[settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD] == VEC.PROVIDER.name
        else:
            assert settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD not in frozen


def test_a_frozen_provider_name_that_is_not_text_is_refused() -> None:
    auth = VEC._authorization("gwa-cat-4")
    _case, intent = VEC._older_case("bad", auth, _older_basic_body())
    for bad in ("", 7, None):
        frozen = json.loads(intent.settle_body or "")
        frozen[settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD] = bad
        row = dataclasses.replace(intent, settle_body=json.dumps(frozen, separators=(",", ":")))
        with VEC._patched_env(auth, VEC._settings()):
            rebuilt = settle_outbox_apply.frozen_generation_for_row(auth, row)
        if bad is None:
            # Read without its nulls, like every frozen field: absent.
            assert rebuilt is not None and rebuilt.provider_name == VEC.PROVIDER.name
        else:
            assert rebuilt is None, bad
    # An intent made with the setting off has no frozen name: the catalog's.
    unfrozen = json.loads(intent.settle_body or "")
    unfrozen.pop(settle_outbox_apply.PROVIDER_NAME_SETTLE_FIELD)
    row = dataclasses.replace(intent, settle_body=json.dumps(unfrozen, separators=(",", ":")))
    with VEC._patched_env(auth, VEC._settings()):
        absent = settle_outbox_apply.frozen_generation_for_row(auth, row)
    assert absent is not None and absent.provider_name == VEC.PROVIDER.name


@pytest.mark.parametrize(("mark", "synthetic"), [
    (" true ", True), ("\tYES\n", True), ("On", True), (1, True), (True, True),
    ("t rue", False), ("", False), (None, False), (0, False),
])
def test_a_settle_marked_synthetic_is_so_in_its_row_its_record_and_its_repair(
    monkeypatch: pytest.MonkeyPatch, mark: Any, synthetic: bool,
) -> None:
    """The route's own generation, the record it sends and what the drain makes of
    the intent read the mark in the metadata alike, however it is written."""
    auth = VEC._authorization("gwa-ws-synth")
    cfg = VEC._settings()
    rows: list[Generation | None] = []
    with VEC._patched_env(auth, cfg) as (route_sent, outbox):
        real_finalize = gateway.STORE.typed_finalize_leased_result

        def spy_finalize(aid: str, **kwargs: Any) -> Any:
            rows.append(kwargs.get("generation"))
            return real_finalize(aid, **kwargs)

        monkeypatch.setattr(gateway.STORE, "typed_finalize_leased_result", spy_finalize)
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate({
                "authorization_id": auth.id, **_older_basic_body(), "metadata": {"trustedrouter_synthetic": mark}}),
            success=True,
            settings=cfg,
        )
        intent = outbox.rows[(auth.id, "settle")]
    route_record_text = base64.b64decode(route_sent[0]["body"]["Full"]).decode("utf-8")
    route_record = _assert_record_shape(route_record_text)
    recorded = json.loads(route_record["generation"]["payload"])
    (row,) = rows
    assert row is not None
    assert row.synthetic is recorded.get("synthetic", False) is synthetic
    assert row.app == recorded["app"]
    # A monitor's settle has no benchmark.
    assert (route_record["benchmark"] is None) is synthetic

    with VEC._patched_env(auth, cfg) as (drain_sent, _outbox):
        assert settle_outbox_apply.apply_frozen_settle(intent) == settle_outbox_apply.ApplyOutcome.SETTLED_NOW
    assert base64.b64decode(drain_sent[0]["body"]["Full"]).decode("utf-8") == route_record_text

    # Nor does its refund: a provider's failure under a monitor is none of a customer's.
    samples: list[Any] = []
    real_sample = gateway._refund_benchmark_sample_safely

    def spy_sample(*args: Any, **kwargs: Any) -> Any:
        samples.append(real_sample(*args, **kwargs))
        return samples[-1]

    monkeypatch.setattr(gateway, "_refund_benchmark_sample_safely", spy_sample)
    with VEC._patched_env(auth, cfg):
        gateway._settle_gateway_authorization(
            GatewaySettleRequest.model_validate({
                "authorization_id": auth.id, **_older_basic_body(), "status": "error", "finish_reason": "error",
                "error_type": "provider_error", "metadata": {"trustedrouter_synthetic": mark}}),
            success=False,
            settings=cfg,
        )
    assert [sample.error_type for sample in samples] == ([] if synthetic else ["provider_error"])


def test_byok_zero_charge_synthetic_and_none_generation() -> None:
    auth = VEC._authorization("gwa-edge-1")
    gen_priced = Generation(
        id="gen-edge-1",
        request_id="req-edge-1",
        workspace_id=auth.workspace_id,
        key_hash=auth.key_hash,
        app="Example App",
        provider_name="Fixture Provider",
        model="fixture-lab/model-v1",
        usage_type=UsageType.BYOK,
        tokens_prompt=100,
        tokens_completion=50,
        total_cost_microdollars=306,
        finish_reason="stop",
        status="success",
        speed_tokens_per_second=50.0,
        streamed=False,
        provider="fixture-provider",
        elapsed_milliseconds=1000,
        created_at="2026-10-14T12:00:00Z",
    )
    byok_rec = _assert_record_shape(
        fastpath_settle.full_record_v1(
            auth, generation=gen_priced, charge=0, usage_type=UsageType.BYOK,
        ).decode("utf-8")
    )
    assert byok_rec["charge"] == 0
    assert byok_rec["usage_type"] == "BYOK"
    assert byok_rec["authorization"]["finalized_cost_microdollars"] == 0
    assert json.loads(byok_rec["generation"]["payload"])["total_cost_microdollars"] == 0
    assert json.loads(byok_rec["activity"]["payload"])["total_cost_microdollars"] == 0
    assert json.loads(byok_rec["benchmark"]["payload"])["total_cost_microdollars"] == 0
    assert byok_rec["key_usage"] is None
    assert gen_priced.total_cost_microdollars == 306

    zero_rec = _assert_record_shape(
        fastpath_settle.full_record_v1(
            auth,
            generation=dataclasses.replace(gen_priced, usage_type=UsageType.CREDITS, total_cost_microdollars=0),
            charge=0,
            usage_type=UsageType.CREDITS,
        ).decode("utf-8")
    )
    assert zero_rec["key_usage"] is None
    assert zero_rec["benchmark"] is not None

    synth_rec = _assert_record_shape(
        fastpath_settle.full_record_v1(
            auth,
            generation=dataclasses.replace(
                gen_priced, usage_type=UsageType.CREDITS, app="TrustedRouter Synthetic", total_cost_microdollars=20,
            ),
            charge=20,
            usage_type=UsageType.CREDITS,
        ).decode("utf-8")
    )
    assert synth_rec["benchmark"] is None
    assert synth_rec["key_usage"] == {"key_hash": "key-vec-1", "amount": 20, "book_to_byok": False}

    none_rec = _assert_record_shape(
        fastpath_settle.full_record_v1(
            auth, generation=None, charge=0, usage_type=UsageType.CREDITS,
        ).decode("utf-8")
    )
    assert none_rec["finished_at"] == "2026-10-14T12:00:00Z"
    assert none_rec["generation"] is None
    assert none_rec["activity"] is None
    assert none_rec["benchmark"] is None
    assert none_rec["key_usage"] is None

    unreserved = fastpath_settle.full_record_v1(
        dataclasses.replace(auth, credit_reservation_id=None), generation=None, charge=0, usage_type=UsageType.CREDITS,
    )
    assert _assert_record_shape(unreserved.decode("utf-8"))["reservation_id"] is None


def test_golden_vectors_match_script_and_literal_digests() -> None:
    generator = _load_vectors_module()
    on_disk = generator.OUTPUT.read_text(encoding="utf-8")
    assert on_disk == generator.render(), (
        "fastpath/testdata/full_records_v1.json is stale: run "
        "PYTHONPATH=src .venv/bin/python scripts/fastpath/full_record_vectors.py"
    )
    parsed_cases = json.loads(on_disk)
    by_name = {case["name"]: case for case in parsed_cases}
    assert set(by_name) == set(EXPECTED_VECTOR_SHAS)
    for name, expected_sha in EXPECTED_VECTOR_SHAS.items():
        case = by_name[name]
        assert case["sha256"] == expected_sha, name
        assert hashlib.sha256(case["record"].encode("utf-8")).hexdigest() == expected_sha, name
        _assert_record_shape(case["record"])

    assert by_name["older_wire_basic"]["record"] == by_name["drain_from_older_wire"]["record"]
    assert by_name["async_v1_wire"]["record"] == by_name["drain_from_async_v1"]["record"]
    assert json.loads(by_name["synthetic_request"]["record"])["benchmark"] is None
    assert json.loads(by_name["byok_zero_lease_charge"]["record"])["charge"] == 0
    assert json.loads(by_name["byok_zero_lease_charge"]["record"])["key_usage"] is None
    assert json.loads(by_name["zero_charge_credits"]["record"])["key_usage"] is None
    older = json.loads(by_name["older_wire_basic"]["record"])
    minimal = json.loads(by_name["all_optional_fields_absent"]["record"])
    assert minimal["reservation_id"] == "res-gwa-vec-minimal"
    assert minimal["boot"] == older["boot"] != ""
    assert minimal["finished_at"] == "2026-10-14T12:00:00Z"
    unicode_gen = json.loads(json.loads(by_name["non_ascii_header_and_tag"]["record"])["generation"]["payload"])
    assert unicode_gen["app"] == "Caf\u00e9 \u6771\u4eac \U0001f680"
    assert unicode_gen["tags"] == {"city": "Z\u00fcrich", "group": "\u30c1\u30fc\u30e0"}
    assert unicode_gen["http_referer"] == "https://app.example.invalid/caf\u00e9"
    tagged_gen = json.loads(json.loads(by_name["tags_and_app_categories"]["record"])["generation"]["payload"])
    assert tagged_gen["tags"] == {"env": "staging", "tier": "gold"}
    assert tagged_gen["app_categories"] == ["code-gen", "cli"]
    cached_gen = json.loads(json.loads(by_name["cached_and_reasoning_tokens"]["record"])["generation"]["payload"])
    assert cached_gen["cached_input_tokens"] == 40
    assert cached_gen["reasoning_tokens"] == 25
    for name, case in by_name.items():
        admitted = json.loads(json.loads(case["record"])["authorization"]["payload"])
        assert admitted["idempotency_key"] == f"idem-{admitted['id']}", name
        assert re.fullmatch("[0-9a-f]{64}", admitted["idempotency_fingerprint"]), name
    negative = json.loads(by_name["cached_count_below_nought"]["record"])
    assert json.loads(negative["generation"]["payload"])["cached_input_tokens"] == -2
    assert json.loads(negative["authorization"]["payload"])["finalized_cached_input_tokens"] == 0
    not_streaming = json.loads(by_name["leased_not_streaming"]["record"])
    assert json.loads(not_streaming["authorization"]["payload"])["stage_d_reason"] == "leased_not_streaming"
    assert json.loads(not_streaming["generation"]["payload"])["streamed"] is False
    assert json.loads(not_streaming["benchmark"]["payload"])["streamed"] is False
    msg_non_stream = json.loads(by_name["leased_messages_non_stream"]["record"])
    assert json.loads(msg_non_stream["authorization"]["payload"])["stage_d_reason"] == "leased_messages"
    assert json.loads(msg_non_stream["generation"]["payload"])["route_type"] == "messages"
    assert json.loads(msg_non_stream["generation"]["payload"])["streamed"] is False
    assert json.loads(msg_non_stream["benchmark"]["payload"])["streamed"] is False
    msg_stream = json.loads(by_name["leased_messages_stream"]["record"])
    assert json.loads(msg_stream["authorization"]["payload"])["stage_d_reason"] == "leased_messages"
    assert json.loads(msg_stream["generation"]["payload"])["route_type"] == "messages"
    assert json.loads(msg_stream["generation"]["payload"])["streamed"] is True
    assert json.loads(msg_stream["benchmark"]["payload"])["streamed"] is True
    assert dt.datetime.fromisoformat(minimal["finished_at"].replace("Z", "+00:00")) == dt.datetime(
        2026, 10, 14, 12, 0, 0, tzinfo=dt.UTC,
    )


def test_each_golden_settle_is_made_again_from_the_inputs_beside_it() -> None:
    cases = [case for case in json.loads(VEC.OUTPUT.read_text(encoding="utf-8")) if case["wire"] == "older"]
    assert len(cases) == 20
    for case in cases:
        body = dict(case["inputs"]["settle_body"])
        auth = GatewayAuthorization(**case["inputs"]["authorization"])
        assert body.pop("authorization_id") == auth.id
        again, _intent = VEC._older_case(case["name"], auth, body)
        assert again["sha256"] == case["sha256"], case["name"]


def test_a_settle_by_its_model_alone_is_served_where_the_catalog_has_the_model() -> None:
    cases = {case["name"]: case for case in json.loads(VEC.OUTPUT.read_text(encoding="utf-8"))}
    for name, fallback, usage, charge in (
        ("a_fallback_model_alone", VEC.FALLBACK, "Credits", 200),
        ("drain_of_a_fallback_model_alone", VEC.FALLBACK, "Credits", 200),
        # By no other than the customer's own key, which costs nothing here.
        ("a_fallback_to_the_customers_key", VEC.OWN_KEY_FALLBACK, "BYOK", 0),
        ("drain_of_a_fallback_to_the_customers_key", VEC.OWN_KEY_FALLBACK, "BYOK", 0),
    ):
        record = json.loads(cases[name]["record"])
        admission, generation = (json.loads(record[part]["payload"]) for part in ("authorization", "generation"))
        assert (generation["model"], generation["provider"]) == (fallback.model_id, fallback.provider)
        assert generation["model"] in admission["candidate_model_ids"]
        assert fallback.id not in admission["candidate_endpoint_ids"]
        assert admission["usage_type"] == "Credits"
        assert {record["usage_type"], admission["finalized_usage_type"], generation["usage_type"]} == {usage}
        assert record["charge"] == charge


def test_the_comparer_requires_what_python_cannot_read_a_generation_without() -> None:
    source = (VECTOR_SCRIPT.parents[2] / "fastpath/internal/auditor/compare_record.go").read_text(encoding="utf-8")
    [listed] = re.findall(r"generationRequired = strings\.Fields\(`([^`]*)`\)", source)
    assert listed.split() == [
        field.name for field in dataclasses.fields(Generation)
        if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
    ]


def _generator(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, VECTOR_SCRIPT.with_name(f"{name}.py"))
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    return generator


def test_key_usage_vectors_match_script() -> None:
    generator = _generator("key_usage_vectors")
    on_disk = generator.OUTPUT.read_text(encoding="utf-8")
    assert on_disk == generator.render(), (
        "fastpath/testdata/key_usage_v1.json is stale: run "
        "PYTHONPATH=src .venv/bin/python scripts/fastpath/key_usage_vectors.py"
    )
    vectors = json.loads(on_disk)
    # Both forms of both usages, and shards other than the first.
    assert len({statement["sql"] for usage in ("credits", "byok") for statement in vectors[usage]}) == 4
    assert {entry["shard"] for entry in vectors["shards"]} > {0}


def test_leased_rows_match_script_and_the_reservation_holds_and_is_charged_nothing() -> None:
    generator = _generator("leased_row_vectors")
    on_disk = generator.OUTPUT.read_text(encoding="utf-8")
    assert on_disk == generator.render(), (
        "fastpath/testdata/leased_rows_v1.json is stale: run "
        "PYTHONPATH=src .venv/bin/python scripts/fastpath/leased_row_vectors.py"
    )
    cases = json.loads(on_disk)
    assert [case["name"] for case in cases] == [
        case["name"] for case in json.loads(VEC.OUTPUT.read_text(encoding="utf-8"))
    ]
    nothing = {"type": "INT64", "value": 0}
    for case in cases:
        tables = [
            next(table for table in generator.ROW_TABLES if f" {table} " in statement["sql"])
            for statement in case["authorize"] + case["settle"]
        ]
        assert tables == [
            "tr_reservation", "tr_gateway_authorization",
            "tr_gateway_authorization", "tr_reservation", "tr_generation",
        ], case["name"]
        # What a settle with no intent commits besides, and in this order.
        booked = [] if case["name"] in {
            "byok_zero_lease_charge", "zero_charge_credits", "all_optional_fields_absent",
            "a_fallback_to_the_customers_key", "drain_of_a_fallback_to_the_customers_key",
        } else ["tr_key_limit", "tr_key_limit"]
        sampled = [] if case["name"] == "synthetic_request" else ["tr_analytics_outbox"]
        assert [
            re.search(r"(?:INTO|UPDATE) (tr_\w+) ", statement["sql"])[1]  # type: ignore[index]
            for statement in case["rest"]
        ] == [
            "tr_operational_analytics_outbox", *sampled, *booked, "tr_reservation", "tr_gateway_authorization",
        ], case["name"]
        reservation, authorization = (statement["params"] for statement in case["authorize"])
        assert authorization["lease_id"] == {"type": "STRING", "value": "LEASE-ID"}, case["name"]
        # The lease holds the credit and books the charge.
        assert reservation["credit_reserved_micro"] == reservation["key_reserved_micro"] == nothing, case["name"]
        assert case["settle"][1]["params"]["actual"] == nothing, case["name"]
        assert reservation["idempotency_scope"]["value"] and reservation["idempotency_fingerprint"]["value"], case["name"]
