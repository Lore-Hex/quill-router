"""Golden marked rows that Python asks the lease by, each with the record it sends.

A marked row's settle is charged before the lease's auditor holds its record to
the row (docs/design/fast-admission-terminals.md section 4.4), so Python must
take no row whose record the auditor would quarantine. This changes a good row in
every way below, one at a time, and keeps the ones that the lease is still asked
for: those that Python takes, and the front door after it, which holds what
Python says of the row to the envelope (FrontDoor.open). The auditor's tests give
each to the real check, beside the reservation that the good row has, and it must
write them (TestSettleWriterWritesWhatPythonTakes). tests/test_fastpath_marked_rows.py
holds fastpath/testdata/marked_rows_v1.json to this script.

fastpath/testdata/marked_settle_v1.json is the good row's own settle as Python
would commit it, in leased_row_vectors.py's form: the settle writer's tests hold
its rows to those beside the golden settles', none of which is of a row that could
be marked.

    PYTHONPATH=src:scripts/fastpath .venv/bin/python scripts/fastpath/marked_row_vectors.py
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
from collections.abc import Iterator
from typing import Any
from unittest import mock

import full_record_vectors as full
import leased_row_vectors as leased
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.cloud.spanner_v1 import param_types

from trusted_router.services import fastpath_marked, fastpath_settle
from trusted_router.stage_d import (
    MESSAGES_SNAPSHOT_REASON,
    NOT_STREAMING_SNAPSHOT_REASON,
    canonical_pricing_snapshot,
    endpoint_pricing_document,
)
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_request_records import (
    AuthorizationDataError,
    _authorization_payload_json,
    read_gateway_authorization,
)
from trusted_router.storage_models import GatewayAuthorization, SettleOutboxRow

OUTPUT = full.ROOT / "fastpath" / "testdata" / "marked_rows_v1.json"
SETTLE = OUTPUT.with_name("marked_settle_v1.json")

GONE = object()
VALUES: dict[str, Any] = {
    "gone": GONE, "null": None, "empty": "", "x": "x", "0": 0, "1": 1, "-1": -1, "true": True, "false": False,
    "1.5": 1.5, "0.0": 0.0, "[]": [], "[x]": ["x"], "{}": {}, "{x}": {"x": "x"},
}
# A payload's members that a column of the row has too, by the column's name.
COLUMNS = {name: name for name in (
    "workspace_id", "key_hash", "model_id", "provider", "usage_type", "estimated_microdollars", "settled", "created_at",
    "idempotency_fingerprint", "finalization_outcome", "finalized_cost_microdollars", "pricing_snapshot",
    "stage_d_boot_kid", "invocation_nonce", "gateway_request_id", "finalized_generation_id", "lease_mark",
)} | {"id": "authorization_id", "credit_reservation_id": "reservation_id"}
# The columns that hold no text.
KINDS = {"settled": bool, "estimated_microdollars": int, "finalized_cost_microdollars": int, "created_at": dt.datetime}


def _prices() -> dict[str, Any]:
    prices = endpoint_pricing_document([full.ENDPOINT_CREDITS])
    (only,) = prices["candidates"]
    return {**prices, "candidates": [{**only, "tiers": [
        {"max_prompt_tokens": 100, "rates": dict(only["rates"])}, {"max_prompt_tokens": None, "rates": dict(only["rates"])}]}]}


BASE = full._authorization(
    "gwa-vec-marked", stage_d_reason="ok", stage_d_prompt_tokens=40, stage_d_max_output_tokens=30,
    pricing_snapshot=canonical_pricing_snapshot(_prices()), fastpath_envelope="ENVELOPE|streams", heartbeat_seq=0,
    lease_mark="settle",
)


SEALED = fastpath_settle.row_of(dataclasses.replace(BASE, lease_id="lease-1"), every=False)


def _intent() -> SettleOutboxRow:
    """The settle of the good row, whose frozen inputs a marked settle goes by. Only
    one that is not marked leaves an intent."""
    _case, intent = full._older_case("marked", dataclasses.replace(BASE, lease_mark=None), {
        "actual_input_tokens": 40, "actual_output_tokens": 30, "request_id": "req-vec-marked", "streamed": True,
        "elapsed_seconds": 2.25, "first_token_seconds": 0.25, "selected_model": full.MODEL_ID,
        "selected_endpoint": full.ENDPOINT_CREDITS_ID,
    })
    return intent


class _OneRow:
    """A reader that has the one row, as a read of it asks."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row

    def execute_sql(self, sql: str, **_kwargs: Any) -> list[tuple[Any, ...]]:
        names = sql.partition("SELECT ")[2].partition(" FROM ")[0].split(", ")
        return [tuple(self.row.get(name) for name in names)]


