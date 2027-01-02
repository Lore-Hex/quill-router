from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

from trusted_router.config import Settings
from trusted_router.errors import api_error
from trusted_router.types import ErrorType

NEW_SIGNUPS_DISABLED_MESSAGE = (
    "New account creation is temporarily disabled. Existing users can still sign in."
)


def require_new_account_creation(settings: Settings) -> None:
    """Reject only a code path that is about to create a user account."""
    if not settings.new_signups_enabled:
        raise api_error(
            403,
            NEW_SIGNUPS_DISABLED_MESSAGE,
            ErrorType.FORBIDDEN,
        )


DISPOSABLE_EMAIL_MESSAGE = (
    "Accounts cannot be created with a disposable email address. "
    "Sign in with a Google or GitHub account whose primary email is permanent."
)

_DISPOSABLE_EMAIL_DOMAINS_PATH = Path(__file__).parent / "data" / "disposable_email_domains.txt"

# Domains seen in abuse that the vendored upstream list does not carry yet.
# Upstream them when convenient; keeping them here survives a list refresh.
LOCAL_DISPOSABLE_EMAIL_DOMAINS = frozenset({
    # 2026-11 stolen-PayPal top-up ring.
    "qtymail.com",
    # Mail.cx temp-mail service: its site, the domain mail.cx redirects from,
    # and the domains its web app offers. 2026-11-28 sign-up burst.
    "mail.cx",
    "uqu.me",
    "9k3r.com",
    "ddker.com",
    # 2026-12 scripted wallet accounts probing which throwaway domains the
    # verification sender mails: domains they verified, and hosts their
    # probe addresses bounced from. Exact hosts where the parent may be an
    # unrelated organisation (or.id, my.id).
    "ripelane.com",
    "hiihuu.malam.or.id",
    "tmail.unduhin.my.id",
    "voltmail.anti-spam.technology",
    "temp-mail.io",
    "tempmail.dev",
    "fakermail.com",
    "burnermail.io",
    "mailtemp.net",
    "spamgourmet.com",
    "spamgourmet.net",
    "spamgourmet.org",
    # Alias forwarders the same campaign probed. They mint unlimited
    # addresses on demand, so they are treated as disposable too: new
    # accounts, verification codes and PayPal top-ups refuse them. Each
    # service's shared alias domains are listed (addy.io, SimpleLogin, 33mail).
    "addy.io",
    "anonaddy.com",
    "anonaddy.me",
    "simplelogin.co",
    "simplelogin.com",
    "simplelogin.fr",
    "aleeas.com",
    "slmail.me",
    "silomails.com",
    "8alias.com",
    "8shield.net",
    "dralias.com",
    "33mail.com",
})


@cache
def disposable_email_domains() -> frozenset[str]:
    """The vendored upstream list plus the local additions, lowercased."""
    lines = _DISPOSABLE_EMAIL_DOMAINS_PATH.read_text(encoding="utf-8").splitlines()
    vendored = {
        line.strip().lower() for line in lines if line.strip() and not line.startswith("#")
    }
    return frozenset(vendored | LOCAL_DISPOSABLE_EMAIL_DOMAINS)


def is_disposable_email(email: str | None) -> bool:
    """Whether the address is at a disposable domain or a subdomain of one."""
    if not email or "@" not in email:
        return False
    domain = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    labels = domain.split(".")
    blocked = disposable_email_domains()
    # foo.example.com checks foo.example.com and example.com, never bare "com".
    return any(".".join(labels[i:]) in blocked for i in range(len(labels) - 1))


def require_non_disposable_email(email: str | None) -> None:
    """Reject a code path that is about to create an account for this address.

    Returning users are untouched: callers invoke this only on the branch that
    creates a user, next to ``require_new_account_creation``.
    """
    if is_disposable_email(email):
        raise api_error(403, DISPOSABLE_EMAIL_MESSAGE, ErrorType.FORBIDDEN)


DISPOSABLE_EMAIL_BILLING_MESSAGE = (
    "Billing is not available for accounts with a disposable email address. "
    "Sign in with a Google or GitHub account whose primary email is permanent."
)
# The ``checkout_guard`` code on the refusal, so the console can show the
# message on its credits page instead of a generic "unavailable" line.
CHECKOUT_GUARD_DISPOSABLE_EMAIL = "billing_disposable_email"


def require_non_disposable_billing_email(email: str | None) -> None:
    """Refuse billing for an account whose email is at a disposable domain.

    Called before any payment provider is contacted (Stripe Checkout, Stripe
    payment-method setup, PayPal, Adyen), so a refused account leaves no
    customer, session or order behind. Unlike ``require_non_disposable_email``
    this applies to existing accounts too: some predate the domain list.
    """
    if is_disposable_email(email):
        raise api_error(
            403,
            DISPOSABLE_EMAIL_BILLING_MESSAGE,
            ErrorType.FORBIDDEN,
            extra={"checkout_guard": CHECKOUT_GUARD_DISPOSABLE_EMAIL},
        )


