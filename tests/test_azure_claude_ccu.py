from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from scripts.pricing.providers import azure
from scripts.providers import sync_azure_foundry as sync

_HEADERS = ["Model", "Base tokens", "Prompt caching", "Name", "Input", "Output",
            "5m writes", "1h writes", "Hits and refreshes"]


def _row(label: str, rates: list[str]) -> str:
    cells = "".join(f"<td>${rate} / MTok</td>" for rate in rates)
    return f"<tr><td><strong>{label}</strong> Description</td>{cells}</tr>"


_OPUS = _row("Claude Opus 5.6", ["4", "20", "5", "8", "0.20"])
_SONNET = _row("Claude Sonnet 5.6", ["2", "10", "2.50", "4", "0.10"])
_TABLE = "<table><tr>" + "".join(f"<th>{h}</th>" for h in _HEADERS) + "</tr>" + _OPUS + _SONNET + "</table>"


def test_ccu_only_uses_standard_table() -> None:
    prices = azure.parse_ccu_prices(_TABLE.replace("Base tokens", "Batch tokens") + _TABLE)
    assert {m: (p.prompt_micro_per_m, p.completion_micro_per_m, p.tiers[0].prompt_cached_micro_per_m)
            for m, p in prices.items()} == {
        "anthropic/claude-opus-5.6": (4_000_000, 20_000_000, 200_000),
        "anthropic/claude-sonnet-5.6": (2_000_000, 10_000_000, 100_000),
    }


@pytest.mark.parametrize("bad", [
    _TABLE.replace(_OPUS, _OPUS * 2), _TABLE.replace(_SONNET, ""),
    _TABLE.replace("5.6", "5.6 Fast"), _TABLE.replace("MTok", "KTok"),
    _TABLE.replace("$5 /", "$6 /"), _TABLE.replace("$8 /", "$7 /"),
    _TABLE.replace("Hits and refreshes", "Unknown"), _TABLE.replace("$0.10", "$0"),
])
def test_ccu_fails_closed_on_schema_or_cache_changes(bad: str) -> None:
    with pytest.raises(ValueError):
        azure.parse_ccu_prices(bad)


def _candidate(model: str) -> sync.DeploymentCandidate:
    spec = azure.CLAUDE_CCU[model]
    return sync.DeploymentCandidate(model, spec.native, spec.version, "Anthropic",
                                    spec.native, "GlobalStandard", 10, True)


@pytest.mark.parametrize("model", sorted(azure.CLAUDE_CCU))
def test_ccu_refresh_requires_exact_admission(model: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    manifest = tmp_path / "azure.json"
    monkeypatch.setattr(azure, "MANIFEST_PATH", manifest)
    manifest.write_text('{"models":[]}')
    assert not azure.admitted_ccu_ids()
    candidate = _candidate(model)
    assert azure.canonical_model_id(candidate.native_name) == model
    row = sync.manifest_row(candidate, azure.parse_ccu_prices(_TABLE)[model])
    manifest.write_text(json.dumps({"models": [row]}))
    assert azure.admitted_ccu_ids() == {model}
    for key in ("azure_deployment_sku", "azure_model_version", "azure_model_format", "azure_model_name", "upstream_id"):
        manifest.write_text(json.dumps({"models": [dict(row, **{key: "wrong"})]}))
        with pytest.raises(ValueError, match="deployment"):
            azure.admitted_ccu_ids()


@pytest.mark.parametrize(("model", "host"), [
    ("anthropic/claude-opus-5.6", "anthropic"), ("anthropic/claude-sonnet-5.6", "azure"),
])
def test_ccu_plan_is_read_only_and_host_specific(model: str, host: str) -> None:
    candidate = _candidate(model)
    offer, plan = f"{host}-claude-offer", f"claude-ccu-{host}-hosted-plan"
    properties = {"publisher": "anthropic", "product": offer, "plan": plan, "accepted": True}

    def agreement(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path.endswith(f"/anthropic/offers/{offer}/plans/{plan}/agreements/current")
        return httpx.Response(200, json={"properties": properties})

    client = object.__new__(sync.AzureManagementClient)
    client._subscription_base = "https://management.azure.com/subscriptions/test"
    with httpx.Client(transport=httpx.MockTransport(agreement)) as http:
        client._client = http
        assert client.marketplace_terms_accepted(candidate)
        for key in list(properties):
            original = properties[key]
            properties[key] = "wrong"
            assert not client.marketplace_terms_accepted(candidate)
            properties[key] = original


@pytest.mark.parametrize("model", sorted(azure.CLAUDE_CCU))
def test_ccu_native_tool_choice_and_usage(model: str, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _candidate(model)

    def fake_post(url: str, **kwargs: object) -> dict[str, object]:
        body = kwargs["request"]
        assert isinstance(body, dict)
        assert url == sync.ANTHROPIC_BASE_URL + "/messages"
        assert body["tool_choice"] == {"type": "auto"}
        assert body["model"] == candidate.native_name
        return {"model": body["model"], "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "call", "name": "pong", "input": {}}],
                "usage": {"input_tokens": 15, "output_tokens": 20}}

    monkeypatch.setattr(sync, "_post_json", fake_post)
    sync._tool_canary(candidate, account_key="test")


@pytest.mark.parametrize("model", sorted(azure.CLAUDE_CCU))
def test_ccu_stream_requires_exact_model_usage_and_native_stop(model: str) -> None:
    candidate = _candidate(model)
    events = [
        {"type": "message_start", "message": {"model": candidate.native_name, "usage": {"input_tokens": 18}}},
        {"type": "content_block_delta", "delta": {"text": "PONG"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    lines = ["data: " + json.dumps(event) for event in events]
    assert sync._stream_canary(lines, protocol="anthropic", ccu_candidate=candidate) == (
        "PONG", {"input_tokens": 18, "output_tokens": 5}, True,
    )
    for bad in [lines[:-1], lines[:-1] + ["data: [DONE]"], lines[1:], lines[:2] + lines[3:],
                [lines[0].replace(candidate.native_name, "wrong"), *lines[1:]],
                [line.replace("18", "false") for line in lines], lines + lines]:
        with pytest.raises(RuntimeError):
            sync._stream_canary(bad, protocol="anthropic", ccu_candidate=candidate)
