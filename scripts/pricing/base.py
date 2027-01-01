"""Human-only orchestration for the hourly self-healing pricing refresh.

This module contains:
  fetch_html           — the ONLY place network IO happens.
  validate             — schema + plausibility checks on parser output.
  ast_whitelist_check  — static gate on LLM-generated parser source.
  sandbox_run_parser   — runs LLM-generated parser in a subprocess
                         with no network, no filesystem, 5s timeout.
  self_heal_parser     — calls TR's smartest model via TR's own API to
                         rewrite parsers/<slug>.py when validation fails.
  fetch_provider       — the per-provider entry point used by refresh.py.

LLM-rewriteable code never imports this module — it lives in
`scripts/pricing/parsers/<slug>.py` as pure `parse(html: str) -> dict`.
Everything in this file is human-maintained.
"""

from __future__ import annotations

import ast
import difflib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from scripts.pricing.catalog_pages import collect_catalog, collect_text_pages
from scripts.pricing.tinfoil_audio import VOXTRAL_HOLD
from trusted_router.provider_contracts import BASETEN_SYSTEMONE_HOLD_REASON
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.provider_manifest_policy import (
    UNSERVED_ROUTE_HOLD_REASON,
    provider_manifest_row_price_is_valid,
)
from trusted_router.unserved_route_hold_plan import record_routability_before_hold

log = logging.getLogger("pricing")

REPO_ROOT = Path(__file__).resolve().parents[2]
PARSERS_DIR = REPO_ROOT / "scripts" / "pricing" / "parsers"
PRICING_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "pricing"

# ----------------------------------------------------------------------
# Plausibility ranges and import whitelist for LLM-generated parser code.
# ----------------------------------------------------------------------

# Per-million-token prices in microdollars. $0.001/M = 1_000;
# $1000/M = 1_000_000_000. Anything outside this is almost certainly a
# parsing bug (units mismatch).
MIN_PRICE_MICRO_PER_M = 0  # 0 is allowed for free tiers; below 0 is a bug.
MAX_PRICE_MICRO_PER_M = 1_000_000_000

# Imports allowed in LLM-generated parsers. No urllib, requests, socket,
# os, subprocess, pathlib, open, __import__.
PARSER_IMPORT_WHITELIST = frozenset(
    {
        "re",
        "bs4",
        "decimal",
        "json",
        "typing",
        "dataclasses",
        # `from __future__ import annotations` is a compile-time directive,
        # not a runtime import — it can't pull in executable code. The
        # self-heal LLM emits it (it's idiomatic and present in every
        # committed parser), and rejecting it made EVERY self-heal attempt
        # fail the whitelist, so venice/novita/mistral could never recover
        # from a deterministic-parse failure and went stale hourly.
        "__future__",
    }
)

# Names that may NEVER appear in LLM-generated parser code regardless of
# import path.
PARSER_NAME_BLACKLIST = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "open",
        "globals",
        "locals",
        "vars",
        "input",
        "breakpoint",
        "memoryview",
    }
)

# Maximum source size for a parser file. Real parsers should be <5KB;
# anything bigger is suspicious.
MAX_PARSER_SOURCE_BYTES = 30_000

# Sandbox-subprocess timeout for running an LLM-generated parser once.
SANDBOX_WALL_CLOCK_SECONDS = 5.0
SANDBOX_OUTPUT_BYTES_MAX = 1_000_000
PARSER_NORMALIZE_TIMEOUT_SECONDS = 10.0

# How many attempts the LLM gets per provider per hourly run. 1 by
# design — if the rewrite fails, we don't loop; the next hourly run
# retries from scratch.
MAX_SELF_HEAL_ATTEMPTS_PER_HOUR = 1

# ``refresh.py`` computes this once from the fresh upstream model catalog
# before provider fetches start.  The mapping is immutable after publication,
# so parser workers can read it safely from the thread pool.  Provider-native
# discovery (Gemini, Novita, and similar adapters) can add stricter per-call
# requirements through ``fetch_provider(required_models=...)``.
_RUNTIME_REQUIRED_MODELS: MappingProxyType[str, frozenset[str]] = MappingProxyType({})

# TR's own API for self-heal calls. Eats own dogfood; free for us.
# Inference API (NOT trustedrouter.com — that's the marketing/control
# plane). TLS terminates inside the attested enclave; the workflow
# overrides via TR_API_BASE env var so prod and staging can both work.
TR_API_BASE = os.environ.get("TR_API_BASE", "https://api.trustedrouter.com")
TR_SELF_HEAL_MODEL = os.environ.get("TR_SELF_HEAL_MODEL", "anthropic/claude-opus-4.7")
TR_API_KEY_ENV = "TR_API_KEY"

# User-Agent for provider fetches. Pricing pages (notably openai.com)
# 403 the obvious "TrustedRouterPriceRefresh/1.0" UA, so we use a
# real Linux/Chrome string. We are scraping public pricing pages — a
# disclosed function of every page where we look for a "$/M tokens"
# label. The trade-off is real: the bot-identifying UA was honest but
# silently dead at the gateway. Override via PROVIDER_FETCH_UA env var
# if you want to revert to identifying.
PROVIDER_FETCH_UA = os.environ.get(
    "PROVIDER_FETCH_UA",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)

PROVIDER_FETCH_TIMEOUT = 30.0
# Retry transient HTTP failures (TCP reset, DNS hiccup, 5xx). httpx's
# transport-level retries fire on failed-to-connect errors; we layer
# on our own retry around explicit 5xx responses since those are
# returned bodies, not transport failures.
PROVIDER_FETCH_TRANSPORT_RETRIES = 3
PROVIDER_FETCH_5XX_RETRIES = 2
PROVIDER_FETCH_5XX_BACKOFF_SECONDS = 1.5


# ----------------------------------------------------------------------
# Result types.
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class PriceTier:
    """One tier of context-conditional pricing.

    A request whose prompt token count is ≤ `max_prompt_tokens` uses
    this tier's rates. The LAST tier in a model's list MUST have
    `max_prompt_tokens=None`, which means "no upper bound — applies to
    anything above the previous tier's threshold." Tiers are evaluated
    in order; the first one whose threshold accommodates the prompt
    wins.

    `prompt_cached_micro_per_m` is the discounted rate that applies to
    the cache-hit portion of an input prompt. None means "upstream
    charges the same rate cached or not." Most providers offer a
    discount (typically 50-90% off) for cache reads.
    """

    max_prompt_tokens: int | None
    prompt_micro_per_m: int
    completion_micro_per_m: int
    prompt_cached_micro_per_m: int | None = None


class ModelPrice:
    """One model's price profile.

    `tiers` is the canonical form (length-1 list for a flat rate;
    length-2+ for context-conditional pricing). The constructor
    accepts either the canonical `tiers=[...]` form or the legacy
    flat-rate form (`prompt_micro_per_m`, `completion_micro_per_m`)
    so existing callers keep working.

    `prompt_micro_per_m` / `completion_micro_per_m` properties return
    the headline (low-tier) rates — the values displayed on /v1/models
    and used by code paths that don't yet speak tier-aware billing.
    """

    __slots__ = ("tiers",)

    def __init__(
        self,
        prompt_micro_per_m: int | None = None,
        completion_micro_per_m: int | None = None,
        *,
        prompt_cached_micro_per_m: int | None = None,
        tiers: list[PriceTier] | None = None,
    ) -> None:
        if tiers is not None:
            if (
                prompt_micro_per_m is not None
                or completion_micro_per_m is not None
                or prompt_cached_micro_per_m is not None
            ):
                raise ValueError("ModelPrice: pass either flat rates OR `tiers=`, not both")
            if not tiers:
                raise ValueError("ModelPrice: `tiers` cannot be empty")
            if tiers[-1].max_prompt_tokens is not None:
                raise ValueError("ModelPrice: last tier must have max_prompt_tokens=None")
            self.tiers = list(tiers)
            return
        if prompt_micro_per_m is None or completion_micro_per_m is None:
            raise ValueError(
                "ModelPrice: must supply prompt_micro_per_m + completion_micro_per_m OR tiers="
            )
        self.tiers = [
            PriceTier(
                max_prompt_tokens=None,
                prompt_micro_per_m=int(prompt_micro_per_m),
                completion_micro_per_m=int(completion_micro_per_m),
                prompt_cached_micro_per_m=(
                    int(prompt_cached_micro_per_m)
                    if prompt_cached_micro_per_m is not None
                    else None
                ),
            )
        ]

    @property
    def prompt_micro_per_m(self) -> int:
        """Headline (low-tier) prompt rate."""
        return self.tiers[0].prompt_micro_per_m

    @property
    def completion_micro_per_m(self) -> int:
        """Headline (low-tier) completion rate."""
        return self.tiers[0].completion_micro_per_m

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ModelPrice):
            return NotImplemented
        return self.tiers == other.tiers

    def __repr__(self) -> str:
        return f"ModelPrice(tiers={self.tiers!r})"


