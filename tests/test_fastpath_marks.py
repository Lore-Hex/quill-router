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
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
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


def _first_of_share(zero: bool, step: int = 8) -> int:
    return next(n for n in range(1000) if fastpath_shares.held_back(f"gwa-{n:032x}", step) is zero)


def _first_of_shares(*, step8_zero: bool, step12_zero: bool) -> int:
    return next(
        n for n in range(10_000)
        if fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_SETTLES) is step8_zero
        and fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_HEARTBEATS) is step12_zero
    )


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
    assert fastpath_marks.held_back_of(settings, row) == (8 if marks and held and not changes else None)
    # A row keeps the mark that it was admitted with: one that has it is the auditor's,
    # whatever its id is said to be by then.
    assert fastpath_marks.held_back_of(settings, dataclasses.replace(row, lease_mark="settle")) is None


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
    assert fastpath_marks.held_back_of(settings, held) == 8 and fastpath_marks.held_back_of(settings, kept) is None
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


@pytest.mark.parametrize("mark", ["settle", "settle,hb", None])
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
    default_expiry = NOW + dt.timedelta(seconds=7_200)

    def authorize(answer: str | None, number: int, key_of: str = "marks-key", **leased: Any) -> Any:
        def ask(authorization: GatewayAuthorization) -> str | None:
            asked.append(authorization.id)
            return answer

        return store.authorize_gateway_typed(
            workspace_id=workspace.id, key_hash=key.hash, authorization_id=f"gwa-{number:032x}", estimate=1_000,
            has_credit_candidate=True, reservation_usage_type="Credits", model_id=MODEL, provider="fixture-provider",
            requested_model_id=MODEL, candidate_model_ids=[MODEL], region="us-central1", endpoint_id=ENDPOINT,
            candidate_endpoint_ids=[ENDPOINT], idempotency_key=key_of, idempotency_fingerprint="f" * 64,
            skip_key_limit=True, stage_d_boot_kid="boot-marks", pricing_snapshot=PRICES, fastpath_mark=ask,
            expires_at=default_expiry, created_at=NOW, **STREAMED, **leased,
        )

    leased = {"fastpath_envelope": "ENVELOPE", "fastpath_end_of_life": "2026-12-19T06:00:00Z",
              "fastpath_lease_id": LEASE_ID}
    _, first = authorize(mark, 1, **leased)
    assert first.lease_mark == mark and asked == [first.id]
    assert database.gateway_authorizations[first.id]["lease_mark"] == mark
    want_expiry = (
        dt.datetime(2026, 12, 19, 6, 5, 0, tzinfo=dt.UTC)
        if mark == fastpath_marks.SETTLES_AND_HEARTBEATS
        else default_expiry
    )
    assert database.reservations[first.credit_reservation_id]["expires_at"] == want_expiry
    _, again = authorize("settle" if mark is None else None, 2, **leased)
    assert again.id == first.id and again.lease_mark == mark
    assert database.reservations[first.credit_reservation_id]["expires_at"] == want_expiry
    # The lease is told beside the mark that names it, and only there.
    assert first.lease_id == again.lease_id == (LEASE_ID if mark else None)
    assert asked == [first.id]
    with database.snapshot() as reader:
        read = read_gateway_authorization(reader, param_types, first.id)
    assert read is not None and read.lease_mark == mark
    # A lease whose id the front door did not tell, and no lease at all.
    for number, admitted in ((3, {**leased, "fastpath_lease_id": None}), (4, {})):
        _, row = authorize("settle,hb", number, key_of=f"marks-key-{number}", **admitted)
        assert row.id == f"gwa-{number:032x}" and row.lease_mark is None and asked == [first.id]
        assert database.reservations[row.credit_reservation_id]["expires_at"] == default_expiry
        assert (row.fastpath_envelope is None) is (number == 4)


