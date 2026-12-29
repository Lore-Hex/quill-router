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


@pytest.mark.parametrize("case", ["healthy", "disabled", "no-rate", "account", "unconfirmed", "conflict", "wrong-model", "no-usage"])
def test_public_prices_need_private_inventory_and_verified_usage(monkeypatch, tmp_path, case):
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "0" if case == "disabled" else "1")
    monkeypatch.setattr(cf, "MANIFEST_PATH", tmp_path / "cf.json")
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "fetch_html", lambda url: "" if case == "no-rate" else TABLE)
    props = {"context_length": 131000}
    if case in {"account", "unconfirmed", "conflict"}:
        props["price"] = [{"unit": "per M input tokens", "price": 1}, {"unit": "per M output tokens", "price": 2}]
        if case == "account":
            monkeypatch.setattr(cf, "fetch_html", lambda url: TABLE.replace("0.017", "1").replace("0.112", "2"))
        if case == "conflict":
            monkeypatch.setattr(cf, "fetch_html", lambda url: pytest.fail("unnecessary HTML price lookup"))
            props["price"].append({"unit": "per M input tokens", "price": 3})
    monkeypatch.setattr(cf, "_account_catalog", lambda *a: ({"result": [
        {"name": NATIVE, "task": "Text Generation", "properties": props},
    ]}, {}))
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
        assert row["pricing_source"] == "Workers AI account API"
    if case == "healthy":
        assert row["input_token_price_per_m"] == 17000
        assert row["output_token_price_per_m"] == 112000


@pytest.mark.parametrize("extra", [
    # Charges that we do not bill, and a second price for the same tokens. An
    # item with "output" in its unit used to replace the output price.
    {"unit": "per audio output minute", "price": 0.002}, {"unit": "per M reasoning output tokens", "price": 5},
    {"unit": "per request", "price": 0.01}, {"unit": "per M output tokens", "price": 0.0011}, {"price": 0.01},
])
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("table_chat", [True, False])
def test_a_charge_that_we_do_not_bill_is_no_price(extra, first, table_chat):
    items = [{"unit": "per M input tokens", "price": 0.06}, {"unit": "per M output tokens", "price": 0.24}]
    assert cf._model_price({"price": items}, table_chat=table_chat) == cf.ModelPrice(60_000, 240_000)
    items = [extra, *items] if first else [*items, extra]
    assert cf._model_price({"price": items}, table_chat=table_chat) is None


def test_only_an_ordinary_model_may_leave_out_per_million():
    items = [{"unit": "input tokens", "price": 0.06}, {"unit": "output tokens", "price": 0.24}]
    assert cf._model_price({"price": items}) == cf.ModelPrice(60_000, 240_000)
    assert cf._model_price({"price": items}, table_chat=True) is None
    assert cf._model_price({"price": items[:1]}, input_only=True) is None


PHONE = "@cf/daily-co/phonellm-mini-alpha-2"
ORDINARY = "@cf/qwen/qwen3.8-27b"


