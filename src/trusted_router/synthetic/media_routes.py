"""Which paid media routes the scheduled checks cover.

The lists come from the catalog, so a model that goes on sale joins its check
and a held or retired one leaves it, with no list here to keep up to date.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from trusted_router.catalog import endpoints_for_model
from trusted_router.image_generation import IMAGE_MODEL_IDS, image_supported_parameters
from trusted_router.speech import SPEECH_MODELS
from trusted_router.transcription import TRANSCRIPTION_MODELS


@dataclass(frozen=True)
class MediaRoute:
    model: str
    provider: str


def prepaid_media_routes(
    model_ids: Iterable[str],
    *,
    prefer: Callable[[str], str | None] = lambda _model: None,
) -> list[MediaRoute]:
    """One prepaid route for each model on sale: the preferred provider's when
    it sells the model, else the first one listed."""
    routes = []
    for model_id in model_ids:
        providers = [
            endpoint.provider
            for endpoint in endpoints_for_model(model_id)
            if endpoint.usage_type == "Credits"
        ]
        if providers:
            preferred = prefer(model_id)
            routes.append(
                MediaRoute(model_id, preferred if preferred in providers else providers[0])
            )
    return spread_by_provider(routes)


def spread_by_provider(routes: Iterable[MediaRoute]) -> list[MediaRoute]:
    """Order routes so each provider's models are spaced over the whole list.

    A rotation then reaches every provider early instead of testing one
    provider's twenty models in a row, and a batch run a few at a time does not
    send a provider all of its requests at once.
    """
    by_provider: dict[str, list[MediaRoute]] = {}
    for route in sorted(routes, key=lambda item: (item.provider, item.model)):
        by_provider.setdefault(route.provider, []).append(route)
    placed = [
        ((index + 0.5) / len(group), provider, route)
        for provider, group in by_provider.items()
        for index, route in enumerate(group)
    ]
    return [route for _, _, route in sorted(placed, key=lambda item: item[:2])]


def rotation_batch(routes: list[MediaRoute], *, slot: int, size: int) -> list[MediaRoute]:
    """The ``size`` routes whose turn it is in this time slot. Consecutive
    slots continue where the last one stopped, so every route gets its turn."""
    if not routes or size <= 0:
        return []
    start = slot * size
    return [routes[(start + offset) % len(routes)] for offset in range(min(size, len(routes)))]


def image_routes() -> list[MediaRoute]:
    """Image models on sale that draw from text alone. A model that only edits
    a picture would need one sent with the request; none is on sale today."""
    return prepaid_media_routes(
        model_id
        for model_id in IMAGE_MODEL_IDS
        if not image_supported_parameters(model_id).get("input_references", {}).get("min")
    )


def speech_routes() -> list[MediaRoute]:
    return prepaid_media_routes(SPEECH_MODELS)


def transcription_routes() -> list[MediaRoute]:
    return prepaid_media_routes(TRANSCRIPTION_MODELS)