def test_leased_authorize_sets_extended_expiry_only_for_second_marked_streams() -> None:
    """_authorize_gateway_leased writes end_of_life + 300 s for a second-marked
    stream and keeps now + 7200 s for a step-12-held-back stream."""
    store, database = make_fake_store(
        request_record_write_mode="typed", generation_records_enabled=True, analytics_outbox_enabled=True)
    workspace = store.create_workspace(owner_user_id="owner-marks", name="marks-expiry")
    _raw, key = store.create_api_key(workspace_id=workspace.id, name="marks-expiry", creator_user_id="owner-marks")
    _seed_credit(store, workspace.id, 1_000_000)
    database.fastpath_leases[LEASE_ID] = {
        "workspace_id": workspace.id, "state": "open", "retire_at": None, "admit_floor": None}
    settings = _heartbeat_mark_settings(
        fastpath_pilot_workspaces=workspace.id,
        fastpath_settle_mark_workspaces=workspace.id,
        fastpath_heartbeat_mark_workspaces=workspace.id,
    )
    default_expiry = NOW + dt.timedelta(seconds=7_200)
    both_num = _first_of_shares(step8_zero=False, step12_zero=False)
    held12_num = _first_of_shares(step8_zero=False, step12_zero=True)
    held8_num = _first_of_shares(step8_zero=True, step12_zero=False)

    def admit(number: int, *, stream: bool = True, eol: str = "2026-12-19T06:00:00.123456+02:00") -> Any:
        extra = {**STREAMED, "pricing_snapshot": PRICES} if stream else {"stage_d_reason": "not_streaming"}
        return store.authorize_gateway_typed(
            workspace_id=workspace.id, key_hash=key.hash, authorization_id=f"gwa-{number:032x}", estimate=1_000,
            has_credit_candidate=True, reservation_usage_type="Credits", model_id=MODEL, provider="fixture-provider",
            requested_model_id=MODEL, candidate_model_ids=[MODEL], region="us-central1", endpoint_id=ENDPOINT,
            candidate_endpoint_ids=[ENDPOINT], idempotency_key=f"idem-{number}-{stream}",
            idempotency_fingerprint="f" * 64, skip_key_limit=True, stage_d_boot_kid="boot-marks",
            fastpath_envelope="ENVELOPE", fastpath_end_of_life=eol, fastpath_lease_id=LEASE_ID,
            fastpath_mark=lambda auth: fastpath_marks.lease_mark(settings, auth),
            expires_at=default_expiry, created_at=NOW, **extra,
        )

    _, both_auth = admit(both_num)
    assert both_auth.lease_mark == fastpath_marks.SETTLES_AND_HEARTBEATS
    assert database.reservations[both_auth.credit_reservation_id]["expires_at"] == dt.datetime(
        2026, 12, 19, 4, 5, 0, 123456, tzinfo=dt.UTC)

    _, held12_auth = admit(held12_num)
    assert held12_auth.lease_mark == fastpath_marks.SETTLES
    assert database.reservations[held12_auth.credit_reservation_id]["expires_at"] == default_expiry

    _, held8_auth = admit(held8_num)
    assert held8_auth.lease_mark is None
    assert database.reservations[held8_auth.credit_reservation_id]["expires_at"] == default_expiry

    _, non_stream_auth = admit(both_num + 100_000, stream=False)
    assert non_stream_auth.lease_mark is None
    assert database.reservations[non_stream_auth.credit_reservation_id]["expires_at"] == default_expiry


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
        "read_only": False,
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
        _env_file=None, environment="test", read_only=False,
        async_settle_enabled=True, async_settle_protection=True,
        fastpath_full_record=True, fastpath_marked_settles=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
    )
    assert loaded.fastpath_edge_settles is True
    assert loaded.fastpath_edge_settle_workspace_ids == {WORKSPACE, OTHER}
    assert loaded.fastpath_edge_settle_percent == 10
    assert loaded.fastpath_answers_settles_of(WORKSPACE) and loaded.fastpath_answers_settles_of(OTHER)
    # A read-only router publishes no answers, so none of its settles is the edge's.
    read_only = loaded.model_copy(update={"read_only": True})
    assert not read_only.fastpath_answers_settles_of(WORKSPACE) and not read_only.fastpath_answers_settles_of(OTHER)


def _heartbeat_mark_settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "fastpath_heartbeat_fields": True,
        "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}",
        "fastpath_settle_mark_workspaces": WORKSPACE,
        "fastpath_settle_mark_percent": 0,
        "fastpath_heartbeat_mark_workspaces": WORKSPACE,
        "fastpath_heartbeat_mark_percent": 0,
    }
    return Settings(_env_file=None, **{**options, **changes})


def test_second_mark_combinations_and_reservation_expiry() -> None:
    """All five combinations of first and second marks plus reservation_expires_at."""
    assert fastpath_marks.SETTLES_AND_HEARTBEATS == "settle,hb"
    assert fastpath_marks.HEARTBEAT_MARK_EXPIRY_MARGIN_SECONDS == 300
    assert fastpath_marks.marks_heartbeats("settle,hb") is True
    for other in (None, "", "settle", "other"):
        assert fastpath_marks.marks_heartbeats(other) is False

    default_expiry = NOW + dt.timedelta(seconds=7_200)
    both_settings = _heartbeat_mark_settings()
    first_only_settings = _settings()
    percent_settings = _heartbeat_mark_settings(
        fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=100,
        fastpath_heartbeat_mark_workspaces="", fastpath_heartbeat_mark_percent=100,
    )

    both_num = _first_of_shares(step8_zero=False, step12_zero=False)
    held8_num = _first_of_shares(step8_zero=True, step12_zero=False)
    held12_num = _first_of_shares(step8_zero=False, step12_zero=True)

    # 1. Unmarked workspace gets no mark and keeps default expiry.
    unmarked = _authorization(both_num, workspace_id=OTHER)
    assert fastpath_marks.lease_mark(both_settings, unmarked) is None
    assert fastpath_marks.reservation_expires_at(unmarked, default=default_expiry) == default_expiry

    # 2. Step-8 held back gets no mark even with heartbeat marks on, keeping default expiry.
    held8 = _authorization(held8_num)
    assert fastpath_marks.lease_mark(both_settings, held8) is None
    assert fastpath_marks.reservation_expires_at(held8, default=default_expiry) == default_expiry

    # 3. First mark only gets "settle" and keeps default expiry.
    first_only = _authorization(both_num)
    first_only.lease_mark = fastpath_marks.lease_mark(first_only_settings, first_only)
    assert first_only.lease_mark == "settle"
    assert fastpath_marks.reservation_expires_at(first_only, default=default_expiry) == default_expiry

    # 4. Step-12 held back keeps "settle" and default expiry.
    held12 = _authorization(held12_num)
    held12.lease_mark = fastpath_marks.lease_mark(both_settings, held12)
    assert held12.lease_mark == "settle"
    assert fastpath_marks.reservation_expires_at(held12, default=default_expiry) == default_expiry

    # 5. Both marks (named and by percent) gets "settle,hb" and end_of_life + 300 s.
    for cfg in (both_settings, percent_settings):
        both = _authorization(both_num)
        both.lease_mark = fastpath_marks.lease_mark(cfg, both)
        assert both.lease_mark == "settle,hb"
        assert fastpath_marks.reservation_expires_at(both, default=default_expiry) == dt.datetime(
            2026, 12, 19, 6, 5, 0, tzinfo=dt.UTC)

    # Non-stream never gets the second mark, and heartbeat mark never applies without first mark.
    non_stream = _authorization(both_num, stage_d_reason="not_streaming", pricing_snapshot=None)
    assert fastpath_marks.lease_mark(both_settings, non_stream) is None
    only_hb_stub: Any = SimpleNamespace(
        fastpath_marks_settles_of=lambda _ws: False,
        fastpath_marks_heartbeats_of=lambda _ws: True,
    )
    assert fastpath_marks.lease_mark(only_hb_stub, _authorization(both_num)) is None

    # Offset and sub-microsecond truncation match Go's UTC().Truncate(Microsecond).Add(5m).
    offset_auth = _authorization(
        both_num, lease_mark="settle,hb", fastpath_end_of_life="2026-10-18T23:30:00.987654999-05:30",
    )
    assert fastpath_marks.reservation_expires_at(offset_auth, default=default_expiry) == dt.datetime(
        2026, 10, 19, 5, 5, 0, 987654, tzinfo=dt.UTC)

    # Missing or naive end_of_life on a second-marked row raises ValueError.
    with pytest.raises(ValueError, match="fastpath_end_of_life"):
        fastpath_marks.reservation_expires_at(
            _authorization(both_num, lease_mark="settle,hb", fastpath_end_of_life=None),
            default=default_expiry,
        )
    with pytest.raises(ValueError, match="timezone"):
        fastpath_marks.reservation_expires_at(
            _authorization(both_num, lease_mark="settle,hb", fastpath_end_of_life="2026-12-19T06:00:00"),
            default=default_expiry,
        )


