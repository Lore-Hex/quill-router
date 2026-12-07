from typing import Any

import httpx
import pytest

from scripts.pricing.prime_intellect_inventory import URL, discover, parse_inventory


def row(native: str = "Example/Example-1", **changes: Any) -> dict[str, Any]:
    return {"object": "model", "id": native, "serving": "hosted",
            "pricing": {"input_usd_per_mtok": "0.025", "output_usd_per_mtok": 0,
                        "cache_read_usd_per_mtok": None}, **changes}


def feed(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"object": "list", "data": list(rows)}


@pytest.mark.parametrize(("output", "expected"), [
    ("text", "chat"), ("embeddings", "embeddings"), ("decisions", "decisions"),
    ("rerank", "rerank"), ("transcription", "transcription"), ("other", "unknown"),
])
def test_tasks_and_units(output: str, expected: str) -> None:
    model, = parse_inventory(feed(row(specs={"modalities": {"output": [output]}})))
    assert model == {"native_id": "Example/Example-1", "task": expected, "serving": "hosted",
                     "pricing": {"input_usd_per_mtok": "0.025", "output_usd_per_mtok": "0"}}


def test_missing_gateway_specs_are_not_chat() -> None:
    model, = parse_inventory(feed(row(serving="gateway", specs=None)))
    assert (model["serving"], model["task"]) == ("gateway", "unknown")


@pytest.mark.parametrize("payload", [
    feed(), feed(row(), row("example/example-1")), feed(row(serving="unknown")),
    feed(row(specs={"modalities": {"output": ["decisions"]}}, output_modalities=["text"])),
    feed(row(pricing={"input_usd_per_mtok": 1})),
    *(feed(row(pricing={"input_usd_per_mtok": v, "output_usd_per_mtok": 1}))
      for v in (None, True, "NaN", "Infinity", "-0.1")),
    feed(row(pricing={"input_usd_per_mtok": 0.1, "output_usd_per_mtok": 0, "per_second": 1})),
])
def test_ambiguous_inventory_fails_closed(payload: Any) -> None:
    with pytest.raises(ValueError):
        parse_inventory(payload)


def test_complete_public_inventory_with_no_credentials() -> None:
    urls = []

    def serve(req: httpx.Request) -> httpx.Response:
        urls.append(str(req.url))
        assert "authorization" not in req.headers
        if req.url.query:
            return httpx.Response(200, json=feed(row("second/model", serving="gateway")))
        return httpx.Response(200, json={**feed(row()), "next_cursor": "2"})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert [m["native_id"] for m in discover(client)] == ["Example/Example-1", "second/model"]
    assert urls == [URL, URL + "?cursor=2"]