WALLET_SIGNUPS_DISABLED_MESSAGE = (
    "New accounts cannot be created with a wallet. Sign in with Google or GitHub. "
    "Wallets that already have an account can still sign in."
)


def wallet_account_creation_allowed(settings: Settings) -> bool:
    return settings.new_signups_enabled and settings.wallet_signup_enabled


def require_wallet_account_creation(settings: Settings) -> None:
    """Reject a code path that is about to create an account for a wallet."""
    require_new_account_creation(settings)
    if not settings.wallet_signup_enabled:
        raise api_error(
            403,
            WALLET_SIGNUPS_DISABLED_MESSAGE,
            ErrorType.FORBIDDEN,
        )


# GMX is one mail provider with a domain per country. gmx.com was excluded after
# scripted GitHub sign-ups on 2026-12-20; the rest are the same mailboxes.
GMX_DOMAINS = frozenset({
    "gmx.com", "gmx.net", "gmx.de", "gmx.at", "gmx.ch", "gmx.li", "gmx.eu", "gmx.fr", "gmx.es",
    "gmx.it", "gmx.pt", "gmx.co.uk", "gmx.us", "gmx.org", "gmx.info", "gmx.biz",
})

# Addresses with these endings have had starter credit since before the
# per-domain limit below covered GitHub and email sign-ups.
ORIGINAL_STARTER_CREDIT_ENDINGS = (".com", ".ai")

# Second levels that country registries sell names under, as in acme.co.uk.
COUNTRY_SECOND_LEVELS = frozenset({
    "ac", "co", "com", "edu", "go", "gob", "gov", "ind", "ltd", "ne", "net", "or", "org", "plc", "sch",
})


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower().rstrip(".")


def _is_registered_name(domain: str) -> bool:
    """Whether a domain is a name someone registered (acme.io, acme.co.uk), not
    a subdomain of one. The per-domain limit counts whole domains, and one
    registered name has unlimited free subdomains."""
    labels = domain.split(".")
    if not all(labels):
        return False
    if len(labels) == 3:
        return len(labels[2]) == 2 and labels[1] in COUNTRY_SECOND_LEVELS
    return len(labels) == 2


def starter_credit_for_email(email: str, starter_credit_microdollars: int) -> int:
    """Starter credit a new account with this address receives.

    Any domain ending qualifies: a company on ``.io``, ``.dev`` or ``.co.uk``
    gets the same test credit as one on ``.com``. Hotmail and Outlook remain
    excluded after the 2026-10-14 starter-credit farming waves, and GMX after
    scripted GitHub sign-ups on 2026-12-20. These addresses can still create
    accounts and pay. So can addresses on a subdomain, which qualify only on
    ``.com`` and ``.ai``. How many accounts on one domain are funded is limited
    separately, by ``google_starter_credit_domain_limit`` and
    ``starter_credit_domain_limit`` below.
    """
    domain = _domain(email)
    if "@" not in email:
        return 0
    if not domain.endswith(ORIGINAL_STARTER_CREDIT_ENDINGS) and not _is_registered_name(domain):
        return 0
    if domain in GMX_DOMAINS or domain.startswith(("hotmail.", "outlook.")):
        return 0
    return starter_credit_microdollars


# Google sign-ups on these consumer domains always receive starter credit.
GOOGLE_UNCAPPED_STARTER_CREDIT_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

# Google sign-ups on any other domain (a Google Workspace or a non-Google
# address registered as a Google account) receive starter credit only for the
# first this-many accounts on that domain. One Workspace domain mints unlimited
# verified addresses: the 2026-11-12 wave created 50 on one domain in an hour.
STARTER_CREDIT_ACCOUNTS_PER_DOMAIN = 3


def google_starter_credit_domain_limit(email: str) -> int | None:
    """Per-domain starter-credit limit for a Google sign-up, None for uncapped."""
    domain = email.rsplit("@", 1)[-1].strip().lower()
    if domain in GOOGLE_UNCAPPED_STARTER_CREDIT_DOMAINS:
        return None
    return STARTER_CREDIT_ACCOUNTS_PER_DOMAIN


def starter_credit_domain_limit(email: str) -> int | None:
    """Per-domain starter-credit limit for a GitHub or email sign-up.

    Throwaway mail services sit on cheap domains outside ``.com``, so every
    other ending has the limit Google sign-ups have. ``.com`` and ``.ai``
    addresses keep the uncapped credit they already had on these paths.
    """
    if _domain(email).endswith(ORIGINAL_STARTER_CREDIT_ENDINGS):
        return None
    return STARTER_CREDIT_ACCOUNTS_PER_DOMAIN


# A GitHub account younger than this receives no starter credit.
GITHUB_STARTER_CREDIT_MIN_ACCOUNT_AGE = timedelta(days=30)


def github_account_old_enough(created_at: str | None, *, now: datetime | None = None) -> bool:
    """Whether a GitHub account created at `created_at` may receive starter credit.

    A missing, unparseable or timezone-less creation time is not old enough.
    """
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    return (now or datetime.now(UTC)) - created >= GITHUB_STARTER_CREDIT_MIN_ACCOUNT_AGE
