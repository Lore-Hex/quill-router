# SES reputation response

TrustedRouter sends transactional mail only. It does not have a bulk or
campaign-mail path. Do not add one or raise outbound volume while either the
seven-day hard-bounce rate is at or above 2% or the complaint rate is at or
above 0.1%.

## Sending classes

| Class | Sender profile | Purpose |
| --- | --- | --- |
| `email_verification` | `auth` | User-requested email verification |
| `email_in_use_notice` | `auth` | Sent instead of a code when the address belongs to another account |
| `budget_alert` | `alerts` | Workspace spend alert |
| `support_inquiry` | `default` | First-party support form to the support inbox |
| `partner_inquiry` | `default` | First-party partner form to the operator inbox |
| `activation_10m` | `default` | Optional first-call reminder; reputation brake keeps this disabled |
| `activation_24h` | `default` | Optional first-call reminder; reputation brake keeps this disabled |

No profile sends from the bare domain. The `default` profile sends as
`hello@account.trustedrouter.com` through the `trustedrouter-account`
configuration set, with a Reply-To of the support inbox when the message has
none of its own. The `auth` profile sends verification codes and
address-in-use notices, the only mail addressed to whatever a requester typed,
as `verify@auth.trustedrouter.com` through `trustedrouter-auth`, so their
bounces are measured and suppressed apart from account mail. Both are managed
in Terraform (`infra/ses_auth.tf`) like notices, and like `alerts`, an `auth`
message never falls back to another sender.

The `alerts` profile sends as `alerts@alerts.trustedrouter.com` through the
`trustedrouter-alerts` configuration set. It has Easy DKIM, a custom MAIL FROM
domain that rejects on MX failure, DMARC quarantine, required TLS, and separate
reputation metrics. Account-level SES reputation is still shared across sender
identities in the AWS account.

The `notices` profile sends customer product notices (route retirements) as
`notices@notices.trustedrouter.com` through the `trustedrouter-notices`
configuration set. Its identity, DKIM, custom MAIL FROM
(`mail.notices.trustedrouter.com`), strict DMARC and configuration set are
managed in Terraform (`infra/ses_notices.tf`). Like `alerts`, a notice never
falls back to another sender.

Every send carries privacy-safe SES message tags for `mail_class`,
`sender_profile`, `acquisition_source`, `acquisition_medium`, and
`acquisition_campaign`. Missing attribution is `unknown`. Raw recipient
addresses and message content must never be added to logs or metric tags.

## Immediate response

1. Confirm the account and every configuration set suppress `BOUNCE` and
   `COMPLAINT` recipients.
2. Keep reputation metrics enabled on every configuration set in use
   (`trustedrouter-account`, `trustedrouter-auth`, `trustedrouter-alerts`,
   `trustedrouter-notices`).
3. Do not delete a suppression entry unless the recipient has independently
   confirmed control of the address and requested another send.
   SES adds permanently bouncing and complaining recipients to the
   account-wide suppression list itself (item 1). The SNS webhook writes only
   the local Spanner block, before the notification is acknowledged; it never
   writes the SES list, and the sending identity has no permission to.
4. Group `email_send.accepted` and `ses_feedback.received` by mail class and
   acquisition source in Axiom. Correlate on `ses_message_id` and count unique
   message IDs or feedback IDs, not raw webhook deliveries: SNS retries are
   normal and must not inflate reputation-event totals.
5. Pause the offending acquisition source or mail class if it exceeds the
   recovery thresholds. Authentication and billing behavior must continue even
   when best-effort alert email is paused.
6. Keep `TR_ACTIVATION_REMINDER_INTERVAL_SECONDS=0` in every production region
   until the recovery gate below has passed. A delayed complaint can arrive
   after the brake; use `ses_message_id` to compare it with the original send
   time before concluding that mail resumed.

AWS documents account-level suppression and automated configuration-set
pausing here:

- https://docs.aws.amazon.com/ses/latest/dg/sending-email-suppression-list.html
- https://docs.aws.amazon.com/ses/latest/dg/monitoring-sender-reputation-pausing.html

## Recovery gate

Do not scale outbound volume until all of these are true:

- seven complete days below 2% hard bounces;
- seven complete days below 0.1% complaints;
- no unexplained or unclassified feedback events;
- DKIM and custom MAIL FROM remain `SUCCESS` for every sending domain;
- the suppression webhook is receiving and classifying test events.

At low volume, percentages are noisy. Report both the numerator and denominator
and do not describe one event in a tiny sample as a stable rate.
