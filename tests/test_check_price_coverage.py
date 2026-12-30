"""Tests for scripts/check_price_coverage.py (price-source coverage audit)."""

from __future__ import annotations

import datetime as dt
import importlib
import json
import shutil
import urllib.error
from pathlib import Path

import pytest

from scripts import check_price_coverage
from scripts.check_price_coverage import audit
from tests.provider_holds import committed_row, why_dark
from trusted_router.provider_manifest_policy import (
    EXPIRED_PROVIDER_MANIFEST,
    _provider_manifest_row_price_is_valid,
    provider_manifest_canary_quarantine_valid_until,
    provider_manifest_valid_until,
)


def _one_day_past_deadline(slug: str, raw: dict) -> dt.datetime:
    """One day past a committed manifest's deadline, found the way the audit finds it.

    A deadline is generated_at plus 14 days unless a published promotion
    (pricing_valid_until) ends first, and a manifest whose every route failed
    its canary is aged by its quarantine deadline instead. The hourly refresh
    moves generated_at, so tests that read committed manifests must not assume
    which bound applies.
    """
    for deadline_of in (
        provider_manifest_valid_until,
        provider_manifest_canary_quarantine_valid_until,
    ):
        deadline = deadline_of(slug, raw, max_age_days=14)
        if deadline is not None and deadline != EXPIRED_PROVIDER_MANIFEST:
            return deadline + dt.timedelta(days=1)
    raise AssertionError(f"{slug}.json has no deadline the coverage audit would use")


def _as_listed(
    slug: str, directory: Path, monkeypatch: pytest.MonkeyPatch
) -> dict:
    """Audit a copy of the committed manifests in which `slug` still lists the
    priced rows its provider delisted, and return that manifest.

    The price refresh tombstones a delisted row (routable false,
    delisted-upstream), and a manifest with no routable row fails route
    validity outright. The age rules below are about a stale manifest, not
    about which rows its provider lists today.
    """
    shutil.copytree(check_price_coverage.MANIFEST_DIR, directory)
    path = directory / f"{slug}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    for row in raw["models"]:
        if row.get("routable_reason") == "delisted-upstream" and (
            _provider_manifest_row_price_is_valid(row)
        ):
            for key in ("routable", "routable_reason", "missing_since"):
                row.pop(key, None)
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", directory)
    return raw

_NEW_AUTOMATIC_FEED_MODELS = {
    "heabsy/qwen38-unc",
    "lebrel/deepseek-v4.1-flash-uncensored",
    "openuncensored/deepseek-v4.1-flash-1214-uncensored",
    "refuseless/glm-5.3-flash-abliterated",
    "meta/muse-spark-1.3",
    "abliteration/abliterated-model",
    "abliterate/abliterate-0.3-fast",
    "aion-labs/aion-3.0",
    "arcee-ai/trinity-large-thinking",
    "openai/gpt-5.6-sol",
    "openai/gpt-6-astra",
    "openai/gpt-oss-120b",
    "upstage/solar-pro4",
    "reka/reka-edge-2603",
    "inception/mercury-2",
    "x-ai/grok-4.6",
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4-flash-0731",
    "mistralai/mistral-small-2603",
    "perceptron/perceptron-mk1.5",
    "perplexity/sonar",
    "z-ai/glm-5.2",
    "sakana-ai/fugu-ultra-v1.1",
    "general-reasoning/relic-y2k-20b-chat",
    "sakana-ai/sakana-namazu-v1.0",
    "dealignai/deepseek-v4.1-flash-1017-uncensored-fp8",
    "decisionmodelsio/s1-fast",
    "decisionmodelsio-eu/s1-fast",
}
_NEW_AUTOMATIC_FEED_ALIASES = {
    "deepseek-v4-flash",
    "glm-5.2",
    "gpt-5.6-sol",
    "gpt-6-astra",
    "grok-4.6",
    "mistral-small-2603",
}
_NEW_AUTOMATIC_FEED_ROWS = _NEW_AUTOMATIC_FEED_MODELS | _NEW_AUTOMATIC_FEED_ALIASES | {"lyber/hy4-abliterated"}