@dataclass
class ProviderPricingResult:
    """Result of fetching one provider's prices for one hourly run."""

    slug: str
    prices: dict[str, ModelPrice]
    source: str  # "deterministic" | "self_healed" | "api"
    heal_diff: str | None = None  # unified diff of the rewritten parser
    fetched_url: str | None = None
    notes: list[str] = field(default_factory=list)
    # Discovery-only and fixed-price media catalogs must not participate in
    # the shared token-price index. Their ModelPrice(0, 0) values are schema
    # placeholders, not free token routes.
    include_in_price_index: bool = True
    # Mixed catalogs can publish chat, embedding, and media rows together.
    # When set, only these chat model IDs enter the shared token-price index;
    # all prices remain available to the provider manifest writer.
    price_index_model_ids: frozenset[str] | None = None
    # Per-model manifest holds also appear in the held-price alert section.
    price_holds: dict[str, str] = field(default_factory=dict)
    # Models whose test request showed a broken promise (an answer from the wrong
    # region or model), not a slow moment. One such test takes a live route off
    # sale; any other failure needs manifest.CANARY_FAILURES_BEFORE_HOLD in a row.
    broken_promises: frozenset[str] = frozenset()
    # Models whose price a reader of a price API took from a web page this time.
    page_priced: frozenset[str] = frozenset()
    # What the same page says each model cost on the day before each price
    # change that it announced and that has come. Empty without one.
    announced: dict[str, tuple[ModelPrice, ...]] = field(default_factory=dict)


def read_stale_provider_manifest(
    *,
    slug: str,
    manifest_path: Path,
    include_in_price_index: bool,
) -> tuple[ProviderPricingResult | None, str | None]:
    """Load an authenticated provider fallback without partial publication."""

    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError) as exc:
        return None, f"committed provider manifest is unreadable ({type(exc).__name__})"
    rows = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        return None, "committed provider manifest has no model rows"
    scale_raw = raw.get("price_scale_to_microdollars_per_million_tokens", 1)
    if isinstance(scale_raw, bool) or (isinstance(scale_raw, float) and not scale_raw.is_integer()):
        return None, "committed provider manifest has invalid price scale"
    try:
        price_scale = int(scale_raw)
    except (TypeError, ValueError, OverflowError):
        return None, "committed provider manifest has invalid price scale"
    if price_scale <= 0:
        return None, "committed provider manifest has invalid price scale"

    prices: dict[str, ModelPrice] = {}
    invalid_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid_rows += 1
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not model_id:
            invalid_rows += 1
            continue
        if not include_in_price_index:
            prices[model_id] = ModelPrice(0, 0)
            continue
        # Token-price recovery is intentionally chat-only. Embedding and
        # fixed-price media rows are validated by provider_manifest_policy
        # and consumed from their manifest, never from the chat price index.
        if row.get("model_type", "chat") != "chat":
            continue
        if not row.get("routable", True):
            continue
        if not provider_manifest_row_price_is_valid(row):
            invalid_rows += 1
            continue
        raw_tiers = row.get("price_tiers")
        if isinstance(raw_tiers, list):
            tiers = [
                PriceTier(
                    max_prompt_tokens=(
                        int(raw_tier["max_prompt_tokens"])
                        if raw_tier.get("max_prompt_tokens") is not None
                        else None
                    ),
                    prompt_micro_per_m=int(raw_tier["input_token_price_per_m"]) * price_scale,
                    completion_micro_per_m=int(raw_tier["output_token_price_per_m"]) * price_scale,
                    prompt_cached_micro_per_m=(
                        int(raw_tier["cached_input_token_price_per_m"]) * price_scale
                        if "cached_input_token_price_per_m" in raw_tier
                        else None
                    ),
                )
                for raw_tier in raw_tiers
            ]
            prices[model_id] = ModelPrice(tiers=tiers)
        else:
            cached_raw = row.get("cached_input_token_price_per_m")
            prices[model_id] = ModelPrice(
                prompt_micro_per_m=int(row["input_token_price_per_m"]) * price_scale,
                completion_micro_per_m=int(row["output_token_price_per_m"]) * price_scale,
                prompt_cached_micro_per_m=(
                    int(cached_raw) * price_scale if cached_raw is not None else None
                ),
            )

    if invalid_rows:
        return None, (f"committed provider manifest has {invalid_rows} invalid model row(s)")
    if not prices:
        return None, "committed provider manifest has no usable model rows"
    return (
        ProviderPricingResult(
            slug=slug,
            prices=prices,
            source="stale_manifest",
            fetched_url=str(manifest_path),
            notes=["provider refresh failed; reused committed provider manifest"],
            include_in_price_index=include_in_price_index,
        ),
        None,
    )


def configure_runtime_required_models(
    required_by_slug: dict[str, set[str] | frozenset[str]],
) -> None:
    """Publish newly discovered model IDs that parsers must price this run.

    Static ``EXPECTED_MODELS`` lists are useful regression floors but cannot
    anticipate launches.  The hourly refresh compares the new provider/model
    catalog with the last committed one and places only newly observed text
    models here.  Missing runtime-required IDs are validation errors, which
    invokes the normal sandboxed parser self-heal instead of silently leaving
    the model unpublished.
    """

    global _RUNTIME_REQUIRED_MODELS  # noqa: PLW0603
    _RUNTIME_REQUIRED_MODELS = MappingProxyType(
        {slug: frozenset(model_ids) for slug, model_ids in required_by_slug.items() if model_ids}
    )


def runtime_required_models(slug: str) -> frozenset[str]:
    """Return the immutable dynamic parser requirements for ``slug``."""

    return _RUNTIME_REQUIRED_MODELS.get(slug, frozenset())


# ----------------------------------------------------------------------
# Network IO — the ONLY place we make outbound HTTP calls. Provider
# modules pass their hardcoded URL constants in.
# ----------------------------------------------------------------------


def _provider_client(*, follow_redirects: bool = True) -> httpx.Client:
    """Construct an httpx.Client with transport-level retries on
    connect-failures (TCP reset, DNS hiccup). 5xx responses are still
    returned bodies and need application-level retry; that's handled
    in `_get_with_retries` below."""
    transport = httpx.HTTPTransport(retries=PROVIDER_FETCH_TRANSPORT_RETRIES)
    return httpx.Client(
        timeout=PROVIDER_FETCH_TIMEOUT,
        follow_redirects=follow_redirects,
        transport=transport,
    )


def _safe_log_url(url: str) -> str:
    """Keep query credentials and signed parameters out of logs."""

    parsed = urlsplit(url)
    hostname = parsed.hostname or "invalid-host"
    if ":" in hostname:
        hostname = f"[{hostname}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{hostname}:{port}" if port is not None else hostname
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def safe_exception_summary(exc: Exception) -> str:
    """Return actionable network failure context without signed URLs.

    HTTP client exceptions retain their request URL, which may contain API
    keys or signed query parameters. Prefer structured status and a scrubbed
    URL; sanitize embedded URLs in wrapper exceptions as a fallback.
    """

    network_exc: BaseException | None = exc
    while network_exc is not None:
        response = getattr(network_exc, "response", None)
        request = getattr(network_exc, "request", None) or getattr(response, "request", None)
        if request is not None or response is not None:
            break
        network_exc = network_exc.__cause__

    response = getattr(network_exc, "response", None)
    status = getattr(response, "status_code", None)
    request = getattr(network_exc, "request", None) or getattr(response, "request", None)
    request_url = getattr(request, "url", None)
    details = [type(exc).__name__]
    if network_exc is not None and network_exc is not exc:
        details.append(f"cause={type(network_exc).__name__}")
    if isinstance(status, int):
        details.append(f"status={status}")
    if request_url is not None:
        details.append(f"url={_safe_log_url(str(request_url))}")
        return " ".join(details)

    category = _safe_provider_error_category(str(exc))
    if category is not None:
        details.append(f"category={category}")
    return " ".join(details)


