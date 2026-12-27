from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from scripts.pricing import refresh
from scripts.pricing.base import ProviderPricingResult
from scripts.pricing.providers import databricks
from scripts.pricing.refresh import PROVIDER_SLUGS
from tests import catalog_vehicles
from tests.provider_holds import row_taken_down_by_refresh
from trusted_router.catalog import PROVIDERS
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.providers import OPENAI_COMPATIBLE_PROVIDERS, ProviderClient
from trusted_router.services.inference_errors import default_provider_secret_ref

FAST_1214 = "deepseek/deepseek-v4.1-flash-1214-fast"
FAST_ENDPOINT = "databricks-deepseek-v4-1-flash-1214-fast"


def _pricing_html() -> str:
    rows = {
        "DeepSeek V4.1 Flash (1214)": ("3.571", "14.286", "0.071"),
        "DeepSeek V4.1 Flash (1214) Fast": ("7.143", "28.571", "0.143"),
        "Kimi K3": ("42.857", "214.286", "4.286"),
        "GLM-5.2": ("20", "62.857", "3.714"),
        "Inkling": ("14.286", "57.857", "2.429"),
        "Qwen 3.5 122B": ("3.143", "31.429", "-"),
        "Qwen 3 Next 80B": ("2.143", "17.143", "-"),
        "GPT OSS 120B": ("2.143", "8.571", "-"),
        "GPT OSS 20B": ("1", "4.286", "-"),
        "Llama 4 Maverick": ("7.143", "21.429", "-"),
        "Llama 3.3 70B": ("7.143", "21.429", "-"),
        "Gemma 3 12B": ("2.143", "7.143", "-"),
        "Llama 3.1 8B": ("2.143", "6.429", "-"),
    }
    body = "".join(
        f"<tr><td>{label}</td><td>{prompt}</td><td>{completion}</td>"
        f"<td>{cached}</td></tr>"
        for label, (prompt, completion, cached) in rows.items()
    )
    return f"<table><tr><th>Model</th><th>Input</th><th>Output</th><th>Cache</th></tr>{body}</table>"


def _supported_models_html() -> str:
    return "\n".join(databricks.UPSTREAM_ID_MAP.values())