def _known_provider_model_payload(url: str, _env_names: tuple[str, ...]) -> dict:
    if url == "https://api.heabsy.com/v1/models":
        assert _env_names == ("HEABSY_API_KEY",)
        return {"data": [{"id": "qwen38-unc"}]}
    if url == "https://attested.lebrel.ai/v1/models":
        assert _env_names == ("LEBREL_API_KEY",)
        return {"data": [{"id": "lebrel/deepseek-v4.1-flash-uncensored"}]}
    if url == "https://api.openuncensored.com/v1/models":
        assert _env_names == ("OPENUNCENSORED_API_KEY",)
        return {"data": [{"id": "deepseek-v4.1-flash-1214-uncensored"}]}
    if url == "https://api.refuseless.com/v1/models":
        assert _env_names == ("REFUSELESS_API_KEY",)
        return {"data": [{"id": "glm-5.3-flash-abliterated"}]}
    extra_feeds = {
        "https://api.atlascloud.ai/v1/models": "anthropic/claude-haiku-4.5-20251001",
        "https://llm.chutes.ai/v1/models": "deepseek-ai/DeepSeek-V3.2-TEE",
        "https://api.deepinfra.com/v1/openai/models": "anthropic/claude-fable-5",
        "https://inference.do-ai.run/v1/models": "minimax-m2.5",
        "https://api.jina.ai/v1/models": "jina-clip-v1",
        "https://api.morphllm.com/v1/models": "morph-ergo",
        "https://integrate.api.nvidia.com/v1/models": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "https://api.stepfun.ai/v1/models": "step-3.5-flash",
        "https://inference.tinfoil.sh/v1/models": "gemma4-31b",
        "https://api.inceptron.io/v1/models": "moonshotai/Kimi-K2.6",
    }
    if url in extra_feeds:
        return {"data": [{"id": extra_feeds[url]}]}
    if url == "https://api.perceptron.inc/v1/models":
        assert _env_names == ("PERCEPTRON_INC_API_KEY",)
        return {"data": [{"id": "perceptron-mk1.5"}]}
    if url == "https://inference.hetzner.com/v1/models":
        assert _env_names == ("HETZNER_API_KEY",)
        return {"data": [{"id": "Qwen/Qwen4-35B-A3B"}]}
    if url == "https://api.lithosai.cloud/v1/models":
        assert _env_names == ("LITHOS_API_KEY",)
        return {"data": [{"id": "zai-org/GLM-5.3"}]}
    if url == "https://api.river.ai/v1/models":
        assert _env_names == ("RIVER_API_KEY",)
        return {"data": [{"id": "GLM-5.3"}]}
    if url == "https://api.subq.ai/v1/models":
        assert _env_names == ("SUBQ_API_KEY",)
        return {"data": [
            {"id": "subq-savant-1.4"},
            {"id": "subq-savant-latest"},
            {"id": "subq-snap-1.1"},
            {"id": "subq-snap-1.3"},
        ]}
    if url == "https://api.doubleword.ai/v1/models?include=pricing":
        assert _env_names == ("DOUBLEWORD_API_KEY",)
        return {"data": [{"id": "moonshotai/Kimi-K3.1-Pro"}, {"id": "batch/only", "tariffs": [
            {"api_key_purpose": "batch", "is_active": True}]}]}
    if url == "https://api.liquid.ai/openai/v1/models":
        assert _env_names == ("LIQUID_API_KEY",)
        return {"data": [{"id": "lfm3-1.7b"}]}
    if url == "https://us.api.particle.ai/v1/models":
        assert _env_names == ("PARTICLE_API_KEY",)
        return {"data": [{"id": "deepseek-ai/deepseek-v41-flash-1017", "is_ready": True},
                         {"id": "tier/only", "service_tier": "flex", "is_ready": True}]}
    if url == "https://api.primalabs.ai/v1/models":
        assert _env_names == ("PRIMA_LABS_API_KEY",)
        return {"data": [{"id": "primalabs-ai/Ergo"}]}
    if url == "https://api.gr.inc/v1/models":
        assert _env_names == ()
        return {"data": [{"id": "relic-y2k-20b-chat", "object": "model", "owned_by": "chaty2k"}]}
    if url == "https://api.lyber.ai/v1/models":
        assert _env_names == ("LYBER_API_KEY",)
        return {"data": [{"id": "hy4-abliterated", "object": "model", "owned_by": "lyber",
                          "lyber": {"ready": True, "modified_weights": True,
                                    "hf_repo": "lyber-ai/hy4-uncensored"}}]}
    if "api.abliteration.ai" in url:
        return {"data": [{"id": "abliterated-model"}]}
    if "bedrock-mantle.us-east-1.api.aws" in url:
        return {"data": [{"id": "openai.gpt-oss-120b", "status": "available"}]}
    if "api.meta.ai" in url:
        return {"data": [{"id": "muse-spark-1.3"}, {"id": "muse-spark-1.3-contributor"}]}
    if "ark.ap-southeast.bytepluses.com" in url:
        return {"data": [{"id": "glm-5-2-260617"}]}
    if "abliterate.ai" in url:
        return {"data": [{"id": "abliterate-0.3-fast"}]}
    if "api.decisionmodels.io" in url:
        return {"data": [{"id": "s1-fast"}]}
    if "api.lyceum.technology" in url:
        return {"data": [{"id": "z-ai/glm-5.3-flash"}]}
    if "llm.eu.greenference.com" in url:
        return {"data": [{"id": "greenference/glm-5.3-flash"}]}
    if "api.hixtube.com" in url:
        return {"data": [{"id": "dealignai/deepseek-v4.1-flash-1017-uncensored-fp8"}]}
    if "inference.muna.ai" in url:
        return {"data": [{"id": "qwen/qwen-3.8-27b"}, {"id": "google/gemma-4-26b-a4b-it"}]}
    if url == "https://inference.negbeta.com/v1/models":
        assert _env_names == ("NEGBETA_API_KEY",)
        return {"data": [{"id": "qwen/qwen3.8-27b"}, {"id": "deepseek/deepseek-v4.1-flash-1017"}]}
    if url == check_price_coverage.onton.URL:
        assert _env_names == ("ONTON_API_KEY",)
        return {"data": [{"id": "onton/ontology"}]}
    if "inference.coralbricks.ai" in url:
        return {"data": [{"id": "deepseek-v4.1-flash-fast"}]}
    if "api.inference.boundless.network" in url or "zro.moonmath.ai" in url:
        return {"data": [{"id": "glm-5.3-flash"}]}
    if "api.privatemode.ai" in url:
        return {"data": [{"id": "gpt-oss-120b"}]}
    if "api.regolo.ai" in url:
        return {"data": [{"model_group": "glm5.2", "mode": "chat"}]}
    if "api.openai.com" in url:
        return {"data": [{"id": "gpt-5.6-sol"}, {"id": "gpt-6-astra"}]}
    if url == "https://api.siliconflow.com/v1/models":
        return {"data": [{"id": "deepseek-ai/DeepSeek-R1"}, {"id": "Kev-4B"}]}
    if "api.x.ai" in url:
        return {"models": [{"id": "grok-4.6"}]}
    if "api.deepseek.com" in url:
        return {"data": [{"id": "deepseek-v4-flash"}]}
    if "api.mistral.ai" in url:
        return {"data": [{"id": "mistral-small-2603"}]}
    if "api.z.ai" in url:
        return {"data": [{"id": "glm-5.2"}]}
    if "api.moonshot.ai" in url:
        return {"data": [{"id": "kimi-k2.7-code"}]}
    if "cerebras.ai" in url:
        return {"data": [{"id": "gpt-oss-120b"}]}
    if "generativelanguage.googleapis.com" in url:
        return {"models": [{"name": "models/gemini-3.5-flash"}]}
    if "api.minimax.io" in url:
        return {"data": [{"id": "MiniMax-M3"}]}
    if "api.fireworks.ai" in url:
        return {"data": [{"id": "accounts/fireworks/models/gpt-oss-120b"}]}
    if "tokenfactory.nebius.com" in url:
        return {"data": [{"id": "meta-llama/Llama-3.3-70B-Instruct"}]}
    if "api.novita.ai" in url:
        return {"data": [{"id": "deepseek/deepseek-v4-flash"}]}
    if "api.friendli.ai" in url:
        return {"data": [{"id": "meta-llama-3.3-70b-instruct"}]}
    if "inference.baseten.co" in url:
        return {"data": [{"id": "zai-org/GLM-5.2"}]}
    if "api.telnyx.com" in url:
        return {"data": [{"id": "moonshotai/Kimi-K3"}]}
    if "pass.wafer.ai" in url:
        return {"data": [{"id": "GLM-5.2"}]}
    if "api.inference.crusoecloud.com" in url:
        return {"data": [{"id": "zai/GLM-5.2"}]}
    if "maas.aliyuncs.com" in url:
        return {"data": [{"id": "glm-5.2"}]}
    if "inference.makora.com" in url:
        return {"data": [{"id": "deepseek-ai/DeepSeek-V4-Flash"}]}
    if "wharf.neurometric.ai" in url:
        return {"data": [{"id": "ibm-granite/granite-4.1-8b"}]}
    if "api.engy.ai" in url:
        return {"data": [{"id": "glm-5.2"}]}
    if "api.confidential.ai" in url:
        return {"data": [{"id": "deepseek-ai/DeepSeek-V4-Flash-0731"}]}
    if "inference.pearlresearch.ai" in url:
        return {"data": [{"id": "deepseek/deepseek-v4-flash"}]}
    if "api.upstage.ai" in url:
        return {"data": [{"id": "solar-pro4"}]}
    if "api.sailresearch.com" in url:
        return {"data": [{"id": "zai-org/GLM-5.2-FP8"}]}
    if "api.reka.ai" in url:
        return {"data": [{"id": "reka-edge-2603"}]}
    if "eu.api.nextbit256.com" in url:
        return {"data": [{"id": "gemma4:26b-a4b", "datacenters": [{"country_code": "ES"}]}]}
    if "api.nextbit256.com" in url:
        return {"data": [{"id": "deepseek:v4-flash-0731"}]}
    if "api.akashml.com" in url:
        return {"data": [{"id": "deepseek-ai/DeepSeek-V4-Flash-0731"}]}
    if "mancer.tech" in url:
        return {"data": [{"id": "deepseek-v4-flash-0731"}]}
    if "api.aionlabs.ai" in url:
        return {"data": [{"id": "aion-labs/aion-3.0"}]}
    if "api.sambanova.ai" in url:
        return {"data": [{"id": "gpt-oss-120b"}]}
    if "api.arcee.ai" in url:
        return {"data": [{"id": "trinity-large-thinking"}]}
    if "api.inceptionlabs.ai" in url:
        return {"data": [{"id": "mercury-2"}, {"id": "mercury-3"}]}
    if "inference.api.nscale.com" in url:
        return {"data": [{"id": "black-forest-labs/FLUX.1-schnell"}]}
    if "api.intelligence.io.solutions" in url:
        return {"data": [{"id": "deepseek-ai/DeepSeek-V4-Flash-0731"}]}
    if "api.scaleway.ai" in url:
        return {"data": [{"id": "glm-5.2"}]}
    if "api.featherless.ai" in url:
        return {"data": [{"id": "zai-org/GLM-5.2"}]}
    if "api.sakana.ai" in url:
        return {
            "data": [
                {"id": "fugu-ultra-v1.1"},
                {"id": "sakana-namazu-v1.0"},
            ]
        }
    if "api.inference.wandb.ai" in url:
        return {"data": [{"id": "zai-org/GLM-5.2"}]}
    if "cloud-api.near.ai" in url:
        return {"data": [{"id": "z-ai/glm-5.2"}]}
    if "api.perplexity.ai" in url:
        return {"data": [{"id": "perplexity/sonar"}]}
    return {"data": []}


def test_audit_reports_embedding_provider_scrapers_as_covered() -> None:
    now = dt.datetime(2026, 6, 7, tzinfo=dt.UTC)
    warnings, info, hard_failures = audit(
        max_age_days=14,
        now=now,
        check_model_discovery=False,
    )
    assert hard_failures == []
    assert not any("cohere" in warning for warning in warnings), warnings
    assert not any("voyage" in warning for warning in warnings), warnings
    assert "cohere: live scraper ✓" in info
    assert "voyage: live scraper ✓" in info
    # Live-scraped providers are reported as covered.
    assert any("openai" in i for i in info), info