def test_step_12_shares_are_independent_of_step_8() -> None:
    assert fastpath_shares.STEP_HEARTBEATS == 12
    ids = [f"gwa-{n:032x}" for n in range(10_000)]
    settles = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_SETTLES)}
    heartbeats = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_HEARTBEATS)}
    assert 60 < len(settles) < 140 and 60 < len(heartbeats) < 140
    assert len(settles & heartbeats) < 10
    assert {fastpath_shares.share(i, fastpath_shares.STEP_HEARTBEATS) for i in ids} == set(range(100))

    workspaces = [f"ws-{n}" for n in range(500)]
    marked = [
        {w for w in workspaces if fastpath_shares.marks_heartbeats_of(w, workspaces=frozenset(), percent=percent)}
        for percent in (0, 1, 10, 50, 100)]
    assert all(a < b for a, b in zip(marked, marked[1:], strict=False))
    assert not marked[0] and marked[-1] == set(workspaces)
    settle_ten = {w for w in workspaces if fastpath_shares.marks_settles_of(w, workspaces=frozenset(), percent=10)}
    assert marked[2] != settle_ten


@pytest.mark.parametrize(("changes", "message"), [
    # (a) workspace list shape and percent range
    ({"fastpath_heartbeat_mark_workspaces": "not an id"}, "invalid fast path heartbeat mark"),
    ({"fastpath_heartbeat_mark_workspaces": ",".join(f"ws-{n}" for n in range(33))},
     "invalid fast path heartbeat mark"),
    ({"fastpath_heartbeat_mark_percent": 101}, "less than or equal to 100"),
    ({"fastpath_heartbeat_mark_percent": -1}, "greater than or equal to 0"),
    # (b) fastpath_marked_heartbeats needs fastpath_heartbeat_rules and fastpath_marked_settles
    ({"fastpath_heartbeat_rules": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_heartbeat_mark_workspaces": ""}, "require fastpath_heartbeat_rules"),
    ({"fastpath_heartbeat_fields": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_heartbeat_mark_workspaces": ""}, "require fastpath_heartbeat_fields"),
    ({"fastpath_marked_settles": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_heartbeat_mark_workspaces": ""}, "require fastpath_marked_settles"),
    ({"fastpath_full_record": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_heartbeat_mark_workspaces": ""}, "require fastpath_full_record"),
    # (c) every workspace in the heartbeat list must have fastpath_marks_settles_of True
    ({"fastpath_heartbeat_mark_workspaces": OTHER}, "whose settles are marked"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 0}, "whose settles are marked"),
    # (d) non-empty heartbeat list or percent > 0 needs fastpath_marked_heartbeats and settle-mark prerequisites
    ({"fastpath_marked_heartbeats": False}, "require fastpath_marked_heartbeats"),
    ({"fastpath_marked_heartbeats": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_settle_mark_percent": 100, "fastpath_heartbeat_mark_workspaces": "",
      "fastpath_heartbeat_mark_percent": 1}, "require fastpath_marked_heartbeats"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 100,
      "fastpath_heartbeat_mark_workspaces": "ws-elsewhere"}, "one the pilot covers"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 100,
      "async_settle_shadow_workspaces": WORKSPACE}, "not one async settle shadows"),
    ({"fastpath_settle_followups": False}, "require fastpath_settle_followups"),
    ({"fastpath_settle_followups": False, "fastpath_settle_mark_workspaces": "",
      "fastpath_settle_mark_percent": 100, "fastpath_heartbeat_mark_workspaces": "",
      "fastpath_heartbeat_mark_percent": 1}, "require fastpath_settle_followups"),
    # (e) heartbeat percent > 0 needs fastpath_settle_mark_percent == 100
    ({"fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 1},
     "fastpath_settle_mark_percent of 100"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 99,
      "fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 1},
     "fastpath_settle_mark_percent of 100"),
    # (f) excluded and probe workspaces are kept off the heartbeat list and percent
    ({"client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 100,
      "fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 1,
      "client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_pilot_exclude": OTHER}, "none it excludes"),
    ({"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": "",
      "fastpath_pilot_exclude": "ws-probe", "fastpath_settle_mark_workspaces": "",
      "fastpath_settle_mark_percent": 100, "fastpath_heartbeat_mark_workspaces": "ws-probe"},
     "one the pilot covers"),
    ({"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": "",
      "fastpath_settle_mark_workspaces": "", "fastpath_settle_mark_percent": 100,
      "fastpath_heartbeat_mark_workspaces": "", "fastpath_heartbeat_mark_percent": 1,
      "client_events_synthetic_workspace_ids": ["ws-probe"]}, "covers no probe's workspace"),
])
def test_heartbeat_mark_settings_that_cannot_hold_do_not_start(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _heartbeat_mark_settings(**changes)


def test_heartbeat_mark_list_accepts_workspace_covered_by_settle_percent() -> None:
    in_half = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 8) < 50)
    out_half = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 8) >= 50)
    ok = _heartbeat_mark_settings(
        fastpath_pilot_workspaces=f"{in_half},{out_half}",
        fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=50,
        fastpath_heartbeat_mark_workspaces=in_half, fastpath_heartbeat_mark_percent=0,
    )
    assert ok.fastpath_marks_heartbeats_of(in_half) and not ok.fastpath_marks_heartbeats_of(out_half)
    with pytest.raises(ValueError, match="whose settles are marked"):
        _heartbeat_mark_settings(
            fastpath_pilot_workspaces=f"{in_half},{out_half}",
            fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=50,
            fastpath_heartbeat_mark_workspaces=out_half, fastpath_heartbeat_mark_percent=0,
        )


def test_heartbeat_mark_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TR_FASTPATH_MARKED_HEARTBEATS",
        "TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES",
        "TR_FASTPATH_HEARTBEAT_MARK_PERCENT",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None, environment="test")
    assert defaults.fastpath_marked_heartbeats is False
    assert not defaults.fastpath_heartbeat_mark_workspace_ids and defaults.fastpath_heartbeat_mark_percent == 0
    assert not any(defaults.fastpath_marks_heartbeats_of(w) for w in edge_policy_vectors.MARKS_ASKED)
    monkeypatch.setenv("TR_FASTPATH_MARKED_HEARTBEATS", "true")
    monkeypatch.setenv("TR_FASTPATH_HEARTBEAT_MARK_WORKSPACES", f" {OTHER} ,{WORKSPACE},, ")
    monkeypatch.setenv("TR_FASTPATH_HEARTBEAT_MARK_PERCENT", "10")
    loaded = Settings(
        _env_file=None, environment="test",
        fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_settle_followups=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
        fastpath_settle_mark_workspaces="", fastpath_settle_mark_percent=100,
    )
    assert loaded.fastpath_marked_heartbeats is True
    assert loaded.fastpath_heartbeat_mark_workspace_ids == {WORKSPACE, OTHER}
    assert loaded.fastpath_heartbeat_mark_percent == 10
    assert loaded.fastpath_marks_heartbeats_of(WORKSPACE) and loaded.fastpath_marks_heartbeats_of(OTHER)
    in_ten = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 12) < 10)
    out_ten = next(
        w for w in edge_policy_vectors.MARKS_ASKED
        if w not in {WORKSPACE, OTHER} and fastpath_shares.share(w, 12) >= 10
    )
    assert loaded.fastpath_marks_heartbeats_of(in_ten) and not loaded.fastpath_marks_heartbeats_of(out_ten)