def _quote(prompt, output, *more):
    return [{"unit": "per M input tokens", "price": prompt}, {"unit": "per M output tokens", "price": output}, *more]


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    """Refresh a committed manifest (id: price and on sale) from account quotes and a price table."""
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_API_TOKEN", "test")
    monkeypatch.setenv("CLOUDFLARE_WORKERS_AI_ACCOUNT_ID", "test")
    monkeypatch.setenv("TR_CLOUDFLARE_WORKERS_AI_ROUTABLE", "1")
    monkeypatch.setattr(cf, "MANIFEST_PATH", tmp_path / "cloudflare-workers-ai.json")
    monkeypatch.setattr(cf, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(cf, "UPSTREAM_ID_MAP", {})
    monkeypatch.setattr(cf, "_EARLY_ACCESS_MODELS", {})
    monkeypatch.setattr(cf, "_EARLY_ACCESS_PRICES", {})
    monkeypatch.setattr(cf, "probe_openai_chat", lambda **_kw: True)

    def refresh(committed, quotes, table=""):
        cf.MANIFEST_PATH.write_text(json.dumps({"provider": cf.SLUG, "models": [
            {"id": cf._canonical_model_id(native), "upstream_id": native, "context_length": 1000,
             "input_token_price_per_m": prompt, "output_token_price_per_m": output, "routable": on_sale,
             **({} if on_sale else {"routable_reason": "awaiting-price"})}
            for native, (prompt, output, on_sale) in committed.items()
        ]}))
        monkeypatch.setattr(cf, "fetch_html", lambda url: table)
        monkeypatch.setattr(cf, "_account_catalog", lambda *a: ({"result": [
            {"name": native, "task": "Text Generation", "properties": {"context_length": 1000, **properties}}
            for native, properties in quotes.items()
        ]}, {}))
        result = cf.fetch()
        cf.write_provider_manifest(result)
        rows = {row["upstream_id"]: row for row in json.loads(cf.MANIFEST_PATH.read_text())["models"]}
        return result, {
            native: (row.get("input_token_price_per_m"), row.get("output_token_price_per_m"), row["routable"])
            for native, row in rows.items()
        }

    return refresh


LIVE = {PHONE: (60_000, 240_000, True), ORDINARY: (450_000, 3_200_000, True), NATIVE: (17_000, 112_000, True)}
OTHERS = {ORDINARY: {"price": _quote(0.4, 3)}, NATIVE: {"price": _quote(0.017, 0.112)}}
PHONE_TABLE = f"<table><tr><td>{PHONE}</td><td>$0.060 per M input tokens $0.240 per M output tokens</td></tr></table>"


@pytest.mark.parametrize("table", [PHONE_TABLE, "", PHONE_TABLE.replace("0.240", "0.0011").replace("0.060", "0.05")])
def test_a_quote_that_the_price_table_does_not_confirm_holds_only_its_model(catalog, table):
    # Cloudflare's account API from 2026-12-21 on. The whole list stood still for it.
    result, rows = catalog(LIVE, {PHONE: {"price": _quote(0.06, 0.0011)}, **OTHERS}, table)
    assert rows == {**LIVE, ORDINARY: (400_000, 3_000_000, True)}
    assert list(result.price_holds) == ["daily-co/phonellm-mini-alpha-2"]
    assert "price table does not confirm" in result.price_holds["daily-co/phonellm-mini-alpha-2"]


@pytest.mark.parametrize("quote", [0.0011, 0.01])
@pytest.mark.parametrize("canary", [True, False])
@pytest.mark.parametrize("known", [True, False])
def test_no_sale_starts_at_a_quote_that_the_price_table_does_not_confirm(catalog, monkeypatch, quote, canary, known):
    """Not after a failed test or a missing price, and not when the model is new to us."""
    monkeypatch.setattr(cf, "probe_openai_chat", lambda **kw: canary or kw["model"] != PHONE)
    committed = {**LIVE, PHONE: (60_000, 240_000, False)} if known else {n: LIVE[n] for n in (ORDINARY, NATIVE)}
    result, rows = catalog(committed, {PHONE: {"price": _quote(0.06, quote)}, **OTHERS}, PHONE_TABLE)
    assert rows == {**LIVE, ORDINARY: (400_000, 3_000_000, True), PHONE: (None, None, False)}
    assert result.price_holds == {"daily-co/phonellm-mini-alpha-2": (
        "kept daily-co/phonellm-mini-alpha-2 off sale: Cloudflare's account API quotes a price that its price table "
        "does not confirm")}
    # The rest is refreshed, and it goes on sale once both say the same.
    if canary:
        result, rows = catalog(committed, {PHONE: {"price": _quote(0.06, 0.24)}, **OTHERS}, PHONE_TABLE)
        assert rows[PHONE] == LIVE[PHONE] and result.price_holds == {}


def test_a_price_that_is_kept_keeps_its_source(catalog):
    fee = {"unit": "per request", "price": 0.01}
    for quote in (_quote(0.06, 0.0011), _quote(0.06, 0.24, fee)):
        catalog(LIVE, {PHONE: {"price": quote}, **OTHERS}, PHONE_TABLE)
        rows = {row["upstream_id"]: row for row in json.loads(cf.MANIFEST_PATH.read_text())["models"]}
        assert "pricing_source" not in rows[PHONE] and rows[NATIVE]["pricing_source"] == "Workers AI account API"


def test_a_new_price_that_the_price_table_confirms_is_published(catalog):
    result, rows = catalog(LIVE, {PHONE: {"price": _quote(0.07, 0.3)}, **OTHERS},
                           PHONE_TABLE.replace("0.060", "0.070").replace("0.240", "0.300"))
    assert rows[PHONE] == (70_000, 300_000, True)
    assert result.price_holds == {}


@pytest.mark.parametrize("native", [PHONE, ORDINARY])
def test_a_quote_that_we_cannot_bill_keeps_a_models_price_and_starts_no_sale(catalog, native):
    fee = {"unit": "per request", "price": 0.01}
    quotes = {PHONE: {"price": _quote(0.06, 0.24)}, **OTHERS}
    prompt, output, _ = LIVE[native]
    quotes[native] = {"price": _quote(prompt / 1_000_000, output / 1_000_000, fee)}
    result, rows = catalog(LIVE, quotes, PHONE_TABLE)
    assert rows[native] == LIVE[native]
    assert "quotes none that we can bill" in result.price_holds[cf._canonical_model_id(native)]
    result, rows = catalog({**LIVE, native: (prompt, output, False)}, quotes, PHONE_TABLE)
    assert rows[native][2] is False
    assert result.price_holds == {}


def test_quotes_that_nobody_can_read_hold_the_whole_provider(catalog):
    fee = {"unit": "per request", "price": 0.01}
    quotes = {native: {"price": _quote(1, 2, fee)} for native in LIVE}
    quotes[NATIVE] = {"price": _quote(0.017, 0.112)}
    with pytest.raises(RuntimeError, match="2 of 3"):
        catalog(LIVE, quotes)


def test_a_price_that_we_wrote_by_hand_does_not_count_as_a_quote(catalog, monkeypatch):
    fee = {"unit": "per request", "price": 0.01}
    live = {**LIVE, "@cf/qwen/qwen3.8-9b": (100_000, 200_000, True)}
    quotes = {native: {"price": _quote(1, 2, fee)} for native in live}
    quotes[NATIVE], quotes[PHONE] = {"price": _quote(0.017, 0.112)}, {"price": _quote(0.06, 0.24)}
    monkeypatch.setattr(cf, "_EARLY_ACCESS_PRICES", {"moonshotai/kimi-k3": cf.ModelPrice(1, 2)})
    with pytest.raises(RuntimeError, match="2 of 4"):
        catalog(live, quotes)


@pytest.mark.parametrize("item", [
    {"unit": "per K input tokens", "price": 1},
    {"unit": "per M input tokens", "price": 1, "currency": "EUR"},
    {"unit": "per M input tokens", "price": 0},
    {"unit": "per M input tokens", "price": "NaN"},
])
def test_reject_unqualified_native_chat_price(item):
    props = {"price": [item, {"unit": "per M output tokens", "price": 2}]}
    assert cf._model_price(props, table_chat=True) is None
