#!/usr/bin/env python3
"""Ingest OpenRouter's public model catalog into a checked-in snapshot.

Run locally (no auth required); commit the resulting JSON under
src/trusted_router/data/openrouter_snapshot.json. PR review covers the
diff. Production reads the snapshot — no live OpenRouter calls at
serve time.

Usage:
    python scripts/ingest_openrouter_catalog.py            # refresh snapshot
    python scripts/ingest_openrouter_catalog.py --check    # CI guard: exits 1 if the file would change

The filter keeps endpoints that resolve to a configured TrustedRouter
downstream. Most use provider-direct keys. The deliberately labelled Meta via
OpenRouter route uses TrustedRouter's OpenRouter inference key because Muse
Spark is not currently available through a direct Meta endpoint. Google AI
Studio and Google Vertex remain separate provider identities.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

from trusted_router.model_aliases import merge_openrouter_model_rows

if not __package__:
    # Support the documented standalone "python scripts/..." entry point.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.pricing.catalog_pages import catalog_get  # noqa: E402
from trusted_router import refreshed_data

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_PATH = refreshed_data.DIRECTORY / "openrouter_snapshot.json"

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
HTTP_TIMEOUT = 30.0
MAX_WORKERS = 8

# OpenRouter occasionally 404s one model's /endpoints while /models still lists
# it. When a large share of lookups 404 or error, the endpoints API itself is
# down: on 2026-11-19 09:49Z every lookup 404'd and the refresh dropped 95 of
# 174 catalog models. Refuse to build a snapshot from such a partial feed.
MAX_UNAVAILABLE_ENDPOINT_FRACTION = 0.25
MIN_UNAVAILABLE_ENDPOINTS_FOR_OUTAGE = 10


class OpenRouterEndpointsOutage(RuntimeError):
    """OpenRouter's /endpoints API failed for too many listed models."""

# OpenRouter's per-endpoint `provider_name` → TR provider slug. Anything
# not in this table gets filtered out (TR has no key/gateway client for it).
PROVIDER_NAME_TO_SLUG: dict[str, str] = {
    # Muse Spark is currently available from Meta only through OpenRouter's
    # standard inference surface. Keep this provider distinct from Meta Llama
    # weights hosted by Cerebras/Novita/etc. so downstream custody is explicit.
    "Meta": "meta",
    "Anthropic": "anthropic",
    "OpenAI": "openai",
    "General Reasoning": "general-reasoning",
    "Onton": "onton",
    "Google": "google-vertex",
    "Google Vertex": "google-vertex",
    "Google Vertex AI": "google-vertex",
    "Vertex AI": "google-vertex",
    "Google AI Studio": "google-ai-studio",
    "Cerebras": "cerebras",
    "CoreWeave": "wandb",
    "Weights & Biases": "wandb",
    "Liquid AI": "liquid",
    "Particle": "particle",
    "PrimaLabs": "primalabs",
    "DeepSeek": "deepseek",
    "Mistral": "mistral",
    "Moonshot AI": "kimi",
    "Moonshot": "kimi",
    "Z.AI": "zai",
    "Z.ai": "zai",
    "ZhipuAI": "zai",
    "Zhipu AI": "zai",
    # Together AI hosts open-weight models (Llama, DeepSeek incl.
    # DeepSeek-OCR, Qwen, Mixtral) plus image gen + embeddings.
    "Together": "together",
    "Together AI": "together",
    # Fireworks AI — OpenAI-compatible serverless inference.
    "Fireworks": "fireworks",
    "Fireworks AI": "fireworks",
    # xAI Grok.
    "xAI": "grok",
    "x-ai": "grok",
    # Novita AI — multi-model serverless (OpenAI-compatible).
    "Novita": "novita",
    "Novita AI": "novita",
    # Phala (RedPill) — TEE-attested confidential inference.
    "Phala": "phala",
    "RedPill": "phala",
    # SiliconFlow — Chinese serverless inference.
    "SiliconFlow": "siliconflow",
    "Silicon Flow": "siliconflow",
    # Tinfoil — TEE-attested confidential inference.
    "Tinfoil": "tinfoil",
    # Venice — privacy-focused LLM gateway.
    "Venice": "venice",
    "Venice.AI": "venice",
    # DeepInfra — open-weight serverless (OpenAI-compatible).
    "DeepInfra": "deepinfra",
    "Deep Infra": "deepinfra",
    # Parasail — open-weight serverless. OR uses `Parasail` as the
    # provider_name; their /v1/models exposes both `parasail-X` and
    # the upstream-author form as aliases (handled in
    # scripts/pricing/providers/parasail.py + the enclave's
    # `parasailModelMap`).
    "Parasail": "parasail",
    # Lightning AI — OR may not list it as a provider for every
    # model; the pricing scraper at lightning.py synthesizes
    # endpoints via refresh.py when OR's feed lags. The mapping is
    # here for the cases OR does list.
    "Lightning AI": "lightning",
    "Lightning": "lightning",
    # GMI Cloud — same shape as Lightning: scraper synthesizes
    # missing endpoints, but if OR adds them we pick them up.
    "GMI": "gmi",
    "GMI Cloud": "gmi",
    "GMICloud": "gmi",
    # Nebius Token Factory + MiniMax first-party endpoints. TR also
    # carries provider-native manifests for both, but keep OR ingest
    # aware so any future OpenRouter endpoint feed rows merge cleanly.
    "Nebius": "nebius",
    "Nebius AI": "nebius",
    "Nebius Token Factory": "nebius",
    "MiniMax": "minimax",
    "Minimax": "minimax",
    "MiniMax AI": "minimax",
    # FriendliAI — OpenAI-compatible Model API at
    # api.friendli.ai/serverless/v1. Added after GLM 5.2 landed there
    # day-zero; keep it in the ingest so future Friendli rows are picked
    # up as soon as the hourly snapshot refresh runs.
    "Friendli": "friendli",
    "FriendliAI": "friendli",
    # Baseten and Wafer — OpenAI-compatible provider-direct endpoints. TR
    # carries provider-native manifests, but OpenRouter rows should merge if
    # the endpoint catalog starts listing them.
    "Baseten": "baseten",
    "Wafer": "wafer",
    "Wafer AI": "wafer",
    # Crusoe Managed Inference.
    "Crusoe": "crusoe",
    "Crusoe Cloud": "crusoe",
}

