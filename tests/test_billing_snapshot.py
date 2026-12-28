from __future__ import annotations

import copy
import hashlib
import json
from collections import UserDict, UserList
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from trusted_router import billing_snapshot as billing
from trusted_router.catalog_data import ModelEndpoint
from trusted_router.pricing import PriceTier

FIXTURE = Path(__file__).parent / "fixtures/async_settlement/billing_v1.json"
FIXTURE_SHA256 = "4aedf13e4ba30b4d1f0767f829e790c37ce3f957a39c15d1eb6aff8c8734fd81"
DATA = json.loads(FIXTURE.read_bytes())
BASE_CASES = DATA["cases"]
BASE_RULES = json.loads(FIXTURE.with_suffix(".rules.json").read_bytes())
# billing_v1.json and billing_v1.rules.json stay byte-identical: other release
# pins hold their bytes. The all-providers supplement names the base vectors
# and mutation rules that asserted the retired adapter list, which the
# contract no longer holds, and adds the vectors and rules for every provider.
# The contract's vectors are the base's without those names, then its own.
SUPPLEMENT = FIXTURE.with_name("billing_v1_providers.json")
SUPPLEMENT_SHA256 = "b74f40c3c079569e63bc8d296ca2a9953e9b09b5b2a5b6eb24b1cf85a2df45f4"
SUPPLEMENT_DATA = json.loads(SUPPLEMENT.read_bytes())
# Repeated here, never read back from the file alone.
SUPERSEDED_CASES = (
    "unknown_adapter", "custom_model_identity", "candidate_provider_literal", "model_provider_prefix",
)
SUPERSEDED_RULES = (
    "candidate_provider_literal", "model_provider_prefix", "candidate_provider_required",
    "candidate_provider_nonnull",
)
ALL_CASES = [
    case for case in BASE_CASES if case["name"] not in SUPPLEMENT_DATA["superseded_cases"]
] + SUPPLEMENT_DATA["cases"]
RULES = [
    rule for rule in BASE_RULES if rule["name"] not in SUPPLEMENT_DATA["superseded_rules"]
] + SUPPLEMENT_DATA["rules"]
# The evaluation vectors also drive real settlement differentials.
CASES = [case for case in ALL_CASES if "operation" not in case]


class FixtureCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    snapshot: dict[str, Any]  # Negative vectors deliberately contain invalid snapshots.
    raw_usage: dict[str, Any]
    expected_normalized_usage: billing.NormalizedUsage | None
    selected_endpoint: str
    expected_charge_micro: billing.UInt | None
    expected_exclusion: Literal[
        "invalid_snapshot", "invalid_context", "invalid_usage", "arithmetic_overflow",
        "malformed_usage", "unsupported_endpoint", "untyped", "non_credits",
        "settlement_authority", "unsupported_route", "service_tier", "app_markup",
        "custom_markup", "receipt_fee", "request_fee", "custom_model", "user_model",
        "tool_cost", "search_cost", "image_cost", "video_cost", "partner", "liberty",
        "native_batch", "fusion", "polyphemus", "private_tier_basis",
    ] | None
    expected_terminal_envelope_hash: billing.Digest | None
    context: dict[str, Any]
    phase: Literal["requested", "observed"]
    reservation_estimate_micro: int | None = None
    catalog_action: str | None = None
    freeze_cache_rate: int | None = None


class ValidationCase(BaseModel):
    """Literal inputs, including malformed wire values; never derive expectations."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "oneOf": [
            {"required": ["input"], "not": {"required": ["raw_json_hex"]}},
            {
                "required": ["raw_json_hex"], "not": {"required": ["input"]},
                "properties": {
                    "raw_json_hex": {"type": "string"},
                    "operation": {"enum": [
                        "snapshot_json", "envelope_json", "acceptance_json",
                        "eligibility_json", "model_json",
                    ]},
                },
            },
        ],
    })
    name: str
    operation: Literal[
        "snapshot_json", "envelope_json", "acceptance_json", "eligibility_json", "model_json",
        "model", "envelope", "acceptance", "type", "field", "checked", "builder",
    ]
    input: Any = None
    raw_json_hex: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{2})*$")
    model: Literal[
        "Frozen", "Eligibility", "Rates", "Tier", "Candidate", "BillingSnapshot",
        "RawUsage", "NormalizedUsage", "Evaluation", "TerminalEnvelope", "AcceptanceOutcome",
        "UInt", "Identity", "Digest", "SettlementMode",
    ] | None = None
    field: str | None = None
    snapshot: dict[str, Any] | None = None
    expected_error: Literal[
        "invalid_snapshot", "invalid_context", "invalid_usage", "invalid_envelope",
        "invalid_acceptance", "invalid_evaluation", "invalid_type", "invalid_builder",
        "snapshot_hash_mismatch", "charge_mismatch", "unsupported_endpoint", "arithmetic_overflow",
        "string_type", "invalid_encoding", "invalid_string",
    ] | None
    expected_hash: str | None = None
    expected_canonical_ascii: str | None = None
    evaluated_usage: dict[str, Any] | None = None

    @model_validator(mode="after")
    def one_input(self) -> ValidationCase:
        if ("input" in self.model_fields_set) == ("raw_json_hex" in self.model_fields_set):
            raise ValueError("exactly one of input and raw_json_hex is required")
        if "raw_json_hex" in self.model_fields_set:
            if self.raw_json_hex is None or not self.operation.endswith("_json"):
                raise ValueError("raw_json_hex requires a JSON parse operation")
        return self


class FixtureSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fixture_version: Literal[1]
    envelope_identity: dict[str, Any]
    cases: list[FixtureCase | ValidationCase]


class SupplementRule(BaseModel):
    """One mutation control, as billing_v1.rules.json's entries are."""

    model_config = ConfigDict(extra="forbid")
    name: str
    rule: str
    cases: list[str] = Field(min_length=1)
    old: str
    new: str
    scope: str | None = None
    failure: Literal["rejected_positive", "value", "error_code"] | None = None
    positive_cases: list[str] | None = None


