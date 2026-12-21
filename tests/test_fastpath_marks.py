"""Which leased authorizations are marked for the lease's auditor
(docs/design/fast-admission-terminals.md section 4.1; services/fastpath_marks):
the rule, the settings that move it, and the column that keeps a row's mark.
tests/test_edge_policy_publish.py holds the published members, and
tests/test_fastpath_authorize_vectors.py the rows that an authorize writes."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from types import SimpleNamespace
from typing import Any

import pytest
from google.cloud.spanner_v1 import param_types

from scripts.fastpath import edge_policy_vectors
from tests.fakes.spanner import make_fake_store
from tests.test_settle_outbox_drain import _seed_credit
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_marks, fastpath_shares
from trusted_router.stage_d import canonical_pricing_snapshot, endpoint_pricing_document
from trusted_router.storage_gcp_request_records import (
    gateway_authorization_insert_statement,
    merge_authorization_typed_columns,
    read_gateway_authorization,
)
from trusted_router.storage_models import GatewayAuthorization
from trusted_router.types import UsageType

WORKSPACE, OTHER = "ws-marks-1", "ws-marks-2"
LEASE_ID = "AbCdEfGhIjKlMnOpQrSt0_"
NOW = dt.datetime(2026, 12, 19, 2, 0, tzinfo=dt.UTC)
MODEL = "fixture-lab/model-v1"
ENDPOINT = f"{MODEL}@fixture-provider/prepaid"
PRICES = canonical_pricing_snapshot(endpoint_pricing_document([SimpleNamespace(
    id=ENDPOINT, provider="fixture-provider", prompt_price_microdollars_per_million_tokens=1_000,
    completion_price_microdollars_per_million_tokens=2_000, request_price_microdollars=0)]))


STREAMED: dict[str, Any] = {"stage_d_reason": "ok", "stage_d_prompt_tokens": 8, "stage_d_max_output_tokens": 64}


def _settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test", "fastpath_full_record": True, "fastpath_marked_settles": True,
        "fastpath_settle_followups": True, "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}", "fastpath_settle_mark_workspaces": WORKSPACE,
        "fastpath_settle_mark_percent": 0,
    }
    return Settings(_env_file=None, **{**options, **changes})


def _authorization(number: int = 0, **changes: Any) -> GatewayAuthorization:
    facts: dict[str, Any] = {
        "id": f"gwa-{number:032x}", "workspace_id": WORKSPACE, "key_hash": "kh-marks", "model_id": MODEL,
        "provider": "fixture-provider", "usage_type": UsageType.CREDITS, "estimated_microdollars": 1_000,
        "credit_reservation_id": f"res-{number:032x}", "endpoint_id": ENDPOINT,
        "candidate_model_ids": [MODEL], "candidate_endpoint_ids": [ENDPOINT], "stage_d_boot_kid": "boot-marks",
        "pricing_snapshot": PRICES, "fastpath_end_of_life": "2026-12-19T06:00:00Z", **STREAMED,
    }
    return GatewayAuthorization(**{**facts, **changes})


def _first_of_share(zero: bool) -> int:
    return next(n for n in range(1000) if fastpath_shares.held_back(f"gwa-{n:032x}", 8) is zero)


def test_a_stream_that_froze_its_prices_is_marked() -> None:
    marked = _first_of_share(zero=False)
    assert fastpath_marks.lease_mark(_settings(), _authorization(marked)) == "settle"
    assert fastpath_marks.lease_mark(
        _settings(fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=100), _authorization(marked),
    ) == "settle"


@pytest.mark.parametrize("changes", [
    {"workspace_id": OTHER},
    {"pricing_snapshot": None},
    # Those that freeze prices for another reason than a stream's.
    *({"stage_d_reason": reason} for reason in (
        "abliterate_estimated_usage", "speech_token_usage", "transcription_token_usage", "fetch_request_fee",
        "not_streaming", None)),
    {"id": f"gwa-{_first_of_share(zero=True):032x}"},
], ids=str)
def test_any_other_is_not(changes: dict[str, Any]) -> None:
    assert fastpath_marks.lease_mark(_settings(), _authorization(_first_of_share(zero=False), **changes)) is None


@pytest.mark.parametrize("changes", [
    # A fee on top of the tokens, which the full record has no place for.
    {"receipt_fee_basis_points": 1200},
    # What a caller may ask, and no column holds.
    {"stage_d_max_output_tokens": 2**63}, {"stage_d_prompt_tokens": 2**63}, {"estimated_microdollars": 2**63},
    {"stage_d_max_output_tokens": 0}, {"idempotency_key": "tr-native-batch:1"}, {"stage_d_boot_kid": None},
], ids=str)
def test_one_whose_row_no_read_would_take_is_not_marked(changes: dict[str, Any]) -> None:
    marked = _first_of_share(zero=False)
    assert fastpath_marks.lease_mark(_settings(), _authorization(marked, stage_d_max_output_tokens=2**63 - 1)) == "settle"
    assert fastpath_marks.lease_mark(_settings(), _authorization(marked, **changes)) is None


@pytest.mark.parametrize("marks", [True, False])
@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("changes", [{}, {"stage_d_reason": "not_streaming"}, {"receipt_fee_basis_points": 1200}], ids=str)
def test_the_hundredth_is_what_would_be_marked_but_for_its_id(marks: bool, held: bool, changes: dict[str, Any]) -> None:
    """A size's gate counts its settles (leased_wire): each is one that the mark's
    own rule leaves for its id alone, and no row is both."""
    settings = _settings() if marks else _settings(fastpath_settle_mark_workspaces="")
    row = _authorization(_first_of_share(zero=held), **changes)
    mark = fastpath_marks.lease_mark(settings, row)
    assert (mark == "settle") is (marks and not held and not changes)
    assert fastpath_marks.held_back_of(settings, row) is (marks and held and not changes)
    # A row keeps the mark that it was admitted with: one that has it is the auditor's,
    # whatever its id is said to be by then.
    assert not fastpath_marks.held_back_of(settings, dataclasses.replace(row, lease_mark="settle"))


def test_a_share_is_a_hundredth_and_each_step_has_its_own() -> None:
    assert fastpath_shares.STEP_SETTLES == 8 and fastpath_shares.STEP_ANSWERS == 11
    ids = [f"gwa-{n:032x}" for n in range(10_000)]
    settles = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_SETTLES)}
    later = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_ANSWERS)}
    assert 60 < len(settles) < 140 and 60 < len(later) < 140
    assert len(settles & later) < 10
    assert {fastpath_shares.share(i, fastpath_shares.STEP_SETTLES) for i in ids} == set(range(100))
    assert {fastpath_shares.share(i, fastpath_shares.STEP_ANSWERS) for i in ids} == set(range(100))


def test_the_percent_only_grows_who_is_marked() -> None:
    """A workspace marked at ten percent is still marked at a hundred, so a step
    up takes none back."""
    ids = [f"ws-{n}" for n in range(500)]
    marked = [
        {w for w in ids if fastpath_shares.marks_settles_of(w, workspaces=frozenset(), percent=percent)}
        for percent in (0, 1, 10, 50, 100)]
    assert all(a < b for a, b in zip(marked, marked[1:], strict=False))
    assert not marked[0] and marked[-1] == set(ids)


def test_the_percent_only_grows_who_is_answered() -> None:
    """Step 11's percent grows monotonically and picks a different subset than step 8."""
    ids = [f"ws-{n}" for n in range(500)]
    answered = [
        {w for w in ids if fastpath_shares.answers_settles_of(w, workspaces=frozenset(), percent=percent)}
        for percent in (0, 1, 10, 50, 100)]
    assert all(a < b for a, b in zip(answered, answered[1:], strict=False))
    assert not answered[0] and answered[-1] == set(ids)
    marked_ten = {w for w in ids if fastpath_shares.marks_settles_of(w, workspaces=frozenset(), percent=10)}
    assert answered[2] != marked_ten


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_full_record": False}, "require fastpath_full_record"),
    ({"fastpath_marked_settles": False}, "require fastpath_marked_settles"),
    ({"fastpath_full_record": False, "fastpath_settle_mark_workspaces": ""}, "require fastpath_full_record"),
    ({"fastpath_marked_settles": False, "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 1},
     "require fastpath_marked_settles"),
    ({"fastpath_settle_followups": False}, "require fastpath_settle_followups"),
    ({"fastpath_settle_followups": False, "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 1},
     "require fastpath_settle_followups"),
    ({"fastpath_settle_mark_workspaces": "ws-elsewhere"}, "one the pilot covers"),
    ({"client_events_synthetic_workspace_ids": [WORKSPACE]}, "covers no probe's workspace"),
    ({"async_settle_shadow_workspaces": WORKSPACE}, "not one async settle shadows"),
    # One that a list of marks does not name, and a percent may take.
    ({"client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 1,
      "client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_pilot_exclude": OTHER}, "none it excludes"),
    ({"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": "",
      "client_events_synthetic_workspace_ids": ["ws-probe"]}, "covers no probe's workspace"),
    ({"fastpath_settle_mark_workspaces": "not an id"}, "invalid fast path settle mark"),
    ({"fastpath_settle_mark_workspaces": ",".join(f"ws-{n}" for n in range(33))}, "invalid fast path settle mark"),
    ({"fastpath_settle_mark_percent": 101}, "less than or equal to 100"),
    ({"fastpath_settle_mark_percent": -1}, "greater than or equal to 0"),
])
def test_settings_that_cannot_hold_do_not_start(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _settings(**changes)


def test_the_settle_drains_worker_takes_the_marks_without_the_pilots_lists() -> None:
    """The worker admits nothing. It has the marks of the routers' revision, which
    passed the pilot's checks, to count whose settle was left with Python, and no
    pilot's list to hold them to (scripts/deploy/settle_drain_config.py)."""
    worker: dict[str, Any] = {
        "service_surface": "settle-drain", "fastpath_pilot_enabled": False, "fastpath_pilot_workspaces": ""}
    settings = _settings(**worker)
    assert settings.fastpath_marks_settles_of(WORKSPACE) and not settings.fastpath_marks_settles_of(OTHER)
    assert not settings.fastpath_covers(WORKSPACE)
    held, kept = _authorization(_first_of_share(True)), _authorization(_first_of_share(False))
    assert fastpath_marks.held_back_of(settings, held) and not fastpath_marks.held_back_of(settings, kept)
    assert _settings(**worker, fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=100
                     ).fastpath_marks_settles_of(OTHER)
    # Every other check is the worker's too, and no other surface is let off.
    with pytest.raises(ValueError, match="require fastpath_marked_settles"):
        _settings(**worker, fastpath_marked_settles=False)
    with pytest.raises(ValueError, match="invalid fast path settle mark"):
        _settings(**worker, fastpath_settle_mark_workspaces="not an id")
    for surface in ("combined", "internal", "public"):
        with pytest.raises(ValueError, match="one the pilot covers"):
            _settings(**{**worker, "service_surface": surface})


@pytest.mark.parametrize("changes", [
    {"idempotency_key": 5}, {"idempotency_fingerprint": b"f"}, {"credit_reservation_id": 7}, {"key_hash": None},
    {"estimated_microdollars": "1000"}, {"estimated_microdollars": True}, {"workspace_id": 3},
])
def test_a_row_whose_columns_no_admission_wrote_says_none(changes: dict[str, Any]) -> None:
    """A stored row with a column of another type fails nothing where rows are
    named: it says no admission, marked or not. What a front door makes of
    that beside an envelope is its own (frontdoor.go, open), and is not said
    here."""
    from trusted_router.services import fastpath_settle

    whole = _authorization(idempotency_key="k")
    said = fastpath_settle.row_of(whole, every=True)
    assert said is not None and len(said["Admission"]) == 64 and said["Unmarked"] is True
    odd = _authorization(**{"idempotency_key": "k", **changes})
    assert fastpath_settle.row_of(odd, every=False) is None
    assert fastpath_settle.row_of(odd, every=True) == {"Admission": "", "Unmarked": True}
    marked = _authorization(
        **{"idempotency_key": "k", "lease_mark": fastpath_marks.SETTLES, "lease_id": LEASE_ID, **changes})
    assert fastpath_settle.row_of(marked, every=False) == {
        "Admission": "", "Lease": LEASE_ID, "EndOfLife": "2026-12-19T06:00:00Z"}


def test_a_probe_that_the_pilot_leaves_out_may_be_named_beside_marks() -> None:
    probe: dict[str, Any] = {"client_events_synthetic_workspace_ids": ["ws-probe"]}
    assert _settings(**probe)
    everyone = {"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": ""}
    assert not _settings(**probe, **everyone, fastpath_pilot_exclude="ws-probe").fastpath_covers("ws-probe")
    # And a pilot that marks none covers whom it will.
    none = {"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 0}
    assert _settings(**none, client_events_synthetic_workspace_ids=[WORKSPACE]).fastpath_covers(WORKSPACE)


def test_the_settings_mark_none_unless_told(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("WORKSPACES", "PERCENT"):
        monkeypatch.delenv(f"TR_FASTPATH_SETTLE_MARK_{name}", raising=False)
    settings = Settings(_env_file=None, environment="test")
    assert not settings.fastpath_settle_mark_workspace_ids and settings.fastpath_settle_mark_percent == 0
    assert not any(settings.fastpath_marks_settles_of(w) for w in edge_policy_vectors.MARKS_ASKED)
    assert _settings(fastpath_settle_mark_workspaces=f" {OTHER} ,{WORKSPACE},, ").fastpath_settle_mark_workspace_ids \
        == {WORKSPACE, OTHER}


def test_the_mark_is_in_the_column_and_in_the_payload() -> None:
    marked = _authorization(lease_mark="settle")
    sql, params, types = gateway_authorization_insert_statement(
        param_types, marked, created_at=NOW, lease_id=LEASE_ID)
    assert "lease_id, lease_mark" in sql and "@lease_id, @lease_mark" in sql
    assert (params["lease_id"], params["lease_mark"], types["lease_mark"]) == (LEASE_ID, "settle", param_types.STRING)
    # A row with no mark has the same payload but for it, and its column is NULL.
    _, unmarked, _ = gateway_authorization_insert_statement(
        param_types, dataclasses.replace(marked, lease_mark=None), created_at=NOW, lease_id=LEASE_ID)
    assert json.loads(params["payload"]) == {**json.loads(unmarked["payload"]), "lease_mark": "settle"}
    assert "lease_mark" not in json.loads(unmarked["payload"]) and unmarked["lease_mark"] is None
    # What is read is the column's.
    assert "lease_mark" not in merge_authorization_typed_columns({"lease_mark": "settle"}, {"lease_mark": None})
    assert merge_authorization_typed_columns({}, {"lease_mark": "settle"})["lease_mark"] == "settle"


def test_a_row_with_no_lease_is_not_written_with_a_mark() -> None:
    with pytest.raises(ValueError, match="no lease id has no mark"):
        gateway_authorization_insert_statement(param_types, _authorization(lease_mark="settle"), created_at=NOW)


@pytest.mark.parametrize("mark", ["settle", None])
def test_the_row_keeps_the_mark_it_was_admitted_with(mark: str | None) -> None:
    """Whatever the settings say by then: the store asks once, for a leased row
    only, and a retry of the request reads the first one's mark and asks nothing."""
    store, database = make_fake_store(
        request_record_write_mode="typed", generation_records_enabled=True, analytics_outbox_enabled=True)
    workspace = store.create_workspace(owner_user_id="owner-marks", name="marks")
    _raw, key = store.create_api_key(workspace_id=workspace.id, name="marks", creator_user_id="owner-marks")
    _seed_credit(store, workspace.id, 1_000_000)
    database.fastpath_leases[LEASE_ID] = {
        "workspace_id": workspace.id, "state": "open", "retire_at": None, "admit_floor": None}
    asked: list[str] = []

    def authorize(answer: str | None, number: int, key_of: str = "marks-key", **leased: Any) -> Any:
        def ask(authorization: GatewayAuthorization) -> str | None:
            asked.append(authorization.id)
            return answer

        return store.authorize_gateway_typed(
            workspace_id=workspace.id, key_hash=key.hash, authorization_id=f"gwa-{number:032x}", estimate=1_000,
            has_credit_candidate=True, reservation_usage_type="Credits", model_id=MODEL, provider="fixture-provider",
            requested_model_id=MODEL, candidate_model_ids=[MODEL], region="us-central1", endpoint_id=ENDPOINT,
            candidate_endpoint_ids=[ENDPOINT], idempotency_key=key_of, idempotency_fingerprint="f" * 64,
            skip_key_limit=True, stage_d_boot_kid="boot-marks", pricing_snapshot=PRICES, fastpath_mark=ask, **STREAMED, **leased,
        )

    leased = {"fastpath_envelope": "ENVELOPE", "fastpath_end_of_life": "2026-12-19T06:00:00Z",
              "fastpath_lease_id": LEASE_ID}
    _, first = authorize(mark, 1, **leased)
    assert first.lease_mark == mark and asked == [first.id]
    assert database.gateway_authorizations[first.id]["lease_mark"] == mark
    _, again = authorize("settle" if mark is None else None, 2, **leased)
    assert again.id == first.id and again.lease_mark == mark
    # The lease is told beside the mark that names it, and only there.
    assert first.lease_id == again.lease_id == (LEASE_ID if mark else None)
    assert asked == [first.id]
    with database.snapshot() as reader:
        read = read_gateway_authorization(reader, param_types, first.id)
    assert read is not None and read.lease_mark == mark
    # A lease whose id the front door did not tell, and no lease at all.
    for number, admitted in ((3, {**leased, "fastpath_lease_id": None}), (4, {})):
        _, row = authorize("settle", number, key_of=f"marks-key-{number}", **admitted)
        assert row.id == f"gwa-{number:032x}" and row.lease_mark is None and asked == [first.id]
        assert (row.fastpath_envelope is None) is (number == 4)


@pytest.mark.parametrize("marked", [False, True])
def test_a_router_names_every_row_once_it_answers_marked_settles(monkeypatch: pytest.MonkeyPatch, marked: bool) -> None:
    """A front door from before marks refuses a call that names one."""
    monkeypatch.setattr(gateway, "_fastpath_client", None)
    monkeypatch.setattr(gateway, "STORE", SimpleNamespace(_database=object()))
    changes = {} if marked else {"fastpath_settle_mark_workspaces": "", "fastpath_marked_settles": False}
    client = gateway._fastpath_front_door(_settings(**changes))
    assert client is not None and client.names_every_row is marked


def _edge_settle_settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "async_settle_enabled": True,
        "async_settle_protection": True,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}",
        "fastpath_edge_settles": True,
        "fastpath_edge_settle_workspaces": WORKSPACE,
        "fastpath_edge_settle_percent": 0,
    }
    return Settings(_env_file=None, **{**options, **changes})


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_edge_settles": False}, "require fastpath_edge_settles"),
    ({"fastpath_edge_settles": False, "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 1},
     "require fastpath_edge_settles"),
    ({"fastpath_marked_settles": False, "fastpath_edge_settle_workspaces": ""}, "require fastpath_marked_settles"),
    ({"async_settle_enabled": False, "fastpath_edge_settle_workspaces": ""}, "require async_settle_admission_enabled"),
    ({"async_settle_enabled": False, "async_settle_protection": False, "fastpath_edge_settle_workspaces": ""},
     "require async_settle_admission_enabled"),
    ({"fastpath_edge_settle_workspaces": "ws-elsewhere"}, "one the pilot covers"),
    ({"async_settle_shadow_workspaces": WORKSPACE}, "not one async settle shadows"),
    ({"client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 1,
      "client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_pilot_exclude": OTHER}, "none it excludes"),
    ({"fastpath_edge_settle_workspaces": "not an id"}, "invalid fast path edge settle"),
    ({"fastpath_edge_settle_workspaces": ",".join(f"ws-{n}" for n in range(33))}, "invalid fast path edge settle"),
    ({"fastpath_edge_settle_percent": 101}, "less than or equal to 100"),
    ({"fastpath_edge_settle_percent": -1}, "greater than or equal to 0"),
    ({"async_settle_authority_epoch": 1 << 63}, "TR_ASYNC_SETTLE_AUTHORITY_EPOCH"),
])
def test_edge_settle_settings_that_cannot_hold_do_not_start(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _edge_settle_settings(**changes)


def test_edge_settle_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TR_FASTPATH_EDGE_SETTLES", "TR_FASTPATH_EDGE_SETTLE_WORKSPACES", "TR_FASTPATH_EDGE_SETTLE_PERCENT"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None, environment="test")
    assert defaults.fastpath_edge_settles is False
    assert not defaults.fastpath_edge_settle_workspace_ids and defaults.fastpath_edge_settle_percent == 0
    assert not any(defaults.fastpath_answers_settles_of(w) for w in edge_policy_vectors.MARKS_ASKED)
    monkeypatch.setenv("TR_FASTPATH_EDGE_SETTLES", "true")
    monkeypatch.setenv("TR_FASTPATH_EDGE_SETTLE_WORKSPACES", f" {OTHER} ,{WORKSPACE},, ")
    monkeypatch.setenv("TR_FASTPATH_EDGE_SETTLE_PERCENT", "10")
    loaded = Settings(
        _env_file=None, environment="test",
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_full_record=True, fastpath_marked_settles=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
    )
    assert loaded.fastpath_edge_settles is True
    assert loaded.fastpath_edge_settle_workspace_ids == {WORKSPACE, OTHER}
    assert loaded.fastpath_edge_settle_percent == 10
    assert loaded.fastpath_answers_settles_of(WORKSPACE) and loaded.fastpath_answers_settles_of(OTHER)