# Fields we keep from each model. Anything not in this list is dropped to
# keep the snapshot diff-friendly and avoid pulling in fields whose schema
# OpenRouter changes without notice.
MODEL_FIELDS = (
    "id",
    "name",
    "created",
    "description",
    "context_length",
    "architecture",
    "pricing",
    "top_provider",
    "per_request_limits",
)

ENDPOINT_FIELDS = (
    "name",
    "model_id",
    "model_name",
    "provider_name",
    "tag",
    "context_length",
    "pricing",
    "quantization",
    "max_completion_tokens",
    "max_prompt_tokens",
    "supported_parameters",
    "status",
    "uptime_last_30m",
    "uptime_last_5m",
    "uptime_last_1d",
    "supports_implicit_caching",
)


def fetch_models(client: httpx.Client) -> list[dict[str, Any]]:
    response = catalog_get(client, f"{OPENROUTER_BASE}/models")
    response.raise_for_status()
    payload = response.json()
    return list(payload.get("data") or [])


def fetch_endpoints(client: httpx.Client, model_id: str) -> list[dict[str, Any]] | None:
    """Return a listed model's endpoints, or None when OpenRouter 404s the lookup."""
    response = catalog_get(client, f"{OPENROUTER_BASE}/models/{model_id}/endpoints")
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json().get("data") or {}
    return list(data.get("endpoints") or [])