class SupplementSchema(BaseModel):
    """billing_v1_providers.json. Its cases use the base's envelope identity."""

    model_config = ConfigDict(extra="forbid")
    fixture_version: Literal[1]
    base_fixture_sha256: billing.Digest
    base_rules_sha256: billing.Digest
    superseded_cases: list[str]
    superseded_rules: list[str]
    cases: list[FixtureCase | ValidationCase]
    rules: list[SupplementRule]


def check_validation_case(case: dict[str, Any]) -> None:
    def validate() -> Any:
        operation = case["operation"]
        payload = bytes.fromhex(case["raw_json_hex"]) if "raw_json_hex" in case else case["input"]
        if operation == "snapshot_json":
            return billing.parse_snapshot(payload)
        if operation == "envelope_json":
            return billing.parse_envelope(payload)
        if operation == "acceptance_json":
            return billing.parse_acceptance(payload)
        if operation == "eligibility_json":
            return billing.parse_eligibility(payload)
        if operation == "model_json":
            return getattr(billing, case["model"]).model_validate_json(payload)
        if operation == "envelope":
            snapshot = billing.BillingSnapshot.model_validate(case["snapshot"])
            envelope = billing.TerminalEnvelope.model_validate(payload)
            if "evaluated_usage" in case:
                # An explicit fixture fault at the evaluator boundary, not a wire field.
                result = billing.Evaluation(usage=case["evaluated_usage"], charge_micro=payload["charge_micro"])
                with patch.object(billing, "evaluate", return_value=result):
                    billing.validate_envelope(snapshot, envelope)
            else:
                billing.validate_envelope(snapshot, envelope)
            return envelope
        if operation == "acceptance":
            return billing.AcceptanceOutcome.model_validate(payload)
        if operation == "type":
            return TypeAdapter(getattr(billing, case["model"])).validate_python(payload)
        if operation == "field":
            field = getattr(billing, case["model"]).model_fields[case["field"]]
            return TypeAdapter(field.rebuild_annotation()).validate_python(payload)
        if operation == "checked":
            return billing.checked(payload)
        if operation == "builder":
            # ModelEndpoint is a dataclass; preserve raw values without coercion.
            endpoint = endpoint_from_candidate(payload["candidate"])
            endpoint = replace(endpoint, **payload.get("endpoint_overrides", {}))
            return billing.build_snapshot([endpoint], billing.Eligibility())
        return getattr(billing, case["model"]).model_validate(payload)

    error = case["expected_error"]
    if error == "string_type":
        with pytest.raises(ValidationError) as caught:
            validate()
        errors = caught.value.errors()
        assert [item["type"] for item in errors] == ["string_type"]
        location = () if case["operation"] == "field" else (case["field"],)
        assert errors[0]["loc"] == location
        return
    if error is not None:
        # Stable wire categories for model errors, exact reasons for semantic checks.
        exact = error in ("invalid_encoding", "invalid_string")
        match = None if error.startswith("invalid_") and not exact else f"^{error}$"
        with pytest.raises(ValueError, match=match):
            validate()
    else:
        result = validate()
        if case.get("expected_canonical_ascii") is not None:
            assert billing.canonical_bytes(result) == case["expected_canonical_ascii"].encode("ascii")
        if case.get("expected_hash") is not None:
            assert billing.canonical_hash(result) == case["expected_hash"]


