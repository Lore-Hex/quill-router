"""Pure catalog eligibility rule for Pool provider offers.

A provider does not choose an offer's capability tier: a ``(provider, model)``
pair may be offered in plain grade ``G`` only if the NYTE Token Index puts the
model in ``G`` (``GRADE_MEMBERS``, data/grade_members.json, refreshed with the
index) and that provider serves it on a current,
non-retired confidential Credits route that the gateway will run. It may be
offered in the matching open grade ``G-open`` if the index puts the model in
``G`` and that provider serves it on any current, non-retired Credits route
that ordinary routing can use. What a grade sells is what the index grades it;
an order that misses its deadline falls back to the grade's routing pool
(``TIER_MODEL_ORDERS``), the first members of the same list.
"""

from __future__ import annotations

from dataclasses import dataclass

from trusted_router.catalog_data import (
    GRADE_MEMBERS,
    PRIVACY_TIER_CONFIDENTIAL,
    ModelEndpoint,
)
from trusted_router.catalog_privacy import endpoint_meets_privacy_requirement
from trusted_router.catalog_registry import MODEL_ENDPOINTS, MODELS
from trusted_router.gateway_confidential_routes import gateway_supports_floor
from trusted_router.provider_lifecycle import provider_model_retired
from trusted_router.token_auction import is_open_grade, plain_grade

OFFERABLE_GRADES: tuple[str, ...] = (
    "advanced",
    "professional",
    "efficient",
    "advanced-open",
    "professional-open",
    "efficient-open",
)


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

    Ordered by ``OFFERABLE_GRADES`` (the three plain confidential grades first,
    then the three open grades in the same order), then the plain grade's member
    list order in ``GRADE_MEMBERS``, then ascending provider id. Each pair
    appears once.

    Only endpoints that ordinary routing (``routing.py`` / ``endpoints_for_model``)
    could serve a Credits chat-text request on are eligible: ``usage_type`` must
    be ``"Credits"``, ``endpoint.catalog_is_current()`` must hold, and
    ``provider_model_retired(...)`` must be false. Plain grades additionally
    require a confidential route admitted by ``gateway_supports_floor``.
    """
    alias_model_ids = {
        model_id
        for grade in OFFERABLE_GRADES
        for model_id in GRADE_MEMBERS.get(f"trustedrouter/{plain_grade(grade)}", ())
    }
    endpoints_by_model: dict[str, list[ModelEndpoint]] = {}
    for ep in MODEL_ENDPOINTS.values():
        if ep.model_id in alias_model_ids and ep.usage_type == "Credits":
            endpoints_by_model.setdefault(ep.model_id, []).append(ep)
    for model_endpoints in endpoints_by_model.values():
        model_endpoints.sort(key=lambda ep: ep.provider)

    pairs: list[OfferablePair] = []
    seen: set[OfferablePair] = set()
    for grade in OFFERABLE_GRADES:
        open_grade = is_open_grade(grade)
        alias_models = GRADE_MEMBERS.get(f"trustedrouter/{plain_grade(grade)}", ())
        for model_id in alias_models:
            model = MODELS.get(model_id)
            if (
                model is None
                or not model.supports_chat
                or model.supports_rerank
                or model.internal_only
                or "text" not in model.output_modalities
            ):
                continue
            for endpoint in endpoints_by_model.get(model_id, ()):
                if not endpoint.catalog_is_current():
                    continue
                if provider_model_retired(
                    endpoint.provider,
                    endpoint.model_id,
                    endpoint.upstream_id,
                ):
                    continue
                if not open_grade:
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


def in_grade(grade: str, model: str) -> bool:
    """Whether ``model`` is a member of ``grade`` in today's index lists,
    whatever its routes (``is_offerable`` also needs a qualifying route)."""
    return model in GRADE_MEMBERS.get(f"trustedrouter/{plain_grade(grade)}", ())
