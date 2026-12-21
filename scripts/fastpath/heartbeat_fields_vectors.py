"""Golden heartbeats: what the gateway sends for a leased stream, and what its
lease's owner must receive.

Each case goes through `_heartbeat_gateway_sync` and the real
`FrontDoorClient`, with the row, its transaction and the network stood in for.
`TestAGatewaysHeartbeatReachesItsOwnerAsSent` (fastpath/internal/frontdoor)
posts each body to a front door, with ENVELOPE replaced by one it sealed, and
`tests/test_fastpath_heartbeat_vectors.py` holds the file to this script.

    uv run python scripts/fastpath/heartbeat_fields_vectors.py
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import httpx
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from trusted_router.routes.internal import gateway  # noqa: E402
from trusted_router.schemas import GatewayHeartbeatRequest  # noqa: E402
from trusted_router.services import fastpath_frontdoor, fastpath_heartbeat, shape_counts  # noqa: E402
from trusted_router.storage_models import GatewayAuthorization  # noqa: E402
from trusted_router.types import UsageType  # noqa: E402

OUTPUT = ROOT / "fastpath" / "testdata" / "heartbeat_fields_requests_v1.json"

ZERO = {
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "price_tier_input_tokens": 0,
    "reasoning_tokens": 0,
}
SOME = {key: n for n, key in enumerate(ZERO, start=1)}
BIG = {key: (1 << 53) + n for n, key in enumerate(ZERO, start=1)}
FULL = {**ZERO, "input_tokens": 1 << 62, "output_tokens": (1 << 62) - 1, "reasoning_tokens": (1 << 63) - 1}

AUTHORIZATION = GatewayAuthorization(
    id="gwa-1",
    workspace_id="ws-1",
    key_hash="key-1",
    model_id="model-1",
    provider="provider-1",
    usage_type=UsageType.CREDITS,
    estimated_microdollars=300,
    credit_reservation_id="res-1",
    heartbeat_seq=0,
    stage_d_reason="ok",
    stage_d_prompt_tokens=100,
    stage_d_max_output_tokens=100,
    stage_d_boot_kid="boot-1",
    fastpath_envelope="ENVELOPE",
    fastpath_end_of_life="2026-10-08T13:00:00Z",
)


def _case(
    name: str,
    counts: dict[str, int],
    *,
    usage: dict[str, int] | None = None,
    seq: int = 2,
    endpoint: str = "provider-1/endpoint-1",
    running: int = 120,
    cap: int = 300,
    send: bool = True,
    rules: bool = False,
    refused: bool = False,
) -> dict[str, Any]:
    """A heartbeat whose usage is `usage`, or else `counts`, which are the
    counts its owner must receive. With `rules` the owner's are compared with the
    row's, which has `refused` it by one of them or not."""
    request = {
        "authorization_id": AUTHORIZATION.id,
        "elapsed_ms": 1000,
        "selected_endpoint_id": endpoint,
        "seq": seq,
        "started_at_ms": 1788307200000,
        "stream": True,
        "usage": usage or counts,
    }
    sent: list[str] = []

    def answer(call: httpx.Request) -> httpx.Response:
        sent.append(call.content.decode("utf-8"))
        return httpx.Response(200, json={"Status": "accepted", "Deadline": "2026-10-08T12:01:00Z"})

    accepted = SimpleNamespace(
        accepted=not refused, replay=False, seq=seq, expires_at_ms=1788307500000, cap_micro=cap, running_micro=running,
        reason="usage_regression" if refused else None, held_seq=seq - 1, owner_rule=refused,
    )
    store = SimpleNamespace(
        request_record_write_mode="typed",
        get_gateway_authorization=lambda _id: AUTHORIZATION,
        heartbeat_gateway_typed=lambda **_: accepted,
    )
    # Its clock stands, so the limit only ends a hang.
    client = fastpath_frontdoor.FrontDoorClient(
        lambda _budget: ("10.0.0.1:8080",), timeout_seconds=120.0, clock=lambda: 0.0, transport=httpx.MockTransport(answer),
    )
    # How its answer compares is nothing to the request.
    with mock.patch.object(fastpath_heartbeat, "record_owner_rules", return_value="same"), mock.patch.multiple(
        gateway,
        STORE=store,
        typed_billing_store=lambda _store: store,
        require_internal_gateway=lambda *_: None,
        _gateway_boot_auth_accepted=lambda *_: True,
        _cloud_trace_id=lambda _request: "-",
        _fastpath_front_door=lambda _settings: client,
        _fastpath_checks=lambda _settings: client,
        shape_counts=mock.MagicMock(),
    ):
        with contextlib.suppress(HTTPException):
            gateway._heartbeat_gateway_sync(
                mock.MagicMock(),
                GatewayHeartbeatRequest.model_validate(request),
                SimpleNamespace(  # type: ignore[arg-type]
                    heartbeat_grace_seconds=30, fastpath_heartbeat_fields=send, fastpath_heartbeat_rules=rules,
                    fastpath_marked_heartbeats=False,
                ),
                b"",
                shape_counts.Compared(),
            )
    client.close()
    [body] = sent

    canonical = json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8")
    owner: dict[str, Any] = {
        "GatewaySeq": seq,
        "Hash": base64.b64encode(hashlib.sha256(canonical).digest()).decode("ascii"),
        "Usage": counts["input_tokens"] + counts["output_tokens"],
        "Running": 0 if refused else min(running, cap),
    }
    if rules:
        owner["Check" if refused else "Tell"] = True
    if seq == 1 and not refused:
        basis = fastpath_heartbeat.basis(AUTHORIZATION, selected_endpoint_id=endpoint)
        owner["Basis"] = base64.b64encode(basis).decode("ascii")
    if seq > 1:
        owner["EchoGranted"] = True
    if send:
        owner |= {"Counts": counts, "Endpoint": endpoint}
    return {"name": name, "body": body, "owner": owner}


def cases() -> list[dict[str, Any]]:
    return [
        _case("a first heartbeat, with its basis", SOME, seq=1),
        _case("a later heartbeat", SOME),
        _case("no tokens yet", ZERO, seq=1, running=0),
        _case(
            "the actual counts before the estimated ones",
            {**ZERO, "input_tokens": 40, "cache_read_input_tokens": 7},
            usage={
                "actual_input_tokens": 40, "actual_output_tokens": 0,
                "input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 7,
            },
        ),
        _case("counts a float would round", BIG, running=(1 << 53) + 7, cap=(1 << 53) + 9),
        _case("the largest counts", FULL),
        _case("an endpoint of 128 four-byte characters", SOME, endpoint="\U0001f600" * 128),
        _case("an endpoint with control characters inside", SOME, endpoint="a\x00b\nc\x1cd\x7fe\u2028f\x1c"),
        _case("an endpoint that Go would escape", SOME, endpoint="<" * 128),
        _case("a running charge above the cap", SOME, running=420),
        _case("the setting off", SOME, seq=1, send=False),
        _case("a first heartbeat whose owner tells what it holds", SOME, seq=1, rules=True),
        _case("a later heartbeat whose owner tells what it holds", SOME, rules=True),
        _case("a heartbeat that the row refused, checked", SOME, rules=True, refused=True),
    ]


def render() -> str:
    """The file's text: one case a line, so a change shows as the cases it changes."""
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases()]
    return "[\n" + ",\n".join(lines) + "\n]\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
