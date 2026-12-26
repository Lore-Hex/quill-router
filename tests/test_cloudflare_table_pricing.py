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


@pytest.mark.parametrize("case", ["healthy", "disabled", "no-rate", "account", "conflict", "wrong-model", "no-usage"])
def test_public_prices_need_private_inventory_and_verified_usage(monkeypatch, tmp_path, case):
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "0" if case == "disabled" else "1")
    monkeypatch.setattr(cf, "MANIFEST_PATH", tmp_path / "cf.json")
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "fetch_html", lambda url: "" if case == "no-rate" else TABLE)
    props = {"context_length": 131000}
    if case in {"account", "conflict"}:
        monkeypatch.setattr(cf, "fetch_html", lambda url: pytest.fail("unnecessary HTML price lookup"))
        props["price"] = [{"unit": "per M input tokens", "price": 1},
                          {"unit": "per M output tokens", "price": 2},
                          {"unit": "per M cached input tokens", "price": 0.1}]
        if case == "conflict":
            props["price"].append({"unit": "per M input tokens", "price": 3})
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
    assert row["routable"] is (case in {"account", "healthy"})
    assert calls == ([NATIVE] if case in ("healthy", "account", "wrong-model", "no-usage") else [])
    if case == "account":
        assert row["input_token_price_per_m"] == 1_000_000
        assert row["output_token_price_per_m"] == 2_000_000
        assert row["cached_input_token_price_per_m"] == 100_000
    if case == "healthy":
        assert row["input_token_price_per_m"] == 17000
        assert row["output_token_price_per_m"] == 112000


@pytest.mark.parametrize("extra,price", [
    # Another meter beside the token rates, as Cloudflare's phone model has:
    # it must not replace the rate of a million tokens.
    ([{"unit": "per audio input minute", "price": 0.0011}, {"unit": "per audio output minute", "price": 0.002}],
     cf.ModelPrice(60_000, 240_000, prompt_cached_micro_per_m=6_000)),
    ([{"unit": "per M output tokens", "price": 0.24}], cf.ModelPrice(60_000, 240_000, prompt_cached_micro_per_m=6_000)),
    ([{"unit": "per M output tokens", "price": 0.0011}], None),
])
@pytest.mark.parametrize("first", [True, False])
def test_only_token_units_price_tokens(extra, price, first):
    items = [{"unit": "per M input tokens", "price": 0.06}, {"unit": "per M cached input tokens", "price": 0.006},
             {"unit": "per M output tokens", "price": 0.24}]
    properties = {"price": extra + items if first else items + extra}
    assert cf._model_price(properties) == price
    assert cf._other_units(properties) == {item["unit"] for item in extra if "audio" in item["unit"]}


@pytest.mark.parametrize("item", [
    {"unit": "per K input tokens", "price": 1},
    {"unit": "per M input tokens", "price": 1, "currency": "EUR"},
    {"unit": "per M input tokens", "price": 0},
    {"unit": "per M input tokens", "price": "NaN"},
])
def test_reject_unqualified_native_chat_price(item):
    props = {"price": [item, {"unit": "per M output tokens", "price": 2}]}
    assert cf._model_price(props, table_chat=True) is None
