from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from scripts.pricing import refresh
from scripts.pricing.providers import relace, stepfun
from tests.provider_holds import assert_still_served
from trusted_router.catalog_data import (
    GATEWAY_PREPAID_PROVIDER_SLUGS,
    PROVIDER_JURISDICTION_CN,
    PROVIDER_JURISDICTION_UNVERIFIED,
    PROVIDERS,
)
from trusted_router.catalog_ingest import _supplemental_provider_models_and_endpoints

RELACE_QUICKSTART = """
| Model | Model ID | Context | Input | Output | Cached Input |
| --- | --- | --- | --- | --- | --- |
| DeepSeek V4 Flash 0731 | `deepseek-ai/DeepSeek-V4-Flash-0731` | 1M | \\$0.14 / M | \\$0.28 / M | \\$0.028 / M |
| Kimi K3 | `moonshotai/kimi-k3` | 1M | $3.00 / M | $15.00 / M | $0.30 / M |
| Future Model | `future/model` | 256K | $1.00 / M | $2.00 / M | $0.10 / M |
"""

STEPFUN_PRICING = """
<table>
  <tr><th>Model</th><th>Billing Unit</th><th>Input (Cache Miss)</th><th>Input (Cache Hit)</th><th>Output Price</th></tr>
  <tr><td>step-3.7-flash</td><td>1M tokens</td><td>$0.20</td><td>$0.04</td><td>$1.15</td></tr>
  <tr><td>step-3.5-flash-2603</td><td>1M tokens</td><td>$0.10</td><td>$0.02</td><td>$0.30</td></tr>
  <tr><td>step-3.5-flash</td><td>1M tokens</td><td>$0.10</td><td>$0.02</td><td>$0.30</td></tr>
  <tr><td>stepaudio-2.5-chat</td><td>1M tokens</td><td>$1.50</td><td>$0.30</td><td>$3.50</td></tr>
</table>
"""


def test_stepfun_catalog_intersects_live_availability_with_known_prices() -> None:
    prices = stepfun._parse_pricing(STEPFUN_PRICING)
    rows = stepfun._parse_catalog(
        {
            "data": [
                {"id": "step-3.5-flash"},
                {"id": "step-3.7-flash"},
                {"id": "step-tts-mini"},
            ]
        },
        prices,
    )
    assert set(rows) == {
        "stepfun/step-3.5-flash",
        "stepfun/step-3.7-flash",
    }
    assert rows["stepfun/step-3.7-flash"]["upstream_id"] == "step-3.7-flash"
    assert rows["stepfun/step-3.7-flash"]["context_length"] == 262_144
    assert prices["stepfun/step-3.7-flash"].prompt_micro_per_m == 200_000
    assert prices["stepfun/step-3.7-flash"].tiers[0].prompt_cached_micro_per_m == 40_000
    assert prices["stepfun/step-3.7-flash"].completion_micro_per_m == 1_150_000


def test_relace_pricing_parser_is_allowlisted_and_exact() -> None:
    prices, rows = relace._parse_quickstart(RELACE_QUICKSTART)
    assert set(rows) == {
        "deepseek/deepseek-v4-flash-0731",
        "moonshotai/kimi-k3",
    }
    deepseek = prices["deepseek/deepseek-v4-flash-0731"]
    assert deepseek.prompt_micro_per_m == 140_000
    assert deepseek.completion_micro_per_m == 280_000
    assert deepseek.tiers[0].prompt_cached_micro_per_m == 28_000
    assert rows["moonshotai/kimi-k3"]["context_length"] == 1_000_000


def _native_relace(model: str) -> dict:
    return {
        "id": model,
        "owned_by": "relace",
        "name": model,
        "input_modalities": [
            {
                "type": "text",
                "pricing": [{"type": "prompt", "unit": "token", "cost_usd": "0.0000008"}],
                "supported_inputs": {"max_context_length": {"unit": "token", "value": 256000}},
            }
        ],
        "output_modalities": [
            {
                "type": "text",
                "pricing": [{"type": "completion", "unit": "token", "cost_usd": "0.0000012"}],
                "max_length": {"unit": "token", "value": 128000},
                "supported_parameters": {"tools": {}},
            }
        ],
    }