_SECRET_ENV_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH)", re.IGNORECASE)
_URL_IN_TEXT = re.compile(r"[a-z][a-z0-9+.-]*://[^\s'\"<>]+", re.IGNORECASE)
_SECRET_PATTERNS = (
    re.compile(r"\b(bearer|basic)\s+\S+", re.IGNORECASE),
    re.compile(
        r"\b(api[_-]?key|access[_-]?token|token|secret|password|passwd|signature|sig|"
        r"authorization|x-goog-api-key|credential)s?\b\s*[=:]\s*['\"]?[^\s'\",;&]+",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:sk|pk|rk|ak|key|tok|ghp|gho|xox[abp])[-_][A-Za-z0-9_\-]{12,}"),
    re.compile(r"\b[A-Za-z0-9+/=_\-]{40,}"),
)
SAFE_MESSAGE_LIMIT = 300


def safe_exception_message(exc: BaseException) -> str | None:
    """The text of a self-authored discovery failure, with secrets removed.

    Network exceptions return None: their text can echo request URLs or a
    provider's response, and safe_exception_summary already gives their
    status and scrubbed URL. Otherwise the message keeps its diagnosis (an
    adapter's own "lyceum: invalid token limits") with URL queries and
    userinfo dropped, the value of every secret-named environment variable,
    bearer/basic credentials, key=value secrets and long opaque tokens
    redacted, whitespace collapsed and the result bounded.
    """
    current: BaseException | None = exc
    while current is not None:
        if getattr(current, "request", None) is not None or getattr(current, "response", None) is not None:
            return None
        current = current.__cause__
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 -- a broken __str__ must not hide the type
        return None
    for name, value in os.environ.items():
        if len(value) >= 6 and _SECRET_ENV_NAME.search(name):
            text = text.replace(value, "[redacted]")
    text = _URL_IN_TEXT.sub(lambda match: _safe_log_url(match.group(0)), text)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    text = " ".join(text.split())
    if len(text) > SAFE_MESSAGE_LIMIT:
        text = text[: SAFE_MESSAGE_LIMIT - 3] + "..."
    return text or None


def _safe_provider_error_category(message: str) -> str | None:
    """Classify self-authored failures without copying their raw text."""

    folded = message.casefold()
    if "timed out" in folded or "timeout" in folded:
        return "timeout"
    if "self-heal" in folded:
        return "self_heal_failed"
    if "sandbox" in folded:
        return "sandbox_failed"
    if "parser" in folded:
        return "parser_failed"
    if "validation" in folded or "invalid price" in folded or "malformed" in folded:
        return "validation_failed"
    if "manifest" in folded:
        return "manifest_invalid"
    if "no priced" in folded or "no supported" in folded or "no active models" in folded:
        return "no_supported_models"
    if "no data list" in folded or "unexpected shape" in folded:
        return "unexpected_catalog_shape"
    if ("required" in folded or "not set" in folded or "must be set together" in folded) and any(
        marker in folded for marker in ("api_key", "api key", "token", "credential")
    ):
        return "missing_credentials"
    if "missing expected model" in folded or "missing required model" in folded:
        return "missing_required_models"
    return None


def _has_sensitive_headers(headers: dict[str, str] | None) -> bool:
    if not headers:
        return False
    markers = ("authorization", "api-key", "apikey", "token", "secret", "credential")
    return any(any(marker in name.casefold() for marker in markers) for name in headers)


def _request_may_contain_credentials(
    url: str,
    headers: dict[str, str] | None,
) -> bool:
    parsed = urlsplit(url)
    return bool(parsed.username or parsed.password or parsed.query) or _has_sensitive_headers(
        headers
    )


def _same_origin(left: str, right: str) -> bool:
    def origin(url: str) -> tuple[str, str, int | None]:
        parsed = urlsplit(url)
        return parsed.scheme.casefold(), (parsed.hostname or "").casefold(), parsed.port

    try:
        return origin(left) == origin(right)
    except ValueError:
        return False


def _get_with_retries(client: httpx.Client, url: str, headers: dict[str, str]) -> httpx.Response:
    """GET with N retries on 5xx and a fixed backoff. 4xx responses
    do NOT retry — those mean "this URL is wrong" or "we're rate
    limited" and retrying just makes it worse."""
    last_response: httpx.Response | None = None
    for attempt in range(PROVIDER_FETCH_5XX_RETRIES + 1):
        response = client.get(url, headers=headers)
        if response.status_code < 500:
            return response
        last_response = response
        if attempt < PROVIDER_FETCH_5XX_RETRIES:
            log.warning(
                "pricing.fetch_5xx_retry url=%s status=%d attempt=%d/%d",
                _safe_log_url(url),
                response.status_code,
                attempt + 1,
                PROVIDER_FETCH_5XX_RETRIES,
            )
            time.sleep(PROVIDER_FETCH_5XX_BACKOFF_SECONDS * (attempt + 1))
    assert last_response is not None
    return last_response


def _get_with_safe_redirects(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    *,
    sensitive_request: bool,
    allow_redirects: bool,
) -> httpx.Response:
    """Follow authenticated redirects only within the original origin."""

    current_url = url
    for _redirect in range(6):
        response = _get_with_retries(client, current_url, headers)
        if not response.is_redirect:
            return response
        if not allow_redirects:
            return response
        location = response.headers.get("location")
        if not location:
            return response
        next_url = urljoin(current_url, location)
        if urlsplit(next_url).scheme.casefold() != "https":
            return response
        if sensitive_request and not _same_origin(current_url, next_url):
            return response
        current_url = next_url
    raise RuntimeError("provider redirect limit exceeded")


