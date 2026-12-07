import pytest

from scripts.pricing.providers import perceptron


@pytest.mark.parametrize("key", ["other-issuer-token", "pct-m-" + "a" * 64, "pct-short"])
def test_wrong_issuer_and_master_keys_never_leave_process(monkeypatch, key):
    monkeypatch.setenv("PERCEPTRON_API_KEY", key)
    monkeypatch.setattr("scripts.pricing.providers._direct_openai.fetch_json",
                        lambda *a, **kw: pytest.fail("network called with rejected credential"))
    with pytest.raises(RuntimeError, match="not sending credential"):
        perceptron.fetch()


def test_scoped_cloud_key_is_recognized(monkeypatch):
    key = "pct-" + "1" * 64
    monkeypatch.setenv("PERCEPTRON_API_KEY", key)
    assert perceptron.CATALOG._api_key() == key
