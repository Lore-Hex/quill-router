import json

import httpx
import pytest

from scripts.pricing.providers import cloudflare_workers_ai as cf

NATIVE = "@cf/ibm-granite/granite-4.0-h-micro"
USD = "$0.017 per M input tokens<br>$0.112 per M output tokens"
TABLE = f"<table><tr><td>{NATIVE}</td><td>{USD}</td><td>1542 neurons</td></tr></table>"


@pytest.mark.parametrize("bad", [
    TABLE + TABLE, TABLE.replace(NATIVE, NATIVE + "-preview"),
    TABLE.replace("$0.017", "$0"), TABLE.replace("output", "cached input"),
    TABLE.replace("M output", "K output"), TABLE.replace("$0.112", "EUR 0.112"),
])
def test_table_requires_unambiguous_per_million_usd(bad):
    assert cf._table_chat_prices(bad) == {}


@pytest.mark.parametrize("case", ["healthy", "disabled", "no-rate", "conflict", "wrong-model", "no-usage"])
def test_public_prices_need_private_inventory_and_verified_usage(monkeypatch, tmp_path, case):
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "0" if case == "disabled" else "1")
    monkeypatch.setattr(cf, "MANIFEST_PATH", tmp_path / "cf.json")
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "fetch_html", lambda url: "" if case == "no-rate" else TABLE)
    props = {"context_length": 131000}
    if case == "conflict":
        props["price"] = [{"unit": "per M input tokens", "price": 1},
                          {"unit": "per M output tokens", "price": 2}]
    monkeypatch.setattr(cf, "_account_catalog", lambda *a: {"result": [
        {"name": NATIVE, "task": "Text Generation", "properties": props},
    ]})
    calls = []

    def post(url, *, headers, json, **kwargs):
        assert url.endswith("/ai/v1/chat/completions")
        assert headers["cf-aig-collect-log"] == headers["cf-aig-collect-log-payload"] == "false"
        calls.append(json["model"])
        return httpx.Response(200, json={"model": NATIVE if case != "wrong-model" else "wrong",
            "usage": {} if case == "no-usage" else {
                "prompt_tokens": 33, "completion_tokens": 3, "total_tokens": 36,
            }, "choices": [{"message": {"content": "PONG"}}]})

    monkeypatch.setattr(httpx, "post", post)
    cf.write_provider_manifest(cf.fetch())
    row = next(m for m in json.loads(cf.MANIFEST_PATH.read_text())["models"] if m["id"] == NATIVE[4:])
    assert row["routable"] is (case == "healthy")
    assert calls == ([NATIVE] if case in ("healthy", "wrong-model", "no-usage") else [])
    if case == "healthy":
        assert row["input_token_price_per_m"] == 17000
        assert row["output_token_price_per_m"] == 112000