def check_case(case: dict[str, Any]) -> None:
    if "operation" in case:
        check_validation_case(case)
        return
    error = case["expected_exclusion"]
    if error == "invalid_snapshot":
        with pytest.raises(ValueError):
            billing.parse_snapshot(json.dumps(case["snapshot"]))
        return
    snapshot = billing.parse_snapshot(json.dumps(case["snapshot"]))
    if error == "invalid_context":
        with pytest.raises(ValidationError):
            billing.Eligibility.model_validate(case["context"])
        return
    context = billing.Eligibility.model_validate(case["context"])
    if case["phase"] == "requested":
        with pytest.raises(ValueError, match=error):
            billing.build_snapshot([endpoint_from_candidate(case["snapshot"]["candidates"][0])], context)
        return
    if error == "invalid_usage":
        with pytest.raises(ValueError):
            billing.RawUsage.model_validate(case["raw_usage"])
        return
    raw = billing.RawUsage.model_validate(case["raw_usage"])
    if error:
        with pytest.raises(ValueError, match=error):
            billing.evaluate(snapshot, case["selected_endpoint"], raw, context)
        return
    result = billing.evaluate(snapshot, case["selected_endpoint"], raw, context)
    assert result.charge_micro == case["expected_charge_micro"]
    assert result.usage.model_dump() == case["expected_normalized_usage"]
    envelope = billing.TerminalEnvelope.model_validate({
        **DATA["envelope_identity"], "selected_endpoint": case["selected_endpoint"],
        "snapshot_hash": billing.canonical_hash(snapshot), "usage": result.usage,
        "charge_micro": result.charge_micro,
        "route_type": context.route_type, "streamed": context.streamed,
    })
    billing.validate_envelope(snapshot, envelope)
    assert billing.canonical_hash(envelope) == case["expected_terminal_envelope_hash"]
    assert billing.parse_snapshot(billing.canonical_bytes(snapshot)) == snapshot


@pytest.mark.parametrize("case", ALL_CASES, ids=lambda case: case["name"])
def test_literal_golden(case: dict[str, Any]) -> None:
    check_case(case)