def _edge_heartbeat_settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "fastpath_heartbeat_fields": True,
        "fastpath_heartbeat_rules": True,
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_marked_heartbeats": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}",
        "fastpath_edge_heartbeats": True,
        "fastpath_edge_heartbeat_workspaces": WORKSPACE,
        "fastpath_edge_heartbeat_percent": 0,
    }
    return Settings(_env_file=None, **{**options, **changes})


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_edge_heartbeats": False}, "require fastpath_edge_heartbeats"),
    ({"fastpath_edge_heartbeats": False, "fastpath_edge_heartbeat_workspaces": "",
      "fastpath_edge_heartbeat_percent": 1}, "require fastpath_edge_heartbeats"),
    ({"fastpath_marked_heartbeats": False, "fastpath_edge_heartbeat_workspaces": ""},
     "require fastpath_marked_heartbeats"),
    ({"fastpath_heartbeat_rules": False, "fastpath_edge_heartbeat_workspaces": ""},
     "require fastpath_heartbeat_rules"),
    ({"fastpath_heartbeat_fields": False, "fastpath_edge_heartbeat_workspaces": ""},
     "require fastpath_heartbeat_fields"),
    ({"fastpath_marked_settles": False, "fastpath_edge_heartbeat_workspaces": ""},
     "require fastpath_marked_settles"),
    ({"fastpath_full_record": False, "fastpath_edge_heartbeat_workspaces": ""},
     "require fastpath_full_record"),
    ({"fastpath_edge_heartbeat_workspaces": "ws-elsewhere"}, "one the pilot covers"),
    ({"async_settle_shadow_workspaces": WORKSPACE}, "not one async settle shadows"),
    ({"client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_edge_heartbeat_workspaces": "", "fastpath_edge_heartbeat_percent": 1,
      "client_events_synthetic_workspace_ids": [OTHER]}, "covers no probe's workspace"),
    ({"fastpath_pilot_exclude": OTHER}, "none it excludes"),
    ({"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": "",
      "fastpath_pilot_exclude": "ws-probe", "fastpath_edge_heartbeat_workspaces": "ws-probe"},
     "one the pilot covers"),
    ({"storage_backend": "spanner-clickhouse", "fastpath_pilot_all": True, "fastpath_pilot_workspaces": "",
      "fastpath_edge_heartbeat_workspaces": "", "fastpath_edge_heartbeat_percent": 1,
      "client_events_synthetic_workspace_ids": ["ws-probe"]}, "covers no probe's workspace"),
    ({"fastpath_edge_heartbeat_workspaces": "not an id"}, "invalid fast path edge heartbeat"),
    ({"fastpath_edge_heartbeat_workspaces": ",".join(f"ws-{n}" for n in range(33))},
     "invalid fast path edge heartbeat"),
    ({"fastpath_edge_heartbeat_percent": 101}, "less than or equal to 100"),
    ({"fastpath_edge_heartbeat_percent": -1}, "greater than or equal to 0"),
])
def test_edge_heartbeat_settings_that_cannot_hold_do_not_start(
    changes: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _edge_heartbeat_settings(**changes)


def test_edge_heartbeat_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TR_FASTPATH_EDGE_HEARTBEATS",
        "TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES",
        "TR_FASTPATH_EDGE_HEARTBEAT_PERCENT",
    ):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None, environment="test")
    assert defaults.fastpath_edge_heartbeats is False
    assert not defaults.fastpath_edge_heartbeat_workspace_ids and defaults.fastpath_edge_heartbeat_percent == 0
    assert not any(defaults.fastpath_answers_heartbeats_of(w) for w in edge_policy_vectors.MARKS_ASKED)
    monkeypatch.setenv("TR_FASTPATH_EDGE_HEARTBEATS", "true")
    monkeypatch.setenv("TR_FASTPATH_EDGE_HEARTBEAT_WORKSPACES", f" {OTHER} ,{WORKSPACE},, ")
    monkeypatch.setenv("TR_FASTPATH_EDGE_HEARTBEAT_PERCENT", "10")
    loaded = Settings(
        _env_file=None, environment="test",
        fastpath_heartbeat_fields=True, fastpath_heartbeat_rules=True,
        fastpath_full_record=True, fastpath_marked_settles=True, fastpath_marked_heartbeats=True,
        fastpath_pilot_enabled=True, fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
    )
    assert loaded.fastpath_edge_heartbeats is True
    assert loaded.fastpath_edge_heartbeat_workspace_ids == {WORKSPACE, OTHER}
    assert loaded.fastpath_edge_heartbeat_percent == 10
    assert loaded.fastpath_answers_heartbeats_of(WORKSPACE) and loaded.fastpath_answers_heartbeats_of(OTHER)