def _row(payload: str, columns: dict[str, Any]) -> dict[str, Any]:
    row = {column: columns.get(member) for member, column in COLUMNS.items()}
    return {"created_at": dt.datetime.fromisoformat(full.CREATED_AT), **{
        name: value for name, value in row.items() if name != "created_at"},
        **columns.get("_row", {}), "lease_id": "lease-1", "payload": payload}


def _columns(row: dict[str, Any]) -> dict[str, Any]:
    """What the row's columns say, but for its lease, which the auditor's tests name."""
    at = row["created_at"]
    said, finer = at.isoformat(timespec="microseconds"), getattr(at, "nanosecond", 0) % 1000
    return {**{name: value for name, value in row.items() if name not in ("payload", "lease_id")},
            "created_at": said.replace("+", f"{finer:03d}+") if finer else said}


def _changes(good: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """Each changed row: what it is called, its payload as an authorize writes it
    out, and what its columns say."""
    for name, payload, columns in _changed_members(good):
        yield name, json_body(payload), columns
    text = json_body(good)
    yield "written in another order", json.dumps(dict(reversed(good.items())), separators=(",", ":")), good
    yield "written with spaces", json.dumps(good, sort_keys=True), good
    yield "written after a space", " " + text, good
    yield "written before a line", text + "\n", good
    yield "written in escapes", text.replace("fixture", "\\u0066ixture", 1), good
    for member in good:
        yield f"{member} written twice", f'{{"{member}":"x",{text[1:]}', good
        yield f"{member} written twice, the last another", f'{text[:-1]},"{member}":"x"}}', good
    made = full.CREATED_AT.removesuffix("Z").partition(".")
    for digits in ("000000001", "000000999", "000001", "999999999"):
        time = DatetimeWithNanoseconds.from_rfc3339(f"{made[0]}.{digits}Z")
        yield f"a column's time at .{digits}", text, {**good, "_row": {"created_at": time}}


def _changed_members(good: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:

    def both(name: str, **changes: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
        payload = {**good, **changes}
        return name, payload, payload

    # A payload leaves out what a row does not have.
    for field in (*(each.name for each in dataclasses.fields(GatewayAuthorization)), "a_member_of_no_row"):
        for called, value in VALUES.items():
            payload = {name: value_ for name, value_ in {**good, field: value}.items() if value_ is not GONE}
            # Only the front door can read an envelope.
            if field != "fastpath_envelope" or not isinstance(value, str):
                yield f"{field} {called}", payload, good
                # No row is without the time it was made.
                fits = type(value) is KINDS.get(field, str) or value is None and field != "created_at"
                if field in COLUMNS and fits and value != good.get(field):
                    yield f"{field} {called}, in its column alone", good, {**good, field: value}
                if field in COLUMNS:
                    yield f"{field} {called}, its column too", payload, payload
    yield from (both(name, **changes) for name, changes in _named(good))


def _named(good: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    yield "both marks", {"lease_mark": "settle,hb"}
    for called, request in {"a request id": "rlog_" + "0a" * 16, "a request id of no form": "rlog_x"}.items():
        yield called, {"gateway_request_id": request}
    for text in ("2026-10-14T14:00:00+00:00", "2026-10-14T14:00:00.000000Z", "2026-10-14T14:00:00.0Z",
                 "2026-10-14 14:00:00Z", "2026-10-14T14:00:00", "2026-10-14T16:00:00+02:00", "2026-10-14T14:00:00z"):
        yield f"ends at {text}", {"fastpath_end_of_life": text}
    for called, key in {"of another request": "another", "in no encoding": "key\ud800"}.items():
        yield f"the key {called}", {"idempotency_key": key}
    yield "the fingerprint of another request", {"idempotency_fingerprint": "0f" * 32}
    for tokens in ("stage_d_prompt_tokens", "stage_d_max_output_tokens"):
        for called, count in {"2**63-1": 2**63 - 1, "2**63": 2**63, "2**64+1": 2**64 + 1}.items():
            yield f"{tokens} {called}", {tokens: count}
    for called, (endpoints, models) in {
        "none": ([], []), "one model more": ([full.ENDPOINT_CREDITS_ID], [full.MODEL_ID, "b/y"]),
        "one endpoint more": ([full.ENDPOINT_CREDITS_ID, "b/y@q/prepaid"], [full.MODEL_ID]),
        **{f"{endpoint!r} of {model!r} too": ([full.ENDPOINT_CREDITS_ID, endpoint], [full.MODEL_ID, model])
           for endpoint, model in (
               ("b/y@q/prepaid", "b/y"), ("b/y@q/prepaid", "c/z"), ("@q/prepaid", ""), ("b/y@q/byok", "b/y"),
               ("b/y@/prepaid", "b/y"), ("b@y@q/prepaid", "b@y"), ("b/y@q/r/prepaid", "b/y"), ("b/y", "b/y"),
               ("b/y@q/prepaid\n", "b/y"), ("b\n/y@q/prepaid", "b\n/y"), (full.ENDPOINT_CREDITS_ID, full.MODEL_ID))},
    }.items():
        prices = json.loads(good["pricing_snapshot"])
        prices["candidates"] = [{**prices["candidates"][0], "endpoint_id": endpoint} for endpoint in endpoints]
        yield f"let in to {called}", {"candidate_endpoint_ids": endpoints, "candidate_model_ids": models,
                                      "pricing_snapshot": canonical_pricing_snapshot(prices)}
        if len(endpoints) > 1:
            prices["candidates"].reverse()
            yield f"let in to {called}, priced in another order", {
                "candidate_endpoint_ids": endpoints, "candidate_model_ids": models,
                "pricing_snapshot": canonical_pricing_snapshot(prices)}
    for called, text in _price_texts(good["pricing_snapshot"]):
        yield f"prices {called}", {"pricing_snapshot": text}


def _price_texts(good: str) -> Iterator[tuple[str, str]]:
    prices = json.loads(good)
    places: dict[str, tuple[Any, ...]] = {
        "": (), "candidate": ("candidates", 0), "rates": ("candidates", 0, "rates"),
        "tier": ("candidates", 0, "tiers", 0), "last tier": ("candidates", 0, "tiers", 1),
        "tier's rates": ("candidates", 0, "tiers", 0, "rates"),
    }
    for place, path in places.items():
        def at(document: Any, path: tuple[Any, ...] = path) -> dict[str, Any]:
            for step in path:
                document = document[step]
            return document

        for member in (*at(prices), "note"):
            for called, value in {**VALUES, "2**63": 2**63, "2**63-1": 2**63 - 1}.items():
                changed = copy.deepcopy(prices)
                if value is GONE:
                    at(changed).pop(member, None)
                else:
                    at(changed)[member] = value
                yield f"with {place} {member} {called}", canonical_pricing_snapshot(changed)
    yield "spaced out", json.dumps(prices, sort_keys=True)
    yield "in another order", json.dumps(dict(reversed(prices.items())), separators=(",", ":"))
    yield "after a space", " " + good
    yield "before a line", good + "\n"
    yield "said twice", good.replace('"v":', '"v":2,"v":')
    yield "in escapes", good.replace("fixture", "\\u0066ixture")
    yield "that end early", good[:-1]
    yield "with no tiers", canonical_pricing_snapshot(endpoint_pricing_document([full.ENDPOINT_CREDITS]))


def _not_streaming_intent(authorization: GatewayAuthorization) -> SettleOutboxRow:
    """The settle of a marked non-streaming row, with streamed false."""
    _case, intent = full._older_case("marked_not_streaming", dataclasses.replace(authorization, lease_mark=None), {
        "actual_input_tokens": 40, "actual_output_tokens": 30, "request_id": "req-vec-marked", "streamed": False,
        "elapsed_seconds": 2.25, "selected_model": full.MODEL_ID,
        "selected_endpoint": full.ENDPOINT_CREDITS_ID,
    })
    return intent


def _messages_intent(authorization: GatewayAuthorization, *, streamed: bool) -> SettleOutboxRow:
    """The settle of a marked messages row, streamed or not."""
    label = "marked_messages_stream" if streamed else "marked_messages_non_stream"
    _case, intent = full._older_case(label, dataclasses.replace(authorization, lease_mark=None), {
        "actual_input_tokens": 40, "actual_output_tokens": 30, "request_id": "req-vec-marked", "streamed": streamed,
        "route_type": "messages", "elapsed_seconds": 2.25, "selected_model": full.MODEL_ID,
        "selected_endpoint": full.ENDPOINT_CREDITS_ID,
    })
    return intent


def cases() -> list[dict[str, Any]]:
    """The rows that Python takes, each as its payload and the record sent for it."""
    good = json.loads(_authorization_payload_json(BASE))
    written = json_body(good)
    rows = [("as it is written", written, good), *(
        each for each in _changes(good) if (each[1], repr(each[2])) != (written, repr(good)))]
    intent, taken = _intent(), []
    with full._patched_env(BASE, full._settings()), mock.patch.object(fastpath_settle.logger, "error"):
        for name, payload, columns in rows:
            record = _record(_row(payload, columns), intent)
            if record is not None:
                taken.append({"name": name, "payload": payload, "columns": _columns(_row(payload, columns)),
                              "record": record.decode(), "admission": SEALED["Admission"]})
    not_streaming = dataclasses.replace(
        BASE, stage_d_reason=NOT_STREAMING_SNAPSHOT_REASON, fastpath_envelope="ENVELOPE",
    )
    ns_good = json.loads(_authorization_payload_json(not_streaming))
    ns_written = json_body(ns_good)
    ns_intent = _not_streaming_intent(not_streaming)
    with full._patched_env(not_streaming, full._settings()), mock.patch.object(fastpath_settle.logger, "error"):
        ns_record = _record(_row(ns_written, ns_good), ns_intent)
        assert ns_record is not None, "expected Python to take leased_not_streaming marked settle"
        taken.append({
            "name": "leased not streaming",
            "payload": ns_written,
            "columns": _columns(_row(ns_written, ns_good)),
            "record": ns_record.decode(),
            "admission": SEALED["Admission"],
        })
        second_marked = {**ns_good, "lease_mark": "settle,hb"}
        assert _record(_row(json_body(second_marked), second_marked), ns_intent) is None, (
            "expected Python to refuse leased_not_streaming with the second mark"
        )
    for label, streamed in (("leased messages non-stream", False), ("leased messages stream", True)):
        messages_row = dataclasses.replace(
            BASE, stage_d_reason=MESSAGES_SNAPSHOT_REASON, fastpath_envelope="ENVELOPE",
        )
        msg_good = json.loads(_authorization_payload_json(messages_row))
        msg_written = json_body(msg_good)
        msg_intent = _messages_intent(messages_row, streamed=streamed)
        with full._patched_env(messages_row, full._settings()), mock.patch.object(fastpath_settle.logger, "error"):
            msg_record = _record(_row(msg_written, msg_good), msg_intent)
            assert msg_record is not None, f"expected Python to take {label} marked settle"
            taken.append({
                "name": label,
                "payload": msg_written,
                "columns": _columns(_row(msg_written, msg_good)),
                "record": msg_record.decode(),
                "admission": SEALED["Admission"],
            })
            msg_second_marked = {**msg_good, "lease_mark": "settle,hb"}
            assert _record(_row(json_body(msg_second_marked), msg_second_marked), msg_intent) is None, (
                f"expected Python to refuse {label} with the second mark"
            )
    return taken


def _its_own(authorization: GatewayAuthorization) -> bool:
    """What the front door holds the row to: its envelope was sealed for it."""
    row = fastpath_settle.row_of(authorization, every=False)
    assert row is not None and SEALED is not None
    ends = [dt.datetime.fromisoformat(each["EndOfLife"]) for each in (row, SEALED)]
    return {**row, "EndOfLife": ends[0]} == {**SEALED, "EndOfLife": ends[1]}


def _record(row: dict[str, Any], intent: SettleOutboxRow) -> bytes | None:
    try:
        authorization = read_gateway_authorization(_OneRow(row), param_types, BASE.id)
        assert authorization is not None
        if authorization.lease_mark is None or not fastpath_settle.let_in(authorization, intent):
            return None
        record = fastpath_settle.marked_record(
            authorization, generation=fastpath_marked._frozen_generation(authorization, intent),
            charge=intent.actual_cost_micro)
        return record if _its_own(authorization) else None
    except (AuthorizationDataError, fastpath_settle.Undecided):
        return None


def settle() -> dict[str, Any]:
    """What Python commits for the good row, if it were to settle it itself."""
    _intent()
    row_id, _unmarked, call = full.finalize_by_case["marked"]
    call = {**call, "authorization_snapshot": BASE}
    committed = leased._settle_statements(row_id, BASE, call)
    return {"name": "marked", "authorize": leased._authorize_statements(BASE), "settle": committed,
            "rest": leased._rest_of_the_settle(row_id, BASE, call, committed)}


def render_settle() -> str:
    return json.dumps([settle()], sort_keys=True, indent=1) + "\n"


def render() -> str:
    """One JSON case per line so a diff shows only the cases that changed."""
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    SETTLE.write_text(render_settle(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(full.ROOT)} and {SETTLE.relative_to(full.ROOT)}")
