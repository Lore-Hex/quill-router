from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from scripts.pricing import openai_catalog
from scripts.pricing.providers import nvidia_nim
from tests import catalog_vehicles
from tests.pinned_manifests import NVIDIA_NIM_LLAMA_3_2_11B_VISION, build_manifest_rows
from trusted_router.catalog_data import (
    DEEPSEEK_V4_PRO_0813_MODEL_ID,
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    PROVIDERS,
)
from trusted_router.provider_contracts import provider_model_operator_held
from trusted_router.provider_lifecycle import provider_model_retired

LLM_REFERENCE_HTML = """
<section>
  <h2>Large Language models</h2>
  <a class="Sidebar-link_parent"><span>deepseek-ai / deepseek-v4-flash-0731</span></a>
  <a class="Sidebar-link_parent"><span>meta / llama-3.1-8b-instruct</span></a>
  <a class="Sidebar-link_parent"><span>thinking machines / inkling</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-0</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-1</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-2</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-3</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-4</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-5</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-6</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-7</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-8</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-9</span></a>
  <a class="Sidebar-link_parent"><span>vendor / model-10</span></a>
</section>
"""


def _install_catalog(monkeypatch, rows: list[dict[str, str]]) -> list[str]:
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"data": rows})

    class FakeClient(httpx.Client):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(nvidia_nim.httpx, "Client", FakeClient)
    monkeypatch.setattr(nvidia_nim, "fetch_html", lambda _url: LLM_REFERENCE_HTML)
    return seen_auth


def test_parse_llm_reference_normalizes_provider_names() -> None:
    assert nvidia_nim.parse_llm_reference_model_ids(LLM_REFERENCE_HTML) >= {
        "deepseek/deepseek-v4-flash-0731",
        "meta-llama/llama-3.1-8b-instruct",
        "thinkingmachines/inkling",
    }


def test_nvidia_nim_candidate_filter_keeps_new_chat_and_blocks_specialists() -> None:
    assert nvidia_nim._looks_like_chat_model("moonshotai/kimi-k3") is True
    assert nvidia_nim._looks_like_chat_model("nvidia/nemotron-safety-guard") is False
    assert nvidia_nim._looks_like_chat_model("nvidia/nemotron-content-safety") is False
    assert nvidia_nim._looks_like_chat_model("nvidia/riva-translate-4b") is False
    assert nvidia_nim._looks_like_chat_model("nvidia/nv-embed-v2") is False
    assert nvidia_nim._looks_like_chat_model("nvidia/nemotron-3.5-decision-8b") is False


def test_nvidia_nim_discovers_canaries_and_holds_non_chat_models(monkeypatch, tmp_path) -> None:
    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(11)]
    rows.extend(
        [
            {"id": "deepseek-ai/deepseek-v4-flash-0731", "object": "model"},
            {"id": "nvidia/nv-embed-v1", "object": "model"},
        ]
    )
    seen_auth = _install_catalog(monkeypatch, rows)
    probed: list[str] = []

    def probe(**kwargs) -> bool:
        probed.append(kwargs["model"])
        assert kwargs["require_message"] is True
        return kwargs["model"] != "vendor/model-1"

    manifest = tmp_path / "nvidia-nim.json"
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", probe)
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)

    result = nvidia_nim.fetch()
    nvidia_nim.write_provider_manifest(result)

    assert seen_auth == ["Bearer nim-test-key"]
    assert "nvidia/nv-embed-v1" not in probed
    assert "deepseek-ai/deepseek-v4-flash-0731" in probed
    payload = json.loads(manifest.read_text())
    by_id = {row["id"]: row for row in payload["models"]}
    assert payload["model_count"] == 13
    assert by_id["deepseek/deepseek-v4-flash-0731"].get("routable", True)
    assert by_id["vendor/model-1"]["routable_reason"] == "provider-canary-failed"
    non_chat = by_id["nvidia/nv-embed-v1"]
    assert non_chat["model_type"] == "discovery"
    assert non_chat["endpoints"] == []
    assert non_chat["routable"] is False
    assert non_chat["routable_reason"] == "unsupported-chat-endpoint"
    assert non_chat["input_token_price_per_m"] == 2_000_000
    assert non_chat["output_token_price_per_m"] == 10_000_000
    assert result.prices["vendor/model-0"] == nvidia_nim._CONSERVATIVE_HOSTED_PRICE
    assert result.prices["nvidia/nv-embed-v1"] == nvidia_nim._CONSERVATIVE_HOSTED_PRICE


