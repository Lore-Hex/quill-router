"""What Python takes of a marked row, held to what the lease's auditor writes and
to what an authorize writes (docs/design/fast-admission-terminals.md section 4.4)."""

from __future__ import annotations

import datetime as dt
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.cloud.spanner_v1 import param_types

from trusted_router.services import fastpath_settle
from trusted_router.stage_d import LEASED_SNAPSHOT_REASONS, billing_pricing_snapshot
from trusted_router.storage_codec import json_body
from trusted_router.storage_gcp_request_records import read_gateway_authorization
from trusted_router.types import UsageType

ROOT = Path(__file__).parents[1]
TESTDATA = ROOT / "fastpath/testdata"


@pytest.fixture(scope="module")
def vectors() -> Any:
    with pytest.MonkeyPatch.context() as path:
        path.syspath_prepend(str(ROOT / "scripts/fastpath"))
        return importlib.import_module("marked_row_vectors")


def test_the_rows_that_python_takes_are_the_ones_that_the_auditor_is_held_to(vectors: Any) -> None:
    text = (TESTDATA / "marked_rows_v1.json").read_text(encoding="utf-8")
    assert text == vectors.render()
    both = [case for case in json.loads(text) if case["name"] == "both marks"]
    assert len(both) == 1
    assert both[0]["columns"]["lease_mark"] == "settle,hb"
    payload = json.loads(both[0]["payload"])
    assert payload["lease_mark"] == "settle,hb" and payload["heartbeat_seq"] == 0
    for field in ("heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage"):
        assert field not in payload
    not_streaming = [case for case in json.loads(text) if case["name"] == "leased not streaming"]
    assert len(not_streaming) == 1
    assert not_streaming[0]["columns"]["lease_mark"] == "settle"
    ns_payload = json.loads(not_streaming[0]["payload"])
    assert ns_payload["stage_d_reason"] == "leased_not_streaming"
    assert ns_payload["lease_mark"] == "settle" and ns_payload["heartbeat_seq"] == 0
    for name in ("leased messages non-stream", "leased messages stream"):
        matched = [case for case in json.loads(text) if case["name"] == name]
        assert len(matched) == 1, name
        assert matched[0]["columns"]["lease_mark"] == "settle", name
        msg_payload = json.loads(matched[0]["payload"])
        assert msg_payload["stage_d_reason"] == "leased_messages", name
        assert msg_payload["lease_mark"] == "settle" and msg_payload["heartbeat_seq"] == 0, name


@pytest.mark.parametrize("beats", [{}, {
    "heartbeat_seq": 7, "heartbeat_at": dt.datetime(2026, 10, 14, 12, 0, 3, 250_000, tzinfo=dt.UTC),
    "heartbeat_hash": "hash-7", "started_at": dt.datetime(2026, 10, 14, 12, 0, 3, tzinfo=dt.UTC),
    "selected_endpoint_id": "fixture-lab/model-v1@fixture-provider/prepaid", "delivered_usage": '{"output_tokens":5}'}],
    ids=["no heartbeat", "heartbeats"])
def test_the_settle_that_the_writer_is_held_to_is_of_a_row_that_python_reads(vectors: Any, beats: dict[str, Any]) -> None:
    """Before it and after: the writer's tests find its rows to be these, with and
    without heartbeats (TestWriteSettlesWritesWhatPythonWrites)."""
    text = (TESTDATA / "marked_settle_v1.json").read_text(encoding="utf-8")
    assert text == vectors.render_settle()
    [golden] = json.loads(text)
    admit, end = ({name: each["value"] for name, each in statement["params"].items()}
                  for statement in (golden["authorize"][1], golden["settle"][0]))
    row = {**admit, **beats, "settled": False, "created_at": dt.datetime.fromisoformat(admit["created_at"])}
    read = read_gateway_authorization(vectors._OneRow(row), param_types, row["authorization_id"])
    assert read is not None and (read.lease_mark, read.settled, read.heartbeat_seq) == ("settle", False, beats.get("heartbeat_seq", 0))
    said = {name: value.isoformat().replace("+00:00", "Z") if isinstance(value, dt.datetime) else value
            for name, value in {"heartbeat_seq": 0, **beats}.items()}
    ended = {**row, "settled": True, "finalization_outcome": "settled",
             "finalized_cost_microdollars": end["finalized_cost_microdollars"],
             "payload": json.dumps({**json.loads(end["payload"]), **said})}
    read = read_gateway_authorization(vectors._OneRow(ended), param_types, row["authorization_id"])
    assert read is not None and (read.settled, read.finalized_cost_microdollars) == (True, 100)


def test_each_column_is_taken_away_alone_too(vectors: Any) -> None:
    """Python takes no such row, so the list of those that it takes does not show
    that they were tried."""
    good = json.loads(vectors._authorization_payload_json(vectors.BASE))
    filled = {name for name in vectors.COLUMNS if good.get(name) is not None} - {"created_at"}
    assert len(filled) >= 14
    tried = [(payload, columns) for _name, payload, columns in vectors._changes(good)]
    for name in filled:
        assert (json_body(good), {**good, name: None}) in tried, name


def _admitted() -> list[Any]:
    """Every golden request let in by a lease whose settles can be marked, which
    the edge writes the same rows for (fastpath/internal/authorize)."""
    found = []
    for name in ("authorize_cases_v1.json", "authorize_async_cases_v1.json"):
        for case in json.loads((TESTDATA / name).read_text(encoding="utf-8"))["cases"]:
            row = (case.get("expect") or {}).get("authorization_row")
            if row and json.loads(row["payload"]).get("stage_d_reason") in ({"ok"} | LEASED_SNAPSHOT_REASONS):
                found.append(pytest.param(row, id=case["name"]))
    return found


ADMITTED = _admitted()


def test_there_are_admitted_rows_to_read() -> None:
    assert len(ADMITTED) >= 49


@pytest.mark.parametrize("row", ADMITTED)
def test_a_row_as_an_authorize_writes_it_is_taken(vectors: Any, row: dict[str, Any]) -> None:
    """Refused, its settles would be retried for ever. One that its own case did not
    mark is as it would be, marked."""
    payload = json.loads(row["payload"])
    if row.get("lease_mark") is None and "lease_mark" not in payload:
        row = {**row, "lease_mark": "settle", "payload": json_body({**payload, "lease_mark": "settle"})}
    row = {**row, "lease_id": "a-lease",
           "created_at": dt.datetime.fromtimestamp(row["created_at_us"] / 1_000_000, tz=dt.UTC)}
    read = read_gateway_authorization(vectors._OneRow(row), param_types, row["authorization_id"])
    assert read is not None and read.lease_mark == row["lease_mark"] and read.lease_mark in {"settle", "settle,hb"}
    assert billing_pricing_snapshot(read) is not None  # as a mark asks (services/fastpath_marks.py)
    served: Any = SimpleNamespace(usage_type=UsageType.CREDITS, model=read.model_id, provider=read.provider,
                                  total_cost_microdollars=3)
    assert fastpath_settle._unrecordable(read, served, 3) is None