def test_fetch_admits_supported_models_from_second_document_page(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    def serve(req: httpx.Request) -> httpx.Response:
        urls.append(str(req.url))
        assert req.headers["Accept"] == "text/html"
        if str(req.url) == databricks.PRICING_URL:
            return httpx.Response(200, text=_pricing_html())
        if str(req.url) == databricks.SUPPORTED_MODELS_URL:
            return httpx.Response(200, text='<link rel="next" href="?page=2">')
        assert req.url.params["page"] == "2"
        return httpx.Response(200, text=_supported_models_html())

    client = httpx.Client(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(databricks.httpx, "Client", lambda **_: client)
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    for name in ("_DISCOVERED_MANIFEST_ROWS", "_LIVE_CANARY_HEALTHY_MODEL_IDS", "_LIVE_CANARY_CHECKED_MODEL_IDS"):
        monkeypatch.setattr(databricks, name, getattr(databricks, name))
    result = databricks.fetch()
    assert len(urls) == 3
    assert "openai/gpt-oss-20b" in result.prices


def test_databricks_parser_converts_official_dbu_rates_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABRICKS_DBU_USD", raising=False)
    prices, discovered = databricks._parse_catalog(
        _pricing_html(),
        _supported_models_html(),
    )

    assert set(prices) == set(databricks.EXPECTED_MODELS)
    fast = prices[FAST_1214].tiers[0]
    assert (fast.prompt_micro_per_m, fast.completion_micro_per_m, fast.prompt_cached_micro_per_m) == (
        500_000, 2_000_000, 10_000,
    )
    assert discovered[FAST_1214]["upstream_id"] == FAST_ENDPOINT
    assert discovered[FAST_1214]["context_length"] == 1_048_576
    assert prices["moonshotai/kimi-k3"].prompt_micro_per_m == 3_000_000
    assert prices["moonshotai/kimi-k3"].completion_micro_per_m == 15_000_000
    assert prices["moonshotai/kimi-k3"].tiers[0].prompt_cached_micro_per_m == 300_000
    assert prices["z-ai/glm-5.2"].prompt_micro_per_m == 1_400_000
    assert prices["z-ai/glm-5.2"].completion_micro_per_m == 4_400_000
    assert prices["openai/gpt-oss-20b"].prompt_micro_per_m == 70_000
    assert prices["openai/gpt-oss-20b"].completion_micro_per_m == 300_000
    assert discovered["z-ai/glm-5.2"]["upstream_id"] == "databricks-glm-5-2"
    assert discovered["moonshotai/kimi-k3"]["context_length"] == 1_048_576
    assert discovered["moonshotai/kimi-k3"]["input_modalities"] == ["text", "image"]
    expected_request = {
        "tier": 2,
        "status": "submitted",
        "submitted_on": "2026-08-19",
        "input_tokens_per_minute": 1_000_000,
        "output_tokens_per_minute": 100_000,
    }
    assert discovered["moonshotai/kimi-k3"]["account_rate_limit_request"] == expected_request
    assert discovered["z-ai/glm-5.2"]["account_rate_limit_request"] == expected_request
    assert discovered["thinkingmachines/inkling"]["account_rate_limit_request"] == expected_request
    assert "account_rate_limit_request" not in discovered["openai/gpt-oss-120b"]


def test_databricks_fast_requires_its_own_endpoint_and_price() -> None:
    supported = _supported_models_html()
    pricing = _pricing_html()
    for rates, docs in [
        (pricing, supported.replace(FAST_ENDPOINT, "databricks-deepseek-v4-1-flash-1214")),
        (pricing, supported.replace(FAST_ENDPOINT, FAST_ENDPOINT + "-preview")),
        (pricing.replace("DeepSeek V4.1 Flash (1214) Fast", "Other model"), supported),
    ]:
        prices, discovered = databricks._parse_catalog(rates, docs)
        assert FAST_1214 not in prices and FAST_1214 not in discovered


def test_databricks_parser_prunes_route_when_documented_endpoint_disappears() -> None:
    supported = _supported_models_html().replace("databricks-glm-5-2", "")
    prices, discovered = databricks._parse_catalog(_pricing_html(), supported)

    assert "z-ai/glm-5.2" not in prices
    assert "z-ai/glm-5.2" not in discovered


DATABRICKS_PRICING_2026_11_07 = (
    Path(__file__).parent / "fixtures/pricing/databricks_fm_serving_2026-11-07.html"
).read_text(encoding="utf-8")


def test_databricks_reads_only_the_standard_pay_per_token_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Refresh run 42359425520 held Databricks on a bare "empty pricing dict":
    # the page added Priority, Provisioned Throughput and Batch tables that
    # repeat each label (the last one won, with no per-token rate) and renamed
    # four rows. Rates match the manifest last published on 2026-09-06.
    monkeypatch.delenv("DATABRICKS_DBU_USD", raising=False)
    supported = _supported_models_html().replace("databricks-inkling", "")
    prices, _ = databricks._parse_catalog(DATABRICKS_PRICING_2026_11_07, supported)
    assert set(prices) == set(databricks.EXPECTED_MODELS) - {"thinkingmachines/inkling", FAST_1214}
    kimi = prices["moonshotai/kimi-k3"].tiers[0]  # not the Priority row (75 DBU)
    assert (kimi.prompt_micro_per_m, kimi.completion_micro_per_m, kimi.prompt_cached_micro_per_m) == (
        3_000_000, 15_000_000, 300_000,
    )
    assert prices["z-ai/glm-5.2"].completion_micro_per_m == 4_400_000  # "GLM-5.2, 5.3"
    assert prices["openai/gpt-oss-20b"].completion_micro_per_m == 300_000  # "GPT-OSS-20B"
    assert prices["qwen/qwen3-next-80b-a3b-instruct"].completion_micro_per_m == 1_200_000
    assert prices["meta-llama/llama-4-maverick"].completion_micro_per_m == 1_500_000


@pytest.mark.parametrize(
    ("old", "new", "match"),
    [
        ("<td>GPT-OSS-20B</td>", "<td>Llama 3.1 8B</td>", "twice"),
        ("Pay Per Token (DBU Per 1M Tokens)</th>", "Per Token Pricing</th>", "heading changed"),
    ],
)
def test_databricks_ambiguous_pay_per_token_table_fails_closed(old: str, new: str, match: str) -> None:
    assert old in DATABRICKS_PRICING_2026_11_07
    with pytest.raises(RuntimeError, match=match):
        databricks._parse_catalog(DATABRICKS_PRICING_2026_11_07.replace(old, new, 1), _supported_models_html())


def test_databricks_validation_failure_names_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Response:
        text = "<table></table>"

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def get(self, *_a: Any, **_kw: Any) -> _Response:
            return _Response()

    monkeypatch.setattr(databricks.httpx, "Client", _Client)
    with pytest.raises(RuntimeError, match=r"^databricks: empty pricing dict"):
        databricks.fetch()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "dbc-1234.cloud.databricks.com",
            "https://dbc-1234.cloud.databricks.com",
        ),
        (
            "https://adb-123.azuredatabricks.net/",
            "https://adb-123.azuredatabricks.net",
        ),
        (
            "https://dbc-123.gcp.databricks.com:443",
            "https://dbc-123.gcp.databricks.com",
        ),
    ],
)
def test_databricks_workspace_host_allowlist(raw: str, expected: str) -> None:
    assert databricks.normalize_workspace_host(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "http://dbc-1234.cloud.databricks.com",
        "https://dbc-1234.cloud.databricks.com:8443",
        "https://user@dbc-1234.cloud.databricks.com",
        "https://dbc-1234.cloud.databricks.com/path",
        "https://dbc-1234.cloud.databricks.com?next=evil",
        "https://cloud.databricks.com.evil.example",
        "https://127.0.0.1",
    ],
)
def test_databricks_workspace_host_rejects_unapproved_targets(raw: str) -> None:
    with pytest.raises(RuntimeError, match="approved workspace URL|is empty"):
        databricks.normalize_workspace_host(raw)