@pytest.mark.parametrize(
    "legacy_reason",
    ["production-entitlement-required", "unsupported-chat-endpoint"],
)
def test_nvidia_nim_recanaries_machine_held_chat_routes(
    monkeypatch, tmp_path, legacy_reason: str
) -> None:
    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(12)]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    manifest.write_text(
        json.dumps(
            {
                "provider": "nvidia-nim",
                "models": [
                    {
                        "id": "vendor/model-0",
                        "routable": False,
                        "routable_reason": legacy_reason,
                    }
                ],
            }
        )
    )
    probed: list[str] = []
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")

    def probe(**kwargs) -> bool:
        probed.append(kwargs["model"])
        return True

    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", probe)
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)

    result = nvidia_nim.fetch()
    nvidia_nim.write_provider_manifest(result)

    assert "vendor/model-0" in probed
    payload = json.loads(manifest.read_text())
    migrated = next(row for row in payload["models"] if row["id"] == "vendor/model-0")
    assert migrated.get("routable", True) is True
    assert "routable_reason" not in migrated


@pytest.mark.parametrize("healthy", [False, True])
@pytest.mark.parametrize("size", ["11b", "90b"])
def test_nvidia_stalled_vision_route_requires_successful_recovery_canary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, healthy: bool, size: str,
) -> None:
    from scripts.pricing.manifest import models_requiring_canary
    from trusted_router import catalog_ingest

    model = f"meta-llama/llama-3.2-{size}-vision-instruct"
    upstream = f"meta/llama-3.2-{size}-vision-instruct"
    rows = [{"id": f"vendor/model-{index}"} for index in range(11)] + [{"id": upstream}]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    manifest.write_text(json.dumps({"provider": "nvidia-nim", "models": [{
        "id": model, "upstream_id": upstream, "model_type": "chat",
        "endpoints": ["chat/completions"], "routable": False,
        "routable_reason": "provider-canary-failed",
    }]}))
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nvidia_nim, "_DISCOVERED_ROWS", {})
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "test-key")
    probed: list[str] = []

    def probe(**kwargs) -> bool:
        probed.append(kwargs["model"])
        assert kwargs["require_message"] is True
        return healthy if kwargs["model"] == upstream else True

    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", probe)
    assert models_requiring_canary(manifest, {model}) == {model}
    nvidia_nim.write_provider_manifest(nvidia_nim.fetch())
    assert upstream in probed
    row = next(row for row in json.loads(manifest.read_text())["models"] if row["id"] == model)
    assert row["routable"] is healthy
    assert row.get("routable_reason") == (None if healthy else "provider-canary-failed")
    assert models_requiring_canary(manifest, {model}) == (set() if healthy else {model})

    monkeypatch.setattr(catalog_ingest, "_PROVIDER_MODELS_DIR", tmp_path)
    _, endpoints = catalog_ingest._supplemental_provider_models_and_endpoints()
    assert (f"{model}@nvidia-nim/prepaid" in endpoints) is healthy


def _write_manifest(manifest: Path, rows: list[dict[str, object]]) -> None:
    manifest.write_text(json.dumps({"provider": "nvidia-nim", "models": rows}))


def test_nvidia_nim_recanaries_every_live_route_on_every_refresh(monkeypatch, tmp_path) -> None:
    live = {f"vendor/model-{index}" for index in range(6)}
    manifest = tmp_path / "nvidia-nim.json"
    _write_manifest(
        manifest,
        [{"id": model_id, "model_type": "chat"} for model_id in sorted(live)]
        + [{"id": "vendor/held", "routable": False, "routable_reason": "provider-canary-failed"}],
    )
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)

    for hour in range(24):
        checked = nvidia_nim._models_to_canary(
            live | {"vendor/held"}, now=datetime(2026, 11, 15, hour, tzinfo=UTC)
        )
        assert checked == live | {"vendor/held"}


