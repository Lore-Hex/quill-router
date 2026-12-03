# Notices sender authorization

`infra/ses_notices.tf` configures the verified notices identity, DNS and
configuration set. That does not authorize the existing send-only IAM user.
The separate operator-managed policy below is required as well.

On October 18, 2026, the retirement preview failed with SES `AccessDenied`:
`trustedrouter-ses-sender` could send sign-in mail and operational alerts,
but not mail from `notices.trustedrouter.com`. DKIM, identity verification,
and custom MAIL FROM were already successful. The narrowly scoped policy
was applied and IAM evaluation changed from denied to allowed for the exact
sender and configuration set. Alternate From addresses remained denied.

## Repair

Use an authorized AWS operator in account `330422590279`, not the GCP ops
identity or the GitHub deploy role. The latter intentionally lacks IAM-user
policy writes. Do not broaden CI permissions merely to manage this policy.

```bash
aws sts get-caller-identity
aws sesv2 get-email-identity --region us-east-1 \
  --email-identity notices.trustedrouter.com
aws iam put-user-policy --user-name trustedrouter-ses-sender \
  --policy-name TrustedRouterSesNoticesSendOnly \
  --policy-document file://scripts/ops/policies/ses-notices-sender.json
```

Do not replace `TrustedRouterSesSendOnly`: it owns sign-in and alert mail.
The notices policy grants only `ses:SendEmail`, only the notices identity and
configuration set, and only `notices@notices.trustedrouter.com` as the From
address. It does not grant raw-email sending or wildcard sender permissions.

## Verify

Read the policy back and compare it to the checked-in JSON. Simulate
`ses:SendEmail` for both exact resource ARNs with the `ses:FromAddress` context
set to `notices@notices.trustedrouter.com`. Both resource decisions must be
allowed. Repeat with `anything@notices.trustedrouter.com`; both must be denied.

Check the next application `email_send.accepted` event for profile `notices`.
IAM simulation proves authorization, not delivery. Leave retirement notices
in preview mode until the separately reviewed customer rollout. A failed
preview consumes that day's deduplication marker; do not delete production
markers or send to customers merely to test the permission repair. An
operator-only canary or the next day's preview can establish actual delivery.

Preserve account and application suppression, TLS requirements, feedback
destinations, custom MAIL FROM failure behavior, and all alert thresholds.

## Auth and account senders

`infra/ses_auth.tf` configures two more sending subdomains the same way:
`auth.trustedrouter.com` (verification codes and address-in-use notices,
profile `auth`) and `account.trustedrouter.com` (the rest of the default
profile's mail). The send-only user needs one more policy for each, of the
same shape as the notices policy:

```bash
aws iam put-user-policy --user-name trustedrouter-ses-sender \
  --policy-name TrustedRouterSesAuthSendOnly \
  --policy-document file://scripts/ops/policies/ses-auth-sender.json
aws iam put-user-policy --user-name trustedrouter-ses-sender \
  --policy-name TrustedRouterSesAccountSendOnly \
  --policy-document file://scripts/ops/policies/ses-account-sender.json
```

Apply both, and confirm that `aws sesv2 get-email-identity` reports DKIM
`SUCCESS` and MAIL FROM `SUCCESS` for both identities, before the application
release that sends from them. Without them SES refuses every send from these
addresses (`AccessDenied`, or `MessageRejected` while an identity is
unverified), verification codes included.

SES stopped checking `auth.trustedrouter.com` after its first 72 hours, when
its records did not exist yet. Terraform restarts the MAIL FROM check by
writing the setting again after the records exist. DKIM has no such call:
after the records exist, choose Retry for DKIM on the identity in the SES
console (us-east-1), then compare the identity's DKIM tokens with the
`_domainkey` records Terraform published.

Verify each policy the way the notices policy is verified: simulate
`ses:SendEmail` for the identity and configuration set ARNs with
`ses:FromAddress` set to the policy's address (allowed), and to another
address at the same subdomain (denied).

Keep the bare-domain statement (`SendTransactionalEmail`) in
`TrustedRouterSesSendOnly` until the release has served for a week and no
rollback to the bare-domain sender is planned; then remove that one statement
and keep `SendOperationalAlerts`. A user's inline policies share a limit of
2,048 characters, not counting whitespace; the four documents together use
about 1,700.
