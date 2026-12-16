## New provider: [name]

Use this template only after [Provider Operations approval](https://trustedrouter.com/providers/marketplace#after-approval).
Keep the key, private reports, raw attestations and receipts out of this public PR.

- Provider slug and public documentation:
- Added model IDs, endpoints, regions and advertised capabilities:
- Confidential endpoint IDs, immutable release references and public ZDR terms:
- Catalog, pricing source and refresh adapter:
- Related gateway changes, if needed:

## Integration checks

- [ ] This fork PR adds only the approved provider, including docs and regression tests.
- [ ] Automatic discovery and price refresh cover the inventory, including a previously unseen ID.
- [ ] The provider checker passes tiers 1-4. Sanitized commands, date and results:
- [ ] End-to-end staging calls pinned to this provider with no fallback returned the expected model, usage and cost. Streaming and other advertised capabilities were tested.
- [ ] Every confidential endpoint passed full attestation and negative tests. At least one model qualifies.
- [ ] Repository checks and required CI pass on the final commit.

## Private submission to Provider Operations

- [ ] Submitted the PR URL, final head SHA, CI link, dated results, full endpoint attestations and reproducible verifier instructions privately.
- [ ] At least two distinct frontier models independently confirmed the integration and end-to-end confidentiality of every claimed endpoint on this commit and release.
- [ ] Attached each signed TrustedRouter receipt, nonce, signing-key attestation and original review request and response bytes privately, without credentials.

Repeat the checks and both reviews after changes. Provider Operations verifies
the evidence and approves listing separately.