def test_step_14_shares_are_independent_of_earlier_steps() -> None:
    assert fastpath_shares.STEP_HEARTBEAT_ANSWERS == 14
    ids = [f"gwa-{n:032x}" for n in range(10_000)]
    hb_answers = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_HEARTBEAT_ANSWERS)}
    assert 60 < len(hb_answers) < 140
    assert {fastpath_shares.share(i, fastpath_shares.STEP_HEARTBEAT_ANSWERS) for i in ids} == set(range(100))
    for earlier in (fastpath_shares.STEP_SETTLES, fastpath_shares.STEP_ANSWERS, fastpath_shares.STEP_HEARTBEATS):
        other = {i for i in ids if fastpath_shares.held_back(i, earlier)}
        assert len(hb_answers & other) < 10
    workspaces = [f"ws-{n}" for n in range(500)]
    answered = [
        {w for w in workspaces if fastpath_shares.answers_heartbeats_of(w, workspaces=frozenset(), percent=percent)}
        for percent in (0, 1, 10, 50, 100)]
    assert all(a < b for a, b in zip(answered, answered[1:], strict=False))
    assert not answered[0] and answered[-1] == set(workspaces)
    marked_ten = {w for w in workspaces if fastpath_shares.marks_heartbeats_of(w, workspaces=frozenset(), percent=10)}
    assert answered[2] != marked_ten


@pytest.mark.parametrize("marks_hb", [True, False])
@pytest.mark.parametrize("held12", [True, False])
@pytest.mark.parametrize("lease_mark", ["settle", "settle,hb", None])
def test_heartbeat_held_back_of_matches_step_12_hundredth(
    marks_hb: bool, held12: bool, lease_mark: str | None,
) -> None:
    """Step 12's hundredth is a leased row with lease_mark='settle' alone whose
    workspace is second-marked, whose id is held back at step 12, and whose
    admission time is readable as an RFC 3339 timestamp with a timezone."""
    settings = _heartbeat_mark_settings(
        fastpath_heartbeat_mark_workspaces=WORKSPACE if marks_hb else "",
    )
    number = _first_of_shares(step8_zero=False, step12_zero=held12)
    row = _authorization(
        number,
        lease_mark=lease_mark,
        fastpath_envelope="v1.env.sig",
        created_at="2026-12-28T10:35:12.123456789Z",
    )
    expected = marks_hb and held12 and lease_mark == fastpath_marks.SETTLES
    assert fastpath_marks.heartbeat_held_back_of(settings, row) is expected
    assert fastpath_marks.heartbeat_held_back_hour(settings, row) == (
        "2026-12-28T10" if expected else None
    )
    # Non-UTC offset is normalized to its UTC admission hour.
    if expected:
        tz_row = dataclasses.replace(row, created_at="2026-12-28T05:35:12.123456-05:00")
        assert fastpath_marks.heartbeat_held_back_hour(settings, tz_row) == "2026-12-28T10"
        # Missing, naive, or malformed admission times fail closed.
        for bad_time in ("", None, "2026-12-28T10:35:12", "not-a-time", "2026-13-01T00:00:00Z", "1969-12-31T23:59:59Z"):
            bad_row = dataclasses.replace(row, created_at=bad_time)  # type: ignore[arg-type]
            assert fastpath_marks.heartbeat_held_back_hour(settings, bad_row) is None
            assert not fastpath_marks.heartbeat_held_back_of(settings, bad_row)
    # Without an envelope or with fastpath_marked_heartbeats off it is always False.
    assert not fastpath_marks.heartbeat_held_back_of(
        settings, dataclasses.replace(row, fastpath_envelope=None),
    )
    off = _heartbeat_mark_settings(
        fastpath_marked_heartbeats=False, fastpath_heartbeat_mark_workspaces="",
    )
    assert not fastpath_marks.heartbeat_held_back_of(off, row)


