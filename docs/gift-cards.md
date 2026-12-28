# TrustedRouter gift cards

A $25 code adds $25 to the recipient's existing workspace credit balance.
It is not a fixed token count. Ordinary credit and transfer rules apply.
The buyer pays the standard card processing fee on top of the gift.
Only the buyer needs Level 4 identity verification and a saved card or
Stripe Link payment method attached to their workspace's Stripe customer.
The gift itself is paid by card at checkout. The five daily checkout attempts
reset at 00:00 UTC. Rejected prerequisites do not consume a daily attempt.
A signed-in recipient uses a workspace they own.

## Listing a gift

Use `GET /gift-cards/catalog.json` on the issuing TrustedRouter domain.
List only the returned products while `sales_enabled` is true. Key by
`sku`; display `face_usd` in credits, and `fee_cents` and `total_cents`
as USD cents. Link to `url` for the public description or `purchase_url`
for checkout. Refresh before quoting a price. The console confirms the
current total before payment. The feed is public and contains no codes.

This is a referral integration, not a bulk issuance API. Checkout, code
retrieval and redemption stay on TrustedRouter. Send only the copied
code privately to the recipient, along with the catalog's `redeem_url`.
Never put a code in a link, analytics, logs or support tickets.

## Launch and operations

1. Confirm Stripe's approval for this gift card product, including ordinary
   credit transfers, before enabling sales. Check the
   [restricted business rules](https://stripe.com/legal/restricted-businesses).
2. Use a single issuing GCP credit ledger. Route checkout, redemption and
   Stripe events to that ledger. Identity federation does not replicate
   outstanding gifts. Keep every issuing control replica on the same
   environment, project, instance, database and keyring.
3. Bind `TR_GIFT_CARD_SECRET` to a numbered version of
   `trustedrouter-gift-card-keyring` on control only through the reviewed
   release configuration. Use a dedicated random 32-byte secret encoded as 64
   lowercase hex characters. Never reuse a Stripe key. Keep the keyring
   backed up in the secret manager. Never supply it to the public surface.
4. Check checkout, purchase history, copy, concurrent redemption, payment
   review, refund and dispute reconciliation with Stripe test credentials
   on an isolated test ledger. A successful redirect is not proof of payment.
5. Set `TR_GIFT_CARD_SALES_ENABLED=true` on issuing control first and public
   last. To stop sales, unset it on both and retain the keyring, Stripe
   configuration and webhook. Paid gifts and already-open checkouts can
   still complete. To rotate, first deploy the new key **last** in the
   comma-separated keyring everywhere. Once all replicas can read both,
   move the new key to the front. Keep earlier keys for outstanding orders.

Stripe's PaymentIntent records the order. Search Stripe by
`metadata['gift_workspace']` for buyer support; this is deliberately not
a top-up to the buyer. The recipient ledger claims `gift_card:<payment_intent_id>`
atomically with the credit. A payment dispute or refund follows that
payment to the recipient's ledger. A gift does not confer the buyer's
identity verification, lifetime funding or trust level.
