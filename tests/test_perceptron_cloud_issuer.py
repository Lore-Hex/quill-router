import pytest

from scripts.pricing.providers import perceptron


@pytest.mark.parametrize("key", ["other-issuer-token", "pct-m-" + "a" * 64, "pct-short"])
def test_wrong_issuer_and_master_keys_never_leave_process(monkeypatch, key):
    monkeypatch.delenv("PERCEPTRON_CLOUD_API_KEY", raising=False)
    monkeypatch.setenv("PERCEPTRON_API_KEY", key)
    monkeypatch.setattr("scripts.pricing.providers._direct_openai.fetch_json",
                        lambda *a, **kw: pytest.fail("network called with rejected credential"))
    with pytest.raises(RuntimeError, match="not sending credential"):
        perceptron.fetch()


def test_scoped_cloud_key_is_recognized(monkeypatch):
    monkeypatch.delenv("PERCEPTRON_CLOUD_API_KEY", raising=False)
    key = "pct-" + "1" * 64
    monkeypatch.setenv("PERCEPTRON_API_KEY", key)
    assert perceptron.CATALOG._api_key() == key


def test_cloud_discovery_uses_only_the_correct_issuer(monkeypatch):
    key = "pct-" + "2" * 64
    monkeypatch.setenv("PERCEPTRON_CLOUD_API_KEY", key)
    monkeypatch.setenv("PERCEPTRON_API_KEY", "ambiguous")
    monkeypatch.setenv("PERCEPTRON_INC_API_KEY", "inc-only")
    assert perceptron.CATALOG._api_key() == key
    monkeypatch.delenv("PERCEPTRON_API_KEY")
    monkeypatch.delenv("PERCEPTRON_CLOUD_API_KEY")
    assert perceptron.CATALOG._api_key() is None
