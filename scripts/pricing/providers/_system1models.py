"""Decision Models' regional catalogs, using the existing regional credentials."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from scripts.pricing.base import ModelPrice, ProviderPricingResult
from scripts.pricing.base import fetch_catalog_json as fetch_json
from scripts.pricing.manifest import (
    apply_canary_results,
    write_discovered_chat_manifest,
)
from trusted_router import refreshed_data
from trusted_router.provider_contract import PROVIDER_MODEL_DOCUMENTATION_MAX_LENGTHS
from trusted_router.provider_contracts import decision_models_id, decision_models_sells_text_alone

BASE_URL = "https://api.decisionmodels.io/v1"
URL = f"{BASE_URL}/models"
PRICING_URL = "https://decisionmodels.io/pricing"
logger = logging.getLogger(__name__)
PRO_LEGACY_UNTIL = date(2026, 11, 12)
# Both regional accounts existed (and were billed) by this instant: the EU
# account's EUR receipts are dated 2026-10-12, the day Decision Models emailed
# the November tariff to existing accounts.
ACCOUNTS_CREATED_BY = datetime(2026, 10, 12, tzinfo=UTC)
# A busy model answers 503 or 429 and does not bill (decisionmodels.io/openapi.json).
# Those on attested hardware have few machines and no fallback, so one busy
# moment must not take a model off sale until the next refresh.
BUSY_STATUSES = {429, 503}
MAX_OPTIONS = 255  # Our own limit for a choice question.
BUSY_PAUSES_SECONDS = (5, 15)
_sleep = time.sleep


def _account_rates(rates: Any) -> Any:
    """The tariff our accounts are billed at, not the new-account list.

    From 2026-11-12 the top-level price is the new-account list (S1-LAUNCH-7)
    and ``existing_accounts`` carries the previous list that accounts created
    before ``accounts_created_before`` keep (decisionmodels.io/pricing:
    "Accounts created before then are billed at the previous list").
    Reading the top level priced every Pro route at $0.097/$0.103, an
    unapproved 2.5x spike, so the refresh held the whole provider and kept the
    expired discount rows. A malformed block fails closed.
    """
    if not isinstance(rates, dict) or "existing_accounts" not in rates:
        return rates
    existing = rates["existing_accounts"]
    if not isinstance(existing, dict):
        raise ValueError("malformed existing-account tariff")
    raw = existing.get("accounts_created_before")
    if not isinstance(raw, str):
        raise ValueError("existing-account tariff has no account cutoff")
    cutoff = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if cutoff.tzinfo is None:
        raise ValueError("existing-account cutoff is not a UTC instant")
    return existing if ACCOUNTS_CREATED_BY < cutoff else rates


def _free_launch_tariff(rates: Any, tier: str) -> bool:
    """True only for an explicit, well-formed $0 launch promotion.

    reax-1.4 launched (2026-12) as ``launch_pricing: true`` with USD ``"0"``.
    Rejecting it as a malformed price rejected the whole catalog and froze
    both manifests toward the 14-day route deadline (Sentry QUILL-ROUTER-F6).
    A free tariff is not one we may route or bill, so the model is skipped,
    but only this exact shape: the billing contract must be unchanged and
    the regional USD rate an exact decimal zero. Anything else (a zero rate
    without the launch flag, a non-decimal string, a changed unit) still
    goes through ``_input_price`` and fails the whole catalog closed.
    """
    if (
        not isinstance(rates, dict)
        or rates.get("launch_pricing") is not True
        or rates.get("unit") != "per_million_input_tokens"
        or rates.get("output_tokens") != "free"
        or not isinstance(rates.get("USD"), dict)
    ):
        return False
    raw = rates["USD"].get(tier)
    return (
        isinstance(raw, str)
        and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw) is not None
        and Decimal(raw) == 0
    )


def _input_price(rates: Any, tier: str) -> int:
    if (
        not isinstance(rates, dict)
        or rates.get("unit") != "per_million_input_tokens"
        or rates.get("output_tokens") != "free"
    ):
        raise ValueError("changed input-only billing contract")
    raw = rates["USD"][tier]
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        raise ValueError("not a decimal USD string")
    amount = Decimal(raw) * 1_000_000
    if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
        raise ValueError("invalid precision or nonpositive rate")
    return int(amount)


def _error_code(response: httpx.Response) -> str:
    """The provider's machine-readable error code, and nothing else it says.

    A refusal for our account (terms or a sub-processor not accepted yet) and a
    busy model both leave a route off sale; only the code tells them apart. The
    refresh log is public, so message text stays out of it.
    """
    try:
        body = response.json()
    except ValueError:
        return "(no error code)"
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,64}", code):
        return code
    return "(no error code)"


def _about(slug: str, item: dict[str, Any], native: str) -> str:
    """What our listing says about one model, from the catalog's separate fields.

    The provider's own description is about its own API: images, several
    questions in a request, free requests and prices that do not apply here.
    """
    sentences = [
        f"Typed yes/no, choice and score decisions with probabilities: {native} by Decision Models, "
        + ("in the EU tier." if slug.endswith("-eu") else "in the Global tier.")
    ]
    version_of = decision_models_id(slug, item.get("version_of"))
    if version_of:
        sentences.append(f"A pinned version of {version_of}.")
    elif item.get("kind") == "alias":
        sentences.append("The provider may move this name to a newer version.")
    if item.get("tee") is True:
        sentences.append(
            "Decision Models states that it runs only on attested hardware (a TEE). "
            "TrustedRouter has not verified that."
        )
    try:
        retires = date.fromisoformat(item["retires_at"])
    except (KeyError, TypeError, ValueError):
        pass
    else:
        successor = decision_models_id(slug, item.get("successor"))
        sentences.append(
            f"Decision Models retires it on {retires.isoformat()}"
            + (f" and names {successor} as its successor." if successor else ".")
        )
    attribution = item.get("attribution")
    if isinstance(attribution, str):
        # Their words on a public page: no control or text-direction characters.
        shown = "".join(char for char in " ".join(attribution.split()) if char.isprintable())
        if shown:
            sentences.append(f"Attribution given by the provider: {shown}")
    about = ""
    for sentence in sentences:
        # A longer text would cost the model its whole documentation.
        if len(about) + 1 + len(sentence) <= PROVIDER_MODEL_DOCUMENTATION_MAX_LENGTHS["description"]:
            about = f"{about} {sentence}".strip()
    return about


class System1Catalog:
    def __init__(self, tier: str) -> None:
        if tier not in {"eu", "global"}:
            raise ValueError("unknown System1 tier")
        self.tier = tier
        self.slug = "decisionmodelsio-eu" if tier == "eu" else "decisionmodelsio"
        self.key_env = f"SYSTEM1MODELS_{tier.upper()}_API_KEY"
        self.manifest_path = refreshed_data.PROVIDER_MODELS / f"{self.slug}.json"
        self.upstream_id_map: dict[str, str] = {}
        self.rows: dict[str, dict[str, Any]] = {}
        # Upstream IDs that answered as another region, tier or model than asked.
        self.broken_promises: set[str] = set()

    def canonical_model_id(self, native_id: str) -> str | None:
        return decision_models_id(self.slug, native_id)

    def _offered(self, item: dict[str, Any]) -> bool:
        availability = item.get("tier_availability")
        return (
            item.get("status") == "available"
            and isinstance(availability, dict)
            and availability.get(self.tier) is True
        )

    def committed_models(self) -> dict[str, str]:
        """The provider's ID behind each of ours in the committed manifest.

        Routable or held, but not delisted. An unreadable manifest raises:
        when in doubt, the model counts as published and the refresh fails closed.
        """
        if not self.manifest_path.exists():
            return {}
        try:
            models = json.loads(self.manifest_path.read_text())["models"]
            return {
                row["id"]: row.get("upstream_id") or row["id"].partition("/")[2]
                for row in models
                if row.get("routable_reason") != "delisted-upstream"
            }
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"{self.slug}: committed manifest is unreadable") from exc

    def discover(self, payload: object, *, today: date | None = None) -> tuple[dict[str, ModelPrice], dict[str, dict[str, Any]]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise RuntimeError(f"{self.slug}: catalog has no data list")
        prices: dict[str, ModelPrice] = {}
        rows: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        today = today or datetime.now(UTC).date()
        committed = self.committed_models()

        def skip_unreadable(model_id: str, problem: str) -> None:
            """Leave out one model we cannot read, unless we publish it.

            A dotted ID, a free launch and an ID with a slash each arrived on
            a model we had never sold, and each stopped the prices of all the
            others for days. A model we do publish must not just vanish (see
            the free launch below), so that one still holds the provider.
            """
            if model_id in committed:
                raise RuntimeError(f"{self.slug}: {problem}")
            logger.warning("%s: skipping one model: %s", self.slug, problem)

        def owner(model_id: str) -> str | None:
            """Which of the provider's models has this name of ours, if several could.

            The one we already list keeps it, so that no customer is moved to
            another model or price by a new spelling. Then the one spelled like
            ours, then the only one offered.
            """
            offered = [
                item["id"] for item in payload["data"]
                if isinstance(item, dict) and isinstance(item.get("id"), str)
                and self._offered(item) and self.canonical_model_id(item["id"]) == model_id
            ]
            plain = model_id.partition("/")[2]
            if model_id in committed:
                return committed[model_id]
            if plain in offered:
                return plain
            return offered[0] if len(offered) == 1 else None

        for item in payload["data"]:
            native = item.get("id") if isinstance(item, dict) else None
            if not isinstance(native, str) or native in seen:
                raise RuntimeError(f"{self.slug}: invalid or duplicate model ID")
            seen.add(native)
            model_id = self.canonical_model_id(native)
            if model_id is None:
                # Not a form we publish, so no model of ours can have this ID.
                logger.warning(
                    "%s: skipping one model: unsupported model ID %.120r", self.slug, native
                )
                continue
            if not isinstance(item.get("tier_availability"), dict):
                if committed.get(model_id, native) == native:
                    skip_unreadable(model_id, f"{native} has no regional availability declaration")
                continue
            if not self._offered(item):
                continue
            if owner(model_id) != native:
                logger.warning(
                    "%s: skipping one model: the name %s is not free for %.120r", self.slug, model_id, native
                )
                continue
            rates = item.get("prices")
            try:
                account_rates = _account_rates(rates)
                free_launch = _free_launch_tariff(account_rates, self.tier)
                amount = 0 if free_launch else _input_price(account_rates, self.tier)
                image_rates = rates.get("image_requests")
                image_amount = None
                if image_rates is not None:
                    image_amount = _input_price(image_rates, self.tier)
                    if image_rates.get("applies_to") != "requests_with_image":
                        raise ValueError("unknown image billing condition")
            except (KeyError, TypeError, ValueError, InvalidOperation):
                skip_unreadable(model_id, f"{native} has no exact USD/{self.tier} price")
                continue
            modalities = item.get("modalities")
            question_types = item.get("question_types")
            if (
                modalities not in (["text"], ["text", "image"])
                or not isinstance(question_types, list)
                or not all(isinstance(kind, str) for kind in question_types)
                or set(question_types) != {"noul", "choice", "score"}
            ):
                skip_unreadable(model_id, f"{native} has an unsupported decision contract")
                continue
            context = item.get("max_input_tokens", 0)
            if type(context) is not int or context < 0:
                skip_unreadable(model_id, f"{native} has invalid input-token limit")
                continue
            if free_launch:
                # Validated like every other model above. A model we already publish
                # must not just vanish: the manifest writer would keep its
                # old paid route (and the mass-prune guard would keep doing
                # so), so hold the whole provider and let route freshness
                # expire it. Only a model we have never published is skipped.
                if model_id in committed:
                    raise RuntimeError(
                        f"{self.slug}: published model {native} now has a free launch tariff"
                    )
                logger.warning(
                    "%s: skipping %s: free launch tariff (%.120r) is not routable or billable",
                    self.slug,
                    native,
                    account_rates.get("price_version"),
                )
                continue
            # Published regional existing-customer terms, corroborated by the
            # EU account's EUR receipts on 2026-10-12. Never convert charge_nanos
            # as USD or apply the discount to a different future tariff.
            legacy_pro = (
                native in {"s1-pro", "s1-pro-2"}
                and today < PRO_LEGACY_UNTIL
                and amount == {"eu": 84_000, "global": 80_000}[self.tier]
            )
            if legacy_pro:
                amount = {"eu": 40_000, "global": 38_000}[self.tier]
            prices[model_id] = ModelPrice(amount, 0)
            text_alone = decision_models_sells_text_alone(native)
            if text_alone:
                modalities, image_amount = ["text"], None
            hold = None
            if item.get("fixed_questions") is not None:
                hold = "decision-fixed-questions-unsupported"
            elif image_amount is not None:
                hold = "decision-image-pricing-unsupported"
            elif not text_alone:
                hold = "decision-image-contract-unsupported"
            options = item.get("max_options")
            limit = (
                f" with at most {min(options, MAX_OPTIONS)} options"
                if type(options) is int and options > 0 else ""
            )
            example = {
                "model": model_id,
                "state": "Mia owns a red bicycle.",
                "questions": {
                    "color": {
                        "type": "choice",
                        "instructions": "Which color is the bicycle?",
                        "criteria": {"red": None, "blue": None},
                    }
                },
            }
            rows[model_id] = {
                "id": model_id,
                "upstream_id": native,
                "display_name": f"Decision Models {native} ({self.tier.upper()})",
                "context_length": context,
                "model_type": "decision",
                "endpoints": ["decide"],
                "input_modalities": modalities,
                "output_modalities": ["decision"],
                "supported_features": [],
                "supported_sampling_parameters": [],
                "documentation": {
                    "description": _about(self.slug, item, native),
                    "input_format": f"POST /v1/decide: state (at most 16 KiB serialized JSON) and exactly one boolean/noul, choice or score question{limit}. The model's input-token limit also applies. Text only. No streaming."
                    + (" This model is not currently routable through TrustedRouter: " + hold + "." if hold else ""),
                    "output_format": "Verified answers and probabilities, with inputTokens usage. Input-only billing; output tokens are free. The EU route cannot fall back to Global.",
                    "example_input": json.dumps(example),
                    "example_output": json.dumps(
                        {
                            "model": model_id,
                            "answers": {
                                "color": {
                                    "type": "choice",
                                    "choice": "red",
                                    "probabilities": {"red": 0.99, "blue": 0.01},
                                }
                            },
                        }
                    ),
                },
                "decision_contract_hold": hold,
                "decision_image_input_price_per_m": image_amount,
                "pricing_valid_until": f"{PRO_LEGACY_UNTIL.isoformat()}T00:00:00Z" if legacy_pro else None,
            }
            if hold:
                rows[model_id].update(routable=False, routable_reason=hold)
                rows[model_id]["documentation"].pop("example_input")
                rows[model_id]["documentation"].pop("example_output")
        if not prices:
            raise RuntimeError(f"{self.slug}: no available priced decision models")
        return prices, rows

    def probe(self, key: str, row: dict[str, Any]) -> bool:
        stated: list[tuple[Any, str]] = []
        try:
            for pause in (*BUSY_PAUSES_SECONDS, None):
                response = httpx.post(
                    f"{BASE_URL}/systemone",
                    timeout=40,  # They ask for at least 35 seconds.
                    headers={"Authorization": f"Bearer {key}", "S1-Region": self.tier},
                    json={
                        "model": row["upstream_id"],
                        "state": "Mia owns a red bicycle.",
                        "questions": {
                            "color": {
                                "type": "choice",
                                "instructions": "Which color is the bicycle?",
                                "criteria": {"red": None, "blue": None},
                            }
                        },
                    },
                )
                if response.status_code not in BUSY_STATUSES or pause is None:
                    break
                _sleep(pause)
            if not response.is_success:
                self._log_failed_probe(row, f"HTTP {response.status_code} {_error_code(response)}")
                return False
            # A wrong region, tier or model counts also in an answer that is
            # otherwise unreadable.
            stated = [(response.headers.get("S1-Region"), self.tier)]
            body = response.json()
            if isinstance(body, dict):
                stated += [(body.get("model"), row["upstream_id"]), (body.get("tier"), self.tier)]
            usage = body["usage"]
            checks = {
                "region header": response.headers.get("S1-Region") == self.tier,
                "model name": body["model"] == row["upstream_id"],
                "tier": body["tier"] == self.tier,
                "answer": body["answers"]["color"]["choice"] == "red",
                "input tokens": type(usage["input_tokens"]) is int and usage["input_tokens"] > 0,
                "output tokens": type(usage["output_tokens"]) is int and usage["output_tokens"] == 0,
                "decisions": type(usage["decisions"]) is int and usage["decisions"] == 1,
            }
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            self._log_failed_probe(row, type(exc).__name__)
            if any(name is not None and name != promised for name, promised in stated):
                self.broken_promises.add(row["upstream_id"])
            return False
        wrong = [name for name, right in checks.items() if not right]
        if wrong:
            # This log is public: only what can be a model ID is repeated.
            answered = body["model"]
            named = (
                f" (answered as {answered})"
                if "model name" in wrong and isinstance(answered, str)
                and re.fullmatch(r"[A-Za-z0-9._/-]{1,128}", answered) else ""
            )
            self._log_failed_probe(row, "unexpected " + ", ".join(wrong) + named)
        if not {"region header", "model name", "tier"}.isdisjoint(wrong):
            self.broken_promises.add(row["upstream_id"])
        return not wrong

    def _log_failed_probe(self, row: dict[str, Any], reason: str) -> None:
        logger.warning("%s: test request to %s failed: %s", self.slug, row["upstream_id"], reason)

    def fetch(self) -> ProviderPricingResult:
        self.rows = {}
        self.broken_promises.clear()
        self.upstream_id_map.clear()
        key = os.environ.get(self.key_env, "").strip()
        if not key:
            raise RuntimeError(f"{self.slug}: {self.key_env} required for discovery canaries")
        prices, rows = self.discover(fetch_json(URL))
        # This is a small catalog. Recheck existing routes too: /models can
        # advertise an available Global tier while inference returns 503.
        checked = {model_id for model_id, row in rows.items() if not row["decision_contract_hold"]}
        healthy = {model_id for model_id in sorted(checked) if self.probe(key, rows[model_id])}
        apply_canary_results(rows, checked_model_ids=checked, healthy_model_ids=healthy)
        self.rows = rows
        self.upstream_id_map.update({model: row["upstream_id"] for model, row in rows.items()})
        return ProviderPricingResult(
            slug=self.slug,
            prices=prices,
            source="api",
            fetched_url=URL,
            include_in_price_index=False,
            broken_promises=frozenset(
                model for model, row in rows.items() if row["upstream_id"] in self.broken_promises),
        )

    def write_provider_manifest(self, result: ProviderPricingResult) -> list[str]:
        if not self.rows:
            raise RuntimeError(f"{self.slug}: fetch must succeed before writing manifest")
        if self.manifest_path.exists():
            previous = json.loads(self.manifest_path.read_text())
            for old in previous.get("models", []):
                row = self.rows.get(old.get("id"))
                if row is None or row.get("routable") is not False or old.get("routable") is False:
                    continue
                prompt, output = old.get("input_token_price_per_m"), old.get("output_token_price_per_m")
                if type(prompt) is int and prompt > 0 and type(output) is int and output == 0:
                    row["settlement_prices"] = {"input_token_price_per_m": prompt, "output_token_price_per_m": output}
        holds = {model: row["decision_contract_hold"] for model, row in self.rows.items() if row["decision_contract_hold"]}
        notes = write_discovered_chat_manifest(
            result,
            manifest_path=self.manifest_path,
            discovered_rows=self.rows,
            source_url=URL,
            pricing_source_url=URL,
            operator_hold_reasons=holds,
        )
        # The legacy Pro discount is row-scoped: each discounted row carries
        # its own pricing_valid_until, which ends only that model's routes.
        # A manifest-level deadline would end every route of the provider.
        raw = json.loads(self.manifest_path.read_text())
        if "pricing_valid_until" in raw:
            del raw["pricing_valid_until"]
            self.manifest_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
        return notes
