from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from scripts import generate_provider_og
from scripts.generate_provider_og import CARD_VERSION, generate
from tests.lifecycle_clock import LIFECYCLE_CLOCK_OVERRIDDEN
from trusted_router.catalog import PROVIDERS, providers_for_display
from trusted_router.config import Settings
from trusted_router.provider_branding import (
    PROVIDER_BRANDS,
    provider_homepage_url,
    provider_logo_url,
    provider_og_image_url,
)
from trusted_router.provider_lifecycle import LIFECYCLE_CLOCK_OVERRIDE_ENV
from trusted_router.provider_og import all_provider_og_facts
from trusted_router.storage import STORE, ProviderBenchmarkSample
from trusted_router.types import UsageType

STATIC_DIR = Path(__file__).parents[1] / "src" / "trusted_router" / "static"

# Current counts are provider-health telemetry, separate from release CI.
# The monitor uses the real clock; renderer and privacy checks run on both
# clocks. The hourly refresh regenerates cards after catalog changes.
_needs_real_clock = pytest.mark.skipif(
    LIFECYCLE_CLOCK_OVERRIDDEN,
    reason="social cards embed live route counts; only the real clock's catalog matches",
)


def test_every_catalog_provider_has_local_branding() -> None:
    public_slugs = {provider.slug for provider in providers_for_display()}
    assert set(PROVIDER_BRANDS) == public_slugs
    for slug in public_slugs:
        logo = STATIC_DIR / provider_logo_url(slug).removeprefix("/static/")
        assert logo.is_file(), slug
        assert logo.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), slug
        with Image.open(logo) as provider_logo:
            assert provider_logo.format == "PNG", slug
            assert min(provider_logo.size) >= 16, slug
        assert provider_homepage_url(slug)


def test_unknown_provider_logo_falls_back_locally() -> None:
    assert provider_logo_url("future-provider") == "/static/favicon.svg"
    assert provider_homepage_url("future-provider") is None


def test_telnyx_profile_keeps_application_contacts_private(test_settings: Settings) -> None:
    from trusted_router.dashboard import public_provider_detail_html

    html = public_provider_detail_html(test_settings, "telnyx")
    assert html is not None
    for text in ("Telnyx LLC", "966115342", "27-0273220", "Telnyx-owned GPUs",
                 "third-party BYOK", "not yet a Provider Reliability Contract v2",
                 "https://telnyx.com/legal/data-processing-addendum",
                 "https://api.telnyx.com/v2/pricing/products/inference",
                 "https://status.telnyx.com", "https://support.telnyx.com",
                 "priority and flex tiers are not enabled through TrustedRouter"):
        assert text in html
    profile = PROVIDER_BRANDS["telnyx"]
    for label, value in (*profile.company_details, *profile.resources):
        assert "@" not in value
        assert not re.search(r"\+\d[\d ()-]{6,}", value)
        assert not value.startswith("mailto:")
        assert not re.search(r"contact|phone|signer", label, re.I)
    provider = PROVIDERS["telnyx"]
    assert provider.provider_e2ee is not True
    assert provider.provider_confidential_compute is not True
    assert provider.provider_zero_data_retention is True
    assert provider.prepaid_zero_data_retention is False


def test_telnyx_privacy_evidence_preserves_endpoint_scope_and_training_exceptions(
    test_settings: Settings,
) -> None:
    from trusted_router.dashboard import public_provider_detail_html

    provider = PROVIDERS["telnyx"]
    assert provider.provider_policy_url == "https://telnyx.com/privacy-policy"
    for detail in (
        "/v2/ai/openai/chat/completions",
        "/v2/ai/openai/embeddings",
        "request metadata is retained",
        "third-party models",
        "/v2/ai/embeddings",
        "any region",
        "DPA 3.1",
        "written opt-in",
        "de-identified under 3.5",
        "not confidential compute",
    ):
        assert detail in provider.provider_policy

    profile = PROVIDER_BRANDS["telnyx"]
    details = dict(profile.company_details)
    assert "Personal Data" in details["Policy precedence"]
    assert "SCCs and UK Addendum" in details["Policy precedence"]
    assert "DPA 12.1" in details["Policy precedence"]
    assert dict(profile.resources)["Content retention policy"] == provider.provider_policy_url
    assert dict(profile.resources)["DPA: training and precedence"] == (
        "https://telnyx.com/legal/data-processing-addendum"
    )

    html = public_provider_detail_html(test_settings, "telnyx")
    assert html is not None
    for detail in ("de-identified under 3.5", "DPA 12.1", "Content retention policy"):
        assert detail in html