def test_leased_not_streaming_gets_no_mark_and_is_not_held_back() -> None:
    both_settings = _heartbeat_mark_settings()
    percent_settings = _heartbeat_mark_settings(
        fastpath_settle_mark_workspaces="",
        fastpath_settle_mark_percent=100,
        fastpath_heartbeat_mark_workspaces="",
        fastpath_heartbeat_mark_percent=100,
    )
    both_num = _first_of_shares(step8_zero=False, step12_zero=False)
    held8_num = _first_of_shares(step8_zero=True, step12_zero=False)
    held12_num = _first_of_shares(step8_zero=False, step12_zero=True)

    for cfg in (_settings(), both_settings, percent_settings):
        row = _authorization(both_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
        assert fastpath_marks.lease_mark(cfg, row) is None

        held8_row = _authorization(held8_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
        assert fastpath_marks.held_back_of(cfg, held8_row) is None

    held12_row = _authorization(
        held12_num,
        stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON,
        lease_mark=fastpath_marks.SETTLES,
        fastpath_envelope="v1.env.sig",
        created_at="2026-12-28T10:35:12.123456789Z",
    )
    assert fastpath_marks.heartbeat_held_back_hour(both_settings, held12_row) is None
    assert fastpath_marks.heartbeat_held_back_of(both_settings, held12_row) is False
    assert fastpath_marks.heartbeat_held_back_hour(percent_settings, held12_row) is None
    assert fastpath_marks.heartbeat_held_back_of(percent_settings, held12_row) is False


def _not_streaming_settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}",
        "fastpath_settle_mark_workspaces": "",
        "fastpath_settle_mark_percent": 100,
        "fastpath_not_streaming_percent": 100,
    }
    return Settings(_env_file=None, **{**options, **changes})


def test_step_17_shares_are_independent_and_monotonic() -> None:
    assert fastpath_shares.STEP_NOT_STREAMING == 17
    ids = [f"gwa-{n:032x}" for n in range(10_000)]
    ns = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_NOT_STREAMING)}
    assert 60 < len(ns) < 140
    assert {fastpath_shares.share(i, fastpath_shares.STEP_NOT_STREAMING) for i in ids} == set(range(100))
    for earlier in (
        fastpath_shares.STEP_SETTLES,
        fastpath_shares.STEP_ANSWERS,
        fastpath_shares.STEP_HEARTBEATS,
        fastpath_shares.STEP_HEARTBEAT_ANSWERS,
    ):
        other = {i for i in ids if fastpath_shares.held_back(i, earlier)}
        assert len(ns & other) < 10
    workspaces = [f"ws-{n}" for n in range(500)]
    covered = [
        {w for w in workspaces if fastpath_shares.freezes_not_streaming_of(w, percent=percent)}
        for percent in (0, 1, 10, 50, 100)
    ]
    assert all(a < b for a, b in zip(covered, covered[1:], strict=False))
    assert not covered[0] and covered[-1] == set(workspaces)


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_settle_mark_percent": 0}, "fastpath_settle_mark_percent of 100"),
    ({"fastpath_settle_mark_percent": 99}, "fastpath_settle_mark_percent of 100"),
    ({"fastpath_not_streaming_percent": -1}, "greater than or equal to 0"),
    ({"fastpath_not_streaming_percent": 101}, "less than or equal to 100"),
])
def test_not_streaming_percent_settings_that_cannot_hold_do_not_start(
    changes: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _not_streaming_settings(**changes)


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_edge_settles": False, "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
      "fastpath_edge_settle_not_streaming": True}, "fastpath_edge_settle_not_streaming requires"),
    ({"fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
      "fastpath_edge_settle_not_streaming": True}, "fastpath_edge_settle_not_streaming requires"),
    ({"fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 99,
      "fastpath_edge_settle_not_streaming": True}, "fastpath_edge_settle_not_streaming requires"),
    ({"fastpath_edge_settle_workspaces": WORKSPACE, "fastpath_edge_settle_percent": 50,
      "fastpath_edge_settle_not_streaming": True}, "fastpath_edge_settle_not_streaming requires"),
])
def test_edge_settle_not_streaming_settings_that_cannot_hold_do_not_start(
    changes: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _edge_settle_settings(**changes)


def test_not_streaming_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TR_FASTPATH_NOT_STREAMING_PERCENT", "TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None, environment="test")
    assert defaults.fastpath_not_streaming_percent == 0
    assert defaults.fastpath_edge_settle_not_streaming is False
    assert not any(defaults.fastpath_freezes_not_streaming_of(w) for w in edge_policy_vectors.MARKS_ASKED)

    monkeypatch.setenv("TR_FASTPATH_NOT_STREAMING_PERCENT", "10")
    monkeypatch.setenv("TR_FASTPATH_EDGE_SETTLE_NOT_STREAMING", "true")
    loaded = Settings(
        _env_file=None,
        environment="test",
        read_only=False,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_pilot_enabled=True,
        fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
        fastpath_settle_mark_percent=100,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
    )
    assert loaded.fastpath_not_streaming_percent == 10
    assert loaded.fastpath_edge_settle_not_streaming is True
    in_ten = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 17) < 10)
    out_ten = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 17) >= 10)
    assert loaded.fastpath_freezes_not_streaming_of(in_ten) and not loaded.fastpath_freezes_not_streaming_of(out_ten)


