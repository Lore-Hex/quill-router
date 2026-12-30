"""The model a new account's welcome page starts with.

Someone who signs up from ``/models/<id>`` came for that model. The welcome
page puts it in the code samples and, when the starter balance comfortably
covers it, in the live first call. Everything else keeps the default route.
"""

from __future__ import annotations

from urllib.parse import unquote

from trusted_router.catalog import MODELS, Model, endpoints_for_model, is_publicly_listed
from trusted_router.catalog_data import META_MODEL_IDS, offers_chat
from trusted_router.dashboard import MODEL_SEO_SECTIONS
from trusted_router.money import TOKENS_PER_MILLION
from trusted_router.public_catalog_aliases import canonical_public_model_id

DEFAULT_FIRST_CALL_MODEL = "trustedrouter/cheap"
# The live check in static/console.js sends this max_tokens and a short prompt.
FIRST_CALL_MAX_TOKENS = 512
FIRST_CALL_PROMPT_TOKENS = 32
# The live check must leave credit for the user's own first requests.
FIRST_CALL_MAX_BALANCE_SHARE = 3

_MODEL_PAGE_PREFIX = "/models/"


def first_call_model(model_id: str | None) -> str | None:
    """The catalog id for a model a new account can call on chat with credits,
    or None. The input comes from the browser, so only a catalog id returns."""
    if not model_id:
        return None
    model = MODELS.get(canonical_public_model_id(model_id, MODELS))
    if (
        model is None
        or model.id in META_MODEL_IDS
        or not is_publicly_listed(model)
        or not offers_chat(model)
        or model.output_modalities != ("text",)
        or not _credit_costs(model)
    ):
        return None
    return model.id


def model_from_page_path(path: str | None) -> str | None:
    """The first-call model for a sign-up that began on a model page."""
    if not path or not path.startswith(_MODEL_PAGE_PREFIX):
        return None
    model_id = unquote(path.removeprefix(_MODEL_PAGE_PREFIX)).strip().rstrip("/")
    base, separator, section = model_id.rpartition("/")
    if separator and section in MODEL_SEO_SECTIONS:
        model_id = base
    return first_call_model(model_id)


def live_check_model(model_id: str | None, available_microdollars: int) -> str:
    """The model for the live first call: `model_id`, a `first_call_model`
    result, unless its reservation would use up too much of the balance."""
    model = MODELS.get(model_id) if model_id else None
    if model is None:
        return DEFAULT_FIRST_CALL_MODEL
    costs = _credit_costs(model)
    if not costs or max(costs) * FIRST_CALL_MAX_BALANCE_SHARE > available_microdollars:
        return DEFAULT_FIRST_CALL_MODEL
    return model.id


def _credit_costs(model: Model) -> list[int]:
    """Upper-bound cost of the live check on each route that takes credits."""
    return [
        endpoint.request_price_microdollars
        + -(-(
            endpoint.prompt_price_microdollars_per_million_tokens * FIRST_CALL_PROMPT_TOKENS
            + endpoint.completion_price_microdollars_per_million_tokens * FIRST_CALL_MAX_TOKENS
        ) // TOKENS_PER_MILLION)
        for endpoint in endpoints_for_model(model.id)
        if endpoint.usage_type == "Credits"
    ]
