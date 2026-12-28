from email.message import Message

import pytest

from scripts.deploy.verify_pelikan import has_one_year_public_cache


@pytest.mark.parametrize("fields", [
    ("public,max-age=31536000",),
    ("max-age=31536000, immutable, public",),
    ("Public", "MAX-AGE=31536000"),
])
def test_pelikan_client_cache_lifetime(fields: tuple[str, ...]) -> None:
    headers = Message()
    for field in fields:
        headers["Cache-Control"] = field
    assert has_one_year_public_cache(headers)


@pytest.mark.parametrize("fields", [
    (),
    ("private, max-age=31536000",),
    ("max-age=31536000, immutable",),
    ("public, s-maxage=31536000",),
    ("public, max-age=300, immutable",),
    ("public, max-age=31536000", "max-age=31536000"),
    ("public, max-age=31536000", "max-age=0"),
    ("public, max-age=31536000", "private"),
    ("public, max-age=31536000, no-store",),
    ("public, max-age=31536000, immutable", "no-cache"),
])
def test_pelikan_rejects_missing_short_or_conflicting_cache_policy(fields: tuple[str, ...]) -> None:
    headers = Message()
    for field in fields:
        headers["Cache-Control"] = field
    assert not has_one_year_public_cache(headers)