def test_leased_not_streaming_mark_and_step_17_hundredth() -> None:
    """A row with NOT_STREAMING_SNAPSHOT_REASON gets 'settle' (never 'settle,hb')
    by step 17's workspace share and step 17's hundredth, ignoring step 8's."""
    ns_num = next(
        n for n in range(10_000)
        if fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_SETTLES)
        and not fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_NOT_STREAMING)
    )
    held17_num = next(
        n for n in range(10_000)
        if not fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_SETTLES)
        and fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_NOT_STREAMING)
    )
    # Even with heartbeat marks at 100%, a non-streaming row gets "settle" alone.
    cfg = _heartbeat_mark_settings(
        fastpath_settle_mark_workspaces="",
        fastpath_settle_mark_percent=100,
        fastpath_heartbeat_mark_workspaces="",
        fastpath_heartbeat_mark_percent=100,
        fastpath_not_streaming_percent=100,
    )
    # Held back at step 8 only: still marked at step 17!
    row_step8_held = _authorization(ns_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert fastpath_marks.lease_mark(cfg, row_step8_held) == fastpath_marks.SETTLES
    assert fastpath_marks.held_back_of(cfg, row_step8_held) is None

    # Held back at step 17: not marked, and counted as step 17 alone.
    row_step17_held = _authorization(held17_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON)
    assert fastpath_marks.lease_mark(cfg, row_step17_held) is None
    assert fastpath_marks.held_back_of(cfg, row_step17_held) == 17
    # Already marked rows are not held back.
    assert fastpath_marks.held_back_of(
        cfg, dataclasses.replace(row_step17_held, lease_mark="settle"),
    ) is None
    # Failed not_admitted_so is neither marked nor held back.
    bad_fee = _authorization(ns_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON, receipt_fee_basis_points=100)
    assert fastpath_marks.lease_mark(cfg, bad_fee) is None
    bad_held = _authorization(held17_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON, receipt_fee_basis_points=100)
    assert fastpath_marks.held_back_of(cfg, bad_held) is None
    # Uncovered workspace at step 17 gets neither mark nor held-back.
    ws_share = fastpath_shares.share(WORKSPACE, fastpath_shares.STEP_NOT_STREAMING)
    uncovered = _not_streaming_settings(fastpath_not_streaming_percent=ws_share)
    assert fastpath_marks.lease_mark(uncovered, row_step8_held) is None
    assert fastpath_marks.held_back_of(uncovered, row_step17_held) is None
    # Step-8 stream rows are never counted as step 17 held back.
    stream_row = _authorization(held17_num, stage_d_reason="ok")
    assert fastpath_marks.held_back_of(cfg, stream_row) is None


def _messages_settings(**changes: Any) -> Settings:
    options: dict[str, Any] = {
        "environment": "test",
        "fastpath_full_record": True,
        "fastpath_marked_settles": True,
        "fastpath_settle_followups": True,
        "fastpath_pilot_enabled": True,
        "fastpath_pilot_workspaces": f"{WORKSPACE},{OTHER}",
        "fastpath_settle_mark_workspaces": "",
        "fastpath_settle_mark_percent": 100,
        "fastpath_messages_percent": 100,
    }
    return Settings(_env_file=None, **{**options, **changes})


def test_step_15_shares_are_independent_and_monotonic() -> None:
    assert fastpath_shares.STEP_MESSAGES == 15
    ids = [f"gwa-{n:032x}" for n in range(10_000)]
    msg = {i for i in ids if fastpath_shares.held_back(i, fastpath_shares.STEP_MESSAGES)}
    assert 60 < len(msg) < 140
    assert {fastpath_shares.share(i, fastpath_shares.STEP_MESSAGES) for i in ids} == set(range(100))
    for other_step in (
        fastpath_shares.STEP_SETTLES,
        fastpath_shares.STEP_ANSWERS,
        fastpath_shares.STEP_HEARTBEATS,
        fastpath_shares.STEP_HEARTBEAT_ANSWERS,
        fastpath_shares.STEP_NOT_STREAMING,
    ):
        other = {i for i in ids if fastpath_shares.held_back(i, other_step)}
        assert len(msg & other) < 10
    workspaces = [f"ws-{n}" for n in range(500)]
    covered = [
        {w for w in workspaces if fastpath_shares.freezes_messages_of(w, percent=percent)}
        for percent in (0, 1, 10, 50, 100)
    ]
    assert all(a < b for a, b in zip(covered, covered[1:], strict=False))
    assert not covered[0] and covered[-1] == set(workspaces)


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_settle_mark_percent": 0}, "fastpath_settle_mark_percent of 100"),
    ({"fastpath_settle_mark_percent": 99}, "fastpath_settle_mark_percent of 100"),
    ({"fastpath_messages_percent": -1}, "greater than or equal to 0"),
    ({"fastpath_messages_percent": 101}, "less than or equal to 100"),
])
def test_messages_percent_settings_that_cannot_hold_do_not_start(
    changes: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _messages_settings(**changes)


@pytest.mark.parametrize(("changes", "message"), [
    ({"fastpath_edge_settles": False, "fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
      "fastpath_edge_settle_messages": True}, "fastpath_edge_settle_messages requires"),
    ({"fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 0,
      "fastpath_edge_settle_messages": True}, "fastpath_edge_settle_messages requires"),
    ({"fastpath_edge_settle_workspaces": "", "fastpath_edge_settle_percent": 99,
      "fastpath_edge_settle_messages": True}, "fastpath_edge_settle_messages requires"),
    ({"fastpath_edge_settle_workspaces": WORKSPACE, "fastpath_edge_settle_percent": 50,
      "fastpath_edge_settle_messages": True}, "fastpath_edge_settle_messages requires"),
])
def test_edge_settle_messages_settings_that_cannot_hold_do_not_start(
    changes: dict[str, Any], message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _edge_settle_settings(**changes)


def test_messages_settings_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TR_FASTPATH_MESSAGES_PERCENT", "TR_FASTPATH_EDGE_SETTLE_MESSAGES"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None, environment="test")
    assert defaults.fastpath_messages_percent == 0
    assert defaults.fastpath_edge_settle_messages is False
    assert not any(defaults.fastpath_freezes_messages_of(w) for w in edge_policy_vectors.MARKS_ASKED)

    monkeypatch.setenv("TR_FASTPATH_MESSAGES_PERCENT", "10")
    monkeypatch.setenv("TR_FASTPATH_EDGE_SETTLE_MESSAGES", "true")
    loaded = Settings(
        _env_file=None,
        environment="test",
        read_only=False,
        async_settle_enabled=True,
        async_settle_protection=True,
        fastpath_full_record=True,
        fastpath_marked_settles=True,
        fastpath_settle_followups=True,
        fastpath_pilot_enabled=True,
        fastpath_pilot_workspaces=f"{WORKSPACE},{OTHER}",
        fastpath_settle_mark_percent=100,
        fastpath_edge_settles=True,
        fastpath_edge_settle_percent=100,
    )
    assert loaded.fastpath_messages_percent == 10
    assert loaded.fastpath_edge_settle_messages is True
    in_ten = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 15) < 10)
    out_ten = next(w for w in edge_policy_vectors.MARKS_ASKED if fastpath_shares.share(w, 15) >= 10)
    assert loaded.fastpath_freezes_messages_of(in_ten) and not loaded.fastpath_freezes_messages_of(out_ten)


