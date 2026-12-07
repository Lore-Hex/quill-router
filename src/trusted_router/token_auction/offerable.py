"""Pure catalog eligibility rule for Pool provider offers.

A provider does not choose an offer's capability grade: a ``(provider, model)``
pair may be offered in grade ``G`` only if the model belongs to the router's
alias pool for ``G`` and that provider serves it on a confidential route that
the gateway will run. A grade's deliverables and the models its orders fall
back to therefore come from one list, kept in one place.
"""

from __future__ import annotations

from dataclasses import dataclass

from trusted_router.catalog_data import (
    PRIVACY_TIER_CONFIDENTIAL,
    TIER_MODEL_ORDERS,
    ModelEndpoint,
)
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS
from trusted_router.gateway_confidential_routes import gateway_supports_floor

OFFERABLE_GRADES: tuple[str, ...] = ("advanced", "professional", "efficient")


@dataclass(frozen=True, slots=True)
class OfferablePair:
    """One (grade, provider, model) triple eligible to be offered in Pool."""

    grade: str
    provider: str
    model: str


def offer_identity(endpoint: ModelEndpoint) -> tuple[str, str]:
    """Return the ``(provider, model)`` identity stored on an offer.

    Uses the catalog's lower-case provider slug and exact, case-sensitive
    public catalog model id — never an upstream model name, endpoint id, or
    display name.
    """
    return (endpoint.provider, endpoint.model_id)


def offerable_pairs() -> tuple[OfferablePair, ...]:
    """Return every currently offerable ``(grade, provider, model)`` triple.

    Ordered by ``OFFERABLE_GRADES``, then the grade's alias list order in
    ``TIER_MODEL_ORDERS``, then ascending provider id. Each pair appears once.
    """
    pairs: list[OfferablePair] = []
    seen: set[OfferablePair] = set()
    for grade in OFFERABLE_GRADES:
        alias_models = TIER_MODEL_ORDERS.get(f"trustedrouter/{grade}", ())
        for model_id in alias_models:
            model = MODELS.get(model_id)
            if model is None or not model.supports_chat or "text" not in model.output_modalities:
                continue
            endpoints = sorted(
                (ep for ep in MODEL_ENDPOINTS.values() if ep.model_id == model_id),
                key=lambda ep: ep.provider,
            )
            for endpoint in endpoints:
                if endpoint.usage_type != "Credits":
                    continue
                if not endpoint_meets_privacy_requirement(endpoint, PRIVACY_TIER_CONFIDENTIAL):
                    continue
                if not gateway_supports_floor(endpoint, (PRIVACY_TIER_CONFIDENTIAL,)):
                    continue
                pair = OfferablePair(grade, *offer_identity(endpoint))
                if pair not in seen:
                    seen.add(pair)
                    pairs.append(pair)
    return tuple(pairs)


def offerable_for_provider(provider: str) -> tuple[OfferablePair, ...]:
    """Return all currently offerable pairs served by ``provider``."""
    return tuple(pair for pair in offerable_pairs() if pair.provider == provider)


def is_offerable(grade: str, provider: str, model: str) -> bool:
    """Return True iff ``(grade, provider, model)`` is currently offerable."""
    return OfferablePair(grade=grade, provider=provider, model=model) in offerable_pairs()
