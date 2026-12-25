"""Where a buyer lands after a hosted checkout, for every rail and every caller."""

from __future__ import annotations

from urllib.parse import urlencode

CREDITS_PATH = "/console/credits"
PAYPAL_CAPTURE_PATH = f"{CREDITS_PATH}/paypal/capture"

# The buyer returns before the money has settled: the page must not say that the
# payment succeeded, because a bank debit can still fail days later. With "auto"
# the buyer picks the method on Stripe's page, so it is not known here.
_SETTLES_LATER = frozenset({"adyen", "ach", "bank", "us_bank_account"})


def default_checkout_returns(
    origin: str, *, payment_method: str, workspace_id: str
) -> tuple[str, str]:
    """The (success, cancel) addresses of a checkout whose caller named none.

    PayPal's success page is the one that captures the approved order: without it
    the buyer is never charged or credited. It carries the workspace that started
    the checkout, because the browser may have another one selected on return.
    """
    credits_page = f"{origin}{CREDITS_PATH}"
    cancel = f"{credits_page}?checkout=cancel"
    if payment_method == "paypal":
        query = urlencode({"workspace": workspace_id})
        return f"{origin}{PAYPAL_CAPTURE_PATH}?{query}", cancel
    outcome = "processing" if payment_method in _SETTLES_LATER else "success"
    return f"{credits_page}?checkout={outcome}", cancel
