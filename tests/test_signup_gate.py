from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trusted_router.signup_gate import (
    GITHUB_STARTER_CREDIT_MIN_ACCOUNT_AGE,
    STARTER_CREDIT_ACCOUNTS_PER_DOMAIN,
    github_account_old_enough,
    starter_credit_domain_limit,
    starter_credit_for_email,
)

NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC)


def _iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_github_account_age_boundary() -> None:
    assert GITHUB_STARTER_CREDIT_MIN_ACCOUNT_AGE == timedelta(days=30)
    exactly = NOW - GITHUB_STARTER_CREDIT_MIN_ACCOUNT_AGE
    assert github_account_old_enough(_iso(exactly), now=NOW)
    assert not github_account_old_enough(_iso(exactly + timedelta(seconds=1)), now=NOW)
    assert github_account_old_enough("2011-01-25T18:44:36Z", now=NOW)
    assert github_account_old_enough("2011-01-25T18:44:36+00:00", now=NOW)


@pytest.mark.parametrize("created_at", [
    None,
    "",
    "not-a-date",
    "2011-01-25T18:44:36",  # no timezone
    "2026-10-15T00:00:00Z",  # in the future
])
def test_github_account_of_unknown_or_impossible_age_is_not_old_enough(created_at: str | None) -> None:
    assert not github_account_old_enough(created_at, now=NOW)


@pytest.mark.parametrize(("email", "credit"), [
    ("real@example.com", 300_000),
    ("real@gmail.com", 300_000),
    ("farm@hotmail.com", 0),
    ("farm@HotMail.co.uk", 0),
    ("farm@nothotmail.com", 300_000),
    ("farm@outlook.com", 0),
    ("farm@OUTLOOK.fr", 0),
    ("farm@notoutlook.com", 300_000),
    ("farm@gmx.com", 0),
    ("farm@GMX.com", 0),
    ("farm@notgmx.com", 300_000),
    ("real@gmx.ai", 300_000),
    ("real@gmx.example.com", 300_000),
    # Match the final domain label, including on subdomains.
    ("real@Example.COM", 300_000),
    ("real@sub.example.com", 300_000),
    ("real@example.com.", 300_000),
    ("real@example.ai", 300_000),
    ("real@sub.Example.AI.", 300_000),
    ("farm@outlook.ai", 0),
    # Every other ending qualifies too.
    ("real@proton.me", 300_000),
    ("real@example.co.uk", 300_000),
    ("real@example.org", 300_000),
    ("real@Example.IO.", 300_000),
    ("real@example.dev", 300_000),
    ("real@example.edu", 300_000),
    ("real@example.com.br", 300_000),
    # The mail providers that were farmed stay out on their other endings.
    ("farm@hotmail.de", 0),
    ("farm@GMX.de", 0),
    ("farm@gmx.net", 0),
    ("farm@gmx.co.uk", 0),
    ("real@notgmx.net", 300_000),
    # A subdomain does not qualify: one registered name has unlimited of them.
    ("farm@a.example.xyz", 0),
    ("farm@a.example.co.uk", 0),
    ("farm@co.example.io", 0),
    ("farm@example.co.xyz", 0),
    ("real@example.ai.org", 0),
    # Not an address on a domain.
    ("real@.io", 0),
    ("real@example..io", 0),
    ("real@exampleai", 0),
    ("real@examplecom", 0),
    ("real@", 0),
    ("not-an-email", 0),
    ("example.io", 0),
])
def test_starter_credit_for_email(email: str, credit: int) -> None:
    assert starter_credit_for_email(email, 300_000) == credit


@pytest.mark.parametrize(("email", "limit"), [
    # No one who had uncapped credit on these paths loses it.
    ("a@acme.com", None),
    ("a@Acme.AI.", None),
    ("a@gmail.com", None),
    # The endings that did not qualify before are limited per domain.
    ("a@acme.io", STARTER_CREDIT_ACCOUNTS_PER_DOMAIN),
    ("a@acme.co.uk", STARTER_CREDIT_ACCOUNTS_PER_DOMAIN),
    ("a@acme.com.br", STARTER_CREDIT_ACCOUNTS_PER_DOMAIN),
    ("a@proton.me", STARTER_CREDIT_ACCOUNTS_PER_DOMAIN),
])
def test_github_and_email_domain_limit(email: str, limit: int | None) -> None:
    assert starter_credit_domain_limit(email) == limit