def test_relace_native_rates_are_per_token_and_missing_cache_is_not_free():
    p, rows = relace._specialized_catalog(
        {
            "data": [
                _native_relace("relace-apply-3"),
                _native_relace("relace-search"),
                {"id": "other"},
            ]
        }
    )
    assert set(rows) == {"relace/relace-apply-3", "relace/relace-search"}
    price = p["relace/relace-apply-3"]
    assert (price.prompt_micro_per_m, price.completion_micro_per_m) == (800000, 1200000)
    assert price.tiers[0].prompt_cached_micro_per_m is None
    assert rows["relace/relace-apply-3"]["supported_features"] == ["chat"]
    assert rows["relace/relace-search"]["supported_features"] == ["chat", "tools"]
    assert rows["relace/relace-search"]["max_output_tokens"] == 128000


@pytest.mark.parametrize(
    "invalid", ["provider", "duplicate", "missing", "unit", "zero", "cache", "context", "no_tools"]
)
def test_relace_native_rates_fail_closed(invalid):
    row = _native_relace("relace-search")
    entries = [row]
    rate = row["output_modalities"][0]["pricing"][0]
    if invalid == "provider":
        row["owned_by"] = "other"
    if invalid == "duplicate":
        entries.append(row)
    if invalid == "missing":
        row["output_modalities"][0]["pricing"] = []
    if invalid == "unit":
        rate["unit"] = "million_tokens"
    if invalid == "zero":
        rate["cost_usd"] = "0"
    if invalid == "cache":
        row["input_modalities"][0]["pricing"].append({"type": "cache"})
    if invalid == "context":
        row["output_modalities"][0]["max_length"]["value"] = 256001
    if invalid == "no_tools":
        row["output_modalities"][0]["supported_parameters"] = {}
    with pytest.raises(ValueError):
        relace._specialized_catalog({"data": entries})


@pytest.mark.parametrize("native", ["relace-apply-3", "relace-search"])
@pytest.mark.parametrize("bad", [None, "model", "empty", "usage"])
def test_relace_specialized_probe_requires_the_promised_output(monkeypatch, native, bad):
    def post(url, **kw):
        assert (
            url == "https://models.relace.ai/v1/chat/completions" and kw["json"]["model"] == native
        )
        assert kw["follow_redirects"] is False
        msg = (
            {"content": "def color(): return 'blue'"}
            if native == "relace-apply-3"
            else {
                "tool_calls": [
                    {"function": {"name": "report_back", "arguments": '{"path":"colors.py"}'}}
                ]
            }
        )
        d = {
            "model": "other" if bad == "model" else native,
            "choices": [{"message": {} if bad == "empty" else msg}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "total_tokens": 14 if bad == "usage" else 13,
            },
        }
        return httpx.Response(200, json=d, request=httpx.Request("POST", url))

    monkeypatch.setattr(relace.httpx, "post", post)
    assert relace._specialized_canary("synthetic", native) is (bad is None)


def test_stepfun_and_relace_are_fully_wired_provider_direct_routes() -> None:
    assert {"stepfun", "relace"} <= set(refresh.PROVIDER_SLUGS)
    assert {"stepfun", "relace"} <= GATEWAY_PREPAID_PROVIDER_SLUGS
    assert PROVIDERS["stepfun"].provider_headquarters_country == PROVIDER_JURISDICTION_CN
    assert "relace" in PROVIDER_JURISDICTION_UNVERIFIED


_SAMPLE_ROUTES = (
    ("stepfun/step-3.7-flash", stepfun),
    ("deepseek/deepseek-v4-flash-0731", relace),
    ("relace/relace-apply-3", relace),
    ("relace/relace-search", relace),
)


def test_stepfun_and_relace_committed_manifests_are_ingested() -> None:
    models, endpoints = _supplemental_provider_models_and_endpoints()
    for model_id, provider in _SAMPLE_ROUTES:
        manifest = json.loads(provider.MANIFEST_PATH.read_text(encoding="utf-8"))
        row = next(row for row in manifest["models"] if row["id"] == model_id)
        # A row the refresh tombstoned is dark; a routable one is ingested.
        if row.get("routable") is False:
            assert f"{model_id}@{provider.SLUG}/prepaid" not in endpoints
        else:
            assert model_id in models
            assert f"{model_id}@{provider.SLUG}/prepaid" in endpoints


@pytest.mark.provider_health
@pytest.mark.parametrize(("model_id", "provider"), _SAMPLE_ROUTES)
def test_stepfun_and_relace_serve_their_routes(model_id: str, provider) -> None:
    # Live provider state: provider-catalog-health.yml reports it hourly, and
    # the price refresh does not wait on it.
    _models, endpoints = _supplemental_provider_models_and_endpoints()
    assert_still_served(f"{model_id}@{provider.SLUG}/prepaid", endpoints)