def fetch_html(
    url: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> str:
    """Fetch one provider's pricing page. Network IO lives here, only here.

    URL must be passed in by the caller from a hardcoded constant in
    `scripts/pricing/providers/<slug>.py`. The LLM-rewriteable parser
    tier never sees a URL and cannot make network calls.
    """
    headers = {"User-Agent": PROVIDER_FETCH_UA}
    if extra_headers:
        headers.update(extra_headers)
    sensitive_request = _request_may_contain_credentials(url, extra_headers)
    with _provider_client(follow_redirects=False) as client:
        response = _get_with_safe_redirects(
            client,
            url,
            headers,
            sensitive_request=sensitive_request,
            allow_redirects=True,
        )
        response.raise_for_status()
        return collect_text_pages(url, response, lambda target: _get_with_safe_redirects(
            client, target, headers, sensitive_request=sensitive_request, allow_redirects=False,
        ))


def normalize_parser_input(source: str, *, include_raw_html: bool = True) -> str:
    """Project official HTML and Markdown into a stable parser input.

    Provider pages vary between server-rendered tables, documentation
    Markdown, and visual site-builder cards. Parsers historically depended on
    a third-party HTML-to-Markdown mirror, so a mirror outage disabled many
    otherwise healthy sources at once. This projection preserves the raw HTML
    for DOM-aware parsers and appends deterministic headings, table rows, and
    visible text for line-oriented parsers.

    ``include_raw_html=False`` returns only the compact projection. The
    self-heal model receives that form so scripts, styles, and application
    bundles cannot inflate its context or distract it from pricing evidence.
    """

    unescaped = source.replace(r"\$", "$")
    # Documentation Markdown can legitimately embed JSX tables and ``<div>``
    # examples. Treat only an actual document shell as HTML; parsing mixed
    # Markdown/JSX through BeautifulSoup would rewrite operators and destroy
    # the price-row syntax.
    if not re.search(r"<\s*(?:!doctype|html|body)\b", unescaped, re.I):
        return unescaped

    soup = BeautifulSoup(unescaped, "html.parser")
    compact_soup = BeautifulSoup(unescaped, "html.parser")
    for element in compact_soup(["script", "style", "noscript", "template", "svg"]):
        element.decompose()

    lines: list[str] = []
    for heading in compact_soup.find_all(re.compile(r"^h[1-6]$")):
        title = heading.get_text(" ", strip=True)
        if title:
            level = int(heading.name[1])
            lines.append(f"{'#' * level} {title}")

    for table in compact_soup.find_all("table"):
        for row in table.find_all("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
            if not any(cells):
                continue
            lines.append("| " + " | ".join(cells) + " |")
            lines.append("\t".join(cells))

    visible = compact_soup.get_text("\n", strip=True)
    projection = "\n".join([*lines, visible]).replace(r"\$", "$")
    if not include_raw_html:
        return projection
    # Keep the original DOM first so BeautifulSoup parsers see exactly what
    # the provider served. The appended projection is inert text to the DOM.
    return f"{str(soup)}\n\n<!-- trustedrouter-normalized -->\n{projection}"


# In a header's name, wherever and however it is joined to the rest of it, what
# speaks of pages or of a part: Link, Content-Range, X-NextPageToken,
# X-Total_Count, X-Results-Truncated. Last-Modified has none of these, and Accept-Ranges says only
# what may be asked for.
_OF_A_PART = re.compile(
    "continuation|cursor|incomplete|link|more|next|offset|omitted|page|pagina|paging|partial|range|remainder|subset|total|truncat")


def _each_field_once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len(fields := dict(pairs)) != len(pairs):
        raise ValueError("reply names a field twice")
    return fields


def fetch_json(
    url: str,
    *,
    extra_headers: dict[str, str] | None = None,
    follow_redirects: bool | None = None,
    single_page: bool = False,
    whole: bool = False,
    _catalog: bool = False,
) -> Any:
    """Fetch a provider JSON API (e.g., Together's /v1/models). The
    only providers that bypass the parser tier are those with a real
    JSON pricing API; this helper lives here so its network IO is also
    accounted for in the human-only tier. ``extra_headers`` supports
    provider-specific authentication. ``single_page`` refuses a partial reply
    or one whose Link header names a next page. ``whole`` takes the address's own
    HTTP 200 alone, with no header that speaks of pages or of a part, and refuses
    a reply in which an object names a field twice, of which json takes the last."""
    headers = {"User-Agent": PROVIDER_FETCH_UA, "Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    sensitive_request = _request_may_contain_credentials(url, extra_headers)
    allow_redirects = follow_redirects is not False and not whole
    with _provider_client(follow_redirects=False) as client:
        response = _get_with_safe_redirects(
            client,
            url,
            headers,
            sensitive_request=sensitive_request,
            allow_redirects=allow_redirects,
        )
        response.raise_for_status()
        if single_page and (
            response.status_code != 200
            or re.search(r"""\brel\s*=\s*["']?[^"',;]*\bnext\b""", response.headers.get("link", ""), re.I)
        ):
            raise ValueError(f"{url}: reply is only part of the list")
        if whole:
            if response.status_code != 200 or any(
                    _OF_A_PART.search(name.casefold()) for name in response.headers if name.casefold() != "accept-ranges"):
                raise ValueError(f"{url}: reply may be only part of the list")
            return json.loads(response.content, object_pairs_hook=_each_field_once)
        if _catalog:
            def next_response(target: str) -> httpx.Response:
                return _get_with_safe_redirects(
                    client, target, headers, sensitive_request=sensitive_request, allow_redirects=False,
                )

            return collect_catalog(url, response, next_response)[0]
        return response.json()


def fetch_catalog_json(
    url: str, *, extra_headers: dict[str, str] | None = None, follow_redirects: bool | None = None,
) -> Any:
    """Read the full model inventory; signed documents and other JSON use fetch_json instead."""
    return fetch_json(url, extra_headers=extra_headers, follow_redirects=follow_redirects, _catalog=True)


# ----------------------------------------------------------------------
# Workflow warnings and manifest safety.
# ----------------------------------------------------------------------


def emit_workflow_warning(message: str) -> None:
    """Emit a warning locally and in the GitHub Actions step summary."""

    line = f"WARNING: {message}"
    print(line, file=sys.stderr)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    try:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(f"{line}\n")
    except OSError as exc:
        print(f"WARNING: could not append to GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)


def guard_manifest_prune(
    old_rows: list[Any],
    new_rows: list[Any],
    *,
    provider_slug: str | None = None,
    allow_confirmed_delistings: bool = False,
    confirmed_disabled_ids: Collection[str] = (),
) -> list[Any]:
    """Keep the old manifest when one pass would disable 50% of its routes.

    Delisted tombstones remain in the baseline so repeated smaller upstream
    changes cannot compound against a shrinking denominator. Curated
    metadata-only rows and never-priced discovery rows were never routes and
    therefore do not dilute that baseline. Nor is a model that
    ``provider_lifecycle`` has retired at this provider: the catalog sells it no
    more, so its row may be tombstoned (never deleted) however many there are.
    ``provider_slug`` is the catalog's name of the provider, which is the name
    of its manifest file ("google-ai-studio"), not of its reader ("gemini").
    """

    def routable_ids(rows: list[Any]) -> set[str]:
        return {
            row["id"]
            for row in rows
            if isinstance(row, dict)
            and row.get("routable") is not False
            and isinstance(row.get("id"), str)
            and row["id"]
        }

    old_routable_ids = routable_ids(old_rows)
    new_routable_ids = routable_ids(new_rows)
    baseline_ids = {
        row["id"]
        for row in old_rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row["id"]
        and (row.get("routable") is not False or row.get("routable_reason") == "delisted-upstream")
    }
    # Explicit adapter evidence may quarantine a retained row, never delete it.
    # Unconfirmed losses still use the unchanged availability guard.
    quarantined_ids = {
        row["id"] for row in new_rows
        if isinstance(row, dict) and isinstance(row.get("id"), str)
        and row.get("routable") is False
    }
    retired_ids = {
        row["id"] for row in old_rows
        if provider_slug and isinstance(row, dict) and isinstance(row.get("id"), str)
        and provider_model_retired(provider_slug, row["id"], row.get("upstream_id"))
    }
    baseline_ids -= retired_ids
    disabled = old_routable_ids - new_routable_ids - (retired_ids & quarantined_ids)
    emptied_manifest = bool(old_rows) and not new_rows
    mass_prune = bool(disabled) and len(disabled) * 2 >= len(baseline_ids)
    confirmed_quarantine = bool(disabled) and disabled <= (set(confirmed_disabled_ids) & quarantined_ids)
    confirmed_delistings = False
    if allow_confirmed_delistings and disabled and not emptied_manifest:
        rows_by_id = {
            row["id"]: row
            for row in new_rows
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and row["id"]
        }
        confirmed_delistings = all(
            isinstance((row := rows_by_id.get(model_id)), dict)
            and row.get("routable") is False
            and row.get("routable_reason") == "delisted-upstream"
            and isinstance(row.get("missing_since"), str)
            and bool(row["missing_since"])
            for model_id in disabled
        )
    if not emptied_manifest and (not mass_prune or confirmed_delistings or confirmed_quarantine):
        return new_rows

    provider = f"{provider_slug}: " if provider_slug else ""
    emit_workflow_warning(
        f"{provider}manifest rebuild blocked by mass-prune guard "
        f"(would disable {len(disabled)} of {len(baseline_ids)} baseline routes; "
        f"old={len(old_rows)}, new={len(new_rows)}); kept old manifest unchanged"
    )
    return old_rows


def reconcile_manifest_tombstones(
    old_rows: list[Any],
    present_rows: dict[str, dict[str, Any]],
    *,
    priced_ids: set[str],
    source: str,
    missing_date: str | None = None,
) -> list[Any]:
    """Merge a fresh discovery feed without deleting committed rows.

    An absent route is stamped on its first fresh API miss and tombstoned on
    its second. System-created tombstones recover when the model reappears;
    hand-curated ``routable: false`` rows are preserved byte-for-byte at the
    row-data level. ``present_rows`` must contain already-merged provider
    metadata and prices for every feed-present model, including models whose
    price failed to parse.
    """

    fresh = source == "api"
    discovery_managed_reasons = {
        "account-unfunded",
        "awaiting-canary",
        "awaiting-price",
        "delisted-upstream",
        "price-unavailable",
        "provider-canary-failed",
        # A later successful Vertex admission probe may recover missing limits.
        "vertex-metadata-unavailable",
        "vertex-price-context-incomplete",
        # Vertex rechecks adapter support, complete pricing/limits and a live
        # canary before recovering this machine-created classification.
        "unsupported-vertex-api",
        # Tinfoil checks the complete Voxtral contract again on every fetch.
        VOXTRAL_HOLD,
        # Code-owned, not an operator decision: provider_contracts decides
        # which Baseten System One IDs are reviewed, and the Baseten writer
        # reapplies this hold to every unreviewed ID at the final manifest
        # boundary. Treating it as sticky kept reviewed IDs dark after their
        # System One canary passed.
        BASETEN_SYSTEMONE_HOLD_REASON,
    }
    # Decision Models' reader held every ID outside s1- until 2026-12-26. No
    # reader sets this now, so a model that is still offered is judged by price
    # and test request like any other. One that is gone keeps the reason: it was
    # never sold, and must not count as a lost route in guard_manifest_prune.
    retired_hold_reasons = {"decision-model-namespace-unsupported"}
    # River's reader sets this again on every refresh for each priced model it
    # does not know. Once the model is added there, a live test decides, as for
    # a new model. One that is gone keeps the reason, as above.
    # Open editions also recheck hosting on every discovery. A returning
    # direct offer must pass both canaries; the writer re-applies current
    # partner exclusions even when a mass prune keeps the old snapshot.
    renewed_hold_reasons = {"awaiting-gateway-support", "partner-hosted"}
    today = missing_date or datetime.now(UTC).date().isoformat()
    existing_ids = {
        row["id"]
        for row in old_rows
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]
    }
    reconciled: list[Any] = []

    for old_row in old_rows:
        if not isinstance(old_row, dict):
            reconciled.append(old_row)
            continue
        model_id = old_row.get("id")
        if not isinstance(model_id, str) or not model_id:
            reconciled.append(dict(old_row))
            continue

        # A false row without a reason is fully curated metadata. Discovery
        # cannot safely merge or replace it because there is no machine-owned
        # state marker to distinguish from a deliberate operator decision.
        curated_unroutable = old_row.get("routable") is False and "routable_reason" not in old_row
        if curated_unroutable:
            reconciled.append(dict(old_row))
            continue

        old_reason = old_row.get("routable_reason")
        old_operator_hold = (
            old_row.get("routable") is False
            and isinstance(old_reason, str)
            and old_reason not in discovery_managed_reasons
        )

        present = present_rows.get(model_id)
        if present is not None:
            row = dict(present)
            present_reason = row.get("routable_reason")
            present_operator_hold = (
                row.get("routable") is False
                and isinstance(present_reason, str)
                and present_reason not in discovery_managed_reasons
            )
            if fresh:
                row.pop("missing_since", None)
                if present_operator_hold:
                    row.pop("unresolved_since", None)
                elif old_operator_hold and old_reason not in retired_hold_reasons | renewed_hold_reasons:
                    if old_reason == UNSERVED_ROUTE_HOLD_REASON and present_reason == "provider-canary-failed":
                        # This hold ends by itself. The route is then held for
                        # its failed test, until it passes one.
                        record_routability_before_hold(row)
                    row["routable"] = False
                    row["routable_reason"] = old_reason
                elif (
                    old_reason == "price-unavailable"
                    and present_reason == "price-unavailable"
                    and model_id in priced_ids
                ):
                    # A writer that carries the committed row forward keeps the
                    # old reason even after the price returns; clear it the way
                    # the shared chat writer does.
                    row.pop("routable", None)
                    row.pop("routable_reason", None)
                    row.pop("unresolved_since", None)
                elif present_reason in {None, "delisted-upstream", "awaiting-price", "price-unavailable"} and old_reason in {
                    "delisted-upstream",
                    "awaiting-price",
                }:
                    # Recovery needs a usable price. A returning route whose
                    # price did not parse would otherwise publish no token rate.
                    if model_id in priced_ids:
                        row["routable"] = True
                        row.pop("routable_reason", None)
                        row.pop("unresolved_since", None)
                    elif old_reason == "delisted-upstream" and (
                        row.get("routable") is not False
                        or row.get("routable_reason") == "delisted-upstream"
                    ):
                        row["routable"] = False
                        row["routable_reason"] = "price-unavailable"
            reconciled.append(row)
            continue

        row = dict(old_row)
        if fresh:
            if row.get("missing_since"):
                if not old_operator_hold:
                    row["routable"] = False
                    row["routable_reason"] = "delisted-upstream"
            else:
                row["missing_since"] = today
        reconciled.append(row)

    for model_id in sorted(present_rows.keys() - existing_ids):
        row = dict(present_rows[model_id])
        # Discovery adapters may classify a new route with an explicit
        # operator hold (for example a zero-price trial that cannot enter the
        # prepaid ledger). Preserve that stronger classification instead of
        # replacing it with the generic awaiting-price state.
        reason = row.get("routable_reason")
        operator_hold = (
            row.get("routable") is False
            and isinstance(reason, str)
            and reason not in discovery_managed_reasons
        )
        classified_hold = row.get("routable") is False and reason in {
            "provider-canary-failed", "vertex-metadata-unavailable",
            "vertex-price-context-incomplete", "unsupported-vertex-api",
            VOXTRAL_HOLD,
        }
        if model_id not in priced_ids and not operator_hold and not classified_hold:
            row["routable"] = False
            row["routable_reason"] = "awaiting-price"
            row["unresolved_since"] = today
        elif operator_hold:
            row.pop("unresolved_since", None)
        reconciled.append(row)

    return reconciled


# ----------------------------------------------------------------------
# Validation — applied to deterministic parser output AND self-healed
# parser output. Same rules either way.
# ----------------------------------------------------------------------


def _coerce_to_model_prices(raw: object) -> tuple[dict[str, ModelPrice] | None, list[str]]:
    """Coerce a parser's return value into a {model_id: ModelPrice}.

    Each row in the parser output may be:
      * **Flat**: `{"prompt_micro_per_m": int, "completion_micro_per_m": int}`
        — single-tier pricing, the common case.
      * **Tiered**: `{"tiers": [{"max_prompt_tokens": int|None,
                                  "prompt_micro_per_m": int,
                                  "completion_micro_per_m": int}, ...]}`
        — context-conditional pricing (Gemini 2.5 Pro etc.).

    Used for both deterministic parser output and sandbox subprocess
    output. Both shapes go through the same validation paths.
    """
    errors: list[str] = []
    if not isinstance(raw, dict):
        return None, [f"parser must return dict, got {type(raw).__name__}"]
    out: dict[str, ModelPrice] = {}
    for model_id, row in raw.items():
        if not isinstance(model_id, str) or not model_id:
            errors.append(f"non-string or empty model_id: {model_id!r}")
            continue
        if not re.fullmatch(r"[A-Za-z0-9._\-/:]+", model_id):
            errors.append(f"model_id has unexpected chars: {model_id!r}")
            continue
        if not isinstance(row, dict):
            errors.append(f"{model_id}: row must be dict, got {type(row).__name__}")
            continue
        # Tiered shape takes precedence if `tiers` is present.
        if "tiers" in row:
            tiers, tier_errors = _coerce_tiers(model_id, row["tiers"])
            if tier_errors:
                errors.extend(tier_errors)
                continue
            out[model_id] = ModelPrice(tiers=tiers)
            continue
        # Flat shape.
        prompt = row.get("prompt_micro_per_m")
        completion = row.get("completion_micro_per_m")
        cached = row.get("prompt_cached_micro_per_m")
        if not isinstance(prompt, int) or isinstance(prompt, bool):
            errors.append(f"{model_id}: prompt_micro_per_m must be int, got {prompt!r}")
            continue
        if not isinstance(completion, int) or isinstance(completion, bool):
            errors.append(f"{model_id}: completion_micro_per_m must be int, got {completion!r}")
            continue
        if cached is not None and (not isinstance(cached, int) or isinstance(cached, bool)):
            errors.append(
                f"{model_id}: prompt_cached_micro_per_m must be int or None, got {cached!r}"
            )
            continue
        out[model_id] = ModelPrice(
            prompt_micro_per_m=prompt,
            completion_micro_per_m=completion,
            prompt_cached_micro_per_m=cached,
        )
    return (out if not errors else None), errors


def _coerce_tiers(model_id: str, raw_tiers: object) -> tuple[list[PriceTier], list[str]]:
    """Coerce a parser-supplied `tiers` array into a list of PriceTier.
    Returns (tiers, errors); on errors, tiers is empty and errors lists
    every problem found."""
    errors: list[str] = []
    if not isinstance(raw_tiers, list) or not raw_tiers:
        return [], [f"{model_id}: tiers must be a non-empty list"]
    coerced: list[PriceTier] = []
    for idx, tier in enumerate(raw_tiers):
        if not isinstance(tier, dict):
            errors.append(f"{model_id}: tiers[{idx}] must be dict")
            continue
        max_prompt = tier.get("max_prompt_tokens")
        prompt = tier.get("prompt_micro_per_m")
        completion = tier.get("completion_micro_per_m")
        cached = tier.get("prompt_cached_micro_per_m")
        if max_prompt is not None and not isinstance(max_prompt, int):
            errors.append(f"{model_id}: tiers[{idx}].max_prompt_tokens must be int or None")
            continue
        if isinstance(max_prompt, bool):  # bool is a subclass of int — guard it
            errors.append(f"{model_id}: tiers[{idx}].max_prompt_tokens must be int, got bool")
            continue
        if not isinstance(prompt, int) or isinstance(prompt, bool):
            errors.append(f"{model_id}: tiers[{idx}].prompt_micro_per_m must be int")
            continue
        if not isinstance(completion, int) or isinstance(completion, bool):
            errors.append(f"{model_id}: tiers[{idx}].completion_micro_per_m must be int")
            continue
        if cached is not None and (not isinstance(cached, int) or isinstance(cached, bool)):
            errors.append(f"{model_id}: tiers[{idx}].prompt_cached_micro_per_m must be int or None")
            continue
        coerced.append(
            PriceTier(
                max_prompt_tokens=max_prompt,
                prompt_micro_per_m=prompt,
                completion_micro_per_m=completion,
                prompt_cached_micro_per_m=cached,
            )
        )
    if errors:
        return [], errors
    if coerced[-1].max_prompt_tokens is not None:
        return (
            [],
            [f"{model_id}: last tier must have max_prompt_tokens=None (uncapped fallback)"],
        )
    # Verify thresholds are strictly ascending (None always last).
    last_threshold = -1
    for idx, tier in enumerate(coerced[:-1]):
        if tier.max_prompt_tokens is None or tier.max_prompt_tokens <= last_threshold:
            return (
                [],
                [
                    f"{model_id}: tier thresholds must be strictly ascending; "
                    f"tiers[{idx}].max_prompt_tokens={tier.max_prompt_tokens}"
                ],
            )
        last_threshold = tier.max_prompt_tokens
    return coerced, []


def validate(
    prices: dict[str, ModelPrice],
    expected_models: list[str],
    *,
    required_models: list[str] | tuple[str, ...] | frozenset[str] = (),
    allow_all_zero: bool = False,
) -> list[str]:
    """Return a list of validation errors. Empty list = pass.

    Checks:
      - non-empty
      - every tier's prompt/completion in [MIN, MAX]
      - warn when a model in `expected_models` is absent (retirement detector)
      - fail when a newly discovered model in `required_models` is absent
      - units sanity: at least one tier across all models has nonzero
        price (otherwise the parser likely missed the price column), unless
        the provider adapter explicitly qualifies a genuine free endpoint
    """
    errors: list[str] = []
    if not prices:
        errors.append("empty pricing dict")
        return errors
    for model_id, row in prices.items():
        for idx, tier in enumerate(row.tiers):
            if (
                tier.prompt_micro_per_m < MIN_PRICE_MICRO_PER_M
                or tier.prompt_micro_per_m > MAX_PRICE_MICRO_PER_M
            ):
                errors.append(
                    f"{model_id}: tiers[{idx}].prompt {tier.prompt_micro_per_m} "
                    f"outside [{MIN_PRICE_MICRO_PER_M}, {MAX_PRICE_MICRO_PER_M}]"
                )
            if (
                tier.completion_micro_per_m < MIN_PRICE_MICRO_PER_M
                or tier.completion_micro_per_m > MAX_PRICE_MICRO_PER_M
            ):
                errors.append(
                    f"{model_id}: tiers[{idx}].completion "
                    f"{tier.completion_micro_per_m} outside "
                    f"[{MIN_PRICE_MICRO_PER_M}, {MAX_PRICE_MICRO_PER_M}]"
                )
    missing = [m for m in expected_models if m not in prices]
    if missing:
        emit_workflow_warning(
            f"expected models missing from fresh provider feed: {missing}; "
            "accepting feed so retired models can be pruned"
        )
    missing_required = sorted(set(required_models) - set(prices))
    if missing_required:
        errors.append(f"newly discovered models missing from parser output: {missing_required}")
    has_nonzero = any(
        tier.prompt_micro_per_m > 0 or tier.completion_micro_per_m > 0
        for row in prices.values()
        for tier in row.tiers
    )
    if not has_nonzero and not allow_all_zero:
        errors.append(
            "all prices are zero — parser likely missed the price column (units mismatch?)"
        )
    return errors


def apply_required_model_price_aliases(
    prices: dict[str, ModelPrice],
    required_models: frozenset[str],
    aliases: dict[str, str],
) -> tuple[dict[str, ModelPrice], list[str]]:
    """Copy an approved family price onto required provider aliases.

    Some providers publish one unversioned pricing row while their model API
    exposes dated, separately addressable snapshots. Provider modules own the
    alias map so parser output cannot invent pricing relationships. Only model
    IDs required by this provider refresh are expanded; unrelated aliases do not
    silently become routable merely because a broad family prefix matched.
    """

    expanded = dict(prices)
    applied: list[str] = []
    for target_model in sorted(required_models):
        if target_model in expanded:
            continue
        source_model = aliases.get(target_model)
        if source_model is None or source_model == target_model:
            continue
        source_price = expanded.get(source_model)
        if source_price is None:
            continue
        expanded[target_model] = ModelPrice(tiers=list(source_price.tiers))
        applied.append(f"{target_model} <- {source_model}")
    return expanded, applied


# ----------------------------------------------------------------------
# AST whitelist gate — runs BEFORE any execution of LLM-generated code.
# ----------------------------------------------------------------------


def ast_whitelist_check(source: str) -> list[str]:
    """Return a list of policy violations. Empty = pass.

    This is the static defense: if the LLM tries to import urllib or
    call subprocess.run, this rejects the source before sandbox_run
    even spawns a process.
    """
    errors: list[str] = []
    if len(source.encode("utf-8")) > MAX_PARSER_SOURCE_BYTES:
        errors.append(f"source > {MAX_PARSER_SOURCE_BYTES} bytes")
        return errors
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]

    parse_func_node: ast.FunctionDef | None = None
    top_level_names: set[str] = set()

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root not in PARSER_IMPORT_WHITELIST:
                    errors.append(f"import {alias.name!r} not in whitelist")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".", 1)[0]
            if root not in PARSER_IMPORT_WHITELIST:
                errors.append(f"from {node.module!r} import ... not in whitelist")
        elif isinstance(node, ast.FunctionDef):
            top_level_names.add(node.name)
            if node.name == "parse":
                parse_func_node = node
        elif isinstance(node, ast.AsyncFunctionDef):
            errors.append(f"async functions not allowed: {node.name!r}")
        elif isinstance(node, ast.ClassDef):
            errors.append(f"top-level class not allowed: {node.name!r}")
        elif isinstance(node, ast.Assign):
            # Allow simple module-level constants only (Name = literal).
            for target in node.targets:
                if isinstance(target, ast.Name):
                    top_level_names.add(target.id)
                else:
                    errors.append(
                        f"complex top-level assignment target not allowed: {ast.dump(target)}"
                    )
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                top_level_names.add(node.target.id)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            # Module docstring is fine.
            pass
        else:
            errors.append(f"unexpected top-level node: {type(node).__name__}")

    if parse_func_node is None:
        errors.append("missing top-level function `parse`")
        return errors

    # Validate the parse() signature: exactly one positional arg. The arg
    # NAME is not constrained — sandbox_run_parser invokes `parse(html)`
    # positionally (the value is the captured page source regardless of the
    # parameter's name), and the self-heal LLM frequently names it `text`/
    # `markdown`/`source`. Requiring the literal name `html` rejected
    # otherwise-valid self-heal output and was a no-op for safety.
    args = parse_func_node.args
    if (
        len(args.args) != 1
        or args.vararg is not None
        or args.kwarg is not None
        or args.kwonlyargs
        or args.posonlyargs
    ):
        errors.append("parse() must take exactly one positional arg")

    # Walk the entire AST once for blacklisted name references.
    for sub in ast.walk(tree):
        if isinstance(sub, ast.Name) and sub.id in PARSER_NAME_BLACKLIST:
            errors.append(f"forbidden name reference: {sub.id!r}")
        elif isinstance(sub, ast.Attribute):
            # Block dunder attribute access, which is the standard
            # escape hatch (e.g., obj.__class__.__bases__[0].__subclasses__()).
            if sub.attr.startswith("__") and sub.attr.endswith("__"):
                if sub.attr not in {"__name__", "__doc__"}:
                    errors.append(f"forbidden dunder attribute: {sub.attr!r}")
        elif isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Name) and func.id in PARSER_NAME_BLACKLIST:
                errors.append(f"forbidden call: {func.id!r}")
            if isinstance(func, ast.Name) and func.id == "getattr":
                # Only allow getattr(x, "literal") — no dynamic attrs.
                if len(sub.args) >= 2 and not (
                    isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str)
                ):
                    errors.append("getattr with non-literal attr name not allowed")

    return errors