@_needs_real_clock
@pytest.mark.provider_health
def test_provider_social_card_counts_match_current_catalog() -> None:
    manifest_path = STATIC_DIR / "og" / "providers" / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    expected = {facts.slug: generate_provider_og._manifest_row(facts) for facts in all_provider_og_facts()}
    # Canonical page name differs from the stable internal provider ID.
    assert expected["wandb"]["page_slug"] == "coreweave"
    assert manifest == expected


@pytest.mark.parametrize("override", [None, "2031-01-02T03:04:05Z"])
def test_provider_count_monitor_skips_only_caller_supplied_overrides(
    override: str | None,
) -> None:
    environ = dict(os.environ)
    environ.pop(LIFECYCLE_CLOCK_OVERRIDE_ENV, None)
    if override is not None:
        environ[LIFECYCLE_CLOCK_OVERRIDE_ENV] = override
    result = subprocess.run(  # noqa: S603 - fixed Python regression script
        [sys.executable, "-c", textwrap.dedent("""
            import os
            import pytest
            from trusted_router.provider_lifecycle import LIFECYCLE_CLOCK_OVERRIDE_ENV

            explicit = bool(os.environ.get(LIFECYCLE_CLOCK_OVERRIDE_ENV))
            from tests import lifecycle_freeze, lifecycle_clock
            from tests.test_provider_branding import (
                test_provider_social_card_counts_match_current_catalog as monitor,
            )

            assert os.environ[LIFECYCLE_CLOCK_OVERRIDE_ENV]
            assert lifecycle_freeze.OVERRIDE_WAS_EXPLICIT is explicit
            assert lifecycle_clock.LIFECYCLE_CLOCK_OVERRIDDEN is explicit
            skips = [mark for mark in monitor.pytestmark if mark.name == "skipif"]
            assert len(skips) == 1
            assert skips[0].args == (explicit,)
        """)],
        env=environ,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.live_catalog
def test_every_provider_has_current_social_card() -> None:
    manifest = json.loads((STATIC_DIR / "og" / "providers" / "manifest.json").read_text())
    facts = {row.slug: row for row in all_provider_og_facts()}
    public_slugs = {provider.slug for provider in providers_for_display()}
    assert set(manifest) == public_slugs
    for slug in public_slugs:
        assert manifest[slug]["card_version"] == CARD_VERSION
        assert manifest[slug]["slug"] == slug
        assert manifest[slug]["name"] == PROVIDERS[slug].name
        assert manifest[slug]["privacy"] == facts[slug].privacy
        assert isinstance(manifest[slug]["model_count"], int)
        assert manifest[slug]["model_count"] >= 0
        assert isinstance(manifest[slug]["route_count"], int)
        assert manifest[slug]["route_count"] >= manifest[slug]["model_count"]
        card_path = STATIC_DIR / provider_og_image_url(slug).removeprefix("/static/")
        assert card_path.is_file(), slug
        with Image.open(card_path) as card:
            assert card.format == "PNG", slug
            assert card.size == (1200, 630), slug


def test_provider_social_cards_use_current_trustedrouter_mark() -> None:
    card_path = STATIC_DIR / "og" / "providers" / "trustedrouter.png"
    with Image.open(card_path) as card:
        header_mark = card.convert("RGB").crop((62, 54, 112, 104))
        color_counts = header_mark.getcolors(maxcolors=50 * 50)

    assert color_counts is not None
    colors = {color for _, color in color_counts}

    assert (237, 232, 219) in colors  # cream routing branches
    assert (169, 205, 185) in colors  # mint attested route


def test_provider_social_card_generation_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Freeze facts once and render into scratch space. Provider retirements or
    # a refresh deadline passing cannot turn renderer correctness into downtime.
    facts = all_provider_og_facts()
    monkeypatch.setattr(generate_provider_og, "all_provider_og_facts", lambda: facts)
    monkeypatch.setattr(generate_provider_og, "OUT_DIR", tmp_path)
    monkeypatch.setattr(generate_provider_og, "MANIFEST_PATH", tmp_path / "manifest.json")
    first_generated, first_unchanged = generate()
    assert first_generated == len(providers_for_display())
    assert first_unchanged == 0
    generated, unchanged = generate()

    assert generated == 0
    assert unchanged == len(providers_for_display())


def test_hourly_catalog_refresh_keeps_provider_cards_current() -> None:
    workflow = (Path(__file__).parents[1] / ".github/workflows/refresh-prices.yml").read_text()

    assert "uv run python scripts/generate_provider_og.py" in workflow
    assert "src/trusted_router/static/og/providers/" in workflow


def test_provider_catalog_and_detail_render_local_logos(client: TestClient) -> None:
    catalog = client.get("/providers")
    detail = client.get("/providers/minimax")

    assert catalog.status_code == 200
    assert detail.status_code == 200
    assert "/static/provider-logos/minimax.png" in catalog.text
    assert "/static/provider-logos/minimax.png" in detail.text
    assert "https://www.minimax.io/" in detail.text
    image_sources = re.findall(r'<img[^>]+src="([^"]+)"', catalog.text)
    provider_sources = [source for source in image_sources if "provider-logos" in source]
    assert provider_sources
    assert all(source.startswith("/static/provider-logos/") for source in provider_sources)


def test_provider_detail_structured_data_describes_visible_provider(
    client: TestClient,
) -> None:
    response = client.get("/providers/minimax")
    match = re.search(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
        response.text,
        re.DOTALL,
    )
    assert match is not None
    payload = json.loads(match.group(1))
    graph = payload["@graph"]
    page = next(node for node in graph if node.get("@type") == "WebPage")
    assert page["about"]["name"] == "MiniMax"
    assert page["about"]["logo"].endswith("/static/provider-logos/minimax.png")


def test_provider_pages_use_provider_specific_social_card(client: TestClient) -> None:
    for path in ("/providers/minimax", "/providers/minimax/performance"):
        response = client.get(path)
        assert response.status_code == 200
        assert (
            '<meta property="og:image" '
            'content="https://trustedrouter.com/static/og/providers/minimax.png">'
        ) in response.text
        assert (
            '<meta name="twitter:image" '
            'content="https://trustedrouter.com/static/og/providers/minimax.png">'
        ) in response.text


def test_model_pages_render_publisher_and_route_logos(client: TestClient) -> None:
    response = client.get("/models/minimax/minimax-m3")

    assert response.status_code == 200
    assert "/static/provider-logos/minimax.png" in response.text
    assert "md-logo-stack" in response.text


def test_leaderboard_rows_render_provider_logo(client: TestClient) -> None:
    STORE.record_provider_benchmark(
        ProviderBenchmarkSample(
            id="provider-logo-leaderboard",
            model="openai/gpt-5.5",
            provider="openai",
            provider_name="OpenAI",
            status="success",
            usage_type=UsageType.CREDITS,
            streamed=True,
            first_token_milliseconds=120,
            source="synthetic",
        )
    )
    response = client.get("/leaderboard")

    assert response.status_code == 200
    assert "/static/provider-logos/openai.png" in response.text
