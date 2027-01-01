"""Discover Gemini and Claude on Vertex; admit only priced, canaried routes."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import google.auth
import httpx
from google.auth.transport.requests import Request

from scripts.pricing import vertex_claude, vertex_retirements
from scripts.pricing.base import ProviderPricingResult, fetch_html, fetch_json, validate
from scripts.pricing.manifest import (
    apply_canary_results,
    models_requiring_canary,
    write_discovered_chat_manifest,
)
from scripts.pricing.vertex_prices import before_changes, cache_write_held, parse
from trusted_router import catalog, refreshed_data
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import RETIREMENT_PAGE

log = logging.getLogger("pricing")

SLUG = "google-vertex"
URL = "https://cloud.google.com/vertex-ai/generative-ai/pricing"
# Claude and other partner-model tariffs moved off the Gemini pricing page to
# their own page (by 2026-11); the Gemini page now only links to it.
PARTNER_PRICING_URL = "https://cloud.google.com/model-garden/partner-models/pricing"
MODELS_URL = "https://aiplatform.googleapis.com/v1beta1/publishers/google/models"
MANIFEST_PATH = refreshed_data.PROVIDER_MODELS / "google-vertex.json"
_CHAT_ID = re.compile(
    r"^gemini-(?:helium|\d+(?:\.\d+)?-(?:pro|flash(?:-lite)?|argon|carbon)(?:-preview)?)$"
)
_RECOVERABLE_HOLDS = frozenset(
    {
        "provider-canary-failed",
        "price-unavailable",
        "awaiting-price",
        "vertex-metadata-unavailable",
        "vertex-price-context-incomplete",
        "delisted-upstream",
        "unsupported-vertex-api",
    }
)
_DISCOVERED_MANIFEST_ROWS: dict[str, dict[str, Any]] = {}
_RETIREMENT_PAGE: dict[str, Any] | None = None


def _authorization() -> tuple[dict[str, str], str]:
    credentials, default_project = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    credentials.refresh(Request())
    project = os.environ.get("VERTEX_PROJECT_ID") or default_project
    if not project or not credentials.token:
        raise RuntimeError(
            "google-vertex: ADC token and project are required for discovery/canaries"
        )
    return {"Authorization": f"Bearer {credentials.token}"}, project


def _publisher_rows(headers: dict[str, str], publisher: str) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    token: str | None = None
    seen: set[str] = set()
    for _ in range(20):
        params = {"pageSize": "100", "listAllVersions": "true"}
        if token:
            params["pageToken"] = token
        payload = fetch_json(
            f"https://aiplatform.googleapis.com/v1beta1/publishers/{publisher}/models?{urlencode(params)}",
            extra_headers=headers, follow_redirects=False
        )
        rows = payload.get("publisherModels") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("google-vertex: publisherModels list missing")
        for row in rows:
            name = row.get("name") if isinstance(row, dict) else None
            if isinstance(name, str) and name.startswith(f"publishers/{publisher}/models/"):
                models.append(row)
        token = payload.get("nextPageToken")
        if not token:
            if not models:
                raise RuntimeError(f"google-vertex: empty {publisher} publisher catalog")
            return models
        if not isinstance(token, str) or token in seen:
            raise RuntimeError("google-vertex: pagination token did not advance")
        seen.add(token)
    raise RuntimeError("google-vertex: publisher catalog exceeded 20 pages")


def _live_model_ids(headers: dict[str, str]) -> set[str]:
    return {
        row["name"].removeprefix("publishers/google/models/")
        for row in _publisher_rows(headers, "google")
        if row["name"].startswith("publishers/google/models/gemini-")
    }


def _live_claude_rows(headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    rows = vertex_claude.native_rows(_publisher_rows(headers, "anthropic"))
    if not rows:
        raise RuntimeError("google-vertex: no recognized Claude publisher models")
    return rows


def _manifest_rows(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    return {row["id"]: row for row in json.loads(path.read_text())["models"]}


def _metadata() -> dict[str, dict[str, Any]]:
    # First-party manifests provide limits, never evidence of Vertex availability.
    result: dict[str, dict[str, Any]] = {}
    for name in ("google-vertex.json", "google-ai-studio.json", "anthropic.json"):
        path = MANIFEST_PATH.with_name(name)
        for model_id, row in _manifest_rows(path).items():
            result.setdefault(model_id, {}).update(row)
    return result


def _probe(headers: dict[str, str], project: str, native_id: str) -> tuple[bool, int | None]:
    config: dict[str, Any] = {"maxOutputTokens": 128}
    if native_id.startswith("gemini-2.5-flash"):
        config["thinkingConfig"] = {"thinkingBudget": 0}
    elif native_id.startswith(("gemini-3", "gemini-4")):
        config["thinkingConfig"] = {"thinkingLevel": "low"}
    try:
        response = httpx.post(
            f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/global/publishers/google/models/{native_id}:generateContent",
            headers=headers,
            json={
                "contents": [{"role": "user", "parts": [{"text": "Reply exactly PONG"}]}],
                "generationConfig": config,
            },
            timeout=60,
        )
        if response.status_code != 200:
            return False, response.status_code
        payload = response.json()
        candidates = payload.get("candidates", [])
        if not candidates:
            return False, 200
        visible = "".join(
            part.get("text", "")
            for part in candidates[0].get("content", {}).get("parts", [])
            if part.get("thought") is not True
        )
        usage = payload.get("usageMetadata", {})
        valid_usage = all(
            type(usage.get(key)) is int and usage[key] >= 0
            for key in ("promptTokenCount", "candidatesTokenCount", "totalTokenCount")
        )
        return visible.strip() == "PONG" and valid_usage and candidates[0].get(
            "finishReason"
        ) == "STOP", 200
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False, None


def _was_priced_and_serving(row: dict[str, Any], now: datetime) -> bool:
    retirement = row.get("retirement_at")
    if isinstance(retirement, str) and datetime.fromisoformat(
        retirement.replace("Z", "+00:00")
    ) <= now:
        # Google drops a retired SKU's price; that is the retirement, not a regression.
        return False
    return row.get("routable") is not False and (
        "input_token_price_per_m" in row or "price_tiers" in row
    )


def _refuse_price_regressions(
    existing: dict[str, dict[str, Any]],
    rows: dict[str, dict[str, Any]],
    unpriced: list[str],
    tariff_held: frozenset[str],
) -> None:
    """Fail this provider, not its routes, when a serving model loses its price.

    Google reshapes the pricing page without notice (2026-11-12: a renamed
    cache column made the parser skip the whole Gemini 4 table). Dropping the
    routes would publish an outage and break snapshot CI for every provider.
    Raising keeps the committed Vertex manifest, lets the rest of the refresh
    publish, and reports ``pricing.provider_failed`` until the parser is fixed.
    Deliberate holds (an unbillable cache-write tariff, a route already held
    for another reason this run) still apply.
    """
    now = datetime.now(UTC)
    lost = sorted(
        mid
        for mid in unpriced
        if mid not in tariff_held
        and _was_priced_and_serving(existing.get(mid, {}), now)
        and rows.get(mid, {}).get("routable") is not False
    )
    if lost:
        raise RuntimeError(
            "google-vertex: serving models lost their official price "
            f"(pricing page changed?): {lost}; keeping the committed manifest"
        )


def _native_ids_on_sale() -> set[str]:
    """What the website sells at Vertex, video models too, less what has retired."""
    return {
        endpoint.upstream_id for endpoint in catalog.MODEL_ENDPOINTS.values()
        if endpoint.provider == SLUG and endpoint.upstream_id
        and not provider_model_retired(SLUG, endpoint.model_id, endpoint.upstream_id)
    }


def _read_retirement_page() -> dict[str, Any] | None:
    """Prices do not wait for that page: if it cannot be read, the last good
    reading stays, and an alert follows once it is days old
    (report_listed_retirements)."""
    try:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8")) if MANIFEST_PATH.exists() else {}
        return vertex_retirements.reading(
            fetch_html(vertex_retirements.URL), manifest.get(RETIREMENT_PAGE), _native_ids_on_sale(),
        )
    except Exception as exc:
        log.warning("pricing.retirement_page_unread slug=%s err=%s message=%r", SLUG, type(exc).__name__, str(exc)[:300])
        return None


def fetch() -> ProviderPricingResult:
    global _DISCOVERED_MANIFEST_ROWS, _RETIREMENT_PAGE  # noqa: PLW0603
    _DISCOVERED_MANIFEST_ROWS = {}
    _RETIREMENT_PAGE = None
    headers, project = _authorization()
    native_ids = _live_model_ids(headers)
    claude_rows = _live_claude_rows(headers)
    html = fetch_html(URL)
    prices = parse(html)
    tariff_held = cache_write_held(html)
    claude_tariffs = vertex_claude.parse(fetch_html(PARTNER_PRICING_URL)) if claude_rows else {}
    prices.update({mid: tariff.price for mid, tariff in claude_tariffs.items()})
    chat_ids = {f"google/{mid}" for mid in native_ids if _CHAT_ID.fullmatch(mid)} | claude_rows.keys()
    metadata = _metadata()
    existing = _manifest_rows(MANIFEST_PATH)
    rows: dict[str, dict[str, Any]] = {}
    discovered = {
        f"google/{mid}": {"id": f"google/{mid}", "upstream_id": mid}
        for mid in native_ids
    } | claude_rows
    for model_id, row in sorted(discovered.items()):
        if model_id not in chat_ids:
            # Media/live/specialized APIs require their own adapters and billing.
            row.update(routable=False, routable_reason="unsupported-vertex-api")
        else:
            source = metadata.get(model_id, {})
            for key in (
                "display_name",
                "context_length",
                "max_output_tokens",
                "features",
                "input_modalities",
            ):
                if key in source:
                    row[key] = source[key]
            if not row.get("context_length") or not row.get("max_output_tokens"):
                row.update(routable=False, routable_reason="vertex-metadata-unavailable")
            elif model_id in tariff_held:
                row.update(routable=False, routable_reason="price-unavailable")
            tariff = claude_tariffs.get(model_id)
            if tariff and tariff.context_limit and row.get("context_length"):
                if row["context_length"] > tariff.context_limit:
                    # Context is currently a model-wide contract, not a hard
                    # per-provider limit. Never publish a partially priced route.
                    if row.get("routable") is not False:
                        row.update(routable=False, routable_reason="vertex-price-context-incomplete")
                    prices.pop(model_id, None)
        old = existing.get(model_id, {})
        if old.get("routable") is False and old.get("routable_reason") not in _RECOVERABLE_HOLDS:
            row.update(routable=False, routable_reason=old.get("routable_reason"))
        rows[model_id] = row
    unpriced = sorted(chat_ids - prices.keys())
    _refuse_price_regressions(existing, rows, unpriced, tariff_held)
    candidates = {
        mid for mid, row in rows.items() if mid in prices and row.get("routable") is not False
    }
    checked = frozenset().union(
        *(
            models_requiring_canary(MANIFEST_PATH, candidates, failure_reason=reason)
            for reason in _RECOVERABLE_HOLDS
        )
    )
    checked |= {
        mid for mid in candidates
        if existing.get(mid, {}).get("upstream_id") != rows[mid]["upstream_id"]
        and mid in claude_rows
    }
    healthy: set[str] = set()
    for mid in sorted(checked):
        probe = vertex_claude.probe if mid in claude_rows else _probe
        ok, status = probe(headers, project, rows[mid]["upstream_id"])
        rows[mid]["canary_status_code"] = status
        if ok:
            healthy.add(mid)
            rows[mid]["canary_verified_at"] = datetime.now(UTC).isoformat()
    apply_canary_results(rows, checked_model_ids=checked, healthy_model_ids=healthy)
    priced = {
        mid: value
        for mid, value in prices.items()
        if mid in rows and mid in chat_ids
    }
    errors = validate(priced, [])
    if errors or not priced:
        raise RuntimeError(f"google-vertex: invalid or empty current prices: {errors}")
    _RETIREMENT_PAGE = _read_retirement_page()
    _DISCOVERED_MANIFEST_ROWS = rows
    return ProviderPricingResult(
        slug=SLUG,
        prices=priced,
        source="api",
        fetched_url=URL,
        announced=before_changes(html),
        price_index_model_ids=frozenset(
            mid for mid in candidates if rows[mid].get("routable") is not False
        ),
        notes=[
            f"Vertex-native discovery: {len(rows)} models; {len(healthy)}/{len(checked)} new/held canaries passed",
            f"Held: native chat models missing complete official prices: {unpriced}",
        ],
    )


def write_provider_manifest(result: ProviderPricingResult) -> list[str]:
    notes = write_discovered_chat_manifest(
        result,
        manifest_path=MANIFEST_PATH,
        discovered_rows=_DISCOVERED_MANIFEST_ROWS,
        source_url=MODELS_URL,
        pricing_source_url=URL,
        # Read off a page: long-context prices that a parser misses are not gone.
    )
    if _RETIREMENT_PAGE is not None:
        raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        raw[RETIREMENT_PAGE] = _RETIREMENT_PAGE
        MANIFEST_PATH.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return notes
