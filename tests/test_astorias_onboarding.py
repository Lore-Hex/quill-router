import copy

import pytest

from scripts import qualify_astorias_catalog as astorias
from trusted_router.provider_contract import PROVIDER_CATALOG_V2_EXAMPLE
from trusted_router.provider_contracts import provider_model_operator_held


def catalog():
    payload = copy.deepcopy(PROVIDER_CATALOG_V2_EXAMPLE)
    payload["provider"]["id"] = "astorias"
    template = payload["data"][0]
    payload["data"] = []
    for model_id in sorted(astorias.EXPECTED_MODELS):
        row = copy.deepcopy(template)
        row["id"] = model_id
        row["capabilities"]["prompt_caching"] = True
        row["pricing"].update(input="1", cached_input="0.5", output="2")
        payload["data"].append(row)
    return payload


def test_priced_catalog_does_not_enable_serving_or_emit_partner_rates(monkeypatch, capsys):
    def fetch(url, *, extra_headers, follow_redirects):
        assert url == "https://api.astorias.ai/trustedrouter/v1/models"
        assert extra_headers == {"Authorization": "Bearer synthetic-secret"}
        assert follow_redirects is False
        return catalog()

    monkeypatch.setenv("ASTORIAS_API_KEY", "synthetic-secret")
    monkeypatch.setattr(astorias, "fetch_json", fetch)
    astorias.main()
    output = capsys.readouterr().out
    for model_id in astorias.EXPECTED_MODELS:
        assert model_id in output
        assert provider_model_operator_held("astorias", model_id)
    assert provider_model_operator_held("astorias", "unexpected/new-model")
    assert "0.5" not in output and "synthetic-secret" not in output


@pytest.mark.parametrize("change", ["wrong_provider", "unpriced", "missing", "duplicate", "new", "cache_price"])
def test_catalog_drift_fails_closed(change):
    payload = catalog()
    rows = payload["data"]
    if change == "wrong_provider":
        payload["provider"]["id"] = "other"
    elif change == "unpriced":
        rows[0]["pricing"]["input"] = None
    elif change == "missing":
        rows.pop()
    elif change == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif change == "new":
        rows[0]["id"] = "other/untested"
    else:
        rows[0]["pricing"]["cached_input"] = "3"
    with pytest.raises((RuntimeError, ValueError)):
        astorias.qualify_catalog(payload)
