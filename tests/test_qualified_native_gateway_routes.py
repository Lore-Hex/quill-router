import pytest

from tests.fixture_routes import serve_on_fixture_route
from trusted_router.catalog_deployment import apply_gateway_admission_holds
from trusted_router.image_generation import ALIBABA_IMAGES
from trusted_router.provider_contracts import provider_model_available_from_gateway_region


@pytest.mark.parametrize("provider,model", [
    ("alibaba", "qwen/qwen-image-3"),
    ("alibaba", "qwen/qwen-image-3-pro"),
    ("alibaba", "qwen/qwen-image-2.1-pro"),
    ("deepinfra", "qwen/qwen3-reranker-0.6b"),
    ("elevenlabs", "elevenlabs/eleven-v4"),
    ("elevenlabs", "elevenlabs/eleven-v4-turbo"),
    ("elevenlabs", "elevenlabs/eleven-v3-conversational"),
    ("elevenlabs", "elevenlabs/eleven-flash-v2"),
    ("deepinfra", "qwen/qwen3-reranker-8b"),
    ("deepinfra", "hexgrad/kokoro-82m"),
    ("deepinfra", "canopylabs/orpheus-3b-0.1-ft"),
    ("deepinfra", "sesame/csm-1b"),
    ("deepinfra", "nvidia/nemotron-3.5-asr-streaming-multilingual-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-0.6b"),
    ("deepinfra", "qwen/qwen3-asr-1.7b"),
    ("deepinfra", "nvidia/nemotron-3.5-transcribe"),
    ("bfl", "black-forest-labs/flux-3-image-klein"),
    ("perceptron-inc", "perceptron/perceptron-mk1.5"),
    ("baseten", "decision-models/baseten-bison-latest"),
    ("baseten", "decision-models/baseten-groundhog-latest"),
    ("baseten", "decision-models/baseten-joey-2b-latest"),
])
@pytest.mark.parametrize("region,listed,authorized", [
    ("us-central1", True, True), ("us-east4", True, True),
    ("us-west1", True, True), ("europe-west4", True, True),
    ("southamerica-east1", True, False),  # Control plane only.
    ("aws-eu-west-1", False, False), ("azure-uaenorth", False, False), ("", False, False),
])
def test_exact_native_routes_require_a_qualified_gateway(monkeypatch, provider, model, region, listed, authorized):
    monkeypatch.setenv("TR_ENVIRONMENT", "production")
    monkeypatch.delenv("TR_PRIMARY_REGION", raising=False)
    monkeypatch.setenv("TR_SERVING_REGION", region)
    overrides = {"upstream_id": ALIBABA_IMAGES[model][0]} if provider == "alibaba" else {}
    ep = serve_on_fixture_route(monkeypatch, model, provider, author=model.split("/", 1)[0], **overrides)
    endpoints = {ep.id: ep}
    apply_gateway_admission_holds({}, endpoints)
    assert (ep.id in endpoints) is listed
    assert provider_model_available_from_gateway_region(provider, model, region) is authorized
