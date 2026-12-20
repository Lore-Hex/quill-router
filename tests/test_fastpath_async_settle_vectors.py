"""Hold fastpath/testdata/async_settle_bodies_v1.json to its generator script."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
VECTOR_SCRIPT = ROOT / "scripts" / "fastpath" / "async_settle_vectors.py"

EXPECTED_REFUSALS = {
    "parse",
    "ticket_form",
    "ticket_signature",
    "ticket_claims",
    "ticket_audience",
    "refund",
    "ticket_binding",
    "snapshot_hash",
    "exclusion",
    "decide_off",
    "price",
    "usage",
    "ticket_expired",
    "ticket_epoch",
    "journal_region",
}

SETTLE_FIELDS = {
    "authorization_id",
    "generation_id",
    "workspace_id",
    "key_hash",
    "reservation_id",
    "invocation_nonce",
    "endpoint",
    "model",
    "provider",
    "route_type",
    "streamed",
    "usage",
    "charge",
    "payload_hash",
    "expires",
}


def _load_vectors_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("async_settle_vectors", VECTOR_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _body_bytes(case: dict[str, object]) -> bytes:
    has_body = "body" in case
    has_b64 = "body_b64" in case
    assert has_body != has_b64, case["name"]
    if has_body:
        text = case["body"]
        assert isinstance(text, str)
        return text.encode("utf-8")
    encoded = case["body_b64"]
    assert isinstance(encoded, str)
    return base64.b64decode(encoded)


def test_async_settle_vectors_match_script() -> None:
    generator = _load_vectors_module()
    on_disk = generator.OUTPUT.read_text(encoding="utf-8")
    assert on_disk == generator.render(), (
        "fastpath/testdata/async_settle_bodies_v1.json is stale: run "
        "PYTHONPATH=src .venv/bin/python scripts/fastpath/async_settle_vectors.py"
    )

    parsed = json.loads(on_disk)
    by_name = {}
    for case in parsed:
        name = case["name"]
        assert name not in by_name, f"duplicate case {name}"
        by_name[name] = case

    refusals_seen = set()
    accepted = []
    for name, case in by_name.items():
        raw = _body_bytes(case)
        settle, refused = generator.run_python(raw, case["rules"], case["now"])
        assert refused == case["refused"], name
        if refused == "":
            assert case["settle"] == settle, name
            assert set(case["settle"]) == SETTLE_FIELDS, name
            accepted.append(case)
        else:
            assert "settle" not in case, name
            refusals_seen.add(refused)

    assert refusals_seen == EXPECTED_REFUSALS

    # Coverage of accepted scenarios.
    routes = {(c["settle"]["route_type"], c["settle"]["streamed"]) for c in accepted}
    assert {
        ("chat.completions", False),
        ("chat.completions", True),
        ("responses", False),
        ("responses", True),
        ("decide", False),
    } <= routes
    charges = {c["settle"]["charge"] for c in accepted}
    assert {0, 1} <= charges
    assert by_name["tier_below_boundary"]["settle"]["charge"] < by_name["tier_at_boundary"]["settle"]["charge"]
    # Crossing the inclusive boundary of 1000 jumps from 1M to 2M per million.
    assert by_name["tier_above_boundary"]["settle"]["charge"] > by_name["tier_at_boundary"]["settle"]["charge"] * 1.5
    assert by_name["int64_max_counts_epoch_and_times"]["settle"]["usage"]["total_prompt_tokens"] == (1 << 63) - 1
    assert by_name["two_keys_first"]["settle"] is not None
    assert by_name["two_keys_second"]["settle"] is not None
    for position in ("multi_candidate_first", "multi_candidate_middle", "multi_candidate_last"):
        assert by_name[position]["settle"] is not None