def test_stepfun_and_relace_refresh_credentials_are_narrowly_wired() -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/refresh-prices.yml").read_text()
    secrets = (root / "scripts/deploy/secrets.sh").read_text()
    expected = {
        "STEPFUN_API_KEY": "trustedrouter-stepfun-api-key",
        "RELACE_API_KEY": "trustedrouter-relace-api-key",
    }
    for env_name, secret_name in expected.items():
        assert f"{env_name}:{secret_name}" in workflow
        assert f'ensure_secret_from_env_file "{env_name}" "{secret_name}"' in secrets
        assert f'grant_tr_deploy_secret_access "{secret_name}"' in secrets


def test_relace_apply_probe_sends_its_documented_task_input() -> None:
    """The apply model rejects anything but <code>...</code> and
    <update>...</update>, so a PONG probe always failed as a probe
    configuration error and the route's health was never measured."""
    from trusted_router.catalog import MODELS
    from trusted_router.provider_contracts import TASK_INPUT_PROVIDER_MODELS
    from trusted_router.synthetic.probes import PONG_PROMPT, _rotation_prompt, rotation_candidates

    route = ("relace", "relace/relace-apply-3")
    assert route in TASK_INPUT_PROVIDER_MODELS
    documentation = MODELS["relace/relace-apply-3"].documentation
    assert documentation is not None
    prompt = _rotation_prompt(*route)
    assert prompt == documentation.example_input
    assert prompt.index("<code>") < prompt.index("</code>") < prompt.index("<update>") < prompt.index("</update>")
    # The search agent answers ordinary questions and keeps the ordinary probe.
    assert _rotation_prompt("relace", "relace/relace-search") == PONG_PROMPT
    # Availability still probes the apply model; the tokens/second benchmark,
    # which sends a free-form prompt, does not.
    assert "relace/relace-apply-3" in rotation_candidates().get("relace", [])
    assert "relace/relace-apply-3" not in rotation_candidates(include_task_input=False).get("relace", [])


def test_every_probed_task_input_route_documents_its_input() -> None:
    """A task-input route the rotation probes must have the input its probe sends."""
    from trusted_router.catalog import MODELS
    from trusted_router.provider_contracts import TASK_INPUT_PROVIDER_MODELS
    from trusted_router.synthetic.probes import _rotation_prompt, rotation_candidates

    probed = {(provider, model) for provider, models in rotation_candidates().items() for model in models}
    for provider, model in sorted(TASK_INPUT_PROVIDER_MODELS & probed):
        documentation = MODELS[model].documentation
        assert documentation is not None and documentation.example_input, (provider, model)
        assert _rotation_prompt(provider, model) == documentation.example_input



def test_relace_apply_is_never_a_general_chat_candidate() -> None:
    """Meta-routers send ordinary prompts, which the apply model rejects."""
    from trusted_router import routing_candidates
    from trusted_router.catalog import MODELS

    apply = MODELS["relace/relace-apply-3"]
    assert not routing_candidates._is_regular_chat_model(apply)
    assert routing_candidates._is_regular_chat_model(MODELS["relace/relace-search"])
    with pytest.raises(routing_candidates.InvalidAutoModelOrder, match="relace/relace-apply-3"):
        routing_candidates.validate_auto_model_order("relace/relace-apply-3")
    everything = len(MODELS)
    for pool in (
        routing_candidates.cheap_candidate_models(limit=everything),
        routing_candidates.free_candidate_models(limit=everything),
    ):
        assert "relace/relace-apply-3" not in {model.id for model in pool}


def test_route_classification_does_not_probe_task_routes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """A free-form "hi" fails a task route, which would then be reported dead."""
    from scripts import classify_provider_routes as classify

    probed: list[str] = []

    def probe(_client: object, _provider: str, model: str) -> tuple[str, int | None, str]:
        probed.append(model)
        return "dead", 400, "invalid request"

    monkeypatch.setattr(classify, "KEY", "test-key")
    monkeypatch.setattr(classify, "probe_route", probe)
    monkeypatch.setattr(classify.time, "sleep", lambda _seconds: None)
    classify.main(["relace"])
    out = capsys.readouterr().out
    assert "relace/relace-apply-3" not in probed
    assert "relace/relace-search" in probed
    assert "not probed here (task input only): relace/relace-apply-3" in out
    assert '"relace/relace-apply-3"' not in out.split("not probed here", 1)[1].split("\n", 1)[1]
