# Morph privileged Kimi

`morph/kimi-k3.1-pro-abliterated` is not the standard Kimi model.
Its native SKU is `morph-kimik3-abliterated`. The global catalog, managed
credential and BYOK paths are held. An entry in the authenticated provider
catalog or a price quote does not qualify it for customer traffic.

## Eligibility

1. Obtain approval for a specific customer's organization, work domain and
   use case. Keep customer identities and credentials out of Git and CI logs.
2. Bind the approval to one local TR API key ID, its creator user ID, its
   workspace ID and the exact approved organization domain. The operator-only
   `TR_MORPH_PRIVILEGED_APPROVALS` mapping contains no provider key. An empty
   mapping denies all. Never populate it from client metadata or DNS alone.
3. At authorization, require the creator to still be an active workspace
   member with a verified email on that domain, a verified phone, approved
   identity and the minimum lifetime top-up on **that user's** account.
   Neither the owner's verification nor a federated account shadow suffices.

## Before activation

The eligibility check is implemented; customer-specific credential routing
is not yet active. Even an eligible caller cannot use the shared prepaid
credential or a customer-editable BYOK configuration. Do not remove the
catalog hold to enable the first customer.

Provision the separately issued Morph key in the approved secret store. Bind
the exact native SKU and customer to that credential in the serving gateway.
Require the normal authenticated authorization path, including on retries;
never admit this SKU via an unscoped snapshot, auto route or fallback.
Check that revocation, a missing key, and an account or domain change deny
without an upstream invocation. Do not send verification records to Morph.
Only activate after CI, guarded deployment and a customer-scoped synthetic
verify the exact route, credential isolation, usage and billing.