def test_nvidia_nim_live_route_failing_recanary_is_held_and_passing_stays_live(
    monkeypatch, tmp_path
) -> None:
    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(12)]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    _write_manifest(
        manifest,
        [{"id": row["id"], "upstream_id": row["id"], "model_type": "chat"} for row in rows[:11]]
        + [{
            "id": "vendor/model-11", "upstream_id": "vendor/model-11", "model_type": "chat",
            "routable": False, "routable_reason": "provider-canary-failed",
        }],
    )
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    probed: list[str] = []

    def probe(**kwargs) -> bool:
        probed.append(kwargs["model"])
        return kwargs["model"] != "vendor/model-0"

    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", probe)

    nvidia_nim.write_provider_manifest(nvidia_nim.fetch())

    assert sorted(probed) == sorted(row["id"] for row in rows)
    by_id = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert by_id["vendor/model-0"]["routable"] is False
    assert by_id["vendor/model-0"]["routable_reason"] == "provider-canary-failed"
    for index in range(1, 11):
        assert by_id[f"vendor/model-{index}"].get("routable", True) is True
        assert "routable_reason" not in by_id[f"vendor/model-{index}"]
    # The held route passed, so the ordinary canary-failed lift applies.
    assert by_id["vendor/model-11"].get("routable", True) is True
    assert "routable_reason" not in by_id["vendor/model-11"]

    # The newly held route is re-canaried next refresh and lifts on a pass.
    probed.clear()
    def passing_probe(**kwargs) -> bool:
        probed.append(kwargs["model"])
        return True

    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", passing_probe)
    nvidia_nim.write_provider_manifest(nvidia_nim.fetch())
    assert "vendor/model-0" in probed
    by_id = {row["id"]: row for row in json.loads(manifest.read_text())["models"]}
    assert by_id["vendor/model-0"].get("routable", True) is True
    assert "routable_reason" not in by_id["vendor/model-0"]


def test_live_route_recanary_is_an_explicit_per_provider_opt_in(tmp_path) -> None:
    from scripts.pricing.manifest import models_requiring_canary

    manifest = tmp_path / "other.json"
    _write_manifest(manifest, [{"id": "vendor/live", "model_type": "chat"}])
    # The shared selector every other provider uses still skips live routes.
    assert models_requiring_canary(manifest, {"vendor/live"}) == frozenset()

    providers_dir = Path(nvidia_nim.__file__).resolve().parent
    opted_in = {
        path.name
        for path in providers_dir.glob("*.py")
        if "routable_models_to_recheck" in path.read_text(encoding="utf-8")
    }
    # Each opt-in is deliberate: NVIDIA NIM (flaky trial endpoint, #2627) and
    # Neurometric (task routes 404 while still listed, QUILL-ROUTER-HF).
    assert opted_in == {"nvidia_nim.py", "neurometric.py"}


def test_nvidia_nim_live_recanary_cap_rotates_over_every_live_route(monkeypatch, tmp_path) -> None:
    # The shipped cap keeps one refresh's live probes bounded.
    assert 0 < nvidia_nim.MAX_LIVE_RECHECKS_PER_RUN <= 24
    live = {f"vendor/model-{index}" for index in range(23)}
    manifest = tmp_path / "nvidia-nim.json"
    _write_manifest(manifest, [{"id": model_id, "model_type": "chat"} for model_id in sorted(live)])
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nvidia_nim, "MAX_LIVE_RECHECKS_PER_RUN", 5)

    covered: set[str] = set()
    for hour in range(5):  # ceil(23 / 5) hourly refreshes
        checked = nvidia_nim._models_to_canary(live, now=datetime(2026, 11, 15, hour, tzinfo=UTC))
        assert len(checked) == 5
        covered |= checked
    assert covered == live


def test_bad_nvidia_hour_holds_live_routes_through_both_mass_prune_guards(
    monkeypatch, tmp_path
) -> None:
    from scripts.pricing.base import guard_manifest_prune

    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(12)]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    _write_manifest(
        manifest,
        [{"id": row["id"], "upstream_id": row["id"], "model_type": "chat"} for row in rows],
    )
    before_rows = json.loads(manifest.read_text())["models"]
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", lambda **_kwargs: False)

    result = nvidia_nim.fetch()
    notes = nvidia_nim.write_provider_manifest(result)

    assert not any("mass-prune" in note for note in notes)
    after_rows = json.loads(manifest.read_text())["models"]
    assert all(row["routable"] is False for row in after_rows)
    assert {row["routable_reason"] for row in after_rows} == {"provider-canary-failed"}
    # Without this run's canary evidence the guard would veto every hold.
    assert guard_manifest_prune(before_rows, after_rows, provider_slug="nvidia-nim") is before_rows
    confirmed = nvidia_nim.confirmed_manifest_quarantines(result, before_rows, after_rows)
    assert confirmed == {row["id"] for row in rows}
    guarded = guard_manifest_prune(
        before_rows, after_rows, provider_slug="nvidia-nim", confirmed_disabled_ids=confirmed,
    )
    assert guarded is after_rows