def test_fixture_schema_and_pin() -> None:
    FixtureSchema.model_validate(DATA)
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert FIXTURE.read_bytes() == (
        json.dumps(DATA, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    ).encode("ascii")
    # Reconstruct the exact Round 2 file, including object order and whitespace.
    original = dict(DATA, cases=BASE_CASES[:102])
    original_bytes = (json.dumps(original, indent=2, ensure_ascii=True) + "\n").encode("ascii")
    assert hashlib.sha256(original_bytes).hexdigest() == "aeb630a2d33eb60ff1a349a382f074a1a1e031c40bff2e79ccc5c6b11b338d4b"
    # Round 4 only appends: preserve all 717 Round 3 cases byte-for-byte.
    round3 = dict(DATA, cases=BASE_CASES[:717])
    round3_bytes = (json.dumps(round3, indent=2, ensure_ascii=True) + "\n").encode("ascii")
    assert hashlib.sha256(round3_bytes).hexdigest() == "949e7eab8be042cb3d8044c0ba087ff0c9e98c96c7894e2f0c3ebd27b2db185b"
    # Round 5 only appends: preserve all 727 Round 4 cases byte-for-byte.
    round4 = dict(DATA, cases=BASE_CASES[:727])
    round4_bytes = (json.dumps(round4, indent=2, ensure_ascii=True) + "\n").encode("ascii")
    assert hashlib.sha256(round4_bytes).hexdigest() == "a748ef09cfbd6bdfb2f84fb0b4a05af7030e6a1a6c69e2a54cf20a096bfcef4b"
    assert len({c["name"] for c in BASE_CASES}) == len(BASE_CASES) == 759
    assert len({c["name"] for c in ALL_CASES}) == len(ALL_CASES)
    assert json.loads(FIXTURE.with_suffix(".schema.json").read_bytes()) == FixtureSchema.model_json_schema()
    for case in CASES:
        accepted = case["expected_exclusion"] is None
        assert accepted == (case["expected_charge_micro"] is not None)
        assert accepted == (case["expected_normalized_usage"] is not None)
        assert accepted == (case["expected_terminal_envelope_hash"] is not None)


def test_supplement_schema_pin_and_supersession() -> None:
    raw = SUPPLEMENT.read_bytes()
    SupplementSchema.model_validate(SUPPLEMENT_DATA)
    assert hashlib.sha256(raw).hexdigest() == SUPPLEMENT_SHA256
    assert raw == (
        json.dumps(SUPPLEMENT_DATA, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    ).encode("ascii")
    assert json.loads(SUPPLEMENT.with_suffix(".schema.json").read_bytes()) == SupplementSchema.model_json_schema()
    # It names the exact base files it supplements; neither has changed.
    assert SUPPLEMENT_DATA["base_fixture_sha256"] == FIXTURE_SHA256
    assert SUPPLEMENT_DATA["base_rules_sha256"] == hashlib.sha256(
        FIXTURE.with_suffix(".rules.json").read_bytes()).hexdigest()
    assert tuple(SUPPLEMENT_DATA["superseded_cases"]) == SUPERSEDED_CASES
    assert tuple(SUPPLEMENT_DATA["superseded_rules"]) == SUPERSEDED_RULES
    base = {case["name"]: case for case in BASE_CASES}
    added = [case["name"] for case in SUPPLEMENT_DATA["cases"]]
    assert set(SUPERSEDED_CASES) <= set(base) and not set(added) & set(base)
    assert len(ALL_CASES) == 759 - len(SUPERSEDED_CASES) + len(added) == 779
    # A superseded vector is one whose only assertion was that the snapshot
    # refuses a candidate for its provider or its model's publisher, and whose
    # exact input the contract now accepts. Nothing else leaves the base.
    for name in SUPERSEDED_CASES:
        case = base[name]
        if "operation" in case:
            assert (case["operation"], case["model"], case["expected_error"]) == (
                "model", "Candidate", "invalid_snapshot")
            billing.Candidate.model_validate(case["input"])
        else:
            assert case["expected_exclusion"] == "invalid_snapshot"
            billing.parse_snapshot(json.dumps(case["snapshot"]))
    # A superseded rule is one whose source edit no longer has its text.
    assert billing.__file__ is not None
    source = Path(billing.__file__).read_text()
    rules = {rule["name"]: rule for rule in BASE_RULES}
    assert len(rules) == len(BASE_RULES) == 374 and set(SUPERSEDED_RULES) <= set(rules)
    for name in SUPERSEDED_RULES:
        assert rules[name]["old"] not in source, name
    assert len({rule["name"] for rule in RULES}) == len(RULES) == 374 - len(SUPERSEDED_RULES) + len(
        SUPPLEMENT_DATA["rules"]) == 388
    # Every base rule that stays still names vectors that stay.
    kept = {case["name"] for case in ALL_CASES}
    for rule in RULES:
        assert set(rule["cases"] + (rule.get("positive_cases") or [])) <= kept, rule["name"]


def endpoint_from_candidate(candidate: dict[str, Any], *, cached: Any = "frozen") -> ModelEndpoint:
    base = candidate["rates"]
    tiers = candidate["tiers"] or [{"max_prompt_tokens": None, "rates": base}]
    return ModelEndpoint(
        id=candidate["endpoint_id"], model_id=candidate["model_id"],
        provider=candidate["provider"], usage_type=candidate["usage_type"],
        prompt_price_microdollars_per_million_tokens=base["input_micro_per_million"],
        completion_price_microdollars_per_million_tokens=base["output_micro_per_million"],
        request_price_microdollars=candidate["request_fee_micro"],
        price_tiers=tuple(PriceTier(
            t["max_prompt_tokens"], t["rates"]["input_micro_per_million"],
            t["rates"]["output_micro_per_million"],
            t["rates"]["cached_input_micro_per_million"] if cached == "frozen" else cached,
        ) for t in tiers),
    )


@pytest.mark.parametrize("case", [c for c in CASES if "freeze_cache_rate" in c], ids=lambda c: c["name"])
def test_freeze_resolves_missing_vs_explicit_cache(case: dict[str, Any]) -> None:
    endpoint = endpoint_from_candidate(case["snapshot"]["candidates"][0], cached=case["freeze_cache_rate"])
    frozen = billing.build_snapshot([endpoint], billing.Eligibility())
    assert frozen.model_dump(mode="json") == case["snapshot"]
    assert billing.evaluate(frozen, endpoint.id, billing.RawUsage(**case["raw_usage"]),
                            billing.Eligibility()).charge_micro == case["expected_charge_micro"]


class _PastTheRawChecks(Exception):
    pass


def _build_accepts_raw_prices(endpoint: ModelEndpoint) -> bool:
    """Whether build_snapshot gets past its raw price checks: its next step,
    endpoint_pricing_candidate, is replaced by a sentinel, so a refusal for any
    later reason (request fee, tier order) cannot answer for them."""
    def past(_endpoint: Any) -> Any:
        raise _PastTheRawChecks

    with patch.object(billing, "endpoint_pricing_candidate", past):
        try:
            billing.build_snapshot([endpoint], billing.Eligibility())
        except _PastTheRawChecks:
            return True
        except ValidationError:
            return False
    raise AssertionError("build_snapshot returned without pricing the endpoint")


def _raw_counterexamples() -> list[tuple[str, ModelEndpoint, bool]]:
    base = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    tier = base.price_tiers[0]
    return [
        ("the fixture endpoint", base, True),
        # The design review's counterexample: endpoint_pricing_candidate
        # publishes 0, build_snapshot refuses the float.
        ("a request price of 0.5", replace(base, request_price_microdollars=0.5), False),
        ("an integral float request price", replace(base, request_price_microdollars=1.0), False),
        ("a boolean request price", replace(base, request_price_microdollars=True), False),
        ("a string prompt price", replace(base, prompt_price_microdollars_per_million_tokens="1"), False),
        ("a negative prompt price", replace(base, prompt_price_microdollars_per_million_tokens=-1), False),
        ("a completion price past int64",
         replace(base, completion_price_microdollars_per_million_tokens=billing.MAX_INT + 1), False),
        ("a completion price at int64's maximum",
         replace(base, completion_price_microdollars_per_million_tokens=billing.MAX_INT), True),
        ("a float tier prompt rate", replace(base, price_tiers=(
            replace(tier, prompt_price_microdollars_per_million_tokens=1.5),)), False),
        ("a float tier completion rate", replace(base, price_tiers=(
            replace(tier, completion_price_microdollars_per_million_tokens=2.5),)), False),
        ("a float tier cached rate", replace(base, price_tiers=(
            replace(tier, prompt_cached_price_microdollars_per_million_tokens=0.5),)), False),
        ("a float tier bound", replace(base, price_tiers=(
            replace(tier, max_prompt_tokens=100.5), replace(tier, max_prompt_tokens=None))), False),
        ("a negative tier bound", replace(base, price_tiers=(
            replace(tier, max_prompt_tokens=-1), replace(tier, max_prompt_tokens=None))), False),
        ("an absent tier cached rate", replace(base, price_tiers=(
            replace(tier, prompt_cached_price_microdollars_per_million_tokens=None),)), True),
        ("no tiers", replace(base, price_tiers=()), True),
    ]


def test_raw_prices_valid_is_total() -> None:
    """A shape the raw checks cannot walk is a refusal, not an exception:
    build_snapshot keeps raising what it raised, raw_prices_valid answers
    false (tests/test_async_settle_ticket.py's fixture with no tier tuple)."""
    base = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    for name, endpoint, error in (
        ("no tier tuple", replace(base, price_tiers=None), TypeError),
        ("a tier without rates", replace(base, price_tiers=(object(),)), AttributeError),
    ):
        assert billing.raw_prices_valid(endpoint) is False, name
        with pytest.raises(error):
            billing.build_snapshot([endpoint], billing.Eligibility())


@pytest.mark.parametrize(("name", "endpoint", "valid"), _raw_counterexamples(),
                         ids=[c[0] for c in _raw_counterexamples()])
def test_raw_prices_valid_is_build_snapshots_raw_check(name: str, endpoint: ModelEndpoint, valid: bool) -> None:
    assert billing.raw_prices_valid(endpoint) is valid, name
    assert _build_accepts_raw_prices(endpoint) is valid, name
    if not valid:
        # Unpatched, build_snapshot still refuses exactly as before.
        with pytest.raises(ValidationError):
            billing.build_snapshot([endpoint], billing.Eligibility())


def test_the_half_microdollar_request_price_publishes_as_zero() -> None:
    """Why the routing snapshot needs billing_valid: its price coerces."""
    from trusted_router.stage_d import endpoint_pricing_candidate

    base = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    half = replace(base, request_price_microdollars=0.5)
    assert endpoint_pricing_candidate(half) == endpoint_pricing_candidate(replace(base, request_price_microdollars=0))
    assert billing.raw_prices_valid(replace(base, request_price_microdollars=0)) is True
    assert billing.raw_prices_valid(half) is False


def test_the_shape_check_names_exactly_what_the_raw_checks_read() -> None:
    """_raw_price_shape's lists are the attributes _require_raw_prices reads,
    and real fields: a misspelling in either fails here, not as a silent
    false on every endpoint."""
    from dataclasses import fields

    class Recording:
        def __init__(self, target: Any, seen: list[str]) -> None:
            self._target, self._seen = target, seen

        def __getattr__(self, name: str) -> Any:
            self._seen.append(name)
            value = getattr(self._target, name)
            if name == "price_tiers":
                return tuple(Recording(tier, tier_seen) for tier in value)
            return value

    endpoint_seen: list[str] = []
    tier_seen: list[str] = []
    base = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    assert base.price_tiers
    billing._require_raw_prices(Recording(base, endpoint_seen))
    assert set(endpoint_seen) == {*billing.RAW_ENDPOINT_PRICE_FIELDS, "price_tiers"}
    assert set(tier_seen) == set(billing.RAW_TIER_PRICE_FIELDS)
    assert set(billing.RAW_ENDPOINT_PRICE_FIELDS) <= {f.name for f in fields(ModelEndpoint)}
    assert set(billing.RAW_TIER_PRICE_FIELDS) <= {f.name for f in fields(PriceTier)}


def test_a_defect_in_the_raw_checks_propagates() -> None:
    """Only the ValidationError the checks raise on purpose is a refusal: a
    programming error inside them is not turned into a false."""
    base = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    assert billing.raw_prices_valid(base) is True  # positive control

    class Broken:
        def validate_python(self, value: Any) -> Any:
            raise KeyError("a defect in the checker")

    # The checker is the module's one strict UInt adapter (_RAW_PRICE).
    with patch.object(billing, "_RAW_PRICE", Broken()), pytest.raises(KeyError):
        billing.raw_prices_valid(base)

    def misspelled(endpoint: Any) -> None:
        TypeAdapter(billing.UInt).validate_python(endpoint.request_price_microdollar)

    with patch.object(billing, "_require_raw_prices", misspelled), pytest.raises(AttributeError):
        billing.raw_prices_valid(base)


@pytest.mark.live_catalog
def test_raw_prices_valid_matches_build_snapshot_on_every_live_endpoint() -> None:
    from trusted_router.catalog import effective_endpoint
    from trusted_router.catalog_registry import CATALOG_RESOLVED_AT, MODEL_ENDPOINTS

    endpoints = list(MODEL_ENDPOINTS.values())
    assert len(endpoints) > 1_000
    accepted = 0
    for endpoint in endpoints:
        for candidate in (endpoint, effective_endpoint(endpoint, at=CATALOG_RESOLVED_AT)):
            valid = billing.raw_prices_valid(candidate)
            assert valid is _build_accepts_raw_prices(candidate), candidate.id
            accepted += valid
    assert accepted > 0


def test_builder_copies_and_sorts_and_freezes() -> None:
    first = endpoint_from_candidate(CASES[4]["snapshot"]["candidates"][0])
    second = endpoint_from_candidate(CASES[5]["snapshot"]["candidates"][0])
    endpoints = [first, second]
    snapshot = billing.build_snapshot(endpoints, billing.Eligibility())
    before = billing.canonical_bytes(snapshot)
    endpoints.clear()  # Removal of catalog objects cannot affect an admitted snapshot.
    assert billing.canonical_bytes(snapshot) == before
    with pytest.raises(ValidationError):
        snapshot.candidates[0].rates.input_micro_per_million = 999
    with pytest.raises(ValueError, match="unique"):
        billing.build_snapshot([first, first], billing.Eligibility())
    with pytest.raises(ValueError):
        billing.build_snapshot([], billing.Eligibility())


@pytest.mark.parametrize("raw", [b'{}', b'[]', b'null', b'\xff'])
def test_bad_json(raw: bytes) -> None:
    with pytest.raises(ValueError):
        billing.parse_snapshot(raw)


@pytest.mark.parametrize("mutation,reason", [
    ({"tiers": [
        {"max_prompt_tokens": maximum, "rates": CASES[4]["snapshot"]["candidates"][0]["rates"]}
        for maximum in (None, 1)
    ]}, "unbounded tier must be last"),
    ({"prompt_convention": "excludes_cache"}, "unsupported prompt convention"),
    ({"unknown_fee": 1}, "Extra inputs are not permitted"),
])
def test_candidate_rejects_unsupported_semantics(mutation: dict[str, Any], reason: str) -> None:
    data = copy.deepcopy(CASES[4]["snapshot"])
    data["candidates"][0].update(mutation)
    with pytest.raises(ValueError, match=reason):
        billing.parse_snapshot(json.dumps(data))


def test_envelope_binding_and_refund() -> None:
    case = CASES[4]
    snapshot = billing.parse_snapshot(json.dumps(case["snapshot"]))
    payload = dict(DATA["envelope_identity"], selected_endpoint=case["selected_endpoint"],
                   snapshot_hash=billing.canonical_hash(snapshot),
                   usage=case["expected_normalized_usage"], charge_micro=13)
    for changes, reason in [({"snapshot_hash": "0" * 64}, "snapshot_hash"),
                            ({"charge_micro": 12}, "charge_mismatch"),
                            ({"selected_endpoint": "absent"}, "unsupported_endpoint")]:
        with pytest.raises(ValueError, match=reason):
            billing.validate_envelope(snapshot, billing.TerminalEnvelope(**dict(payload, **changes)))
    with pytest.raises(ValueError):
        billing.TerminalEnvelope(**dict(payload, terminal_kind="refund"))
    refund = billing.TerminalEnvelope(**dict(payload, terminal_kind="refund", charge_micro=0))
    billing.validate_envelope(snapshot, refund)
    assert billing.canonical_hash(refund) != case["expected_terminal_envelope_hash"]
    with pytest.raises(ValidationError):
        refund.usage.output_tokens = 999


def test_typed_acceptance_outcomes() -> None:
    for status in billing.AcceptanceStatus:
        durable = status in (billing.AcceptanceStatus.ACCEPTED, billing.AcceptanceStatus.DUPLICATE)
        kwargs = {"payload_hash": "a" * 64, "settlement_status": "pending"} if durable else {}
        assert billing.AcceptanceOutcome(status=status, **kwargs).status == status
        with pytest.raises(ValueError):
            billing.AcceptanceOutcome(status=status, **({} if durable else {
                "payload_hash": "a" * 64, "settlement_status": "pending",
            }))


@pytest.mark.parametrize("field,value", [
    ("authorization_id", "another-auth"), ("generation_id", "another-generation"),
    ("workspace_id", "another-workspace"), ("key_id", "another-key"),
    ("invocation_nonce", "another-nonce"), ("journal_region", "europe-west4"),
    ("epoch", 2), ("route_type", "responses"), ("streamed", True),
])
def test_envelope_hash_binds_identity_and_accounting_metadata(field: str, value: Any) -> None:
    case = CASES[4]
    snapshot = billing.parse_snapshot(json.dumps(case["snapshot"]))
    payload = dict(DATA["envelope_identity"], selected_endpoint=case["selected_endpoint"],
                   snapshot_hash=billing.canonical_hash(snapshot),
                   usage=case["expected_normalized_usage"], charge_micro=13)
    payload[field] = value
    changed = billing.TerminalEnvelope.model_validate(payload)
    assert billing.canonical_hash(changed) != case["expected_terminal_envelope_hash"]


JSON_MODELS = [
    model for model in vars(billing).values()
    if isinstance(model, type) and issubclass(model, billing.Frozen)
]


@pytest.mark.parametrize("model", JSON_MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize("raw,error", [
    (b'\xef\xbb\xbf{}', "invalid_encoding"),
    ('{}', None),
    (b'{\x00}\x00', "invalid_encoding"),
    (b'\x00{\x00}', "invalid_encoding"),
    (b'{\x00\x00\x00}\x00\x00\x00', "invalid_encoding"),
    (b'\x00\x00\x00{\x00\x00\x00}', "invalid_encoding"),
    (b'{"unknown":"\xff"}', "invalid_encoding"),
    ('{"unknown":[{"value":"\\ud800"}]}', "invalid_string"),
    ('{"unknown":[{"\\udfff":true}]}', "invalid_string"),
])
def test_all_dto_json_entry_points(model: type[billing.Frozen], raw: bytes | str, error: str | None) -> None:
    if error is not None:
        with pytest.raises(ValueError, match=f"^{error}$"):
            model.model_validate_json(raw)
    else:
        # JSON mode still enforces each DTO's required fields, defaults and types.
        try:
            expected = model.model_validate({})
        except ValidationError:
            with pytest.raises(ValidationError):
                model.model_validate_json(raw)
        else:
            assert model.model_validate_json(raw) == expected


def test_json_wrapper_roundtrips() -> None:
    case = next(case for case in CASES if case["name"] == "openai_cache")
    snapshot = billing.BillingSnapshot.model_validate(case["snapshot"])
    envelope = billing.TerminalEnvelope.model_validate(dict(
        DATA["envelope_identity"], selected_endpoint=case["selected_endpoint"],
        snapshot_hash=billing.canonical_hash(snapshot), usage=case["expected_normalized_usage"],
        charge_micro=case["expected_charge_micro"],
    ))
    for parser, value in [
        (billing.parse_snapshot, snapshot), (billing.parse_envelope, envelope),
        (billing.parse_acceptance, billing.AcceptanceOutcome(status="invalid")),
        (billing.parse_eligibility, billing.Eligibility()),
    ]:
        encoded = billing.canonical_bytes(value)
        assert parser(encoded) == value
        assert parser(encoded.decode("utf-8")) == value
        duplicate = encoded[:-1] + b',' + encoded[1:]
        with pytest.raises(ValueError, match="duplicate JSON key"):
            parser(duplicate)


@pytest.mark.parametrize("value", ["\ud800", "\udfff", {"nested": ["\ud800"]}, {"\udfff": 1}])
def test_python_model_inputs_reject_surrogates(value: Any) -> None:
    with pytest.raises(ValueError, match="invalid_string"):
        billing.Eligibility.model_validate({"usage_type": value})


@pytest.mark.parametrize("mapping", [MappingProxyType, UserDict])
@pytest.mark.parametrize("location", ["value", "key", "nested_value", "nested_key"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_python_mapping_inputs_reject_surrogates(
    mapping: Any, location: str, surrogate: str,
) -> None:
    value = mapping({surrogate: "Credits"} if location.endswith("key")
                    else {"usage_type": surrogate})
    if location.startswith("nested"):
        value = mapping({"unknown": [mapping({"deeper": (value,)})]})
    with pytest.raises(ValueError, match="invalid_string"):
        billing.Eligibility.model_validate(value)


@pytest.mark.parametrize("location", ["value", "key"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_python_sequence_inputs_reject_surrogates(location: str, surrogate: str) -> None:
    value = {surrogate: True} if location == "key" else surrogate
    with pytest.raises(ValueError, match="invalid_string"):
        billing.Eligibility.model_validate({"unknown": UserList([UserList([value])])})


@pytest.mark.parametrize("mapping", [MappingProxyType, UserDict])
def test_python_mapping_inputs_roundtrip(mapping: Any) -> None:
    value = billing.Eligibility.model_validate(mapping({"usage_type": "Credits😀"}))
    assert billing.parse_eligibility(billing.canonical_bytes(value)) == value


@pytest.mark.parametrize("entry", ["dto", "adapter", "container", "frozen_container"])
@pytest.mark.parametrize("surrogate", ["\ud800", "\udfff"])
def test_python_attribute_inputs_reject_surrogates(entry: str, surrogate: str) -> None:
    # Define containers here so mutation controls bind the current DTO schema.
    class Container(BaseModel):
        eligibility: billing.Eligibility

    class FrozenContainer(billing.Frozen):
        eligibility: billing.Eligibility

    value = SimpleNamespace(usage_type=surrogate)
    with pytest.raises(ValueError, match="invalid_string"):
        if entry == "dto":
            billing.Eligibility.model_validate(value, from_attributes=True)
        elif entry == "adapter":
            TypeAdapter(billing.Eligibility).validate_python(value, from_attributes=True)
        elif entry == "container":
            Container.model_validate(SimpleNamespace(eligibility=value), from_attributes=True)
        else:
            FrozenContainer.model_validate(SimpleNamespace(eligibility=value), from_attributes=True)


@pytest.mark.parametrize("location", ["model", "tuple", "list", "dict_key", "dict_value"])
def test_after_validator_walks_all_field_values(location: str) -> None:
    class PlainModel(BaseModel):
        value: str

    class Fields(billing.Frozen):
        model: PlainModel
        tuple_values: tuple[str, ...]
        list_values: list[str]
        dict_values: dict[str, str]

    value = SimpleNamespace(
        model=PlainModel(value="\ud800" if location == "model" else "scalar😀"),
        tuple_values=("\ud800" if location == "tuple" else "scalar😀",),
        list_values=["\ud800" if location == "list" else "scalar😀"],
        dict_values={"\ud800" if location == "dict_key" else "key":
                     "\ud800" if location == "dict_value" else "scalar😀"},
    )
    with pytest.raises(ValueError, match="invalid_string"):
        Fields.model_validate(value, from_attributes=True)


def test_python_attribute_inputs_roundtrip() -> None:
    for validate in (billing.Eligibility.model_validate,
                     TypeAdapter(billing.Eligibility).validate_python):
        value = validate(SimpleNamespace(usage_type="Credits😀"), from_attributes=True)
        assert billing.parse_eligibility(billing.canonical_bytes(value)) == value


def dto_roundtrip_values() -> dict[str, billing.Frozen]:
    case = next(case for case in CASES if case["name"] == "openai_cache")
    snapshot = billing.BillingSnapshot.model_validate(case["snapshot"])
    usage = billing.NormalizedUsage.model_validate(case["expected_normalized_usage"])
    candidate = snapshot.candidates[0]
    return {
        "Frozen": billing.Frozen(),
        "Eligibility": billing.Eligibility(usage_type="Credits😀"),
        "Rates": candidate.rates,
        "Tier": billing.Tier(max_prompt_tokens=None, rates=candidate.rates),
        "Candidate": candidate,
        "BillingSnapshot": snapshot,
        "RawUsage": billing.RawUsage.model_validate(case["raw_usage"]),
        "NormalizedUsage": usage,
        "Evaluation": billing.Evaluation(usage=usage, charge_micro=case["expected_charge_micro"]),
        "TerminalEnvelope": billing.TerminalEnvelope.model_validate(dict(
            DATA["envelope_identity"], selected_endpoint=case["selected_endpoint"],
            snapshot_hash=billing.canonical_hash(snapshot), usage=usage,
            charge_micro=case["expected_charge_micro"],
        )),
        "AcceptanceOutcome": billing.AcceptanceOutcome(status="invalid"),
        "AcceptanceOutcome_accepted": billing.AcceptanceOutcome(
            status="accepted", payload_hash="a" * 64, settlement_status="pending",
        ),
    }


@pytest.mark.parametrize("name", [model.__name__ for model in JSON_MODELS]
                         + ["AcceptanceOutcome_accepted"])
@pytest.mark.parametrize("strict", [None, True])
@pytest.mark.parametrize("as_bytes", [False, True])
def test_dto_json_strict_roundtrips(name: str, strict: bool | None, as_bytes: bool) -> None:
    value = dto_roundtrip_values()[name]
    encoded = billing.canonical_bytes(value)
    raw = encoded if as_bytes else encoded.decode("utf-8")
    parsed = type(value).model_validate_json(raw, strict=strict)
    assert parsed == value
    assert billing.canonical_bytes(parsed) == encoded


@pytest.mark.parametrize("name,field", [("Candidate", "tiers"), ("BillingSnapshot", "candidates")])
def test_python_strict_validation_still_rejects_arrays(name: str, field: str) -> None:
    value = dto_roundtrip_values()[name]
    data = value.model_dump()
    data[field] = list(data[field])
    with pytest.raises(ValidationError) as exc:
        type(value).model_validate(data, strict=True)
    assert [(error["loc"], error["type"]) for error in exc.value.errors()] == [((field,), "tuple_type")]


@pytest.mark.parametrize("changes", [
    {}, {"input": "{}", "raw_json_hex": "7b7d"},
    {"raw_json_hex": None}, {"raw_json_hex": "0"}, {"raw_json_hex": "zz"},
    {"operation": "model", "raw_json_hex": "7b7d"},
])
def test_fixture_wire_input_branch_is_exclusive(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ValidationCase.model_validate({
            "name": "bad_input_branch", "operation": "snapshot_json", "expected_error": None,
            **changes,
        })