def test_databricks_fetch_uses_public_sources_without_operator_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __init__(self, text: str) -> None:
            self.text = text

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            self.responses = [
                FakeResponse(_pricing_html()),
                FakeResponse(_supported_models_html()),
            ]

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
            return self.responses.pop(0)

    monkeypatch.setattr(databricks.httpx, "Client", FakeClient)
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.setattr(databricks, "_DISCOVERED_MANIFEST_ROWS", {})
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", {"old"})
    monkeypatch.setattr(databricks, "_LIVE_CANARY_HEALTHY_MODEL_IDS", {"old"})

    result = databricks.fetch()

    assert set(result.prices) == set(databricks.EXPECTED_MODELS)
    assert databricks._LIVE_CANARY_CHECKED_MODEL_IDS == set()
    assert databricks._LIVE_CANARY_HEALTHY_MODEL_IDS == set()
    assert len(databricks._DISCOVERED_MANIFEST_ROWS) == len(databricks.EXPECTED_MODELS)


def test_databricks_fetch_runs_private_canary_when_pair_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __init__(self, text: str) -> None:
            self.text = text

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            self.responses = [
                FakeResponse(_pricing_html()),
                FakeResponse(_supported_models_html()),
            ]

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
            return self.responses.pop(0)

    monkeypatch.setattr(databricks.httpx, "Client", FakeClient)
    monkeypatch.setenv("DATABRICKS_TOKEN", "token")
    monkeypatch.setenv("DATABRICKS_HOST", "dbc-1234.cloud.databricks.com")
    calls: list[dict[str, Any]] = []

    def fake_probe(**kwargs: Any) -> bool:
        calls.append(copy.deepcopy(kwargs))
        return kwargs["model"] != "system.ai.glm-5-2"

    monkeypatch.setattr(
        databricks,
        "probe_openai_chat",
        fake_probe,
    )

    databricks.fetch()

    routed = {
        model_id for model_id in databricks.EXPECTED_MODELS
        if databricks.UPSTREAM_ID_MAP[model_id] not in {"databricks-kimi-k3", "databricks-inkling", FAST_ENDPOINT}
    }
    assert len(routed) == 9
    assert calls == [
        {
            "base_url": "https://dbc-1234.cloud.databricks.com/ai-gateway/mlflow/v1",
            "api_key": "token",
            "model": "system.ai." + databricks.UPSTREAM_ID_MAP[model_id].removeprefix("databricks-"),
            "max_tokens": 4,
            "require_usage": True,
            "require_message": True,
        }
        for model_id in databricks.EXPECTED_MODELS if model_id in routed
    ]
    assert databricks._LIVE_CANARY_CHECKED_MODEL_IDS == routed
    assert databricks._LIVE_CANARY_HEALTHY_MODEL_IDS == routed - {"z-ai/glm-5.2"}


def test_databricks_fetch_rejects_partial_private_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        text = _pricing_html()

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            self.calls = 0

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
            self.calls += 1
            response = FakeResponse()
            if self.calls == 2:
                response.text = _supported_models_html()
            return response

    monkeypatch.setattr(databricks.httpx, "Client", FakeClient)
    monkeypatch.setenv("DATABRICKS_TOKEN", "token")
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    with pytest.raises(RuntimeError, match="must be set together"):
        databricks.fetch()