def test_nvidia_routes_leave_sale_together_only_at_the_third_bad_refresh(monkeypatch, tmp_path) -> None:
    from scripts.pricing import refresh

    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(12)]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    _write_manifest(manifest, [{"id": row["id"], "upstream_id": row["id"], "model_type": "chat"} for row in rows])
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", lambda **_kwargs: False)

    on_sale = []
    for _refresh in range(3):
        assert refresh._write_provider_manifests({"nvidia_nim": nvidia_nim.fetch()})[1] == []
        on_sale.append(sum(row.get("routable") is not False for row in json.loads(manifest.read_text())["models"]))
    assert on_sale == [12, 12, 0]


def test_nvidia_mass_prune_evidence_covers_only_routes_that_failed_this_run(
    monkeypatch, tmp_path
) -> None:
    result = nvidia_nim.ProviderPricingResult(
        slug="nvidia-nim", prices={}, source="api", fetched_url=nvidia_nim.URL,
    )
    monkeypatch.setattr(nvidia_nim, "_DISCOVERED_ROWS", {
        "vendor/failed": {"routable": False, "routable_reason": "provider-canary-failed"},
        "vendor/passed": {"routable": True},
    })
    after_rows = [
        {"id": "vendor/failed", "routable": False, "routable_reason": "provider-canary-failed"},
        {"id": "vendor/passed", "routable": False, "routable_reason": "provider-canary-failed"},
        {"id": "vendor/missing", "routable": False, "routable_reason": "delisted-upstream"},
    ]
    assert nvidia_nim.confirmed_manifest_quarantines(result, [], after_rows) == {"vendor/failed"}
    stale = nvidia_nim.ProviderPricingResult(
        slug="nvidia-nim", prices={}, source="manifest", fetched_url=nvidia_nim.URL,
    )
    assert nvidia_nim.confirmed_manifest_quarantines(stale, [], after_rows) == frozenset()


def test_nvidia_nim_scheduled_failure_quarantines_only_that_route(monkeypatch, tmp_path) -> None:
    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(11)]
    _install_catalog(monkeypatch, rows)
    manifest = tmp_path / "nvidia-nim.json"
    manifest.write_text(
        json.dumps(
            {
                "provider": "nvidia-nim",
                "models": [{"id": row["id"], "model_type": "chat"} for row in rows],
            }
        )
    )
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(
        nvidia_nim,
        "_models_to_canary",
        lambda _candidates: frozenset({"vendor/model-0"}),
    )
    monkeypatch.setattr(nvidia_nim, "probe_openai_chat", lambda **_kwargs: False)

    result = nvidia_nim.fetch()
    nvidia_nim.write_provider_manifest(result)

    payload = json.loads(manifest.read_text())
    by_id = {row["id"]: row for row in payload["models"]}
    assert by_id["vendor/model-0"]["routable"] is False
    assert by_id["vendor/model-0"]["routable_reason"] == "provider-canary-failed"
    assert by_id["vendor/model-1"].get("routable", True) is True


def test_nvidia_nim_rejects_canonical_model_collisions(monkeypatch, tmp_path) -> None:
    rows = [{"id": f"vendor/model-{index}", "object": "model"} for index in range(11)]
    rows.extend(
        [
            {"id": "meta/collision", "object": "model"},
            {"id": "meta-llama/collision", "object": "model"},
        ]
    )
    _install_catalog(monkeypatch, rows)
    monkeypatch.setenv("NVIDIA_NIM_API_KEY", "nim-test-key")
    monkeypatch.setattr(nvidia_nim, "MANIFEST_PATH", tmp_path / "nvidia-nim.json")

    with pytest.raises(RuntimeError, match="canonical model collision"):
        nvidia_nim.fetch()


def test_openai_probe_can_require_nonempty_message(monkeypatch) -> None:
    payload: dict[str, object] = {"choices": [{"message": {"content": ""}}]}

    def post(*_args, **_kwargs) -> httpx.Response:
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(openai_catalog.httpx, "post", post)
    kwargs = {
        "base_url": "https://provider.example/v1",
        "api_key": "test-key",
        "model": "vendor/model",
        "require_message": True,
    }
    assert openai_catalog.probe_openai_chat(**kwargs) is False

    payload["choices"] = [{"message": {"reasoning_content": "working"}}]
    assert openai_catalog.probe_openai_chat(**kwargs) is True

    monkeypatch.setattr(
        openai_catalog.httpx,
        "post",
        lambda *_args, **_kwargs: httpx.Response(503),
    )
    assert openai_catalog.probe_openai_chat(**kwargs) is False

    def fail(*_args, **_kwargs) -> httpx.Response:
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(openai_catalog.httpx, "post", fail)
    assert openai_catalog.probe_openai_chat(**kwargs) is False