def filter_endpoints(
    endpoints: list[dict[str, Any]], *, public_model_id: str
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    google_endpoints: dict[str, tuple[int, dict[str, Any]]] = {}
    for raw in endpoints:
        provider_name = str(raw.get("provider_name") or "").strip()
        slug = PROVIDER_NAME_TO_SLUG.get(provider_name)
        if slug is None:
            continue
        tag = str(raw.get("tag") or "").lower()
        kept = {key: raw.get(key) for key in ENDPOINT_FIELDS if key in raw}
        kept["tr_provider_slug"] = slug

        if slug in {"google-ai-studio", "google-vertex"}:
            # Vertex also hosts third-party publishers. The enclave's
            # google-vertex adapter is intentionally Gemini-native, so only
            # Google-authored catalog models are valid on either Google
            # product route.
            if not public_model_id.startswith("google/"):
                continue

            # OpenRouter exposes service-tier variants as separate endpoints,
            # while TrustedRouter's direct adapters use the standard product
            # tier. Keep one deterministic standard row per Google product so
            # flex/priority prices cannot overwrite ordinary billing.
            rank = _google_standard_endpoint_rank(slug, tag)
            if rank is None:
                continue
            current = google_endpoints.get(slug)
            if current is None or rank < current[0]:
                google_endpoints[slug] = (rank, kept)
            continue

        out.append(kept)

    out.extend(endpoint for _rank, endpoint in google_endpoints.values())
    out.sort(key=lambda e: (e["tr_provider_slug"], str(e.get("provider_name") or "")))
    return out


def _google_standard_endpoint_rank(slug: str, tag: str) -> int | None:
    if slug == "google-ai-studio":
        return 0 if tag == "google-ai-studio" else None
    if tag == "google-vertex/global":
        return 0
    if tag == "google-vertex":
        return 1
    if tag == "google-vertex/eu":
        return 2
    return None


def slim_model(raw: dict[str, Any], endpoints: list[dict[str, Any]]) -> dict[str, Any]:
    kept = {key: raw.get(key) for key in MODEL_FIELDS if key in raw}
    # Keep the raw ID until all rows are merged: it determines native-ID
    # fallbacks and which row wins when OpenRouter lists both spellings.
    kept["endpoints"] = endpoints
    return kept


def build_snapshot() -> dict[str, Any]:
    with httpx.Client(timeout=HTTP_TIMEOUT) as client:
        models = fetch_models(client)
        kept: list[dict[str, Any]] = []

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            future_to_model = {
                pool.submit(fetch_endpoints, client, model["id"]): model
                for model in models
                if isinstance(model.get("id"), str)
            }
            unavailable: list[str] = []
            for future in as_completed(future_to_model):
                model = future_to_model[future]
                try:
                    endpoints = future.result()
                except httpx.HTTPError as exc:
                    print(f"WARN: {model['id']} endpoints fetch failed: {exc}", file=sys.stderr)
                    unavailable.append(str(model["id"]))
                    continue
                if endpoints is None:
                    unavailable.append(str(model["id"]))
                    continue
                filtered = filter_endpoints(
                    endpoints,
                    public_model_id=str(model["id"]),
                )
                if not filtered:
                    continue
                kept.append(slim_model(model, filtered))
            _raise_on_endpoints_outage(unavailable, len(future_to_model))

    kept = merge_openrouter_model_rows(kept)
    return {
        "source": "openrouter.ai/api/v1/models + /endpoints",
        "filter": "kept models whose endpoints include one of TR's 9 keyed providers",
        "tr_keyed_providers": sorted(set(PROVIDER_NAME_TO_SLUG.values())),
        "model_count": len(kept),
        "models": kept,
    }


def _raise_on_endpoints_outage(unavailable: list[str], attempted: int) -> None:
    """Fail closed when the endpoint feed is too partial to be a catalog."""
    if (
        len(unavailable) >= MIN_UNAVAILABLE_ENDPOINTS_FOR_OUTAGE
        and len(unavailable) > attempted * MAX_UNAVAILABLE_ENDPOINT_FRACTION
    ):
        sample = ", ".join(sorted(unavailable)[:10])
        raise OpenRouterEndpointsOutage(
            f"OpenRouter /endpoints unavailable for {len(unavailable)}/{attempted} "
            f"listed models (limit {MAX_UNAVAILABLE_ENDPOINT_FRACTION:.0%}); "
            f"refusing to build a partial catalog snapshot. Sample: {sample}"
        )


def write_snapshot(snapshot: dict[str, Any]) -> None:
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(snapshot, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    SNAPSHOT_PATH.write_text(text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the snapshot would change (CI guard)",
    )
    args = parser.parse_args()
    if not SNAPSHOT_PATH.is_relative_to(REPO_ROOT):
        print(f"ERROR: the installed trusted_router is another checkout's ({SNAPSHOT_PATH}); "
              "run this with `uv run`", file=sys.stderr)
        return 1

    snapshot = build_snapshot()
    text = json.dumps(snapshot, indent=2, sort_keys=False, ensure_ascii=False) + "\n"

    if args.check:
        if not SNAPSHOT_PATH.exists():
            print(f"ERROR: {SNAPSHOT_PATH} does not exist; run without --check", file=sys.stderr)
            return 1
        existing = SNAPSHOT_PATH.read_text(encoding="utf-8")
        if existing != text:
            print(
                f"ERROR: {SNAPSHOT_PATH.relative_to(REPO_ROOT)} is out of date — "
                f"run scripts/ingest_openrouter_catalog.py and commit the result.",
                file=sys.stderr,
            )
            return 1
        print(f"snapshot OK: {snapshot['model_count']} models")
        return 0

    write_snapshot(snapshot)
    print(f"wrote {SNAPSHOT_PATH.relative_to(REPO_ROOT)}: {snapshot['model_count']} models")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