def test_databricks_manifest_activates_only_models_with_passing_canaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manifest_path = tmp_path / "databricks.json"
    manifest_path.write_text(
        databricks.MANIFEST_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    prices, discovered = databricks._parse_catalog(
        _pricing_html(),
        _supported_models_html(),
    )
    checked = set(discovered)
    healthy = {"openai/gpt-oss-20b", "meta-llama/llama-3.1-8b-instruct"}
    monkeypatch.setattr(databricks, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(databricks, "_DISCOVERED_MANIFEST_ROWS", discovered)
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", checked)
    monkeypatch.setattr(databricks, "_LIVE_CANARY_HEALTHY_MODEL_IDS", healthy)
    monkeypatch.setenv("DATABRICKS_TOKEN", "token")
    monkeypatch.setenv("DATABRICKS_HOST", "dbc-1234.cloud.databricks.com")

    databricks.write_provider_manifest(
        ProviderPricingResult(
            slug="databricks",
            prices=prices,
            source="api",
            fetched_url=databricks.PRICING_URL,
        )
    )

    by_id = {
        row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    }
    # A passing canary activates the row. It does not lift the refresh's own
    # unserved-route hold, which the writer carries forward from the committed
    # row this test starts from.
    for model_id in healthy:
        assert "routable_reason" not in by_id[model_id] or row_taken_down_by_refresh(
            by_id[model_id]
        )
    held = set(databricks._OPERATOR_HOLD_REASONS)
    for model_id in checked - healthy - held:
        assert by_id[model_id]["routable"] is False
        assert by_id[model_id]["routable_reason"] == "provider-canary-failed"
    for model_id in held:
        assert by_id[model_id]["routable"] is False
        assert by_id[model_id]["routable_reason"] == databricks._OPERATOR_HOLD_REASONS[model_id]
    for model_id in (
        "moonshotai/kimi-k3",
        "thinkingmachines/inkling",
        "z-ai/glm-5.2",
    ):
        assert by_id[model_id]["account_rate_limit_request"] == {
            "tier": 2,
            "status": "submitted",
            "submitted_on": "2026-08-19",
            "input_tokens_per_minute": 1_000_000,
            "output_tokens_per_minute": 100_000,
        }


def test_databricks_is_prepaid_standard_privacy_and_not_byok() -> None:
    provider = PROVIDERS["databricks"]
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.stores_content is True
    assert provider.provider_zero_data_retention is False
    assert provider.provider_confidential_compute is False
    assert provider.provider_e2ee is False
    assert OPENAI_COMPATIBLE_PROVIDERS["databricks"][0] == ("DATABRICKS_TOKEN",)
    assert default_provider_secret_ref("databricks") == "env://DATABRICKS_TOKEN"
    assert "databricks" in PROVIDER_SLUGS


@pytest.mark.live_catalog
def test_databricks_canaried_manifest_routes_are_in_catalog() -> None:
    active = {
        row["id"]: row
        for row in json.loads(databricks.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
        if row.get("routable") is not False
    }
    dark = {
        row["id"]
        for row in json.loads(databricks.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
        if row.get("routable") is False
    }

    built = catalog_vehicles.registry_endpoints()
    for model_id, row in active.items():
        if provider_model_retired("databricks", model_id, row["upstream_id"]):
            assert f"{model_id}@databricks/prepaid" not in built
            continue
        endpoint = built[f"{model_id}@databricks/prepaid"]
        assert endpoint.upstream_id == row["upstream_id"]
        assert endpoint.usage_type == "Credits"
    for model_id in dark:
        assert f"{model_id}@databricks/prepaid" not in built


KIMI_K3 = "moonshotai/kimi-k3"
# A Databricks route with no scheduled retirement, so it stays served.
CONTROL = "openai/gpt-oss-120b"


@pytest.mark.live_catalog
def test_databricks_routes_held_for_disabled_account_access() -> None:
    assert databricks._OPERATOR_HOLD_REASONS == {
        KIMI_K3: "provider-access-unavailable",
        FAST_1214: "provider-access-unavailable",
    }
    committed = {
        row["id"]: row
        for row in json.loads(databricks.MANIFEST_PATH.read_text(encoding="utf-8"))["models"]
    }
    assert committed[FAST_1214]["upstream_id"] == FAST_ENDPOINT
    for model_id in (KIMI_K3, FAST_1214):
        assert committed[model_id]["routable"] is False
        assert committed[model_id]["routable_reason"] == "provider-access-unavailable"
    # The control serves, unless the refresh itself holds it as unserved.
    control_held = row_taken_down_by_refresh(committed[CONTROL])
    assert committed[CONTROL].get("routable") is not False or control_held
    built = catalog_vehicles.registry_endpoints()
    assert f"{KIMI_K3}@databricks/prepaid" not in built
    assert f"{FAST_1214}@databricks/prepaid" not in built
    assert (f"{CONTROL}@databricks/prepaid" in built) is not control_held


@pytest.mark.parametrize("held_id", [KIMI_K3, FAST_1214])
def test_databricks_hold_survives_refresh_and_passing_canary(
    held_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Neither a fresh public listing with a price nor a passing private canary
    # may re-admit the route: only deleting the hold entry does.
    manifest_path = tmp_path / "databricks.json"
    raw = json.loads(databricks.MANIFEST_PATH.read_text(encoding="utf-8"))
    for row in raw["models"]:
        if row["id"] == held_id:
            row["routable"] = True
            row.pop("routable_reason", None)
    manifest_path.write_text(json.dumps(raw), encoding="utf-8")
    prices, discovered = databricks._parse_catalog(_pricing_html(), _supported_models_html())
    assert discovered[held_id]["routable"] is True
    monkeypatch.setattr(databricks, "MANIFEST_PATH", manifest_path)
    monkeypatch.setattr(databricks, "_DISCOVERED_MANIFEST_ROWS", discovered)
    monkeypatch.setattr(databricks, "_LIVE_CANARY_CHECKED_MODEL_IDS", set(discovered))
    monkeypatch.setattr(databricks, "_LIVE_CANARY_HEALTHY_MODEL_IDS", set(discovered))
    monkeypatch.setenv("DATABRICKS_TOKEN", "token")
    monkeypatch.setenv("DATABRICKS_HOST", "dbc-1234.cloud.databricks.com")

    databricks.write_provider_manifest(
        ProviderPricingResult(
            slug="databricks", prices=prices, source="api", fetched_url=databricks.PRICING_URL,
        )
    )

    by_id = {
        row["id"]: row for row in json.loads(manifest_path.read_text(encoding="utf-8"))["models"]
    }
    assert by_id[held_id]["routable"] is False
    assert by_id[held_id]["routable_reason"] == "provider-access-unavailable"
    # The control carries no hold, unless the refresh's own unserved-route
    # hold was on the committed row this test starts from.
    assert "routable_reason" not in by_id[CONTROL] or row_taken_down_by_refresh(by_id[CONTROL])


@pytest.mark.parametrize("held_id", [KIMI_K3, FAST_1214])
def test_databricks_hold_stays_out_of_price_index_and_snapshot(
    held_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __init__(self, text: str) -> None:
            self.text = text

        def raise_for_status(self) -> None:
            return None

    class FakeClient:
        def __init__(self, **_kwargs: object) -> None:
            self.responses = [
                FakeResponse(_pricing_html()),
                FakeResponse(_supported_models_html()),
            ]

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def get(self, *_args: object, **_kwargs: object) -> FakeResponse:
            return self.responses.pop(0)

    monkeypatch.setattr(databricks.httpx, "Client", FakeClient)
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.setattr(databricks, "_DISCOVERED_MANIFEST_ROWS", {})

    result = databricks.fetch()

    assert held_id in result.prices
    assert result.price_index_model_ids is not None
    assert held_id not in result.price_index_model_ids
    assert CONTROL in result.price_index_model_ids
    # The hourly refresh drops held rows from snapshot endpoints (#2777).
    assert held_id in refresh._manifest_held_routes()["databricks"]
    snapshot = json.loads(
        (databricks.MANIFEST_PATH.parents[1] / "openrouter_snapshot.json").read_text(
            encoding="utf-8"
        )
    )
    # Fast is registered through provider manifests, not necessarily the snapshot.
    matches = [row for row in snapshot["models"] if row["id"] == held_id]
    if held_id == KIMI_K3:
        assert matches
    assert all(
        endpoint.get("tr_provider_slug") != "databricks"
        for model in matches
        for endpoint in model["endpoints"]
    )


def test_provider_client_requires_workspace_host() -> None:
    client = ProviderClient({"DATABRICKS_TOKEN": "token"})
    with pytest.raises(RuntimeError, match="DATABRICKS_HOST is required"):
        client._provider_base_url("databricks", "unused")