def test_nvidia_nim_is_a_standard_prepaid_provider() -> None:
    provider = PROVIDERS["nvidia-nim"]
    assert "nvidia-nim" in GATEWAY_PREPAID_PROVIDER_SLUGS
    assert provider.supports_chat is True
    assert provider.supports_prepaid is True
    assert provider.supports_byok is False
    assert provider.provider_zero_data_retention is False


@pytest.mark.live_catalog
def test_routable_nvidia_manifest_rows_create_prepaid_endpoints() -> None:
    # Each routable chat row is routed once, at its exact upstream id. What a
    # route bills is test_an_nvidia_route_bills_its_row_price_plus_markup, on a
    # pinned row; what today's routes bill is
    # test_routable_nvidia_routes_bill_the_conservative_price.
    built = catalog_vehicles.registry_endpoints()
    raw = json.loads(nvidia_nim.MANIFEST_PATH.read_text())
    routable = [
        row
        for row in raw["models"]
        if row.get("model_type") == "chat" and row.get("routable") is not False
    ]
    for row in routable:
        if row["id"] == DEEPSEEK_V4_PRO_0813_MODEL_ID:
            # Versioned DeepSeek releases have an explicitly pinned provider
            # set. Provider discovery may prove that NVIDIA serves the exact
            # release, but it must not mutate that published route set.
            continue
        if provider_model_retired("nvidia-nim", row["id"], row["upstream_id"]):
            # A lifecycle retirement removes the route while the row stays
            # in the manifest with its retirement_at annotation.
            assert f"{row['id']}@nvidia-nim/prepaid" not in built
            continue
        if provider_model_operator_held("nvidia-nim", row["id"], row["upstream_id"]):
            # Held for its placeholder price: priced hosts sell the model.
            assert f"{row['id']}@nvidia-nim/prepaid" not in built
            continue
        endpoints = [
            endpoint
            for endpoint in catalog_vehicles.registry_routes(row["id"], "nvidia-nim")
            if str(endpoint.usage_type) == "Credits"
        ]
        assert len(endpoints) == 1
        assert endpoints[0].upstream_id == row["upstream_id"]

    assert not catalog_vehicles.registry_routes(DEEPSEEK_V4_PRO_0813_MODEL_ID, "nvidia-nim")

    unroutable_ids = {
        row["id"]
        for row in raw["models"]
        if row.get("model_type") == "chat" and row.get("routable") is False
    }
    assert not [
        model_id for model_id in unroutable_ids if catalog_vehicles.registry_routes(model_id, "nvidia-nim")
    ]


def test_an_nvidia_route_bills_its_row_price_plus_markup(monkeypatch, tmp_path) -> None:
    # NVIDIA publishes no per-token price, so every row carries the refresh's
    # conservative $2/$10 accounting rate; its route bills that plus the 5.5%
    # markup, at the row's exact upstream id. The row as NVIDIA listed it on
    # 2026-09-30.
    _models, endpoints = build_manifest_rows(
        monkeypatch, tmp_path, "nvidia-nim", [NVIDIA_NIM_LLAMA_3_2_11B_VISION]
    )
    endpoint = endpoints["meta-llama/llama-3.2-11b-vision-instruct@nvidia-nim/prepaid"]
    assert endpoint.usage_type == "Credits"
    assert endpoint.upstream_id == "meta/llama-3.2-11b-vision-instruct"
    assert endpoint.prompt_price_microdollars_per_million_tokens == 2_110_000
    assert endpoint.completion_price_microdollars_per_million_tokens == 10_550_000


@pytest.mark.live_catalog
@pytest.mark.provider_health
def test_routable_nvidia_routes_bill_the_conservative_price() -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    from trusted_router.catalog import endpoints_for_model

    raw = json.loads(nvidia_nim.MANIFEST_PATH.read_text())
    for row in raw["models"]:
        if row.get("model_type") != "chat" or row.get("routable") is False:
            continue
        if row["id"] == DEEPSEEK_V4_PRO_0813_MODEL_ID:
            continue
        for endpoint in endpoints_for_model(row["id"]):
            if endpoint.provider == "nvidia-nim" and str(endpoint.usage_type) == "Credits":
                assert endpoint.prompt_price_microdollars_per_million_tokens == 2_110_000
                assert endpoint.completion_price_microdollars_per_million_tokens == 10_550_000
