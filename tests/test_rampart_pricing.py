import pytest

from trusted_router.pricing import rampart_charge_microdollars
from trusted_router.storage import STORE


@pytest.mark.parametrize(
    ("byok", "receipt_bps", "debit"),
    [(False, 0, 1_110_000), (False, 1_200, 1_175_000),
     (True, 0, 55_000), (True, 1_200, 55_000)],
)
def test_rampart_is_additive_on_equivalent_inference(byok, receipt_bps, debit):
    assert rampart_charge_microdollars(
        1_055_000, byok=byok, receipt_total_bps=receipt_bps
    ) == debit


@pytest.mark.parametrize("byok", [False, True])
def test_rampart_never_bills_zero_usage_or_accepts_negative_input(byok):
    assert rampart_charge_microdollars(0, byok=byok) == 0
    with pytest.raises(ValueError):
        rampart_charge_microdollars(-1, byok=byok)


def test_rampart_byok_rounds_only_the_fee_to_whole_microdollars():
    assert rampart_charge_microdollars(1, byok=True) == 1
    assert rampart_charge_microdollars(10_550, byok=True) == 550
    assert rampart_charge_microdollars(1_000_000, byok=True, passthrough=True) == 55_000
    assert rampart_charge_microdollars(1_000_000, byok=False, passthrough=True) == 1_055_000


@pytest.mark.parametrize("byok", [True, False])
@pytest.mark.parametrize("include_external", [True, False])
def test_scanned_route_settles_wallet_and_key_once(client, user_headers, byok, include_external):
    if byok:
        result = client.put("/v1/byok/providers/anthropic", headers=user_headers,
                            json={"secret_ref": "env://ANTHROPIC_API_KEY", "key_hint": "****9999"})
        assert result.status_code == 201, result.text
    key = client.post("/v1/keys", headers=user_headers, json={
        "name": "scan", "limit": 10, "include_byok_in_limit": include_external,
    }).json()["data"]
    params = {
        "api_key_hash": key["hash"], "model": "anthropic/claude-haiku-4.5", "route_type": "chat.completions",
        "provider": {"usage": "byok" if byok else "credits", "only": ["anthropic"], "allow_fallbacks": False},
        "estimated_input_tokens": 1000, "max_output_tokens": 100,
    }
    wallet = STORE.credit_money[key["workspace_id"]]
    api_key = STORE.api_keys.keys[key["hash"]]
    initial = wallet.total_usage_microdollars

    def authorize(scanned, idem):
        return client.post("/v1/internal/gateway/authorize", json={
            **params, "rampart_applied": scanned, "idempotency_key": idem,
        })

    def settle(auth):
        return client.post("/v1/internal/gateway/settle", json={
            "authorization_id": auth["authorization_id"], "actual_input_tokens": 1000, "actual_output_tokens": 100,
        })

    base_auth = authorize(False, "original")
    assert base_auth.status_code == 200, base_auth.text
    assert authorize(True, "original").status_code == 409
    baseline = settle(base_auth.json()["data"])
    assert baseline.status_code == 200, baseline.text
    retail = baseline.json()["data"]["cost_microdollars"]
    assert retail > 0
    before = wallet.total_usage_microdollars
    assert before - initial == (0 if byok else retail)
    credit_used, byok_used = api_key.usage_microdollars, api_key.byok_usage_microdollars
    result = authorize(True, "scanned")
    assert result.status_code == 200, result.text
    auth = result.json()["data"]
    assert auth["rampart_fee_basis_points"] == 550
    assert auth["usage_type"] == ("BYOK" if byok else "Credits")
    debit = rampart_charge_microdollars(retail, byok=byok)
    assert wallet.reserved_microdollars == debit
    assert api_key.reserved_microdollars == debit + (retail if byok and include_external else 0)
    first = settle(auth)
    assert first.status_code == 200, first.text
    assert first.json()["data"]["cost_microdollars"] == debit
    assert settle(auth).json()["data"]["already_settled"]
    assert wallet.total_usage_microdollars - before == debit
    assert api_key.usage_microdollars - credit_used == debit
    assert api_key.byok_usage_microdollars - byok_used == (retail if byok else 0)
    unused = authorize(True, "refund").json()["data"]
    assert client.post("/v1/internal/gateway/refund", json={"authorization_id": unused["authorization_id"]}).is_success
    assert not api_key.reserved_microdollars and not wallet.reserved_microdollars
    assert wallet.total_usage_microdollars - before == debit
