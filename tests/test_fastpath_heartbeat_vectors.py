"""The gateway reads a front door's answers, and sends it heartbeats, as the Go
side does: both languages are held to the same two files in fastpath/testdata.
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


def test_the_heartbeats_are_what_the_gateway_sends_now() -> None:
    path = ROOT / "scripts" / "fastpath" / "heartbeat_fields_vectors.py"
    spec = importlib.util.spec_from_file_location("heartbeat_fields_vectors", path)
    assert spec and spec.loader
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    assert generator.OUTPUT.read_text() == generator.render(), (
        "fastpath/testdata/heartbeat_fields_requests_v1.json is stale: run "
        "`uv run python scripts/fastpath/heartbeat_fields_vectors.py` and check the front door against it"
    )