# ----------------------------------------------------------------------
# Sandbox subprocess — actually runs the LLM-generated parser, with no
# network, no filesystem (the source is passed via -c, the html via stdin).
# ----------------------------------------------------------------------


_SANDBOX_RUNNER_TEMPLATE = textwrap.dedent(
    """
    {parser_source}

    import json as _sandbox_json
    import sys as _sandbox_sys

    if __name__ == "__main__":
        html = _sandbox_sys.stdin.read()
        result = parse(html)
        _sandbox_sys.stdout.write(_sandbox_json.dumps(result))
    """
).strip()


def sandbox_run_parser(
    parser_source: str, html: str
) -> tuple[dict[str, ModelPrice] | None, list[str]]:
    """Run the LLM-generated parser in a fresh subprocess.

    The subprocess starts with `-S -I` (no site-packages, isolated mode),
    a minimal env (no PATH, no HOME, only PYTHONIOENCODING). HTML goes in
    via stdin; result comes out via stdout as JSON. Wall-clock cap is
    SANDBOX_WALL_CLOCK_SECONDS; output is capped at SANDBOX_OUTPUT_BYTES_MAX.

    The subprocess can still `import bs4` etc. via the whitelist, but
    cannot do network or filesystem IO via standard library means
    (all such names are rejected by the AST whitelist before we get here).

    Returns (prices, errors). On any failure, prices is None and errors
    is non-empty.
    """
    runner = _SANDBOX_RUNNER_TEMPLATE.format(parser_source=parser_source)
    env = {
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        # Keep the venv's site-packages on the path (bs4 lives there)
        # but strip everything else.
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
    }
    try:
        # noqa: S603 — running LLM-generated parser source by design.
        # Defense-in-depth lives in `ast_whitelist_check` (called by
        # the only caller of this function) before we ever get here:
        # imports outside the parser whitelist are rejected, as are
        # eval/exec/open/subprocess names. Subprocess uses `-I`
        # (isolated mode) and a stripped env to remove ambient state.
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-c", runner],
            input=html.encode("utf-8"),
            capture_output=True,
            timeout=SANDBOX_WALL_CLOCK_SECONDS,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, [f"sandbox timeout after {SANDBOX_WALL_CLOCK_SECONDS}s"]
    if proc.returncode != 0:
        stderr_tail = proc.stderr.decode("utf-8", errors="replace")[-500:]
        return None, [f"sandbox exited {proc.returncode}: {stderr_tail}"]
    if len(proc.stdout) > SANDBOX_OUTPUT_BYTES_MAX:
        return None, [f"sandbox output > {SANDBOX_OUTPUT_BYTES_MAX} bytes"]
    try:
        raw = json.loads(proc.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        return None, [f"sandbox output is not valid JSON: {exc}"]
    prices, schema_errors = _coerce_to_model_prices(raw)
    if schema_errors:
        return None, schema_errors
    return prices, []


# ----------------------------------------------------------------------
# Self-heal: ask TR's smartest model to rewrite the parser file.
# ----------------------------------------------------------------------


_SELF_HEAL_SYSTEM_PROMPT = """\
You rewrite a single Python file at scripts/pricing/parsers/<slug>.py.

The file MUST contain exactly one top-level function with this signature:

    def parse(html: str) -> dict:
        ...

The function returns a dict like:
    {
        "anthropic/claude-opus-4.7": {
            "prompt_micro_per_m": 15_000_000,    # $15/M tokens
            "completion_micro_per_m": 75_000_000, # $75/M tokens
        },
        ...
    }
where each value is microdollars per million tokens (i.e. $1/M = 1_000_000).

STRICT RULES:
1. Only import from this whitelist: re, bs4, decimal, json, typing, dataclasses.
2. Do NOT import: urllib, requests, socket, os, subprocess, pathlib, sys.
3. Do NOT call: open, eval, exec, compile, __import__, getattr (except with a
   string literal second arg).
4. Do NOT use any dunder attribute access except __name__ / __doc__.
5. Do NOT define classes; the file is functions and module-level constants only.
6. Pure function: no side effects, no network, no filesystem.
7. Return ONLY the complete new file content inside <file_content>...</file_content>
   tags. Do NOT include explanations outside those tags.

If the previous parser is broken because the page structure changed, look at
the new HTML and write fresh CSS/regex extraction logic. Prefer BeautifulSoup
(`from bs4 import BeautifulSoup`) for HTML structure parsing.
"""


_FILE_CONTENT_RE = re.compile(r"<file_content>\s*(.*?)\s*</file_content>", re.DOTALL)


def self_heal_parser(
    *,
    slug: str,
    current_src: str,
    html: str,
    errors: list[str],
) -> str:
    """Call TR's smartest configured model to rewrite the parser source.

    Returns the new parser source as a string. Raises RuntimeError on
    LLM API failure or response shape failure (no `<file_content>` block,
    empty content, etc.). Does NOT validate the returned source — that
    is the caller's job (ast_whitelist_check + sandbox_run_parser).
    """
    api_key = os.environ.get(TR_API_KEY_ENV)
    if not api_key:
        raise RuntimeError(f"{TR_API_KEY_ENV} not set; cannot call TR for self-heal")
    user_message = (
        f"Provider slug: {slug}\n\n"
        f"Validation errors from the current parser:\n"
        f"{json.dumps(errors, indent=2)}\n\n"
        f"Current parser source (scripts/pricing/parsers/{slug}.py):\n"
        f"```python\n{current_src}\n```\n\n"
        f"Live HTML from the provider's pricing page:\n"
        f"```html\n{html}\n```\n"
    )
    body = {
        "model": TR_SELF_HEAL_MODEL,
        "messages": [
            {"role": "system", "content": _SELF_HEAL_SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        "temperature": 0.0,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=120.0) as client:
        resp = client.post(
            f"{TR_API_BASE}/v1/chat/completions",
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
        payload = resp.json()
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected TR response shape: {exc}") from exc
    if not isinstance(content, str):
        raise RuntimeError(f"unexpected TR content type: {type(content).__name__}")
    match = _FILE_CONTENT_RE.search(content)
    if not match:
        raise RuntimeError("TR response missing <file_content>...</file_content> block")
    new_src = match.group(1).strip()
    if not new_src:
        raise RuntimeError("TR response had empty <file_content> block")
    return new_src


def diff_sources(old: str, new: str, slug: str) -> str:
    """Unified diff of two parser sources, for the commit body."""
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/scripts/pricing/parsers/{slug}.py",
            tofile=f"b/scripts/pricing/parsers/{slug}.py",
        )
    )


def parser_path(slug: str) -> Path:
    return PARSERS_DIR / f"{slug}.py"


def _normalize_and_lint_parser_source(*, slug: str, source: str) -> str:
    """Apply the repository's Ruff fixes and reject remaining violations.

    Ruff only parses and rewrites the candidate; it does not import or execute
    it. The AST whitelist runs both before and after this step, while the
    existing isolated subprocess remains the only place candidate code runs.
    """
    config_path = REPO_ROOT / "pyproject.toml"
    with tempfile.TemporaryDirectory(prefix="trustedrouter-pricing-parser-") as tmp:
        candidate_path = Path(tmp) / f"{slug}.py"
        candidate_path.write_text(source.rstrip() + "\n", encoding="utf-8")
        commands = (
            (
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--fix",
                "--config",
                str(config_path),
                str(candidate_path),
            ),
            (
                sys.executable,
                "-m",
                "ruff",
                "format",
                "--config",
                str(config_path),
                str(candidate_path),
            ),
            (
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--config",
                str(config_path),
                str(candidate_path),
            ),
        )
        for command in commands:
            try:
                result = subprocess.run(  # noqa: S603
                    command,
                    capture_output=True,
                    text=True,
                    timeout=PARSER_NORMALIZE_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{slug}: self-heal Ruff normalization timed out") from exc
            if result.returncode != 0:
                details = "\n".join(
                    part.strip() for part in (result.stdout, result.stderr) if part.strip()
                )
                raise RuntimeError(f"{slug}: self-heal Ruff normalization failed: {details[:2000]}")
        return candidate_path.read_text(encoding="utf-8")


def _assert_fixture_compatibility(
    *,
    slug: str,
    current_parse_fn: Any,
    candidate_source: str,
    allowed_added_models: frozenset[str] = frozenset(),
) -> None:
    """Reject a self-heal that breaks a previously understood page shape.

    Provider pages can expose different markup to different regions or roll
    out a new layout gradually. A generated parser therefore has to be
    additive: when the current parser still understands the captured fixture,
    the candidate must produce the exact same normalized prices for it.
    """
    fixture_path = PRICING_FIXTURES_DIR / f"{slug}.html"
    if not fixture_path.exists():
        return
    fixture_html = normalize_parser_input(fixture_path.read_text(encoding="utf-8"))
    try:
        current_raw = current_parse_fn(fixture_html)
    except Exception:
        return
    current_prices, current_errors = _coerce_to_model_prices(current_raw)
    if current_errors or current_prices is None or not current_prices:
        return

    candidate_prices, candidate_errors = sandbox_run_parser(candidate_source, fixture_html)
    if candidate_errors or candidate_prices is None:
        raise RuntimeError(f"{slug}: self-heal fixture regression: {candidate_errors}")
    removed = sorted(set(current_prices) - set(candidate_prices))
    changed = sorted(
        model_id
        for model_id in set(current_prices) & set(candidate_prices)
        if current_prices[model_id] != candidate_prices[model_id]
    )
    added = sorted(set(candidate_prices) - set(current_prices) - allowed_added_models)
    if removed or changed or added:
        raise RuntimeError(
            f"{slug}: self-heal fixture regression: "
            f"removed={removed}, changed={changed}, added={added}"
        )


# ----------------------------------------------------------------------
# Per-provider orchestration. Used by `providers/<slug>.py:fetch()`.
# ----------------------------------------------------------------------


def fetch_provider(
    *,
    slug: str,
    url: str,
    expected_models: list[str],
    required_models: list[str] | tuple[str, ...] | frozenset[str] = (),
    required_model_price_aliases: dict[str, str] | None = None,
    require_runtime_models: bool = True,
    extra_headers: dict[str, str] | None = None,
    source_transform: Callable[[str], str] | None = None,
    sources_before_changes: Callable[[str], list[str]] | None = None,
) -> ProviderPricingResult:
    """Fetch one provider's prices via the deterministic parser, with
    LLM self-heal as fallback.

    `extra_headers` lets a provider config request specific headers on
    the fetch — e.g. `{"X-Return-Format": "markdown"}` for Jina-proxied
    URLs that should return clean markdown instead of HTML.

    ``require_runtime_models=False`` lets an adapter isolate unpriced launch
    hints from third-party discovery. Explicit ``required_models`` and all
    price validation still apply; the adapter must keep unpriced models dark.

    ``sources_before_changes`` gives the page as it read before each announced
    price change that has come, for ``ProviderPricingResult.announced``.

    Steps:
      1. fetch_html(url, extra_headers=...)
      2. import parsers/<slug>.py and call parse(html)
      3. validate; on success, return.
      4. on failure, call self_heal_parser to get a rewritten source.
      5. ast_whitelist_check the new source. Reject on violation.
      6. normalize and lint the source with the repository's Ruff config.
      7. re-run the AST whitelist on normalized source.
      8. sandbox_run_parser the new source on the captured HTML.
      9. validate the sandbox output.
      10. only after all pass, write the new source to disk and return.
    """
    # Authenticated adapters can quarantine unpriced discoveries per model.
    # A third-party launch hint must not invalidate their other official prices.
    strict_models = frozenset(required_models)
    if require_runtime_models:
        strict_models |= runtime_required_models(slug)
    log.info(
        "pricing.fetch slug=%s url=%s required_models=%d",
        slug,
        url,
        len(strict_models),
    )
    raw_html = fetch_html(url, extra_headers=extra_headers)
    # Provider-owned date selection stays outside the rewriteable parser sandbox.
    html = normalize_parser_input(source_transform(raw_html) if source_transform else raw_html)

    # Exec the parser source in a fresh namespace each call — sidesteps
    # importlib.reload edge cases (the parser file may have been
    # rewritten by an earlier self-heal in this same workflow run) and
    # ensures we always run the on-disk version.
    # noqa: S102 — exec is intentional. The parser source is checked
    # by `ast_whitelist_check` before being persisted to disk by the
    # self-heal flow, so anything we read back from disk has already
    # passed the whitelist (or is a human-written initial parser).
    parser_source = parser_path(slug).read_text(encoding="utf-8")
    parser_ns: dict[str, Any] = {}
    exec(compile(parser_source, str(parser_path(slug)), "exec"), parser_ns)  # noqa: S102
    parse_fn = parser_ns.get("parse")
    if not callable(parse_fn):
        raise RuntimeError(f"{slug}: parsers/{slug}.py has no callable `parse`")
    raw = parse_fn(html)
    prices, schema_errors = _coerce_to_model_prices(raw)
    if schema_errors:
        log.warning("pricing.parse schema_errors slug=%s errors=%s", slug, schema_errors)
        prices = None
    errors = schema_errors[:] if schema_errors else []
    applied_price_aliases: list[str] = []
    if prices is not None:
        prices, applied_price_aliases = apply_required_model_price_aliases(
            prices,
            strict_models,
            required_model_price_aliases or {},
        )
        errors = validate(
            prices,
            expected_models,
            required_models=strict_models,
        )
    if not errors:
        announced: dict[str, tuple[ModelPrice, ...]] = {}
        try:
            for page in sources_before_changes(raw_html) if sources_before_changes else []:
                before, _ = _coerce_to_model_prices(parse_fn(normalize_parser_input(page)))
                for model_id, price in (before or {}).items():
                    announced[model_id] = (*announced.get(model_id, ()), price)
        except Exception as exc:  # The old prices only explain a rise; today's were read.
            log.warning("pricing.old_prices_unread slug=%s err=%s message=%r", slug, type(exc).__name__, str(exc)[:300])
        return ProviderPricingResult(
            slug=slug,
            prices=prices or {},
            source="deterministic",
            fetched_url=url,
            announced=announced,
            notes=(
                ["applied approved price aliases: " + ", ".join(applied_price_aliases)]
                if applied_price_aliases
                else []
            ),
        )

    log.warning("pricing.deterministic_failed slug=%s errors=%s", slug, errors)

    # Self-heal: rewrite parsers/<slug>.py.
    current_src = parser_path(slug).read_text(encoding="utf-8")
    try:
        new_src = self_heal_parser(
            slug=slug,
            current_src=current_src,
            html=normalize_parser_input(raw_html, include_raw_html=False),
            errors=errors,
        )
    except Exception as exc:
        raise RuntimeError(f"{slug}: self-heal LLM call failed: {exc}") from exc

    ast_errors = ast_whitelist_check(new_src)
    if ast_errors:
        raise RuntimeError(f"{slug}: self-heal AST whitelist failed: {ast_errors}")

    new_src = _normalize_and_lint_parser_source(slug=slug, source=new_src)
    normalized_ast_errors = ast_whitelist_check(new_src)
    if normalized_ast_errors:
        raise RuntimeError(
            f"{slug}: normalized self-heal AST whitelist failed: {normalized_ast_errors}"
        )

    sandbox_prices, sandbox_errors = sandbox_run_parser(new_src, html)
    if sandbox_errors:
        raise RuntimeError(f"{slug}: self-heal sandbox failed: {sandbox_errors}")
    assert sandbox_prices is not None  # for type checker
    sandbox_prices, sandbox_price_aliases = apply_required_model_price_aliases(
        sandbox_prices,
        strict_models,
        required_model_price_aliases or {},
    )
    final_errors = validate(
        sandbox_prices,
        expected_models,
        required_models=strict_models,
    )
    if final_errors:
        raise RuntimeError(f"{slug}: self-heal output failed validation: {final_errors}")

    _assert_fixture_compatibility(
        slug=slug,
        current_parse_fn=parse_fn,
        candidate_source=new_src,
        allowed_added_models=strict_models,
    )

    # All gates passed — persist the new parser source.
    parser_path(slug).write_text(new_src, encoding="utf-8")
    diff = diff_sources(current_src, new_src, slug)
    return ProviderPricingResult(
        slug=slug,
        prices=sandbox_prices,
        source="self_healed",
        heal_diff=diff,
        fetched_url=url,
        notes=[
            f"self-healed parser (validation errors: {len(errors)} → 0)",
            *(
                ["applied approved price aliases: " + ", ".join(sandbox_price_aliases)]
                if sandbox_price_aliases
                else []
            ),
        ],
    )
