"""Golden async-v1 settle bodies and what Python makes of them.

Each case runs the real parse, verify, billing.exclusion, price, intent and
verify_ticket functions from async_settle_handler.py and async_settle_ticket.py
in _handle's order, with Ed25519 signers derived from fixed test seeds.
tests/test_fastpath_async_settle_vectors.py holds
fastpath/testdata/async_settle_bodies_v1.json to this script, and Go tests in
fastpath/internal/asyncsettle hold Read to every case.

    PYTHONPATH=src .venv/bin/python scripts/fastpath/async_settle_vectors.py
"""

from __future__ import annotations

import base64
import copy
import itertools
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, get_args, get_origin

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import trusted_router.billing_snapshot as billing  # noqa: E402
import trusted_router.detached_jws as detached_jws  # noqa: E402
from trusted_router.async_settle_ticket import (  # noqa: E402
    PURPOSE,
    TYP,
    TicketClaims,
    TicketSigner,
    verify_lookup_ticket,
    verify_ticket,
)
from trusted_router.schemas import GatewayClientContext  # noqa: E402
from trusted_router.services import async_settle_handler as handler  # noqa: E402
from trusted_router.services.settle_activity import SettleActivity  # noqa: E402
from trusted_router.storage_models import generation_id_for_authorization  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "async_settle_bodies_v1.json"

MAX_INT = (1 << 63) - 1
BASE_IAT = 1791244800
BASE_EXP = BASE_IAT + 300
BASE_NOW = BASE_IAT + 60
AUDIENCE = "router-settlement"
REGION = "us-central1"
EPOCH = 1

SEED_A = bytes.fromhex("21" * 32)
SEED_B = bytes.fromhex("22" * 32)
SEED_OTHER = bytes.fromhex("23" * 32)
SEED_65K = bytes.fromhex("24" * 32)


def _make_key(seed: bytes, kid: str, issuer: str, audience: str = AUDIENCE) -> tuple[Ed25519PrivateKey, dict[str, str]]:
    private = Ed25519PrivateKey.from_private_bytes(seed)
    public = detached_jws.b64encode(private.public_key().public_bytes_raw())
    return private, {"kid": kid, "public_key": public, "issuer": issuer, "audience": audience}


PRIV_A, KEY_A = _make_key(SEED_A, "async-settle-test-key-a", "router-test-a")
PRIV_B, KEY_B = _make_key(SEED_B, "async-settle-test-key-b", "router-test-b")
PRIV_OTHER, KEY_OTHER = _make_key(SEED_OTHER, "async-settle-test-key-other", "router-test-other")
# 22-character kid gives a 73-byte canonical header (98 base64url chars), so
# total token lengths 65,536 and 65,537 both have valid unpadded base64url
# payload lengths (65,350 and 65,351).
PRIV_65K, KEY_65K = _make_key(SEED_65K, "async-settle-test-k65k", "router-test-65k")


def _trusted_key(entry: dict[str, str]) -> detached_jws.TrustedKey:
    return detached_jws.TrustedKey(
        kid=entry["kid"],
        purpose=PURPOSE,
        public_key_b64url=entry["public_key"],
        iss=entry["issuer"],
        aud=entry["audience"],
    )


def _sign_raw(private: Ed25519PrivateKey, header_bytes: bytes, payload_bytes: bytes) -> str:
    material = detached_jws.b64encode(header_bytes) + "." + detached_jws.b64encode(payload_bytes)
    sig = detached_jws.b64encode(private.sign(material.encode("ascii")))
    return material + "." + sig


def _sign_claims(
    private: Ed25519PrivateKey,
    key: dict[str, str],
    claims: dict[str, Any],
    *,
    header: dict[str, Any] | None = None,
) -> str:
    hdr = {"alg": "EdDSA", "kid": key["kid"], "typ": TYP} if header is None else header
    return _sign_raw(private, detached_jws.canonical(hdr), detached_jws.canonical(claims))


def _rates(inp: int, cached: int, create: int, out: int) -> dict[str, int]:
    return {
        "input_micro_per_million": inp,
        "cached_input_micro_per_million": cached,
        "cache_creation_micro_per_million": create,
        "output_micro_per_million": out,
    }


def _candidate(
    endpoint_id: str,
    provider: str,
    model_id: str,
    rates: dict[str, int],
    *,
    tiers: list[dict[str, Any]] | None = None,
    prompt_convention: str | None = None,
) -> dict[str, Any]:
    if prompt_convention is None:
        excludes = provider == "anthropic" or (
            provider in {"amazon-bedrock", "google-vertex"} and model_id.startswith("anthropic/")
        )
        prompt_convention = "excludes_cache" if excludes else "includes_cache"
    return {
        "endpoint_id": endpoint_id,
        "provider": provider,
        "model_id": model_id,
        "usage_type": "Credits",
        "price_history_version": 1,
        "rates": rates,
        "tiers": [] if tiers is None else tiers,
        "request_fee_micro": 0,
        "rounding": "half_up_per_million",
        "prompt_convention": prompt_convention,
        "output_convention": "includes_reasoning",
    }