def test_leased_messages_mark_and_step_15_hundredth() -> None:
    """A row with MESSAGES_SNAPSHOT_REASON gets 'settle' (never 'settle,hb')
    by step 15's workspace share and step 15's hundredth, ignoring steps 8 and 17."""
    msg_num = next(
        n for n in range(10_000)
        if fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_SETTLES)
        and not fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_MESSAGES)
    )
    held15_num = next(
        n for n in range(10_000)
        if not fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_SETTLES)
        and not fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_NOT_STREAMING)
        and fastpath_shares.held_back(f"gwa-{n:032x}", fastpath_shares.STEP_MESSAGES)
    )
    # Even with heartbeat marks at 100%, a messages row gets "settle" alone.
    cfg = _heartbeat_mark_settings(
        fastpath_settle_mark_workspaces="",
        fastpath_settle_mark_percent=100,
        fastpath_heartbeat_mark_workspaces="",
        fastpath_heartbeat_mark_percent=100,
        fastpath_not_streaming_percent=100,
        fastpath_messages_percent=100,
    )
    # Held back at step 8 only: still marked at step 15.
    row_step8_held = _authorization(msg_num, stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    assert fastpath_marks.lease_mark(cfg, row_step8_held) == fastpath_marks.SETTLES
    assert fastpath_marks.held_back_of(cfg, row_step8_held) is None

    # Held back at step 15: not marked, and counted as step 15 alone.
    row_step15_held = _authorization(held15_num, stage_d_reason=MESSAGES_SNAPSHOT_REASON)
    assert fastpath_marks.lease_mark(cfg, row_step15_held) is None
    assert fastpath_marks.held_back_of(cfg, row_step15_held) == 15
    # Already marked rows are not held back.
    assert fastpath_marks.held_back_of(
        cfg, dataclasses.replace(row_step15_held, lease_mark="settle"),
    ) is None
    # Failed not_admitted_so is neither marked nor held back.
    bad_fee = _authorization(msg_num, stage_d_reason=MESSAGES_SNAPSHOT_REASON, receipt_fee_basis_points=100)
    assert fastpath_marks.lease_mark(cfg, bad_fee) is None
    bad_held = _authorization(held15_num, stage_d_reason=MESSAGES_SNAPSHOT_REASON, receipt_fee_basis_points=100)
    assert fastpath_marks.held_back_of(cfg, bad_held) is None
    # Uncovered workspace at step 15 gets neither mark nor held-back.
    ws_share = fastpath_shares.share(WORKSPACE, fastpath_shares.STEP_MESSAGES)
    uncovered = _messages_settings(fastpath_messages_percent=ws_share)
    assert fastpath_marks.lease_mark(uncovered, row_step8_held) is None
    assert fastpath_marks.held_back_of(uncovered, row_step15_held) is None
    # Step-8 stream and step-17 non-streaming rows are never counted as step 15.
    assert fastpath_marks.held_back_of(cfg, _authorization(held15_num, stage_d_reason="ok")) is None
    assert fastpath_marks.held_back_of(
        cfg, _authorization(held15_num, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON),
    ) is None
