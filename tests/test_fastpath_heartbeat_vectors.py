"""The gateway reads a front door's answers, and sends it heartbeats, as the Go
side does: both languages are held to the same files in fastpath/testdata.
"""

from __future__ import annotations

import base64
import dataclasses
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.terminal_corpus.async_v1_answers import _SyncFrontDoorClient
from trusted_router.services import fastpath_frontdoor as fd
from trusted_router.services.fastpath_heartbeat import compare_owner_rules
from trusted_router.storage_gcp_stage_d import HeartbeatResult

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "fastpath" / "testdata" / "heartbeat_fields_answers_v1.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_an_answer_is_read_as_go_reads_it(case: dict[str, Any]) -> None:
    raw = case["wire"].encode() if "wire" in case else bytes.fromhex(case["raw_hex"])
    # On this thread and by a still clock: the answer is what is read here, and
    # a worker's budget is real time.
    client = _SyncFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=1.5,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=raw)),
    )
    reads: list[Any] = [lambda: client.disposition(envelope="sealed")]
    if case["type"] == "TerminalAnswer":
        reads = [
            lambda: client.settle(envelope="sealed", charge=1, full=b"{}", money={}),
            lambda: client.refund(envelope="sealed", money={}),
        ]
    for read in reads:
        if case["accept"]:
            # As JSON text, where true is not 1 and null is not 0.
            data = dataclasses.asdict(read())
            if data["digest"] is not None:
                data["digest"] = base64.b64encode(data["digest"]).decode("ascii")
            got = json.dumps(data, sort_keys=True)
            assert got == json.dumps(case["expected"], sort_keys=True)
        else:
            with pytest.raises(fd.FrontDoorUnavailable):
                read()
    client.close()


@pytest.mark.parametrize("name, file", [
    ("heartbeat_fields_vectors", "heartbeat_fields_requests_v1.json"),
    ("heartbeat_rules_vectors", "heartbeat_rules_v1.json"),
])
def test_the_heartbeats_are_what_the_gateway_sends_now(name: str, file: str) -> None:
    path = ROOT / "scripts" / "fastpath" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    assert generator.OUTPUT.read_text() == generator.render(), (
        f"fastpath/testdata/{file} is stale: run `uv run python scripts/fastpath/{name}.py` "
        "and check the front door against it"
    )


def test_an_owners_word_by_its_rules_is_the_rows() -> None:
    """What the row says of each heartbeat, and what an owner said of it to Go's
    front door, checked and sent: a router finds the same in both."""
    rows, owners = (
        json.loads((ROOT / "fastpath" / "testdata" / name).read_text())
        for name in ("heartbeat_rules_v1.json", "heartbeat_rules_answers_v1.json")
    )
    assert [(row["name"], len(row["beats"])) for row in rows] == [(one["name"], len(one["beats"])) for one in owners]
    raw = b""
    client = _SyncFrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",),
        timeout_seconds=1.5,
        clock=lambda: 0.0,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=raw)),
    )
    for row, said in zip(rows, owners, strict=True):
        for beat, wire in zip(row["beats"], said["beats"], strict=True):
            result = HeartbeatResult(
                accepted=not beat["rule"], reason=beat["rule"] or None, held_seq=beat["before"],
                held_endpoint=beat["endpoint"], owner_rule=bool(beat["rule"]),
            )
            sent: dict[str, Any] = {
                "envelope": "sealed", "seq": beat["seq"], "digest": bytes.fromhex(beat["digest"]), "usage": 1,
                "counts": beat["counts"], "endpoint": beat["endpoint"],
            }
            raw = wire["tell"].encode()
            answers = [client.heartbeat(**sent, running=1, basis=None, tell=True)]
            if beat["rule"]:
                raw = wire["check"].encode()
                answers.append(client.check_heartbeat(**sent))
            for answer in answers:
                word = compare_owner_rules(result, answer, counts=beat["counts"])
                assert word == "same", (row["name"], beat, answer)
    client.close()
