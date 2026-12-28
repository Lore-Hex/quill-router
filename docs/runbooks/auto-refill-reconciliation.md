# Auto-refill requires reconciliation

A workspace with a pending Stripe PaymentIntent must not be charged a second
time to recover from a missing response or webhook. `reconcile_required` is a
stop condition, not permission to generate a fresh key. Other workspaces can
continue refilling.

A refill check that meets it raises the `auto-refill/reconcile` alert
("ALERT auto-refill reconcile required"), one Sentry issue per workspace, at
most once per workspace every 15 minutes in each instance. It names the
workspace and the settlement that triggered the check
(`trigger_authorization_id`), which may be later than the unresolved charge:
start from the workspace's claim below, which holds the Stripe key. The alert
repeats while settles keep triggering checks; the outbox drain retries each
check up to its attempt limit and then dead-letters it, and the per-settle
and follow-up checks retry a few times or not at all, so a quiet workspace can
go quiet here while its claim is still unresolved.

1. Start from the authenticated billing workspace. Use a point read of
   `tr_entities` at `(refill_claim, workspace_id)`. The claim contains the
   Stripe idempotency key, the first dispatch time, and whether the create
   response was received. A legacy pending intent may not have a claim.
2. Inspect Stripe's request log for that key and its PaymentIntent. Match
   customer, workspace metadata, currency, amount, and (for new intents)
   `refill_attempt_key`. Distinguish successful, failed, processing, and
   unknown outcomes. An empty search is not proof of failure.
3. For a terminal intent, inspect the corresponding signed webhook delivery
   and ledger event. Redeliver the **original event** through Stripe's normal
   procedure if necessary. The existing ledger event ID deduplicates credit;
   the matching attempt key updates the pending claim. Never create a
   replacement payment as a diagnostic.
4. Escalate ambiguous, mismatched, or pre-claim records to billing operations;
   do not delete claims, edit balances, or replay expired keys. The automated
   path can retry an ambiguous create only with the same parameters and key
   within 23 hours of the first dispatch. See [Stripe's idempotency contract](https://docs.stripe.com/api/idempotent_requests).
