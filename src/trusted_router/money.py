from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation

MICRODOLLARS_PER_DOLLAR = 1_000_000
MICRODOLLARS_PER_CENT = 10_000
TOKENS_PER_MILLION = 1_000_000
MIN_MICRODOLLARS = -(2**63)
MAX_MICRODOLLARS = 2**63 - 1

# Key budgets are stored as signed INT64 microdollars in both production stores.
MAX_KEY_LIMIT_DOLLARS = Decimal("9223372036854.775807")

# Starter credit granted exactly once with a newly created email/social OAuth account.
# Wallet-only accounts start at zero. Keep this integer-only so signup never
# introduces float rounding into the credit ledger. Settings'
# signup_trial_credit_microdollars defaults to this; no deploy overrides it.
DEFAULT_SIGNUP_CREDIT_MICRODOLLARS = 3 * MICRODOLLARS_PER_CENT
# The most this grant has ever been. Balances granted before a cut keep their
# amount, so code asking "is this only free credit?" compares with this one.
# Raise it with the grant; never lower it.
MAX_SIGNUP_CREDIT_EVER_MICRODOLLARS = 30 * MICRODOLLARS_PER_CENT

# Checkout credit ceiling; Stripe also caps the total INCLUDING processing fees.
MAX_CHECKOUT_DOLLARS = 10_000
MAX_CHECKOUT_MICRODOLLARS = MAX_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR

# PayPal's fixed per-transaction fee makes smaller top-ups uneconomical.
MIN_PAYPAL_CHECKOUT_DOLLARS = 20
MIN_PAYPAL_CHECKOUT_MICRODOLLARS = MIN_PAYPAL_CHECKOUT_DOLLARS * MICRODOLLARS_PER_DOLLAR

VERIFICATION_MIN_LIFETIME_TOPUP_MICRODOLLARS = 25 * MICRODOLLARS_PER_DOLLAR
VERIFF_ATTEMPT_FEE_MICRODOLLARS = 5 * MICRODOLLARS_PER_DOLLAR


class AutoRefillSettingsError(ValueError):
    """An auto-refill configuration that would charge the saved card badly."""


def check_auto_refill_settings(
    *,
    enabled: bool,
    threshold_microdollars: int,
    amount_microdollars: int,
) -> None:
    """Refuse an enabled auto-refill whose threshold is not below its amount.

    Auto-refill charges whenever a settle leaves the balance below the
    threshold. A refill no larger than the threshold lifts the balance only a
    little above it, so a $500 threshold with a $5 amount charges the card
    again after every $5 of usage, each time with its own processing fee.
    Disabling is always allowed, whatever the stored numbers, so a workspace
    saved before this rule can still switch auto-refill off. Every writer of
    these settings calls this, the console form and each store alike.
    """
    if enabled and threshold_microdollars >= amount_microdollars:
        raise AutoRefillSettingsError(
            "The auto-refill threshold must be below the refill amount"
        )


# Movement kinds whose guarded debits may remember a refusal
# (``Store.debit_workspace_guarded(..., remember_refusal=True)``). A remembered
# refusal is a marker in the once-only namespace that payments, grants and
# transfers share, and payment reconciliation reads a marker under one of a
# payment's evidence ids (``stripe_checkout:...``, ``paypal_capture:...``,
# ``x402:...``, a Stripe event id) as "credited". No payment, grant or
# transfer forms an id that starts with a kind listed here and a colon. Add a
# kind only if that holds for it too.
REMEMBERED_REFUSAL_KINDS: frozenset[str] = frozenset({"auction_hold"})


def require_remembered_refusal_id(event_id: str, kind: str) -> None:
    """Check the kind and event id of a guarded debit that may remember a refusal.

    ``kind`` must be one of ``REMEMBERED_REFUSAL_KINDS`` and ``event_id`` must
    be ``<kind>:`` followed by at least one character. The kind is judged
    first. Together the two rules keep remembered refusals inside id families
    that no payment evidence uses.
    """
    if kind not in REMEMBERED_REFUSAL_KINDS:
        raise ValueError("kind_cannot_remember_refusal")
    prefix = f"{kind}:"
    if not event_id.startswith(prefix) or len(event_id) == len(prefix):
        raise ValueError("event_id_must_start_with_kind")


def money_pair(name: str, microdollars: int) -> dict[str, object]:
    """Return both the float-dollar field and the integer-microdollars field
    for a money value, so response shapes don't have to repeat the conversion.
    """
    return {
        name: microdollars_to_float(microdollars),
        f"{name}_microdollars": microdollars,
    }