def test_shared_gemini_scraper_covers_ai_studio_and_vertex() -> None:
    now = dt.datetime(2026, 6, 7, tzinfo=dt.UTC)
    warnings, info, hard_failures = audit(
        max_age_days=14,
        now=now,
        check_model_discovery=False,
    )
    assert hard_failures == []

    assert not any("google-vertex: NO price source" in warning for warning in warnings)
    assert "google-ai-studio: live scraper ✓" in info
    assert "google-vertex: live scraper ✓" in info


@pytest.mark.parametrize("refresher_present", [True, False])
def test_elevenlabs_coverage_requires_the_hourly_speech_refresher(
    refresher_present: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import trusted_router.catalog as catalog

    monkeypatch.setattr(catalog, "GATEWAY_PREPAID_PROVIDER_SLUGS", {"elevenlabs"})
    monkeypatch.setattr(check_price_coverage, "_OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS", set())
    monkeypatch.setattr(check_price_coverage, "EXPIRING_PROVIDER_MANIFEST_SLUGS", set())
    if not refresher_present:
        monkeypatch.setattr(
            check_price_coverage, "_DEDICATED_LIVE_SCRAPERS",
            {"elevenlabs": tmp_path / "missing.py"},
        )
    warnings, info, hard_failures = audit(
        max_age_days=14, now=dt.datetime(2026, 6, 7, tzinfo=dt.UTC),
        check_model_discovery=False,
    )
    if refresher_present:
        assert not warnings and not hard_failures
        assert any(row.startswith("elevenlabs: live scraper") for row in info)
        workflow = (check_price_coverage.ROOT / ".github/workflows/refresh-prices.yml").read_text()
        assert "python -m scripts.pricing.speech" in workflow
    else:
        assert any(row.startswith("elevenlabs: NO price source") for row in hard_failures)


@pytest.mark.parametrize("manifest_state", ["missing", "invalid", "stale"])
def test_prepaid_provider_without_current_price_source_is_a_hard_failure(
    manifest_state: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import trusted_router.catalog as catalog

    monkeypatch.setattr(catalog, "GATEWAY_PREPAID_PROVIDER_SLUGS", {"test-provider"})
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    monkeypatch.setattr(check_price_coverage, "_scraper_slugs", lambda: set())
    monkeypatch.setattr(check_price_coverage, "_OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS", set())
    monkeypatch.setattr(check_price_coverage, "EXPIRING_PROVIDER_MANIFEST_SLUGS", set())

    manifest = tmp_path / "test-provider.json"
    if manifest_state == "invalid":
        manifest.write_text('{"models": []}', encoding="utf-8")
    elif manifest_state == "stale":
        manifest.write_text(
            '{"generated_at": "2026-07-01T00:00:00+00:00", "models": []}',
            encoding="utf-8",
        )

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        dt.datetime(2026, 8, 22, tzinfo=dt.UTC),
        check_model_discovery=False,
    )

    warning = next(item for item in warnings if item.startswith("test-provider:"))
    assert warning in hard_failures


def test_scraper_slugs_use_public_provider_slug_format() -> None:
    scrapers = check_price_coverage._scraper_slugs()

    assert "cloudflare-workers-ai" in scrapers
    assert "atlas-cloud" in scrapers
    assert "zero-g" in scrapers
    assert "cloudflare_workers_ai" not in scrapers


def test_authenticated_model_discovery_refuses_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_fetch_json(
        url: str,
        *,
        extra_headers: dict[str, str],
        follow_redirects: bool,
    ) -> dict[str, list[object]]:
        seen.update(
            url=url,
            authorization=extra_headers.get("Authorization"),
            follow_redirects=follow_redirects,
        )
        return {"data": []}

    monkeypatch.setenv("TEST_PROVIDER_API_KEY", "secret-token")
    monkeypatch.setattr(check_price_coverage, "fetch_provider_json", fake_fetch_json)

    assert check_price_coverage._fetch_json(
        "https://provider.example/v1/models",
        ("TEST_PROVIDER_API_KEY",),
    ) == {"data": []}
    assert seen == {
        "url": "https://provider.example/v1/models",
        "authorization": "Bearer secret-token",
        "follow_redirects": False,
    }


def test_gemini_model_discovery_keeps_api_key_out_of_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    def fake_fetch_json(
        url: str,
        *,
        extra_headers: dict[str, str],
        follow_redirects: bool,
    ) -> dict[str, list[object]]:
        seen.update(url=url, headers=extra_headers, follow_redirects=follow_redirects)
        return {"models": []}

    monkeypatch.setenv("GEMINI_TEST_KEY", "secret-token")
    monkeypatch.setattr(check_price_coverage, "fetch_provider_json", fake_fetch_json)
    url = "https://generativelanguage.googleapis.com/v1beta/models"

    assert check_price_coverage._fetch_json(url, ("GEMINI_TEST_KEY",)) == {"models": []}
    assert seen["url"] == url
    assert seen["follow_redirects"] is False
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["x-goog-api-key"] == "secret-token"


def test_stale_fallback_manifests_are_age_gated_even_with_live_scrapers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _as_listed("upstage", tmp_path / "manifests", monkeypatch)

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        _one_day_past_deadline("upstage", raw),
        check_model_discovery=False,
    )

    warning = next(item for item in warnings if item.startswith("upstage:"))
    assert "live scraper fallback manifest is 15d stale" in warning
    assert warning not in hard_failures


@pytest.mark.parametrize("promotion", [True, False], ids=["promotion-ends-first", "fourteen-days"])
def test_a_fully_quarantined_manifest_is_aged_like_the_audit_ages_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, promotion: bool
) -> None:
    raw = json.loads(
        check_price_coverage.MANIFEST_DIR.joinpath("upstage.json").read_text(encoding="utf-8")
    )
    # Regenerated after the promotion window opened, as the hourly refresh does.
    raw["generated_at"] = "2026-09-27T16:55:00Z"
    raw["pricing_valid_until"] = "2026-10-10T00:00:00+00:00"
    if not promotion:
        del raw["pricing_valid_until"]
    for row in raw["models"]:
        row["routable"] = False
        row["routable_reason"] = "provider-canary-failed"
    (tmp_path / "upstage.json").write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "upstage",
        max_age_days=14,
        now=_one_day_past_deadline("upstage", raw),
    )

    assert warning is not None
    assert "is 15d stale" in warning
    assert covered is None


def test_discovery_only_non_runtime_manifest_warns_without_global_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _as_listed("stepfun", tmp_path / "manifests", monkeypatch)

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        _one_day_past_deadline("stepfun", raw),
        check_model_discovery=False,
    )

    warning = next(item for item in warnings if item.startswith("stepfun:"))
    assert "live scraper fallback manifest is 15d stale" in warning
    assert warning not in hard_failures


def test_nvidia_runtime_fallback_manifest_is_age_gated_provider_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trusted_router.catalog import GATEWAY_PREPAID_PROVIDER_SLUGS

    assert "nvidia-nim" in GATEWAY_PREPAID_PROVIDER_SLUGS
    raw = _as_listed("nvidia-nim", tmp_path / "manifests", monkeypatch)

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        _one_day_past_deadline("nvidia-nim", raw),
        check_model_discovery=False,
    )

    warning = next(item for item in warnings if item.startswith("nvidia-nim:"))
    assert "live scraper fallback manifest is 15d stale" in warning
    assert "provider routes are quarantined" in warning
    assert warning not in hard_failures


def test_manifest_expiry_warns_before_provider_routes_go_dark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
    manifests = tmp_path / "manifests"
    manifest = _as_listed("upstage", manifests, monkeypatch)
    manifest["generated_at"] = generated.isoformat()
    manifests.joinpath("upstage.json").write_text(json.dumps(manifest), encoding="utf-8")

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "upstage",
        max_age_days=14,
        now=generated + dt.timedelta(days=12),
    )

    assert warning is not None
    assert "expires in 2d" in warning
    assert covered is None