def _snapshot(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(candidates, key=lambda c: c["endpoint_id"])
    return {
        "v": 1,
        "kind": "credits_endpoint",
        "candidates": ordered,
        "minimum_charge": "one_micro_if_positive",
        "charge_cap": None,
        "tier_basis": "total_prompt",
        "tier_boundary": "inclusive",
        "tier_fallback": "last_tier",
    }


def _default_candidate() -> dict[str, Any]:
    return _candidate(
        "openai/billing-v1@openai/prepaid",
        "openai",
        "openai/billing-v1",
        _rates(1_000_000, 250_000, 1_250_000, 2_000_000),
    )


def _default_rules(
    *,
    keys: list[dict[str, str]] | None = None,
    journal_region: str = REGION,
    epoch: int = EPOCH,
    decide: bool = True,
) -> dict[str, Any]:
    return {
        "keys": [KEY_A] if keys is None else keys,
        "journal_region": journal_region,
        "epoch": epoch,
        "decide": decide,
    }


def _build_good_parts(
    *,
    candidates: list[dict[str, Any]] | None = None,
    selected_endpoint: str | None = None,
    raw_usage: dict[str, int] | None = None,
    observed: dict[str, Any] | None = None,
    route_type: str = "chat.completions",
    streamed: bool = False,
    auth_id: str = "gwa-vec-001",
    workspace_id: str = "ws-vec-1",
    key_id: str = "key-vec-1",
    reservation_id: str = "res-vec-1",
    nonce: str = "nonce-vec-1",
    journal_region: str = REGION,
    epoch: int = EPOCH,
    iat: int = BASE_IAT,
    exp: int = BASE_EXP,
    async_eligible: bool = True,
    signer_priv: Ed25519PrivateKey = PRIV_A,
    signer_key: dict[str, str] = KEY_A,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a valid settle body and its claims dict using real billing evaluation."""
    cands = [_default_candidate()] if candidates is None else candidates
    snap_dict = _snapshot(cands)
    snap = billing.BillingSnapshot.model_validate(snap_dict)
    snap_hash = billing.canonical_hash(snap)
    endpoint = snap.candidates[0].endpoint_id if selected_endpoint is None else selected_endpoint
    raw_dict = (
        {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 0,
         "cache_creation_tokens": 0, "reasoning_tokens": 0}
        if raw_usage is None else raw_usage
    )
    obs_dict: dict[str, Any] = {"route_type": route_type, "streamed": streamed}
    if observed is not None:
        obs_dict.update(observed)
    eval_obs = billing.Eligibility.model_validate(obs_dict)
    evaluated = billing.evaluate(snap, endpoint, billing.RawUsage.model_validate(raw_dict), eval_obs)
    gen_id = generation_id_for_authorization(auth_id)

    claims: dict[str, Any] = {
        "async_eligible": async_eligible,
        "aud": signer_key["audience"],
        "authorization_id": auth_id,
        "billing_authority": "local",
        "epoch": epoch,
        "exp": exp,
        "generation_id": gen_id,
        "iat": iat,
        "invocation_nonce": nonce,
        "iss": signer_key["issuer"],
        "journal_region": journal_region,
        "key_id": key_id,
        "reservation_id": reservation_id,
        "route_type": route_type,
        "settle_origin": "typed",
        "snapshot_hash": snap_hash,
        "snapshot_version": 1,
        "streamed": streamed,
        "workspace_id": workspace_id,
    }
    ticket = TicketSigner(signer_priv, _trusted_key(signer_key)).sign(claims, iat)
    terminal = {
        "v": 1,
        "authorization_id": auth_id,
        "generation_id": gen_id,
        "workspace_id": workspace_id,
        "key_id": key_id,
        "invocation_nonce": nonce,
        "billing_authority": "local",
        "journal_region": journal_region,
        "epoch": epoch,
        "selected_endpoint": endpoint,
        "snapshot_version": 1,
        "snapshot_hash": snap_hash,
        "usage": evaluated.usage.model_dump(mode="json"),
        "charge_micro": evaluated.charge_micro,
        "terminal_kind": "settle",
        "route_type": route_type,
        "streamed": streamed,
    }
    body = {
        "billing_snapshot": snap_dict,
        "settlement_ticket": ticket,
        "raw_usage": raw_dict,
        "observed": obs_dict,
        "terminal": terminal,
    }
    return body, claims


def _classify_verify_failure(
    value: handler.Input,
    trusted_keys: tuple[detached_jws.TrustedKey, ...],
    now: int,
    exc: HTTPException,
) -> str:
    try:
        raw_claims, key, payload = detached_jws.verify(value.ticket, trusted_keys, TYP, PURPOSE)
    except detached_jws.JWSError as jws_err:
        if str(jws_err) in {"key", "purpose", "signature"}:
            return "ticket_signature"
        return "ticket_form"

    try:
        claims = verify_lookup_ticket(value.ticket, trusted_keys, now)
    except (ValueError, TypeError):
        try:
            parsed = TicketClaims.model_validate(raw_claims)
        except (ValueError, TypeError):
            return "ticket_claims"
        if payload != detached_jws.canonical(raw_claims) or parsed.iss != key.iss:
            return "ticket_claims"
        if parsed.aud != key.aud or parsed.aud != AUDIENCE:
            return "ticket_audience"
        return "ticket_claims"

    if value.terminal.terminal_kind != "settle":
        return "refund"

    terminal = value.terminal.model_dump(mode="json")
    bindings = claims.model_dump(mode="json")
    if (
        any(terminal[k] != bindings[k] for k in terminal.keys() & bindings.keys())
        or value.observed.route_type != claims.route_type
        or value.observed.streamed != claims.streamed
    ):
        return "ticket_binding"

    if billing.canonical_hash(value.snapshot) != claims.snapshot_hash:
        return "snapshot_hash"

    raise AssertionError(f"unexpected verify refusal: {exc.status_code} {exc.detail}")


def _classify_price_failure(value: handler.Input, exc: HTTPException) -> str:
    if exc.status_code == 409:
        return "price"
    try:
        result = billing.evaluate(
            value.snapshot, value.terminal.selected_endpoint, value.raw, value.observed,
        )
    except (ValueError, OverflowError) as eval_err:
        text = str(eval_err)
        if "malformed_usage" in text:
            return "usage"
        if "arithmetic_overflow" in text:
            candidate = next(
                (c for c in value.snapshot.candidates if c.endpoint_id == value.terminal.selected_endpoint),
                None,
            )
            cached = value.raw.cache_read_tokens + value.raw.cache_creation_tokens
            if cached > MAX_INT or (
                candidate is not None
                and candidate.prompt_convention == "excludes_cache"
                and value.raw.input_tokens + cached > MAX_INT
            ):
                return "usage"
        return "price"
    if result.usage != value.terminal.usage:
        return "usage"
    return "price"


def run_python(raw: bytes, rules: dict[str, Any], now: int) -> tuple[dict[str, Any] | None, str]:
    """Run parse, verify, exclusion, decide, price, intent and verify_ticket in _handle's order."""
    trusted_keys = tuple(_trusted_key(k) for k in rules["keys"])
    runtime = SimpleNamespace(
        ticket_keys=trusted_keys,
        effective_journal_region=rules["journal_region"],
        epoch=rules["epoch"],
    )
    try:
        value = handler.parse(raw)
    except HTTPException:
        return None, "parse"

    try:
        claims = handler.verify(value, runtime, "settle", now)
    except HTTPException as exc:
        return None, _classify_verify_failure(value, trusted_keys, now, exc)

    if billing.exclusion(value.observed) is not None:
        return None, "exclusion"

    if claims.route_type == "decide" and not rules["decide"]:
        return None, "decide_off"

    try:
        amount = handler.price(value)
    except HTTPException as exc:
        return None, _classify_price_failure(value, exc)

    try:
        row = handler.intent(value, claims, amount)
    except HTTPException:
        return None, "parse"

    if now >= claims.exp:
        return None, "ticket_expired"

    expected = claims.model_dump(mode="json")
    expected.update(
        journal_region=runtime.effective_journal_region,
        epoch=runtime.epoch,
        aud=AUDIENCE,
    )
    try:
        verify_ticket(value.ticket, trusted_keys, expected, now)
    except ValueError:
        if claims.epoch != runtime.epoch:
            return None, "ticket_epoch"
        if claims.journal_region != runtime.effective_journal_region:
            return None, "journal_region"
        return None, "ticket_audience"

    candidate = next(c for c in value.snapshot.candidates if c.endpoint_id == value.terminal.selected_endpoint)
    return {
        "authorization_id": claims.authorization_id,
        "generation_id": claims.generation_id,
        "workspace_id": claims.workspace_id,
        "key_hash": claims.key_id,
        "reservation_id": claims.reservation_id,
        "invocation_nonce": claims.invocation_nonce,
        "endpoint": candidate.endpoint_id,
        "model": candidate.model_id,
        "provider": candidate.provider,
        "route_type": claims.route_type,
        "streamed": claims.streamed,
        "usage": {
            "uncached_input_tokens": value.terminal.usage.uncached_input_tokens,
            "total_prompt_tokens": value.terminal.usage.total_prompt_tokens,
            "output_tokens": value.terminal.usage.output_tokens,
            "cache_read_tokens": value.terminal.usage.cache_read_tokens,
            "cache_creation_tokens": value.terminal.usage.cache_creation_tokens,
            "reasoning_tokens": value.terminal.usage.reasoning_tokens,
        },
        "charge": amount,
        "payload_hash": row.payload_hash,
        "expires": claims.exp,
        **said_of(value.activity),
    }, ""


def said_of(activity: SettleActivity | None) -> dict[str, Any]:
    """The activity as the vectors hold it: what it says, without what it leaves out."""
    if activity is None:
        return {}
    said = activity.model_dump(mode="json", exclude_none=True, exclude={"v", "synthetic"})
    return {"activity": {name: value for name, value in said.items() if value != []}}


def _record_case(
    name: str,
    raw: bytes,
    rules: dict[str, Any],
    now: int,
    *,
    expect_refused: str = "",
) -> dict[str, Any]:
    settle, refused = run_python(raw, rules, now)
    if refused != expect_refused:
        raise AssertionError(f"{name}: expected refused={expect_refused!r}, got {refused!r}")
    if expect_refused == "" and settle is None:
        raise AssertionError(f"{name}: expected settle result")
    entry: dict[str, Any] = {"name": name, "rules": rules, "now": now, "refused": refused}
    if settle is not None:
        entry["settle"] = settle
    is_plain_text = False
    if not raw.startswith(b"\xef\xbb\xbf") and b"\x00" not in raw:
        try:
            text = raw.decode("utf-8", errors="strict")
            is_plain_text = True
        except UnicodeDecodeError:
            text = ""
    if is_plain_text:
        entry["body"] = text
    else:
        entry["body_b64"] = base64.b64encode(raw).decode("ascii")
    return entry


def _encode(body: dict[str, Any]) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


_RAW_SENTINEL = "__TR_RAW_MEMBER_SENTINEL__"


def _navigate_parent(doc: Any, path: tuple[str | int, ...]) -> tuple[Any, str | int]:
    if not path:
        raise AssertionError("mutation path must not be empty")
    cur = doc
    for step in path[:-1]:
        if isinstance(step, str):
            if not isinstance(cur, dict) or step not in cur:
                raise AssertionError(f"missing object key {step!r} in path {path!r}")
            cur = cur[step]
        else:
            if not isinstance(cur, list) or not (0 <= step < len(cur)):
                raise AssertionError(f"missing list index {step!r} in path {path!r}")
            cur = cur[step]
    return cur, path[-1]


def _set_member(doc: dict[str, Any], path: tuple[str | int, ...], value: Any) -> dict[str, Any]:
    """Return a copy of doc with one existing named member changed."""
    changed = copy.deepcopy(doc)
    parent, key = _navigate_parent(changed, path)
    if isinstance(key, str):
        if not isinstance(parent, dict) or key not in parent:
            raise AssertionError(f"member {path!r} does not exist")
        old = parent[key]
    else:
        if not isinstance(parent, list) or not (0 <= key < len(parent)):
            raise AssertionError(f"index {path!r} out of range")
        old = parent[key]
    if type(old) is type(value) and old == value:
        raise AssertionError(f"member {path!r} did not change (still {old!r})")
    parent[key] = value
    return changed


def _add_member(doc: dict[str, Any], path: tuple[str | int, ...], value: Any) -> dict[str, Any]:
    """Return a copy of doc with one previously absent member added."""
    changed = copy.deepcopy(doc)
    parent, key = _navigate_parent(changed, path)
    if not isinstance(key, str) or not isinstance(parent, dict) or key in parent:
        raise AssertionError(f"member {path!r} already exists or parent is not an object")
    parent[key] = value
    return changed


def _del_member(doc: dict[str, Any], path: tuple[str | int, ...]) -> dict[str, Any]:
    """Return a copy of doc with one existing named member removed."""
    changed = copy.deepcopy(doc)
    parent, key = _navigate_parent(changed, path)
    if not isinstance(key, str) or not isinstance(parent, dict) or key not in parent:
        raise AssertionError(f"member {path!r} does not exist")
    del parent[key]
    return changed


def _encode_raw_member(
    doc: dict[str, Any],
    path: tuple[str | int, ...],
    raw_value: bytes,
) -> bytes:
    """Serialize doc with one named existing member replaced by raw JSON bytes."""
    original = _encode(doc)
    token = json.dumps(_RAW_SENTINEL).encode("ascii")
    if token in original:
        raise AssertionError("sentinel unexpectedly present in base document")
    marked = _set_member(doc, path, _RAW_SENTINEL)
    encoded = _encode(marked)
    if encoded.count(token) != 1:
        raise AssertionError(f"expected sentinel once for {path!r}, found {encoded.count(token)}")
    idx = encoded.index(token)
    out = encoded[:idx] + raw_value + encoded[idx + len(token):]
    if out == original:
        raise AssertionError(f"raw mutation at {path!r} did not change serialized bytes")
    return out


def _encode_duplicate_key(
    doc: dict[str, Any],
    obj_path: tuple[str | int, ...],
    key: str,
    dup_value: Any | None = None,
) -> bytes:
    """Serialize doc with one existing object member emitted twice."""
    original = _encode(doc)
    full_path = (*obj_path, key)
    parent, _ = _navigate_parent(doc, full_path)
    if not isinstance(parent, dict) or key not in parent:
        raise AssertionError(f"duplicate target {full_path!r} does not exist")
    first_val = json.dumps(parent[key], sort_keys=True, separators=(",", ":")).encode("utf-8")
    second_val = first_val if dup_value is None else json.dumps(
        dup_value, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    key_bytes = json.dumps(key).encode("ascii")
    pair_replacement = first_val + b"," + key_bytes + b":" + second_val
    out = _encode_raw_member(doc, full_path, pair_replacement)
    if out == original:
        raise AssertionError(f"duplicate key mutation at {full_path!r} did not change bytes")
    return out


# What a settle says of its request (docs/design/async-settle-activity.md): the
# least of it, and each member with one value.
LEAST_ACTIVITY: dict[str, Any] = {"v": 1, "app": "Example App", "finish_reason": "stop", "elapsed_ms": 1_234}
WHOLE_CLIENT: dict[str, Any] = {
    "v": 1, "source": "tr", "sdk": "tr-py", "sdk_version": "1.2.3-rc.1", "lang": "python", "runtime": "cpython/3.12.1",
    "os": "linux", "arch": "arm64", "timeout_ms": 60_000, "attempt": 2, "prev_outcome": "http_error",
    "prev_error_class": "read_timeout", "prev_host": "apex", "prev_elapsed_ms": 900, "since_first_ms": 1_500,
    "stream": True, "failover_used": False,
}
WHOLE_ACTIVITY: dict[str, Any] = {
    **LEAST_ACTIVITY, "first_token_ms": 321, "synthetic": False, "user": "user-7", "session_id": "session-7",
    "http_referer": "https://app.example/chat", "app_categories": ["cli-agent", "chat"],
    "gateway_request_id": "rlog_0123456789abcdef0123456789abcdef", "client": WHOLE_CLIENT,
}


def _activity_words() -> dict[str, tuple[str, ...]]:
    """Every word that a client's member can hold, as the router's schema lists them."""
    words: dict[str, tuple[str, ...]] = {}
    for name, field in GatewayClientContext.model_fields.items():
        choices = next((get_args(part) for part in get_args(field.annotation) if get_origin(part) is Literal), ())
        if choices and all(isinstance(choice, str) for choice in choices):
            words[name] = choices
    return words


def _activity_cases(good_body: dict[str, Any], rules: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def case(name: str, activity: Any, refused: str = "") -> None:
        out.append(_record_case(
            name, _encode({**good_body, "activity": activity}), rules, BASE_NOW, expect_refused=refused,
        ))

    def client(name: str, refused: str = "", **members: Any) -> None:
        case(name, {**LEAST_ACTIVITY, "client": members}, refused)

    case("activity_least", LEAST_ACTIVITY)
    case("activity_whole", WHOLE_ACTIVITY)
    words = _activity_words()
    for i in range(max(map(len, words.values()))):
        client(f"activity_client_words_{i}", **{name: known[i % len(known)] for name, known in words.items()})
    # Each bound, from inside and from outside. A character is one, whatever it takes in bytes.
    wide = "\U0001f600"
    for member, least, most in (
        ("app", 1, 120), ("user", 0, 256), ("session_id", 0, 256),
    ):
        case(f"activity_{member}_shortest", {**LEAST_ACTIVITY, member: "a" * least})
        case(f"activity_{member}_longest", {**LEAST_ACTIVITY, member: wide * most})
        case(f"refuse_activity_{member}_too_long", {**LEAST_ACTIVITY, member: "a" * (most + 1)}, "parse")
        case(f"refuse_activity_{member}_number", {**LEAST_ACTIVITY, member: 7}, "parse")
    page = "https://app.example/"
    for name, address in (
        ("shortest", "http://a"), ("longest", page + "~" * (2_048 - len(page))), ("port", "https://app.example:8443/a?b=c#d"),
    ):
        case(f"activity_http_referer_{name}", {**LEAST_ACTIVITY, "http_referer": address})
    for name, address in (
        ("too_long", page + "~" * (2_049 - len(page))), ("number", 7), ("empty", ""), ("words", "a line of a letter"),
        ("no_scheme", "app.example/chat"), ("other_scheme", "ftp://app.example/chat"), ("no_host", "https:///chat"),
        ("high_port", "https://app.example:65536/"),
    ):
        case(f"refuse_activity_http_referer_{name}", {**LEAST_ACTIVITY, "http_referer": address}, "parse")
    case("refuse_activity_app_empty", {**LEAST_ACTIVITY, "app": ""}, "parse")
    case("activity_finish_reason_longest", {**LEAST_ACTIVITY, "finish_reason": "!" * 32 + "~" * 32})
    for name, reason in (
        ("empty", ""), ("too_long", "a" * 65), ("space", "tool calls"), ("not_ascii", "arr\u00eat"),
        ("line_end", "stop\n"), ("number", 1),
    ):
        case(f"refuse_activity_finish_reason_{name}", {**LEAST_ACTIVITY, "finish_reason": reason}, "parse")
    for member in ("elapsed_ms", "first_token_ms"):
        case(f"activity_{member}_least", {**LEAST_ACTIVITY, member: 1})
        case(f"activity_{member}_most", {**LEAST_ACTIVITY, member: 86_400_000})
        for name, value in (
            ("zero", 0), ("negative", -1), ("too_much", 86_400_001), ("float", 5.0), ("text", "5"), ("bool", True),
        ):
            case(f"refuse_activity_{member}_{name}", {**LEAST_ACTIVITY, member: value}, "parse")
    for member in LEAST_ACTIVITY:
        case(f"refuse_activity_without_{member}", {k: v for k, v in LEAST_ACTIVITY.items() if k != member}, "parse")
        case(f"refuse_activity_{member}_null", {**LEAST_ACTIVITY, member: None}, "parse")
    for name, version in (("two", 2), ("text", "1"), ("float", 1.0), ("bool", True)):
        case(f"refuse_activity_v_{name}", {**LEAST_ACTIVITY, "v": version}, "parse")
    for name, value in (("one", 1), ("text", "false"), ("null", None)):
        case(f"refuse_activity_synthetic_{name}", {**LEAST_ACTIVITY, "synthetic": value}, "parse")
    for name, value in (
        ("short", "rlog_" + "0" * 31), ("long", "rlog_" + "0" * 33), ("upper", "rlog_" + "A" * 32),
        ("other", "req_" + "0" * 32), ("empty", ""), ("line_end", "rlog_" + "0" * 32 + "\n"),
    ):
        case(f"refuse_activity_gateway_request_id_{name}", {**LEAST_ACTIVITY, "gateway_request_id": value}, "parse")
    case("activity_app_categories_none", {**LEAST_ACTIVITY, "app_categories": []})
    case("activity_app_categories_longest", {**LEAST_ACTIVITY, "app_categories": ["a" * 30, "b-" * 14 + "9c"]})
    for name, value in (
        ("three", ["a", "b", "c"]), ("too_long", ["a" * 31]), ("upper", ["Chat"]), ("empty", [""]), ("dash", ["a-"]),
        ("number", [7]), ("text", "chat"), ("null", None), ("line_end", ["chat\n"]),
    ):
        case(f"refuse_activity_app_categories_{name}", {**LEAST_ACTIVITY, "app_categories": value}, "parse")
    case("refuse_activity_unknown_member", {**LEAST_ACTIVITY, "prompt": "hello"}, "parse")
    for name, value in (("null", None), ("list", []), ("text", "{}"), ("empty", {})):
        case(f"refuse_activity_{name}", value, "parse")

    client("activity_client_empty")
    client("refuse_activity_client_unknown_member", "parse", ip="203.0.113.9")
    for name, version in (("two", 2), ("float", 1.0), ("bool", True)):
        client(f"refuse_activity_client_v_{name}", "parse", v=version)
    for name, value in (("list", []), ("text", "tr-py")):
        case(f"refuse_activity_client_{name}", {**LEAST_ACTIVITY, "client": value}, "parse")
    for member in words:
        client(f"refuse_activity_client_{member}_unknown", "parse", **{member: "no-such-word"})
        client(f"refuse_activity_client_{member}_number", "parse", **{member: 1})
    for member, least, most in (
        ("timeout_ms", 1, 3_600_000), ("attempt", 0, 99), ("prev_elapsed_ms", 0, 3_600_000),
        ("since_first_ms", 0, 3_600_000),
    ):
        client(f"activity_client_{member}_least", **{member: least})
        client(f"activity_client_{member}_most", **{member: most})
        client(f"refuse_activity_client_{member}_too_little", "parse", **{member: least - 1})
        client(f"refuse_activity_client_{member}_too_much", "parse", **{member: most + 1})
        client(f"refuse_activity_client_{member}_float", "parse", **{member: float(least + 1)})
    for member in ("stream", "failover_used"):
        client(f"activity_client_{member}_yes", **{member: True})
        client(f"activity_client_{member}_no", **{member: False})
        client(f"refuse_activity_client_{member}_number", "parse", **{member: 1})
        client(f"refuse_activity_client_{member}_text", "parse", **{member: "true"})
    client("activity_client_sdk_version_longest", sdk_version="1234.1234.1234-" + "a" * 17)
    for name, value in (
        ("too_long", "1234.1234.1234-" + "a" * 18), ("two_parts", "1.2"), ("wide_part", "12345.1.1"),
        ("number", 1),
    ):
        client(f"refuse_activity_client_sdk_version_{name}", "parse", sdk_version=value)
    client("activity_client_runtime_longest", runtime="a" * 10 + "/" + "9" * 24)
    for name, value in (
        ("wide_name", "a" * 11 + "/1"), ("wide_version", "node/" + "1" * 25), ("no_version", "node/"),
        ("upper", "Node/1"), ("number", 1),
    ):
        client(f"refuse_activity_client_runtime_{name}", "parse", runtime=value)

    whole = {**good_body, "activity": WHOLE_ACTIVITY}
    for name, path, key in (
        ("body", (), "activity"), ("activity", ("activity",), "app"), ("client", ("activity", "client"), "sdk"),
    ):
        out.append(_record_case(
            f"refuse_activity_twice_in_{name}", _encode_duplicate_key(whole, path, key), rules, BASE_NOW,
            expect_refused="parse",
        ))
    out.append(_record_case(
        "refuse_activity_lone_surrogate", _encode_raw_member(whole, ("activity", "app"), b'"\\ud800"'), rules, BASE_NOW,
        expect_refused="parse",
    ))
    # It says nothing of the price: a settle that says it still has to be right.
    out.append(_record_case(
        "refuse_activity_wrong_price", _encode(_set_member(whole, ("terminal", "charge_micro"), 1)), rules, BASE_NOW,
        expect_refused="price",
    ))
    return out


def cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    add = out.append

    # 1. Every route and both streamed settings.
    for name, route, streamed in (
        ("route_chat_completions_plain", "chat.completions", False),
        ("route_chat_completions_streamed", "chat.completions", True),
        ("route_responses_plain", "responses", False),
        ("route_responses_streamed", "responses", True),
        ("route_decide_plain", "decide", False),
    ):
        body, _ = _build_good_parts(route_type=route, streamed=streamed)
        add(_record_case(name, _encode(body), _default_rules(decide=True), BASE_NOW))

    # Default observed {} and explicit service_tier="default", plus ticket time boundaries and async_eligible=false.
    body, _ = _build_good_parts(observed={})
    body["observed"] = {}
    add(_record_case("observed_defaults_empty_object", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(observed={"service_tier": "default"})
    add(_record_case("observed_service_tier_default", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(observed={"service_tier": None})
    add(_record_case("observed_service_tier_null", _encode(body), _default_rules(), BASE_NOW))

    # Optional raw_usage counters omitted alone and all three together.
    for name, raw in (
        (
            "raw_usage_omit_cache_read",
            {"input_tokens": 1000, "output_tokens": 200, "cache_creation_tokens": 100, "reasoning_tokens": 50},
        ),
        (
            "raw_usage_omit_cache_creation",
            {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 400, "reasoning_tokens": 50},
        ),
        (
            "raw_usage_omit_reasoning",
            {"input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 400, "cache_creation_tokens": 100},
        ),
        (
            "raw_usage_omit_all_optional",
            {"input_tokens": 1000, "output_tokens": 200},
        ),
    ):
        body, _ = _build_good_parts(raw_usage=raw)
        add(_record_case(name, _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(async_eligible=False)
    add(_record_case("ticket_async_eligible_false", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(iat=BASE_IAT, exp=BASE_EXP)
    add(_record_case("ticket_at_iat_boundary", _encode(body), _default_rules(), BASE_IAT))
    add(_record_case("ticket_at_exp_minus_one", _encode(body), _default_rules(), BASE_EXP - 1))

    # 2. Each prompt convention (direct and resold Anthropic relays, plus non-Anthropic on Bedrock).
    cache_raw = {
        "input_tokens": 1000,
        "output_tokens": 200,
        "cache_read_tokens": 600,
        "cache_creation_tokens": 100,
        "reasoning_tokens": 50,
    }
    for name, endpoint, provider, model in (
        ("convention_includes_cache_openai", "openai/billing-v1@openai/prepaid", "openai", "openai/billing-v1"),
        (
            "convention_includes_cache_bedrock_other",
            "amazon/billing-v1@amazon-bedrock/prepaid",
            "amazon-bedrock",
            "amazon/billing-v1",
        ),
        (
            "convention_excludes_cache_anthropic",
            "anthropic/billing-v1@anthropic/prepaid",
            "anthropic",
            "anthropic/billing-v1",
        ),
        (
            "convention_excludes_cache_bedrock_anthropic",
            "anthropic/billing-v1@amazon-bedrock/prepaid",
            "amazon-bedrock",
            "anthropic/billing-v1",
        ),
        (
            "convention_excludes_cache_vertex_anthropic",
            "anthropic/billing-v1@google-vertex/prepaid",
            "google-vertex",
            "anthropic/billing-v1",
        ),
    ):
        cand = _candidate(endpoint, provider, model, _rates(3_000_000, 300_000, 3_750_000, 15_000_000))
        body, _ = _build_good_parts(candidates=[cand], raw_usage=cache_raw)
        add(_record_case(name, _encode(body), _default_rules(), BASE_NOW))

    # Full crossing of prompt parts (uncached, cache_read, cache_creation) and
    # prompt convention (section 8.1: one expression reads a prompt's parts and
    # their total together).
    prompt_part_candidates = (
        (
            "includes",
            _candidate(
                "openai/billing-v1@openai/prepaid", "openai", "openai/billing-v1",
                _rates(3_000_000, 300_000, 3_750_000, 15_000_000),
            ),
        ),
        (
            "excludes",
            _candidate(
                "anthropic/billing-v1@anthropic/prepaid", "anthropic", "anthropic/billing-v1",
                _rates(3_000_000, 300_000, 3_750_000, 15_000_000),
            ),
        ),
    )
    for conv_name, cand in prompt_part_candidates:
        for u_flag, r_flag, c_flag in itertools.product((0, 1), repeat=3):
            uncached = 300 if u_flag else 0
            cache_read = 600 if r_flag else 0
            cache_create = 100 if c_flag else 0
            input_tokens = uncached + cache_read + cache_create if conv_name == "includes" else uncached
            raw = {
                "input_tokens": input_tokens,
                "output_tokens": 200,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_create,
                "reasoning_tokens": 0,
            }
            body, _ = _build_good_parts(candidates=[cand], raw_usage=raw)
            add(_record_case(
                f"prompt_parts_{conv_name}_u{u_flag}_r{r_flag}_c{c_flag}",
                _encode(body),
                _default_rules(),
                BASE_NOW,
            ))

    # 3. Tiers at, below and above a boundary, unbounded last tier, and bounded last-tier fallback.
    tiered_cand = _candidate(
        "openai/tiered-v1@openai/prepaid",
        "openai",
        "openai/tiered-v1",
        _rates(1_000_000, 500_000, 1_250_000, 2_000_000),
        tiers=[
            {"max_prompt_tokens": 1000, "rates": _rates(1_000_000, 500_000, 1_250_000, 2_000_000)},
            {"max_prompt_tokens": 5000, "rates": _rates(2_000_000, 1_000_000, 2_500_000, 4_000_000)},
            {"max_prompt_tokens": None, "rates": _rates(3_000_000, 1_500_000, 3_750_000, 6_000_000)},
        ],
    )
    for name, prompt_tokens in (
        ("tier_below_boundary", 999),
        ("tier_at_boundary", 1000),
        ("tier_above_boundary", 1001),
        ("tier_at_second_boundary", 5000),
        ("tier_unbounded_last", 5001),
    ):
        raw = {
            "input_tokens": prompt_tokens, "output_tokens": 100,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0,
        }
        body, _ = _build_good_parts(candidates=[tiered_cand], raw_usage=raw)
        add(_record_case(name, _encode(body), _default_rules(), BASE_NOW))

    bounded_fallback_cand = _candidate(
        "openai/bounded-v1@openai/prepaid",
        "openai",
        "openai/bounded-v1",
        _rates(1_000_000, 500_000, 1_250_000, 2_000_000),
        tiers=[
            {"max_prompt_tokens": 1000, "rates": _rates(1_000_000, 500_000, 1_250_000, 2_000_000)},
            {"max_prompt_tokens": 2000, "rates": _rates(4_000_000, 2_000_000, 5_000_000, 8_000_000)},
        ],
    )
    body, _ = _build_good_parts(
        candidates=[bounded_fallback_cand],
        raw_usage={"input_tokens": 3000, "output_tokens": 100,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    add(_record_case("tier_last_fallback", _encode(body), _default_rules(), BASE_NOW))

    # 4. Cache reads, cache creation and reasoning with half-up rounding.
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "deepseek/billing-v1@venice/prepaid", "venice", "deepseek/billing-v1",
            _rates(700_000, 700_000, 875_000, 1_100_000),
        )],
        raw_usage={
            "input_tokens": 1000, "output_tokens": 200,
            "cache_read_tokens": 600, "cache_creation_tokens": 100, "reasoning_tokens": 199,
        },
    )
    add(_record_case("cache_creation_half_up_and_reasoning", _encode(body), _default_rules(), BASE_NOW))

    # 5. A charge of 0 and the least charge of 1.
    body, _ = _build_good_parts(
        raw_usage={"input_tokens": 0, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    add(_record_case("charge_zero_no_tokens", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/free-v1@openai/prepaid", "openai", "openai/free-v1", _rates(0, 0, 0, 0),
        )],
        raw_usage={"input_tokens": 500, "output_tokens": 500,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    add(_record_case("charge_zero_free_rates", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/min-v1@openai/prepaid", "openai", "openai/min-v1", _rates(1, 0, 0, 0),
        )],
        raw_usage={"input_tokens": 1, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    add(_record_case("charge_minimum_one", _encode(body), _default_rules(), BASE_NOW))

    # Size class one across every usage counter.
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "anthropic/one-v1@anthropic/prepaid", "anthropic", "anthropic/one-v1",
            _rates(3_000_000, 300_000, 3_750_000, 15_000_000),
        )],
        raw_usage={
            "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 1, "cache_creation_tokens": 1, "reasoning_tokens": 1,
        },
    )
    add(_record_case("counts_size_one_excludes_cache", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(
        raw_usage={
            "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 1,
        },
    )
    add(_record_case("counts_size_one_includes_cache", _encode(body), _default_rules(), BASE_NOW))

    # 6. Numbers at the ends of 64 bits.
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/max-v1@openai/prepaid", "openai", "openai/max-v1", _rates(0, 0, 0, 0),
        )],
        raw_usage={
            "input_tokens": MAX_INT, "output_tokens": MAX_INT,
            "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": MAX_INT,
        },
        epoch=MAX_INT,
        iat=MAX_INT - 300,
        exp=MAX_INT,
    )
    add(_record_case(
        "int64_max_counts_epoch_and_times",
        _encode(body),
        _default_rules(epoch=MAX_INT),
        MAX_INT - 1,
    ))

    # Free candidate with input_tokens and cache_read_tokens both at 2^63-1 and
    # the other optional counters omitted.
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/free-max-cache@openai/prepaid", "openai", "openai/free-max-cache", _rates(0, 0, 0, 0),
        )],
        raw_usage={"input_tokens": MAX_INT, "output_tokens": 0, "cache_read_tokens": MAX_INT},
    )
    add(_record_case("int64_max_free_input_and_cache_read_omit_rest", _encode(body), _default_rules(), BASE_NOW))

    # Free candidate with cache_creation_tokens, output_tokens and reasoning_tokens at 2^63-1.
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/free-max-create@openai/prepaid", "openai", "openai/free-max-create", _rates(0, 0, 0, 0),
        )],
        raw_usage={
            "input_tokens": MAX_INT, "output_tokens": MAX_INT,
            "cache_creation_tokens": MAX_INT, "reasoning_tokens": MAX_INT,
        },
    )
    add(_record_case("int64_max_free_cache_creation_and_output_omit_read", _encode(body), _default_rules(), BASE_NOW))

    # Cache-exclusive total prompt exactly at 2^63-1 (boundary beside refuse_usage_sum_overflow).
    body, _ = _build_good_parts(
        candidates=[_candidate(
            "anthropic/max-sum@anthropic/prepaid", "anthropic", "anthropic/max-sum", _rates(0, 0, 0, 0),
        )],
        raw_usage={"input_tokens": MAX_INT - 1, "output_tokens": 0, "cache_read_tokens": 1},
    )
    add(_record_case("int64_max_excludes_cache_sum", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(
        candidates=[_candidate(
            "openai/maxrate-v1@openai/prepaid",
            "openai",
            "openai/maxrate-v1",
            _rates(MAX_INT - 500_000, MAX_INT, MAX_INT, 0),
        )],
        raw_usage={"input_tokens": 1, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
        iat=0,
        exp=1,
    )
    add(_record_case("int64_max_rate_and_min_times", _encode(body), _default_rules(), 0))

    # Exact identity length limits beside the over-limit refusal cases.
    ep_128 = "a" * 128
    body, _ = _build_good_parts(
        candidates=[_candidate(ep_128, "openai", "openai/billing-v1", _rates(1_000_000, 250_000, 1_250_000, 2_000_000))],
        selected_endpoint=ep_128,
    )
    add(_record_case("endpoint_at_128", _encode(body), _default_rules(), BASE_NOW))

    model_128 = "m" * 128
    body, _ = _build_good_parts(
        candidates=[_candidate("openai/m@openai/prepaid", "openai", model_128, _rates(1_000_000, 250_000, 1_250_000, 2_000_000))],
    )
    add(_record_case("model_at_128", _encode(body), _default_rules(), BASE_NOW))

    body, _ = _build_good_parts(workspace_id="w" * 64)
    add(_record_case("claim_workspace_at_64", _encode(body), _default_rules(), BASE_NOW))

    # 7. Several candidates with the selected one first, in the middle and last.
    multi = [
        _candidate("a/model-1@openai/prepaid", "openai", "a/model-1", _rates(1_000_000, 500_000, 1_250_000, 2_000_000)),
        _candidate(
            "m/model-2@anthropic/prepaid", "anthropic", "m/model-2", _rates(3_000_000, 300_000, 3_750_000, 15_000_000),
        ),
        _candidate("z/model-3@venice/prepaid", "venice", "z/model-3", _rates(700_000, 700_000, 875_000, 1_100_000)),
    ]
    for name, selected in (
        ("multi_candidate_first", "a/model-1@openai/prepaid"),
        ("multi_candidate_middle", "m/model-2@anthropic/prepaid"),
        ("multi_candidate_last", "z/model-3@venice/prepaid"),
    ):
        body, _ = _build_good_parts(candidates=multi, selected_endpoint=selected, raw_usage=cache_raw)
        add(_record_case(name, _encode(body), _default_rules(), BASE_NOW))

    # 8. Two keys with the ticket of each.
    two_keys = _default_rules(keys=[KEY_A, KEY_B])
    body_a, _ = _build_good_parts(signer_priv=PRIV_A, signer_key=KEY_A)
    add(_record_case("two_keys_first", _encode(body_a), two_keys, BASE_NOW))
    body_b, _ = _build_good_parts(signer_priv=PRIV_B, signer_key=KEY_B)
    add(_record_case("two_keys_second", _encode(body_b), two_keys, BASE_NOW))

    # 9. Refused cases, changed one named member at a time from a good body.
    good_body, good_claims = _build_good_parts()
    good_raw = _encode(good_body)
    good_rules = _default_rules()

    # 9a. Body shape refusals (parse).
    add(_record_case("refuse_body_truncated", good_raw[:-5], good_rules, BASE_NOW, expect_refused="parse"))
    add(_record_case("refuse_body_utf8_bom", b"\xef\xbb\xbf" + good_raw, good_rules, BASE_NOW, expect_refused="parse"))
    # Invalid UTF-8 and raw NUL inside a JSON string value so encoding/json
    # would not refuse the byte before UTF-8 validation.
    add(_record_case(
        "refuse_body_invalid_utf8",
        _encode_raw_member(good_body, ("settlement_ticket",), b'"a\xffb"'),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_raw_nul",
        _encode_raw_member(good_body, ("settlement_ticket",), b'"a\x00b"'),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_lone_surrogate",
        _encode_raw_member(good_body, ("settlement_ticket",), b'"\\ud800"'),
        good_rules, BASE_NOW, expect_refused="parse",
    ))

    add(_record_case(
        "refuse_body_missing_member",
        _encode(_del_member(good_body, ("observed",))),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_extra_member",
        _encode(_add_member(good_body, ("extra",), 1)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    # Older-wire outer fields refused by async-v1 (section 8.1 and section 4.3).
    for name, field, value in (
        ("refuse_body_older_wire_app", "app", "trusted-app"),
        ("refuse_body_older_wire_metadata", "metadata", {"k": "v"}),
        ("refuse_body_older_wire_client", "client", {"source": "sdk"}),
        ("refuse_body_older_wire_latency", "latency", 120),
        ("refuse_body_older_wire_gateway_request_id", "gateway_request_id", "rlog_0123456789abcdef0123456789abcdef"),
    ):
        add(_record_case(
            name,
            _encode(_add_member(good_body, (field,), value)),
            good_rules, BASE_NOW, expect_refused="parse",
        ))

    add(_record_case(
        "refuse_body_duplicate_outer_key",
        _encode_duplicate_key(good_body, (), "observed", {}),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_duplicate_inner_key",
        _encode_duplicate_key(good_body, ("raw_usage",), "input_tokens"),
        good_rules, BASE_NOW, expect_refused="parse",
    ))

    add(_record_case(
        "refuse_body_ticket_not_string",
        _encode(_set_member(good_body, ("settlement_ticket",), 123)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_ticket_null",
        _encode(_set_member(good_body, ("settlement_ticket",), None)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_ticket_missing",
        _encode(_del_member(good_body, ("settlement_ticket",))),
        good_rules, BASE_NOW, expect_refused="parse",
    ))

    add(_record_case(
        "refuse_body_float_in_raw_usage",
        _encode_raw_member(good_body, ("raw_usage", "input_tokens"), b"1000.0"),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_exponent_in_snapshot",
        _encode_raw_member(
            good_body,
            ("billing_snapshot", "candidates", 0, "rates", "input_micro_per_million"),
            b"1e6",
        ),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_bool_for_int",
        _encode(_set_member(good_body, ("raw_usage", "input_tokens"), True)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_int_for_bool",
        _encode(_set_member(good_body, ("terminal", "streamed"), 0)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_int_for_bool_observed",
        _encode(_set_member(good_body, ("observed", "streamed"), 0)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_negative_int",
        _encode(_set_member(good_body, ("raw_usage", "input_tokens"), -1)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_huge_int",
        _encode(_set_member(good_body, ("raw_usage", "input_tokens"), MAX_INT + 1)),
        good_rules, BASE_NOW, expect_refused="parse",
    ))

    add(_record_case(
        "refuse_body_unsorted_candidates",
        _encode(_set_member(good_body, ("billing_snapshot", "candidates"), [multi[1], multi[0]])),
        good_rules, BASE_NOW, expect_refused="parse",
    ))
    add(_record_case(
        "refuse_body_wrong_prompt_convention",
        _encode(_set_member(good_body, ("billing_snapshot", "candidates", 0, "prompt_convention"), "excludes_cache")),
        good_rules, BASE_NOW, expect_refused="parse",
    ))

    b = _set_member(_set_member(good_body, ("terminal", "route_type"), "decide"), ("terminal", "streamed"), True)
    add(_record_case("refuse_body_terminal_decide_streamed", _encode(b), good_rules, BASE_NOW, expect_refused="parse"))

    b = _set_member(_set_member(good_body, ("terminal", "terminal_kind"), "refund"), ("terminal", "charge_micro"), 1)
    add(_record_case("refuse_body_refund_nonzero_charge", _encode(b), good_rules, BASE_NOW, expect_refused="parse"))

    long_ep = "a" * 129
    long_body, _ = _build_good_parts(
        candidates=[_candidate(long_ep, "openai", "openai/billing-v1", _rates(1_000_000, 250_000, 1_250_000, 2_000_000))],
        selected_endpoint=long_ep,
    )
    add(_record_case("refuse_body_endpoint_over_128", _encode(long_body), good_rules, BASE_NOW, expect_refused="parse"))

    long_model = "m" * 129
    long_model_body, _ = _build_good_parts(
        candidates=[_candidate("openai/m@openai/prepaid", "openai", long_model, _rates(1_000_000, 250_000, 1_250_000, 2_000_000))],
    )
    add(_record_case("refuse_body_model_over_128", _encode(long_model_body), good_rules, BASE_NOW, expect_refused="parse"))

    # 9b. Ticket form refusals (ticket_form).
    def _with_ticket(ticket: str, *, base: dict[str, Any] = good_body) -> bytes:
        return _encode(_set_member(base, ("settlement_ticket",), ticket))

    h_part, p_part, s_part = good_body["settlement_ticket"].split(".")
    hdr_dict = {"alg": "EdDSA", "kid": KEY_A["kid"], "typ": TYP}
    hdr_bytes = detached_jws.canonical(hdr_dict)
    claims_bytes = detached_jws.canonical(good_claims)

    add(_record_case("refuse_ticket_two_parts", _with_ticket(h_part + "." + p_part), good_rules, BASE_NOW, expect_refused="ticket_form"))

    # Well-formed signed three-part tickets at 65,536 bytes (passes JWS checks,
    # refused later in ticket_claims for the extra member) and 65,537 bytes
    # (refused in ticket_form by the length check alone).
    body_65k, claims_65k = _build_good_parts(signer_priv=PRIV_65K, signer_key=KEY_65K)
    rules_65k = _default_rules(keys=[KEY_65K])
    base_extra_len = len(detached_jws.canonical(_add_member(claims_65k, ("extra",), "")))
    ticket_at_65536 = _sign_claims(
        PRIV_65K, KEY_65K, _add_member(claims_65k, ("extra",), "a" * (49012 - base_extra_len)),
    )
    ticket_over_65536 = _sign_claims(
        PRIV_65K, KEY_65K, _add_member(claims_65k, ("extra",), "a" * (49013 - base_extra_len)),
    )
    assert len(ticket_at_65536) == 65536 and ticket_at_65536.count(".") == 2
    assert len(ticket_over_65536) == 65537 and ticket_over_65536.count(".") == 2
    add(_record_case(
        "refuse_claim_ticket_at_65536",
        _with_ticket(ticket_at_65536, base=body_65k),
        rules_65k, BASE_NOW, expect_refused="ticket_claims",
    ))
    add(_record_case(
        "refuse_ticket_over_65536",
        _with_ticket(ticket_over_65536, base=body_65k),
        rules_65k, BASE_NOW, expect_refused="ticket_form",
    ))

    add(_record_case(
        "refuse_ticket_padded_header_b64",
        _with_ticket(h_part + "=" + "." + p_part + "." + s_part),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    noncanon_hdr = json.dumps(hdr_dict, sort_keys=True, separators=(", ", ": ")).encode("ascii")
    assert noncanon_hdr != hdr_bytes
    add(_record_case(
        "refuse_ticket_header_noncanonical",
        _with_ticket(_sign_raw(PRIV_A, noncanon_hdr, claims_bytes)),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_header_wrong_alg",
        _with_ticket(_sign_claims(PRIV_A, KEY_A, good_claims, header=_set_member(hdr_dict, ("alg",), "HS256"))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_header_wrong_typ",
        _with_ticket(_sign_claims(PRIV_A, KEY_A, good_claims, header=_set_member(hdr_dict, ("typ",), "tr-other-v1"))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_header_extra_field",
        _with_ticket(_sign_claims(PRIV_A, KEY_A, good_claims, header=_add_member(hdr_dict, ("x",), "y"))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_backslash",
        _with_ticket(_sign_raw(
            PRIV_A, hdr_bytes, _encode_raw_member(good_claims, ("billing_authority",), b'"loc\\u0061l"'),
        )),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_float",
        _with_ticket(_sign_raw(PRIV_A, hdr_bytes, _encode_raw_member(good_claims, ("epoch",), b"1.0"))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_duplicate_key",
        _with_ticket(_sign_raw(PRIV_A, hdr_bytes, _encode_duplicate_key(good_claims, (), "epoch"))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_not_object",
        _with_ticket(_sign_raw(PRIV_A, hdr_bytes, b"[]")),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_negative_int",
        _with_ticket(_sign_claims(PRIV_A, KEY_A, _set_member(good_claims, ("epoch",), -1))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    add(_record_case(
        "refuse_ticket_payload_huge_int",
        _with_ticket(_sign_claims(PRIV_A, KEY_A, _set_member(good_claims, ("epoch",), MAX_INT + 1))),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))
    # Non-canonical base64url trailing bits: len(hdr_bytes) % 3 == 2, so the last
    # base64url character has 2 unused low bits; flipping bit 0 changes the encoding
    # without changing the decoded bytes.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    noncanon_h = h_part[:-1] + alphabet[alphabet.index(h_part[-1]) ^ 1]
    assert base64.urlsafe_b64decode(noncanon_h + "=") == hdr_bytes
    add(_record_case(
        "refuse_ticket_noncanonical_b64",
        _with_ticket(noncanon_h + "." + p_part + "." + s_part),
        good_rules, BASE_NOW, expect_refused="ticket_form",
    ))

    # 9c. Ticket signature and key refusals (ticket_signature).
    sig_raw = bytearray(detached_jws.b64decode(s_part))
    sig_raw[0] ^= 0x01
    bad_sig_token = h_part + "." + p_part + "." + detached_jws.b64encode(bytes(sig_raw))
    add(_record_case("refuse_ticket_bad_signature", _with_ticket(bad_sig_token), good_rules, BASE_NOW, expect_refused="ticket_signature"))
    add(_record_case("refuse_ticket_unknown_kid", good_raw, _default_rules(keys=[KEY_B]), BASE_NOW, expect_refused="ticket_signature"))
    add(_record_case("refuse_ticket_duplicate_kid", good_raw, _default_rules(keys=[KEY_A, KEY_A]), BASE_NOW, expect_refused="ticket_signature"))
    impostor_key = {**KEY_A, "public_key": KEY_OTHER["public_key"]}
    add(_record_case("refuse_ticket_wrong_public_key", good_raw, _default_rules(keys=[impostor_key]), BASE_NOW, expect_refused="ticket_signature"))
    broken_key = {**KEY_A, "public_key": "not-valid-b64=="}
    add(_record_case("refuse_ticket_bad_public_key_encoding", good_raw, _default_rules(keys=[broken_key]), BASE_NOW, expect_refused="ticket_signature"))

    # 9d. Ticket claim refusals (ticket_claims); every altered claim set is re-signed.
    def _resigned(mutated_claims: dict[str, Any]) -> bytes:
        return _with_ticket(_sign_claims(PRIV_A, KEY_A, mutated_claims))

    add(_record_case("refuse_claim_missing", _resigned(_del_member(good_claims, ("reservation_id",))), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_extra", _resigned(_add_member(good_claims, ("extra",), 1)), good_rules, BASE_NOW, expect_refused="ticket_claims"))

    noncanon_claims = json.dumps(good_claims, sort_keys=True, separators=(", ", ": ")).encode("ascii")
    assert noncanon_claims != claims_bytes
    add(_record_case(
        "refuse_claim_noncanonical_spacing",
        _with_ticket(_sign_raw(PRIV_A, hdr_bytes, noncanon_claims)),
        good_rules, BASE_NOW, expect_refused="ticket_claims",
    ))

    add(_record_case("refuse_claim_wrong_type", _resigned(_set_member(good_claims, ("streamed",), 0)), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_bad_nonce_alphabet", _resigned(_set_member(good_claims, ("invocation_nonce",), "bad/nonce")), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    ws65_body = _set_member(
        _set_member(good_body, ("terminal", "workspace_id"), "w" * 65),
        ("settlement_ticket",),
        _sign_claims(PRIV_A, KEY_A, _set_member(good_claims, ("workspace_id",), "w" * 65)),
    )
    add(_record_case("refuse_claim_workspace_over_64", _encode(ws65_body), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_billing_authority", _resigned(_set_member(good_claims, ("billing_authority",), "remote")), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_settle_origin", _resigned(_set_member(good_claims, ("settle_origin",), "older")), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_snapshot_version", _resigned(_set_member(good_claims, ("snapshot_version",), 2)), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_bad_snapshot_hash", _resigned(_set_member(good_claims, ("snapshot_hash",), "G" * 64)), good_rules, BASE_NOW, expect_refused="ticket_claims"))

    c_decide_stream = _set_member(_set_member(good_claims, ("route_type",), "decide"), ("streamed",), True)
    add(_record_case("refuse_claim_decide_streamed", _resigned(c_decide_stream), good_rules, BASE_NOW, expect_refused="ticket_claims"))

    add(_record_case("refuse_claim_wrong_issuer", _resigned(_set_member(good_claims, ("iss",), "other-issuer")), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_future_iat", good_raw, good_rules, BASE_IAT - 1, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_zero_ttl", _resigned(_set_member(good_claims, ("exp",), good_claims["iat"])), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_ttl_over_300", _resigned(_set_member(good_claims, ("exp",), good_claims["iat"] + 301)), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_epoch_zero", _resigned(_set_member(good_claims, ("epoch",), 0)), good_rules, BASE_NOW, expect_refused="ticket_claims"))
    add(_record_case("refuse_claim_wrong_generation_id", _resigned(_set_member(good_claims, ("generation_id",), "gen-" + "0" * 32)), good_rules, BASE_NOW, expect_refused="ticket_claims"))

    # 9e. Ticket audience refusals (ticket_audience).
    c_other_aud = _set_member(good_claims, ("aud",), "other-audience")
    add(_record_case("refuse_audience_claim_wrong", _resigned(c_other_aud), good_rules, BASE_NOW, expect_refused="ticket_audience"))

    other_aud_key = {**KEY_A, "audience": "other-audience"}
    add(_record_case(
        "refuse_audience_key_and_claim_wrong",
        _resigned(c_other_aud),
        _default_rules(keys=[other_aud_key]),
        BASE_NOW,
        expect_refused="ticket_audience",
    ))
    add(_record_case(
        "refuse_audience_key_mismatch",
        good_raw,
        _default_rules(keys=[other_aud_key]),
        BASE_NOW,
        expect_refused="ticket_audience",
    ))

    # 9f. Refund refusal (refund).
    b = _set_member(_set_member(good_body, ("terminal", "terminal_kind"), "refund"), ("terminal", "charge_micro"), 0)
    add(_record_case("refuse_refund", _encode(b), good_rules, BASE_NOW, expect_refused="refund"))

    # 9g. Terminal and observed binding refusals (ticket_binding).
    binding_mutations: list[tuple[str, str, str, Any]] = [
        ("refuse_binding_authorization_id", "terminal", "authorization_id", "gwa-other"),
        ("refuse_binding_generation_id", "terminal", "generation_id", generation_id_for_authorization("gwa-other")),
        ("refuse_binding_workspace_id", "terminal", "workspace_id", "ws-other"),
        ("refuse_binding_key_id", "terminal", "key_id", "key-other"),
        ("refuse_binding_invocation_nonce", "terminal", "invocation_nonce", "nonce-other"),
        ("refuse_binding_journal_region", "terminal", "journal_region", "europe-west4"),
        ("refuse_binding_epoch", "terminal", "epoch", 2),
        ("refuse_binding_snapshot_hash", "terminal", "snapshot_hash", "0" * 64),
        ("refuse_binding_terminal_route_type", "terminal", "route_type", "responses"),
        ("refuse_binding_terminal_streamed", "terminal", "streamed", True),
        ("refuse_binding_observed_route_type", "observed", "route_type", "responses"),
        ("refuse_binding_observed_streamed", "observed", "streamed", True),
    ]
    for name, section, field, value in binding_mutations:
        add(_record_case(
            name,
            _encode(_set_member(good_body, (section, field), value)),
            good_rules, BASE_NOW, expect_refused="ticket_binding",
        ))

    # 9h. Snapshot hash refusal (snapshot_hash).
    add(_record_case(
        "refuse_snapshot_hash_mismatch",
        _encode(_set_member(
            good_body,
            ("billing_snapshot", "candidates", 0, "rates", "input_micro_per_million"),
            good_body["billing_snapshot"]["candidates"][0]["rates"]["input_micro_per_million"] + 1,
        )),
        good_rules, BASE_NOW, expect_refused="snapshot_hash",
    ))

    # 9i. Excluded cohort refusals (exclusion): cohort gates, then all sixteen
    # billing exclusion fields alone and in every pair (section 8.1).
    for name, field, value in (
        ("refuse_excluded_untyped", "typed", False),
        ("refuse_excluded_non_credits", "usage_type", "BYOK"),
        ("refuse_excluded_authority", "authority", "remote"),
        ("refuse_excluded_service_tier", "service_tier", "priority"),
    ):
        add(_record_case(
            name,
            _encode(_add_member(good_body, ("observed", field), value)),
            good_rules, BASE_NOW, expect_refused="exclusion",
        ))

    billing_exclusions: tuple[tuple[str, int | bool], ...] = (
        ("app_markup", 1),
        ("custom_markup", 1),
        ("receipt_fee", 1),
        ("request_fee", 1),
        ("custom_model", True),
        ("user_model", True),
        ("tool_cost", True),
        ("search_cost", True),
        ("image_cost", True),
        ("video_cost", True),
        ("partner", True),
        ("liberty", True),
        ("native_batch", True),
        ("fusion", True),
        ("polyphemus", True),
        ("private_tier_basis", True),
    )
    for field, value in billing_exclusions:
        add(_record_case(
            f"refuse_excluded_{field}",
            _encode(_add_member(good_body, ("observed", field), value)),
            good_rules, BASE_NOW, expect_refused="exclusion",
        ))
    for (field_a, val_a), (field_b, val_b) in itertools.combinations(billing_exclusions, 2):
        paired = _add_member(_add_member(good_body, ("observed", field_a), val_a), ("observed", field_b), val_b)
        add(_record_case(
            f"refuse_excluded_pair_{field_a}_and_{field_b}",
            _encode(paired),
            good_rules,
            BASE_NOW,
            expect_refused="exclusion",
        ))

    # 9j. Decide route while off (decide_off).
    decide_body, _ = _build_good_parts(route_type="decide", streamed=False)
    add(_record_case(
        "refuse_decide_off",
        _encode(decide_body),
        _default_rules(decide=False),
        BASE_NOW,
        expect_refused="decide_off",
    ))

    # 9k. Price refusals (price).
    add(_record_case(
        "refuse_price_mismatch",
        _encode(_set_member(good_body, ("terminal", "charge_micro"), good_body["terminal"]["charge_micro"] + 1)),
        good_rules, BASE_NOW, expect_refused="price",
    ))
    add(_record_case(
        "refuse_price_unknown_endpoint",
        _encode(_set_member(good_body, ("terminal", "selected_endpoint"), "openai/other@openai/prepaid")),
        good_rules, BASE_NOW, expect_refused="price",
    ))

    # Overflow in tokens * rate during pricing.
    # The terminal carries exact usage and exact-arithmetic charge so only the
    # multiplication overflow refuses it; the sibling carries the same input at
    # rate 0 (rate 1 still overflows MAX_INT + 500_000 in rounding) and is
    # accepted by both sides.
    mul_ovf_rate = 2
    mul_ovf_charge = (MAX_INT * mul_ovf_rate + 500_000) // 1_000_000
    overflow_cand = _candidate(
        "openai/overflow@openai/prepaid", "openai", "openai/overflow",
        _rates(mul_ovf_rate, 0, 0, 0),
    )
    overflow_body, _ = _build_good_parts(
        candidates=[overflow_cand],
        raw_usage={"input_tokens": 1, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    mul_ovf_body = _set_member(overflow_body, ("raw_usage", "input_tokens"), MAX_INT)
    mul_ovf_body = _set_member(mul_ovf_body, ("terminal", "usage", "uncached_input_tokens"), MAX_INT)
    mul_ovf_body = _set_member(mul_ovf_body, ("terminal", "usage", "total_prompt_tokens"), MAX_INT)
    mul_ovf_body = _set_member(mul_ovf_body, ("terminal", "charge_micro"), mul_ovf_charge)
    add(_record_case(
        "refuse_price_overflow",
        _encode(mul_ovf_body),
        good_rules, BASE_NOW, expect_refused="price",
    ))

    mul_ok_rate = 0
    mul_ok_charge = (MAX_INT * mul_ok_rate + 500_000) // 1_000_000
    mul_ok_cand = _candidate(
        "openai/overflow@openai/prepaid", "openai", "openai/overflow",
        _rates(mul_ok_rate, 0, 0, 0),
    )
    mul_ok_body, _ = _build_good_parts(
        candidates=[mul_ok_cand],
        raw_usage={"input_tokens": MAX_INT, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    assert mul_ok_body["terminal"]["charge_micro"] == mul_ok_charge
    add(_record_case(
        "price_no_overflow",
        _encode(mul_ok_body),
        good_rules, BASE_NOW,
    ))

    # Exact rounding-addition overflow boundary:
    # 1 * (MAX_INT - 500_000 + 1) fits in int64, then + 500_000 overflows by 1.
    # The terminal carries exact usage and exact-arithmetic charge so only the
    # overflow rejects it; the sibling one rate lower is accepted by both sides.
    round_ovf_rate = MAX_INT - 500_000 + 1
    round_ovf_charge = (1 * round_ovf_rate + 500_000) // 1_000_000
    round_cand = _candidate(
        "openai/roundovf@openai/prepaid", "openai", "openai/roundovf",
        _rates(round_ovf_rate, 0, 0, 0),
    )
    round_body, _ = _build_good_parts(
        candidates=[round_cand],
        raw_usage={"input_tokens": 0, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    round_ovf_body = _set_member(round_body, ("raw_usage", "input_tokens"), 1)
    round_ovf_body = _set_member(round_ovf_body, ("terminal", "usage", "uncached_input_tokens"), 1)
    round_ovf_body = _set_member(round_ovf_body, ("terminal", "usage", "total_prompt_tokens"), 1)
    round_ovf_body = _set_member(round_ovf_body, ("terminal", "charge_micro"), round_ovf_charge)
    add(_record_case(
        "refuse_price_rounding_overflow",
        _encode(round_ovf_body),
        good_rules, BASE_NOW, expect_refused="price",
    ))

    round_ok_rate = round_ovf_rate - 1
    round_ok_charge = (1 * round_ok_rate + 500_000) // 1_000_000
    round_ok_cand = _candidate(
        "openai/roundovf@openai/prepaid", "openai", "openai/roundovf",
        _rates(round_ok_rate, 0, 0, 0),
    )
    round_ok_body, _ = _build_good_parts(
        candidates=[round_ok_cand],
        raw_usage={"input_tokens": 1, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    assert round_ok_body["terminal"]["charge_micro"] == round_ok_charge
    add(_record_case(
        "price_rounding_no_overflow",
        _encode(round_ok_body),
        good_rules, BASE_NOW,
    ))

    # 9l. Usage refusals (usage).
    # Change reasoning_tokens only so charge_micro still equals the evaluated charge.
    add(_record_case(
        "refuse_usage_mismatch",
        _encode(_set_member(good_body, ("raw_usage", "reasoning_tokens"), 10)),
        good_rules, BASE_NOW, expect_refused="usage",
    ))
    add(_record_case(
        "refuse_usage_cache_exceeds_input",
        _encode(_set_member(good_body, ("raw_usage", "cache_read_tokens"), good_body["raw_usage"]["input_tokens"] + 1)),
        good_rules, BASE_NOW, expect_refused="usage",
    ))
    add(_record_case(
        "refuse_usage_reasoning_exceeds_output",
        _encode(_set_member(good_body, ("raw_usage", "reasoning_tokens"), good_body["raw_usage"]["output_tokens"] + 1)),
        good_rules, BASE_NOW, expect_refused="usage",
    ))

    excl_cand = _candidate(
        "anthropic/overflow@anthropic/prepaid", "anthropic", "anthropic/overflow", _rates(0, 0, 0, 0),
    )
    excl_body, _ = _build_good_parts(
        candidates=[excl_cand],
        raw_usage={"input_tokens": 1, "output_tokens": 0,
                   "cache_read_tokens": 0, "cache_creation_tokens": 0, "reasoning_tokens": 0},
    )
    excl_over = _set_member(_set_member(excl_body, ("raw_usage", "input_tokens"), MAX_INT), ("raw_usage", "cache_read_tokens"), 1)
    add(_record_case("refuse_usage_sum_overflow", _encode(excl_over), good_rules, BASE_NOW, expect_refused="usage"))

    # 9m. Expired ticket refusals (ticket_expired).
    add(_record_case("refuse_ticket_expired_exact", good_raw, good_rules, BASE_EXP, expect_refused="ticket_expired"))
    add(_record_case("refuse_ticket_expired_past", good_raw, good_rules, BASE_EXP + 10, expect_refused="ticket_expired"))

    # 9n. Epoch and journal region refusals (ticket_epoch, journal_region).
    add(_record_case(
        "refuse_ticket_wrong_epoch",
        good_raw,
        _default_rules(epoch=EPOCH + 1),
        BASE_NOW,
        expect_refused="ticket_epoch",
    ))
    add(_record_case(
        "refuse_ticket_wrong_journal_region",
        good_raw,
        _default_rules(journal_region="europe-west4"),
        BASE_NOW,
        expect_refused="journal_region",
    ))

    out.extend(_activity_cases(good_body, good_rules))
    return out


def render() -> str:
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