def microdollars_to_decimal(microdollars: int) -> str:
    sign = "-" if microdollars < 0 else ""
    value = abs(int(microdollars))
    whole = value // MICRODOLLARS_PER_DOLLAR
    fraction = value % MICRODOLLARS_PER_DOLLAR
    if fraction == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{fraction:06d}".rstrip("0")


def microdollars_per_million_tokens_to_token_decimal(microdollars: int) -> str:
    sign = "-" if microdollars < 0 else ""
    value = abs(int(microdollars))
    denominator = MICRODOLLARS_PER_DOLLAR * TOKENS_PER_MILLION
    whole = value // denominator
    fraction = value % denominator
    if fraction == 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{fraction:012d}".rstrip("0")


def token_cost_microdollars(tokens: int, microdollars_per_million_tokens: int) -> int:
    raw = int(tokens) * int(microdollars_per_million_tokens)
    if raw <= 0:
        return 0
    return (raw + TOKENS_PER_MILLION // 2) // TOKENS_PER_MILLION


def microdollars_to_float(microdollars: int) -> float:
    # Compatibility only. Ledger math and dashboard rendering use integers.
    return float(microdollars) / MICRODOLLARS_PER_DOLLAR


def dollars_to_microdollars(value: object) -> int:
    try:
        decimal = Decimal(str(value))
        if not decimal.is_finite():
            raise ValueError("dollar amount must be finite")
        # Reject huge exponents before multiplication or conversion to a Python
        # int. This coarse guard leaves all values that can round into int64
        # untouched, including the half-microdollar boundary on either side.
        if decimal.copy_abs() >= Decimal("1e13"):
            raise ValueError("dollar amount must fit in signed int64 microdollars")
        rounded = (decimal * MICRODOLLARS_PER_DOLLAR).to_integral_value(rounding=ROUND_HALF_UP)
        if not MIN_MICRODOLLARS <= rounded <= MAX_MICRODOLLARS:
            raise ValueError("dollar amount must fit in signed int64 microdollars")
        return int(rounded)
    except (DecimalException, OverflowError) as exc:
        raise ValueError("invalid dollar amount") from exc


def key_limit_dollars(value: object) -> Decimal:
    """Validate before comparison, rounding, or conversion to a storage integer."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("must be a dollar amount") from exc
    if not amount.is_finite():
        raise ValueError("must be a finite dollar amount")
    if amount < 0:
        raise ValueError("must be non-negative")
    if amount > MAX_KEY_LIMIT_DOLLARS:
        raise ValueError(f"must be at most {MAX_KEY_LIMIT_DOLLARS} dollars")
    return amount


def format_money_display(microdollars: int) -> str:
    """Render microdollars as a "$1.23" / "-$0.04" display string, always
    showing two decimal places. Used by balance and limit surfaces in the
    console UI where columns benefit from aligned ".00" padding."""
    cents = int(round(microdollars / MICRODOLLARS_PER_CENT))
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100}.{cents % 100:02d}"


# The one public phrase for the signup grant (DEFAULT_SIGNUP_CREDIT_MICRODOLLARS:
# eligible new email/social signups, first workspace only, Credits routes
# only). It names the credit without its amount: #435 keeps the grant amount
# out of public pages (tests/test_public_revenue_pages.py). To state the
# amount, use STARTER_CREDIT_AMOUNT_OFFER here and relax that test.
STARTER_CREDIT_AMOUNT_OFFER = f"{format_money_display(DEFAULT_SIGNUP_CREDIT_MICRODOLLARS)} of free starter credit"
STARTER_CREDIT_OFFER = "free starter credit"


def format_money_precise(microdollars: int) -> str:
    """Render microdollars preserving sub-cent precision when present.
    The activity log uses this so a 1-microdollar generation shows as
    "$0.000001" rather than rounding to "$0.00" and lying."""
    decimal = microdollars_to_decimal(microdollars)
    if decimal.startswith("-"):
        body = decimal[1:]
        return f"-${body}.00" if "." not in body else f"-${body}"
    return f"${decimal}.00" if "." not in decimal else f"${decimal}"


def dollars_to_cents(value: object) -> int:
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid dollar amount") from exc
    if not decimal.is_finite():
        raise ValueError("invalid dollar amount")
    return int((decimal * 100).to_integral_value(rounding=ROUND_HALF_UP))