def test_manifest_audit_rejects_media_price_runtime_would_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_path.joinpath("bfl.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-08-22T00:00:00+00:00",
                "models": [
                    {
                        "id": "black-forest-labs/bad-image-price",
                        "model_type": "image",
                        "routable": True,
                        "fixed_output_price_microdollars": {"1k": 0},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "bfl",
        max_age_days=14,
        now=dt.datetime(2026, 8, 22, tzinfo=dt.UTC),
    )

    assert warning == ("bfl: live scraper fallback manifest fails runtime route validity checks")
    assert covered is None


def test_manifest_audit_rejects_naive_timestamp_runtime_would_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = json.loads(
        check_price_coverage.MANIFEST_DIR.joinpath("upstage.json").read_text(encoding="utf-8")
    )
    manifest["generated_at"] = "2026-08-22T00:00:00"
    tmp_path.joinpath("upstage.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "upstage",
        max_age_days=14,
        now=dt.datetime(2026, 8, 22, tzinfo=dt.UTC),
    )

    assert warning == (
        "upstage: live scraper fallback manifest fails runtime route validity checks"
    )
    assert covered is None


def test_manifest_audit_accepts_fresh_fail_closed_canary_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = dt.datetime(2026, 8, 22, tzinfo=dt.UTC)
    tmp_path.joinpath("krea.json").write_text(
        json.dumps(
            {
                "generated_at": generated.isoformat(),
                "models": [
                    {
                        "id": "krea/krea-2-medium",
                        "model_type": "image",
                        "routable": False,
                        "routable_reason": "provider-canary-failed",
                        "fixed_output_price_microdollars": {"1k": 30_000},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "krea",
        max_age_days=14,
        now=generated + dt.timedelta(days=1),
    )

    assert warning is None
    assert covered is not None
    assert "safely quarantined after provider canaries" in covered


@pytest.mark.parametrize("reason", ["awaiting-price", "operator-hold", None])
def test_manifest_audit_rejects_non_canary_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str | None,
) -> None:
    row = {
        "id": "krea/krea-2-medium",
        "model_type": "image",
        "routable": False,
        "fixed_output_price_microdollars": {"1k": 30_000},
    }
    if reason is not None:
        row["routable_reason"] = reason
    tmp_path.joinpath("krea.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-08-22T00:00:00+00:00",
                "models": [row],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "krea",
        max_age_days=14,
        now=dt.datetime(2026, 8, 22, tzinfo=dt.UTC),
    )

    assert warning == (
        "krea: live scraper fallback manifest fails runtime route validity checks"
    )
    assert covered is None


def test_manifest_audit_rejects_stale_canary_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generated = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
    tmp_path.joinpath("krea.json").write_text(
        json.dumps(
            {
                "generated_at": generated.isoformat(),
                "models": [
                    {
                        "id": "krea/krea-2-medium",
                        "model_type": "image",
                        "routable": False,
                        "routable_reason": "provider-canary-failed",
                        "fixed_output_price_microdollars": {"1k": 30_000},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    warning, covered = check_price_coverage._audit_fallback_manifest(
        "krea",
        max_age_days=14,
        now=generated + dt.timedelta(days=15),
    )

    assert warning is not None
    assert "is 15d stale" in warning
    assert covered is None


def test_transient_docs_fetch_failure_does_not_block_price_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = "zai: model discovery fetch failed (HTTPError status=503 host=docs.z.ai)"
    monkeypatch.setattr(
        check_price_coverage,
        "_model_discovery_audit",
        lambda **_kwargs: ([warning], []),
    )

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        dt.datetime(2026, 8, 22, tzinfo=dt.UTC),
        check_model_discovery=True,
        fetch_text=lambda _url: "",
    )

    assert warning in warnings
    assert warning not in hard_failures


def test_every_manifest_fallback_provider_is_age_gated() -> None:
    expected = set()
    for path in check_price_coverage.PROVIDERS_DIR.glob("*.py"):
        if path.name == "__init__.py" or path.stem.startswith("_"):
            continue
        module = importlib.import_module(f"scripts.pricing.providers.{path.stem}")
        if bool(getattr(module, "MANIFEST_STALE_FALLBACK", False)):
            expected.add(module.SLUG)
    # Shut down in December 2026: nothing reads its prices, so none can expire.
    expected.remove("inception")

    assert check_price_coverage._OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS == expected
    assert check_price_coverage.EXPIRING_PROVIDER_MANIFEST_SLUGS == expected


_FORMER_RUNTIME_ONLY_SLUGS = frozenset(
    {
        "aion-labs", "akashml", "arcee", "mancer", "nextbit",
        "reka", "sail-research", "sambanova", "upstage",
    }
)


def test_former_runtime_only_providers_are_ci_discovered_and_age_gated() -> None:
    from trusted_router.catalog import GATEWAY_PREPAID_PROVIDER_SLUGS

    ci_slugs = {module.SLUG for module in check_price_coverage._CI_DIRECT_OPENAI_DISCOVERY_MODULES}
    assert _FORMER_RUNTIME_ONLY_SLUGS <= ci_slugs
    # Still quarantined per provider if hourly discovery fails for 14 days.
    assert _FORMER_RUNTIME_ONLY_SLUGS <= (
        set(GATEWAY_PREPAID_PROVIDER_SLUGS)
        & set(check_price_coverage._OPTIONAL_STALE_MANIFEST_PROVIDER_SLUGS)
    )


def test_invalid_runtime_fallback_manifest_is_quarantined_without_global_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    (tmp_path / "upstage.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-08-22T00:00:00Z",
                "models": [
                    {
                        "id": "upstage/bad-price",
                        "routable": True,
                        "input_token_price_per_m": 0,
                        "output_token_price_per_m": 100,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    warnings, _info, hard_failures = check_price_coverage._run_audit(
        14,
        dt.datetime(2026, 8, 22, 12, tzinfo=dt.UTC),
        check_model_discovery=False,
    )

    warning = next(item for item in warnings if item.startswith("upstage:"))
    assert "manifest fails runtime route validity checks" in warning
    assert warning not in hard_failures


def test_former_runtime_only_providers_are_discovered_like_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No key in the environment no longer skips discovery silently.

    The hourly workflow always supplies these keys, so discovery runs; an
    absent key surfaces as a fetch failure instead of an 'intentionally
    disabled' pass that let the committed manifest age out unnoticed.
    """
    modules = [
        module for module in check_price_coverage._CI_DIRECT_OPENAI_DISCOVERY_MODULES
        if module.SLUG in _FORMER_RUNTIME_ONLY_SLUGS
    ]
    assert {module.SLUG for module in modules} == _FORMER_RUNTIME_ONLY_SLUGS
    for module in modules:
        for env_name in module.CATALOG.api_key_envs:
            monkeypatch.delenv(env_name, raising=False)

    fetched_urls: list[str] = []

    def fake_fetch_json(url: str, env_names: tuple[str, ...]) -> dict:
        fetched_urls.append(url)
        return _known_provider_model_payload(url, env_names)

    _warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=fake_fetch_json,
        published_model_ids={"z-ai/glm-5.2"} | _NEW_AUTOMATIC_FEED_ROWS,
    )

    for module in modules:
        assert not any("intentionally disabled" in item for item in info if module.SLUG in item)
        expected_url = module.CATALOG.spec.catalog_url or (
            f"{module.CATALOG.spec.base_url.rstrip('/')}/models"
        )
        assert expected_url in fetched_urls


def test_discovery_errors_never_publish_exception_details() -> None:
    sensitive_value = "signed-token-that-must-not-appear"
    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: (_ for _ in ()).throw(RuntimeError(sensitive_value)),
        fetch_json=_known_provider_model_payload,
        published_model_ids=_NEW_AUTOMATIC_FEED_ROWS,
    )

    assert sensitive_value not in "\n".join(warnings)
    assert any("RuntimeError host=docs.z.ai" in item for item in warnings)


def test_urllib_discovery_errors_keep_status_without_url_details() -> None:
    url = "https://docs.z.ai/models?signature=secret"
    error = urllib.error.HTTPError(url, 403, "forbidden", hdrs=None, fp=None)

    assert check_price_coverage._safe_fetch_error(url, error) == (
        "HTTPError status=403 host=docs.z.ai"
    )


def test_zai_model_discovery_extracts_glm_ids_from_docs() -> None:
    text = """
    The GLM Coding Plan now supports GLM-5.2.
    Use `ANTHROPIC_DEFAULT_OPUS_MODEL`: `glm-5.2[1m]`.
    The newest low-cost route is GLM-5.3-Flash.
    Fallbacks: GLM-4.7 and GLM-4.5-Air.
    """

    assert check_price_coverage._discover_zai_coding_plan_models(text) == {
        "z-ai/glm-4.5-air",
        "z-ai/glm-4.7",
        "z-ai/glm-5.2",
        "z-ai/glm-5.3-flash",
    }


def test_provider_glm_model_discovery_normalizes_native_ids() -> None:
    payload = {
        "data": [
            {"id": "zai-org/GLM-5.2"},
            {"id": "zai-org/GLM-5.2-FP8"},
            {"id": "zai-org/GLM-5.3-Flash"},
            {"id": "accounts/fireworks/models/glm-5p2"},
            {"id": "zai-org/glm-5.1"},
            {"id": "not-a-glm-model"},
        ]
    }

    assert check_price_coverage._provider_glm_model_ids(payload) == {
        "z-ai/glm-5.1",
        "z-ai/glm-5.2",
        "z-ai/glm-5.3-flash",
    }


def test_kimi_discovery_ignores_unpriced_auto_alias() -> None:
    assert check_price_coverage._kimi_model_id("moonshot-v1-auto") is None
    assert check_price_coverage._kimi_model_id("kimi-k2.7-code") == "moonshotai/kimi-k2.7-code"


def test_provider_glm_discovery_does_not_invent_routes_from_display_labels() -> None:
    payload = {
        "data": [
            {"id": "zai-org/GLM-5.3-Flash", "name": "ZAI: GLM-5.3 Flash"},
            {
                "id": "zai-org/GLM-5.3-Flash",
                "name": "GLM-5.3-Flash-H200-dev",
                "title": "GLM-5.3-Flash-preview",
                "model": "GLM-5.3-Flash-internal",
            },
        ]
    }

    assert check_price_coverage._provider_glm_model_ids(payload) == {"z-ai/glm-5.3-flash"}


@pytest.mark.parametrize(
    "row,expected",
    [
        ({"model": "zai-org/GLM-5.3", "name": "GLM-5.2"}, "z-ai/glm-5.3"),
        ({"name": "zai-org/GLM-5.3"}, "z-ai/glm-5.3"),
        ({"title": "GLM-5.3-Flash"}, "z-ai/glm-5.3-flash"),
        ({"id": "opaque-123", "model": "zai-org/GLM-5.3"}, "z-ai/glm-5.3"),
        ({"id": "zai-org/GLM-6", "name": "GLM-5.3"}, "z-ai/glm-6"),
        (
            {"id": "zai-org/GLM-5.3-Flash-H200-dev", "name": "GLM-5.3-Flash"},
            "z-ai/glm-5.3-flash-h200-dev",
        ),
    ],
)
def test_provider_glm_discovery_keeps_native_fallbacks_and_real_new_ids(
    row: dict[str, str], expected: str,
) -> None:
    assert check_price_coverage._provider_glm_model_ids({"data": [row]}) == {expected}


@pytest.mark.parametrize("new_id", [False, True])
def test_gmi_coverage_requires_new_ids_not_display_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, new_id: bool,
) -> None:
    model_id = "z-ai/glm-5.3-flash"
    (tmp_path / "gmi.json").write_text(
        json.dumps({"models": [{"id": model_id, "upstream_id": "zai-org/GLM-5.3-Flash"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    monkeypatch.setattr(check_price_coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", ())
    monkeypatch.setattr(
        check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS",
        (("gmi", "https://api.gmi-serving.com/v1/models", ("GMI_API_KEY",)),),
    )
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "No model announcements",
        fetch_json=lambda _url, _env: {
            "data": [{
                "id": "zai-org/GLM-5.3-Flash-H200-dev" if new_id else "zai-org/GLM-5.3-Flash",
                "name": "GLM-5.3-Flash-H200-dev",
            }],
        },
        published_model_ids={model_id},
    )

    gmi_warnings = [warning for warning in warnings if warning.startswith("gmi:")]
    if new_id:
        assert len(gmi_warnings) == 1
        assert "live GLM current model API lists unpublished" in gmi_warnings[0]
        assert "z-ai/glm-5.3-flash-h200-dev" in gmi_warnings[0]
    else:
        assert gmi_warnings == []
        assert any(item.startswith("gmi: GLM model discovery matched catalog") for item in info)


def test_cerebras_discovery_uses_canonical_ids_and_ignores_unknown_models() -> None:
    assert check_price_coverage._cerebras_model_id("gpt-oss-120b") == ("openai/gpt-oss-120b")
    assert check_price_coverage._cerebras_model_id("zai-glm-4.7") == "z-ai/glm-4.7"
    assert check_price_coverage._cerebras_model_id("gemma-4-31b") == ("google/gemma-4-31b-it")
    assert check_price_coverage._cerebras_model_id("qwen-3.8-27b") == "qwen/qwen3.8-27b"
    assert check_price_coverage._cerebras_model_id("qwen3.8-27b") == "qwen/qwen3.8-27b"
    assert check_price_coverage._cerebras_model_id("unknown") is None


def test_baseten_discovery_maps_glm_fast_native_id() -> None:
    assert check_price_coverage._baseten_model_id("zai-org/GLM-5.2-Fast") == "z-ai/glm-5.2-fast"


def test_fireworks_discovery_maps_kimi_k3_native_id() -> None:
    assert (
        check_price_coverage._fireworks_model_id("accounts/fireworks/models/kimi-k3")
        == "moonshotai/kimi-k3"
    )


def test_novita_discovery_ignores_internal_aliases_but_catches_public_families() -> None:
    assert check_price_coverage._novita_model_id("ai_infer_test_1") is None
    assert check_price_coverage._novita_model_id("bunny") is None
    assert check_price_coverage._novita_model_id("gt-4p") is None
    assert check_price_coverage._novita_model_id("gpt-image-2-oai") is None
    assert check_price_coverage._novita_model_id("Kimi-K3") == "moonshotai/kimi-k3"
    assert check_price_coverage._novita_model_id("vendor/Future-Text-1") == ("vendor/future-text-1")


def test_provider_glm_required_gate_targets_current_flagships() -> None:
    assert check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-5.2")
    assert check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-5.3")
    assert check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-5.3-flash")
    assert check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-6")
    assert not check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-5.1")
    assert not check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-5-turbo")
    assert not check_price_coverage._is_required_provider_glm_model_id("z-ai/glm-4.7-h")


def test_reviewed_unpriced_glm_tier_is_exempt_only_at_its_provider() -> None:
    required = check_price_coverage._is_required_provider_glm_model_id
    # Parasail listed GLM-5.3 Flash's fast tier with no published price.
    assert not required("z-ai/glm-5.3-flash-fast", "parasail")
    # The same id at another provider, or with no provider, is still a release.
    assert required("z-ai/glm-5.3-flash-fast", "together")
    assert required("z-ai/glm-5.3-flash-fast")
    # A suffix never proves equivalence: an unreviewed tier still blocks.
    assert required("z-ai/glm-5.3-fast", "parasail")
    assert required("z-ai/glm-6-fast", "parasail")


def test_a_glm_release_with_no_api_price_is_exempt_only_at_its_own_maker() -> None:
    required = check_price_coverage._is_required_provider_glm_model_id
    # Z.AI sells GLM-5.4 inside its Coding Plan only; its Model API has no
    # per-token price yet.
    assert not required("z-ai/glm-5.4", "zai")
    # A host that lists GLM-5.4 has to publish a price for it.
    assert required("z-ai/glm-5.4", "fireworks")
    assert required("z-ai/glm-5.4")
    # Z.AI's next releases still block until they are priced or reviewed.
    assert required("z-ai/glm-5.4-flash", "zai")
    assert required("z-ai/glm-5.5", "zai")


@pytest.mark.parametrize(
    ("live_id", "blocks"),
    [("zai-org/GLM-5.3-Flash-fast", False), ("zai-org/GLM-6-fast", True)],
)
def test_parasail_audit_blocks_only_unreviewed_glm_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_id: str, blocks: bool,
) -> None:
    rows = [{"id": "z-ai/glm-5.3-flash", "upstream_id": "zai-org/GLM-5.3-Flash"}]
    (tmp_path / "parasail.json").write_text(json.dumps({"models": rows}), encoding="utf-8")
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    monkeypatch.setattr(
        check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS",
        (("parasail", "https://api.parasail.io/v1/models", ("PARASAIL_API_KEY",)),),
    )
    monkeypatch.setattr(
        check_price_coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS",
        (("parasail", "https://api.parasail.io/v1/models", ("PARASAIL_API_KEY",),
          check_price_coverage._normalize_glm_model_id),),
    )
    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "No model announcements",
        fetch_json=lambda _url, _env: {"data": [{"id": "zai-org/GLM-5.3-Flash"}, {"id": live_id}]},
        published_model_ids={"z-ai/glm-5.3-flash"},
    )
    tier = check_price_coverage._normalize_glm_model_id(live_id)
    blocking = [w for w in warnings if tier in w and ("current model API" in w or "required" in w)]
    assert bool(blocking) is blocks, warnings
    # The reviewed tier is still visible for review.
    assert any(tier in w for w in warnings), warnings


def test_direct_provider_discovery_uses_route_canonical_ids() -> None:
    normalizers = {
        slug: normalize
        for slug, _url, _env_names, normalize in (
            check_price_coverage._DISCOVERABLE_MANIFEST_PROVIDERS
        )
    }

    assert normalizers["upstage"]("solar-pro4") == "upstage/solar-pro4"
    assert normalizers["upstage"]("solar-decide-flash") == "upstage/solar-decide-flash"
    assert normalizers["siliconflow"]("Kev-4B") == "jaredpalmer/kev-4b"
    assert normalizers["siliconflow"]("jaredpalmer/kev-4b") is None
    assert normalizers["sail-research"]("zai-org/GLM-5.2-FP8") == "z-ai/glm-5.2"
    assert normalizers["reka"]("reka-edge-2603") == "reka/reka-edge-2603"
    assert normalizers["nextbit"]("deepseek:v4-flash-0731") == ("deepseek/deepseek-v4-flash-0731")
    assert normalizers["mancer"]("future-model") is None
    assert normalizers["arcee"]("trinity-large-thinking") == ("arcee-ai/trinity-large-thinking")


def test_direct_provider_discovery_configuration_comes_from_each_catalog() -> None:
    modules = (
        check_price_coverage.upstage,
        check_price_coverage.sail_research,
        check_price_coverage.reka,
        check_price_coverage.nextbit,
        check_price_coverage.akashml,
        check_price_coverage.mancer,
        check_price_coverage.aion_labs,
        check_price_coverage.sambanova,
        check_price_coverage.arcee,
    )
    configured = {
        slug: (url, env_names, normalize)
        for slug, url, env_names, normalize in (
            check_price_coverage._DISCOVERABLE_MANIFEST_PROVIDERS
        )
    }
    for module in modules:
        expected_url = module.CATALOG.spec.catalog_url or (
            f"{module.CATALOG.spec.base_url.rstrip('/')}/models"
        )
        url, env_names, normalize = configured[module.SLUG]
        assert url == expected_url
        assert env_names == module.CATALOG.api_key_envs
        assert normalize("future-model") == module.CATALOG.model_id("future-model")


def test_model_discovery_warns_when_docs_mention_unpublished_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", ())
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)
    (tmp_path / "zai.json").write_text(
        json.dumps({"models": [{"id": "z-ai/glm-4.7"}]}) + "\n",
        encoding="utf-8",
    )
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2, GLM-4.7",
        fetch_json=_known_provider_model_payload,
        published_model_ids={"z-ai/glm-4.7"} | (_NEW_AUTOMATIC_FEED_ROWS - {"z-ai/glm-5.2"}),
    )

    assert info or warnings
    assert any(
        warning.startswith("zai: Coding Plan docs mention unpublished model(s)")
        and "z-ai/glm-5.2" in warning
        for warning in warnings
    )


def test_zai_fetch_failure_does_not_skip_other_provider_discovery() -> None:
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: (_ for _ in ()).throw(OSError("temporary DNS failure")),
        fetch_json=_known_provider_model_payload,
        published_model_ids={
            "moonshotai/kimi-k2.7-code",
            "openai/gpt-oss-120b",
            "google/gemini-3.5-flash",
            "minimax/minimax-m3",
            "z-ai/glm-5.2",
        },
    )

    assert any(warning.startswith("zai: model discovery fetch failed") for warning in warnings)
    assert any(item.startswith("cerebras: model discovery matched") for item in info)
    assert any(item.startswith("kimi: model discovery matched") for item in info)


def test_model_discovery_reports_match_when_docs_models_are_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", ())
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2, GLM-4.7",
        fetch_json=_known_provider_model_payload,
        published_model_ids={"z-ai/glm-5.2", "z-ai/glm-4.7"} | _NEW_AUTOMATIC_FEED_ROWS,
    )

    assert warnings == []
    assert "zai: model discovery matched catalog (2 docs model(s)) ✓" in info
    assert any(item.startswith("siliconflow: model discovery matched catalog") for item in info)
    assert any(item.startswith("minimax: model discovery matched catalog") for item in info)
    assert any(item.startswith("negbeta: model discovery matched catalog") for item in info)
    assert any(item.startswith("general-reasoning: model discovery matched catalog") for item in info)
    assert any(item.startswith("onton: model discovery matched catalog") for item in info)
    assert any(item.startswith("perceptron-inc: model discovery matched catalog") for item in info)
    assert any(item.startswith("lyber: model discovery matched catalog") for item in info)
    assert any(item.startswith("doubleword: model discovery matched catalog (1 ") for item in info)


def test_lyber_audit_flags_new_eligible_checkpoint_but_not_offline_or_restricted() -> None:
    def fetch(url, env_names):
        payload = _known_provider_model_payload(url, env_names)
        if url == "https://api.lyber.ai/v1/models":
            base = payload["data"][0]
            payload["data"].extend([
                {**base, "id": "future-abliterated"},
                {**base, "id": "offline-abliterated", "lyber": {**base["lyber"], "ready": False}},
                {**base, "id": "other-abliterated", "lyber": {**base["lyber"], "hf_repo": "org/Kimi"}},
            ])
        return payload

    warnings, _ = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _: "GLM-5.2", fetch_json=fetch, published_model_ids=set(),
    )
    lyber_warnings = " ".join(w for w in warnings if w.startswith("lyber:"))
    assert "required unpublished model(s) lyber/future-abliterated" in lyber_warnings
    assert "offline-abliterated" not in lyber_warnings and "other-abliterated" not in lyber_warnings


def test_provider_model_discovery_warns_on_unpublished_manifest_model() -> None:
    def fake_fetch_json(url: str, _env_names: tuple[str, ...]) -> dict:
        if "api.minimax.io" in url:
            return {"data": [{"id": "MiniMax-M9"}]}
        return _known_provider_model_payload(url, _env_names)

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=fake_fetch_json,
        published_model_ids={"z-ai/glm-5.2"},
    )

    assert any("minimax/minimax-m9" in warning for warning in warnings)


def test_existing_provider_native_alias_does_not_reappear_as_canonical_launch(
    monkeypatch,
    tmp_path,
) -> None:  # noqa: ANN001
    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    (manifest_dir / "novita.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "zai-org/glm-4.6",
                        "upstream_id": "zai-org/glm-4.6",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", manifest_dir)

    def fake_fetch_json(url: str, env_names: tuple[str, ...]) -> dict:
        if "api.novita.ai" in url:
            return {
                "data": [
                    {
                        "id": "zai-org/glm-4.6",
                        "status": 1,
                        "endpoints": ["chat/completions"],
                        "output_modalities": ["text"],
                    }
                ]
            }
        return _known_provider_model_payload(url, env_names)

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=fake_fetch_json,
        published_model_ids={"z-ai/glm-5.2"},
    )

    assert not any("novita: live model API lists required unpublished" in item for item in warnings)


def test_new_awaiting_price_row_is_not_hidden_by_global_model(
    monkeypatch,
    tmp_path,
) -> None:  # noqa: ANN001
    manifest_dir = tmp_path / "provider_models"
    manifest_dir.mkdir()
    (manifest_dir / "novita.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "id": "vendor/new-model",
                        "upstream_id": "vendor/new-model",
                        "routable": False,
                        "routable_reason": "awaiting-price",
                        "unresolved_since": "2026-07-21",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", manifest_dir)

    def fake_fetch_json(url: str, env_names: tuple[str, ...]) -> dict:
        if "api.novita.ai" in url:
            return {
                "data": [
                    {
                        "id": "vendor/new-model",
                        "status": 1,
                        "endpoints": ["chat/completions"],
                        "output_modalities": ["text"],
                    }
                ]
            }
        return _known_provider_model_payload(url, env_names)

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=fake_fetch_json,
        published_model_ids={"vendor/new-model", "z-ai/glm-5.2"},
    )

    assert any(
        warning.startswith("novita: newly discovered required model(s) still await a price")
        for warning in warnings
    )


def test_inactive_provider_rows_do_not_trigger_model_discovery() -> None:
    assert not check_price_coverage._active_discovery_row(
        {
            "id": "vendor/retired",
            "status": 4,
            "endpoints": ["chat/completions"],
            "output_modalities": ["text"],
        }
    )
    assert not check_price_coverage._active_discovery_row(
        {
            "model": "zai-org/GLM-5.2-FP8-Lora",
            "type": "serverless",
            "state": "STOPPED",
        }
    )
    assert not check_price_coverage._active_discovery_row(
        {
            "id": "vendor/image-only",
            "status": 1,
            "endpoints": ["chat/completions"],
            "output_modalities": ["image"],
        }
    )


def test_provider_glm_discovery_warns_on_unpublished_route(monkeypatch, tmp_path) -> None:  # noqa: ANN001
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    def fake_fetch_json(url: str, _env_names: tuple[str, ...]) -> dict:
        if "deepinfra.com" in url:
            return {"data": [{"id": "zai-org/GLM-5.2"}]}
        if "fireworks.ai" in url:
            return {"data": [{"id": "accounts/fireworks/models/glm-5p2"}]}
        if "novita.ai" in url:
            return {"data": [{"id": "zai-org/glm-5.2"}]}
        return _known_provider_model_payload(url, _env_names)

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-4.7",
        fetch_json=fake_fetch_json,
        # Global publication through another host must not hide these missing
        # provider-specific routes.
        published_model_ids={"z-ai/glm-4.7", "z-ai/glm-5.2"},
    )

    assert any(
        "deepinfra: live GLM current model API lists unpublished model(s) z-ai/glm-5.2" in warning
        for warning in warnings
    )
    assert any(
        "fireworks: live GLM current model API lists unpublished model(s) z-ai/glm-5.2" in warning
        for warning in warnings
    )
    assert any(
        "novita: live GLM current model API lists unpublished model(s) z-ai/glm-5.2" in warning
        for warning in warnings
    )


@pytest.mark.parametrize("published, gap", [
    ("z-ai/glm-5-3-flash-uncensored", False),
    ("z-ai/glm-5.3-flash", True),
])
def test_venice_uncensored_glm_requires_its_own_callable_route(monkeypatch, published, gap):
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", (("venice", "fixture:venice", ()),))
    monkeypatch.setattr(check_price_coverage, "_manifest_provider_model_ids", lambda slug: {published} if slug == "venice" else set())
    warnings, _ = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "",
        fetch_json=lambda url, _env: {"data": [{"id": "glm-5-3-flash-uncensored"}]} if url == "fixture:venice" else {"data": []},
        published_model_ids={"z-ai/glm-5.3-flash-uncensored"},
    )
    assert any(w.startswith("venice: live GLM current model API lists unpublished") for w in warnings) is gap


def test_provider_glm_discovery_warns_when_live_catalog_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        check_price_coverage,
        "_GLM_DISCOVERABLE_PROVIDER_APIS",
        (("deepinfra", "https://api.deepinfra.com/v1/openai/models", ()),),
    )

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=lambda _url, _env_names: {"data": []},
        published_model_ids={"z-ai/glm-5.2"} | _NEW_AUTOMATIC_FEED_ROWS,
    )

    assert "deepinfra: GLM model discovery returned no model ids" in warnings


def test_provider_glm_discovery_accepts_nonempty_catalog_without_glm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        check_price_coverage,
        "_GLM_DISCOVERABLE_PROVIDER_APIS",
        (("together", "https://api.together.xyz/v1/endpoints?type=serverless", ()),),
    )

    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=lambda _url, _env_names: {
            "data": [
                {
                    "model": "openai/gpt-oss-120b",
                    "type": "serverless",
                    "state": "STARTED",
                }
            ]
        },
        published_model_ids={"z-ai/glm-5.2"} | _NEW_AUTOMATIC_FEED_ROWS,
    )

    assert not any("together: GLM model discovery" in warning for warning in warnings)
    assert "together: live model catalog currently lists no GLM routes ✓" in info


def test_provider_glm_discovery_warns_when_all_catalog_routes_are_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        check_price_coverage,
        "_GLM_DISCOVERABLE_PROVIDER_APIS",
        (("together", "https://api.together.xyz/v1/endpoints?type=serverless", ()),),
    )

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=lambda _url, _env_names: {
            "data": [
                {
                    "model": "zai-org/GLM-5.2-FP8-Lora",
                    "type": "serverless",
                    "state": "STOPPED",
                }
            ]
        },
        published_model_ids={"z-ai/glm-5.2"} | _NEW_AUTOMATIC_FEED_ROWS,
    )

    assert "together: GLM model discovery returned no model ids" in warnings


def test_together_glm_discovery_uses_serverless_models_and_collapses_deployment_aliases() -> None:
    together_urls = [
        url
        for slug, url, _env_names in check_price_coverage._GLM_DISCOVERABLE_PROVIDER_APIS
        if slug == "together"
    ]

    assert together_urls == ["https://api.together.xyz/v1/endpoints?type=serverless"]
    assert check_price_coverage._provider_glm_model_ids(
        {
            "data": [
                {
                    "model": "zai-org/GLM-5.2-FP8-Lora",
                    "type": "serverless",
                    "state": "STARTED",
                }
            ]
        }
    ) == {"z-ai/glm-5.2"}


def test_provider_glm_discovery_keeps_legacy_variants_visibility_only(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    def fake_fetch_json(url: str, _env_names: tuple[str, ...]) -> dict:
        if "novita.ai" in url:
            return {"data": [{"id": "zai-org/glm-4.7-h"}]}
        if "inference.baseten.co" in url or "pass.wafer.ai" in url:
            return {"data": []}
        return _known_provider_model_payload(url, _env_names)

    warnings, _info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-4.7",
        fetch_json=fake_fetch_json,
        published_model_ids={"z-ai/glm-4.7"},
    )

    assert any(
        "novita: live GLM variant model API lists unpublished model(s) z-ai/glm-4.7-h" in warning
        for warning in warnings
    )
    assert not any("current model API" in warning for warning in warnings)


GAP_ANNOTATION = "::error title=Model discovery coverage gap::"


def test_required_discovery_gap_is_annotated_without_blocking_publication(
    monkeypatch,
    capsys,
) -> None:
    # 2026-10-24/25: kimi, fireworks and parasail gaps blocked every provider
    # for six runs in a row. A gap is one provider's missing route; the
    # others must still publish.
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        warning = (
            "deepinfra: live GLM current model API lists unpublished model(s) "
            "z-ai/glm-5.3 — add/update provider_models/deepinfra.json"
        )
        return ([warning], ["openai: live scraper ✓"], [warning])

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    rc = check_price_coverage.main(
        ["--annotate-model-discovery-gaps", "--now", "2026-06-14T00:00:00Z"]
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert "Provider-scoped discovery gaps (unrelated providers still publish):" in out
    assert (
        f"{GAP_ANNOTATION}deepinfra: live GLM current model API lists unpublished "
        "model(s) z-ai/glm-5.3 — add/update provider_models/deepinfra.json"
    ) in out.splitlines()


KIMI_GAP = (
    "kimi: live model API lists required unpublished model(s) kimi-k3.1-pro — refresh "
    "provider_models/kimi.json or add a provider-direct price source"
)
STALE_MANIFEST = "nvidia-nim: live scraper fallback manifest is 20d stale (> 14d) — prices may be wrong"
VIDEO_CONTRACT = "runway: official fixed-cost video price differs from production"


def test_gap_annotation_covers_only_required_discovery_warnings(
    monkeypatch,
    capsys,
) -> None:
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        return (
            ["cohere: NO price source", KIMI_GAP],
            ["openai: live scraper ✓"],
            [KIMI_GAP],
        )

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    rc = check_price_coverage.main(
        ["--annotate-model-discovery-gaps", "--now", "2026-06-14T00:00:00Z"]
    )

    assert rc == 0
    annotations = [
        line for line in capsys.readouterr().out.splitlines() if line.startswith(GAP_ANNOTATION)
    ]
    assert annotations == [f"{GAP_ANNOTATION}{KIMI_GAP}"]


@pytest.mark.parametrize("blocker", [STALE_MANIFEST, VIDEO_CONTRACT])
def test_non_discovery_hard_failures_still_block_under_the_annotate_flag(
    monkeypatch, capsys, blocker: str,
) -> None:
    # Only a provider's missing route is demoted to an annotation. A stale
    # no-scraper manifest or an official video price contract mismatch means
    # the catalog itself may be wrong, so it keeps blocking publication even
    # when a discovery gap sits next to it.
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        return ([KIMI_GAP, blocker], ["openai: live scraper ✓"], [KIMI_GAP, blocker])

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    rc = check_price_coverage.main(
        ["--annotate-model-discovery-gaps", "--now", "2026-06-14T00:00:00Z"]
    )

    assert rc == 1
    lines = capsys.readouterr().out.splitlines()
    annotations = [line for line in lines if line.startswith(GAP_ANNOTATION)]
    assert annotations == [f"{GAP_ANNOTATION}{KIMI_GAP}"]
    assert f"  - {blocker}" in lines[lines.index("Publication blocked (not a provider-scoped discovery gap):"):]


def test_discovery_gap_markers_match_the_audit_collector() -> None:
    assert check_price_coverage._DISCOVERY_GAP_MARKERS == (  # noqa: SLF001
        "required unpublished model",
        "newly discovered required model",
        "live GLM current model API lists unpublished",
    )
    for blocker in (STALE_MANIFEST, VIDEO_CONTRACT, "fallback manifest expiry policy mismatch: x",
                    "cohere: NO price source (scraper missing) — catalog prices cannot refresh safely",
                    "zai: Coding Plan docs mention unpublished model(s) z-ai/glm-5.3"):
        assert not check_price_coverage._is_discovery_gap(blocker)  # noqa: SLF001


def test_gap_annotation_skips_visibility_only_price_warnings(
    monkeypatch,
    capsys,
) -> None:
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        return (["cohere: NO price source"], ["openai: live scraper ✓"], [])

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    rc = check_price_coverage.main(
        ["--annotate-model-discovery-gaps", "--now", "2026-06-14T00:00:00Z"]
    )

    assert rc == 0
    assert GAP_ANNOTATION not in capsys.readouterr().out


def test_gap_annotation_skips_provider_api_visibility_warning(
    monkeypatch,
    capsys,
) -> None:
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        return (
            ["novita: live model API lists unpublished model(s) test/model"],
            ["zai: model discovery matched catalog (1 docs model(s)) ✓"],
            [],
        )

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    rc = check_price_coverage.main(
        ["--annotate-model-discovery-gaps", "--now", "2026-06-14T00:00:00Z"]
    )

    assert rc == 0
    assert GAP_ANNOTATION not in capsys.readouterr().out


def test_strict_still_fails_on_every_warning(monkeypatch) -> None:
    def fake_run_audit(*args, **kwargs):  # noqa: ANN001, ANN202
        return (["cohere: NO price source"], [], [])

    monkeypatch.setattr(check_price_coverage, "_run_audit", fake_run_audit)

    assert check_price_coverage.main(["--strict", "--now", "2026-06-14T00:00:00Z"]) == 1


def test_manifest_state_buckets_rows_by_routability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"id": "z-ai/glm-5.3-flash", "upstream_id": "zai-org/GLM-5.3-Flash"},
        {
            "id": "a/awaiting", "routable": False, "routable_reason": "awaiting-price",
            "unresolved_since": "2026-09-01",
        },
        {"id": "a/delisted", "routable": False, "routable_reason": "delisted-upstream"},
    ]
    tmp_path.joinpath("wandb.json").write_text(
        json.dumps({"provider": "wandb", "models": rows}), encoding="utf-8"
    )
    monkeypatch.setattr(check_price_coverage, "MANIFEST_DIR", tmp_path)

    routable, unresolved, classified, new_unresolved = (
        check_price_coverage._manifest_provider_model_state("wandb")
    )
    assert routable == {"z-ai/glm-5.3-flash", "zai-org/GLM-5.3-Flash"}
    assert unresolved == new_unresolved == {"a/awaiting"}
    assert classified == {"a/delisted"}


@pytest.mark.provider_health
def test_wandb_flash_manifest_is_classified_priced_and_routable() -> None:
    """Live provider state: whether W&B lists GLM 5.3 Flash today.
    provider-catalog-health.yml reports it hourly, and the price refresh does
    not wait on it."""
    routable, unresolved, classified, new_unresolved = (
        check_price_coverage._manifest_provider_model_state("wandb")
    )
    model_id = "z-ai/glm-5.3-flash"
    if why_dark(committed_row("wandb", model_id) or {}):
        return  # taken down by the refresh: test_wandb_serves_glm_5_3_flash reports it
    assert model_id not in classified
    assert model_id in routable
    assert model_id not in unresolved
    assert model_id not in new_unresolved


@pytest.mark.parametrize("normalize_before_replay", [False, True])
def test_wandb_flash_ci_discovery_replay_has_no_publication_blocker(
    monkeypatch: pytest.MonkeyPatch, normalize_before_replay: bool,
) -> None:
    provider = next(
        entry for entry in check_price_coverage._DISCOVERABLE_MANIFEST_PROVIDERS
        if entry[0] == "wandb"
    )
    native_id = "zai-org/GLM-5.3-Flash"
    normalized = provider[3](native_id)
    assert normalized == "z-ai/glm-5.3-flash"
    monkeypatch.setattr(check_price_coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", (provider,))
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", ())
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=lambda _url, _env_names: {
            "data": [{"id": normalized if normalize_before_replay else native_id}],
        },
        published_model_ids=set(),
    )
    assert not any(
        warning.startswith("wandb:") and (
            "required unpublished" in warning or "newly discovered required" in warning
        )
        for warning in warnings
    ), warnings
    # Both native and normalized IDs resolve to the same verified priced row.
    assert not any(warning.startswith("wandb:") for warning in warnings), warnings
    assert "wandb: model discovery matched catalog (1 id(s)) ✓" in info


def test_regolo_discovery_includes_clef_and_excludes_unsupported_and_nested_routers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = next(
        entry for entry in check_price_coverage._DISCOVERABLE_MANIFEST_PROVIDERS
        if entry[0] == "regolo"
    )
    assert provider[3]("glm5.2") == "z-ai/glm-5.2"
    monkeypatch.setattr(check_price_coverage, "_DISCOVERABLE_MANIFEST_PROVIDERS", (provider,))
    monkeypatch.setattr(check_price_coverage, "_GLM_DISCOVERABLE_PROVIDER_APIS", ())
    warnings, info = check_price_coverage._model_discovery_audit(
        fetch_text=lambda _url: "Supported Models: GLM-5.2",
        fetch_json=lambda _url, _env_names: {"data": [
            {"model_group": "glm5.2", "mode": "chat"},
            {"model_group": "clef-flash", "mode": "decision"},
            {"model_group": "unknown-decision", "mode": "decision"},
            {"model_group": "brick-fast", "mode": "chat"},
            {"model_group": "embedding-new", "mode": "embedding"},
        ]},
        published_model_ids=set(),
    )
    assert not any(warning.startswith("regolo:") for warning in warnings), warnings
    assert "regolo: model discovery matched catalog (2 id(s)) ✓" in info
