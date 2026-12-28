# Confidential AI Onboarding

Provider slug: `confidential-ai`. Company: Inexorable, Inc. (US), doing business
as Confidential AI. Serving regions in its policy are the US and El Salvador;
US company jurisdiction is not a US-only residency guarantee.

## Verified September 8, 2026

The authenticated `https://api.confidential.ai/v1/models` catalog returned:

| Native model | Catalog model | State |
| --- | --- | --- |
| `deepseek-ai/DeepSeek-V4-Flash-0731` | `deepseek/deepseek-v4-flash-0731` | Inference and price verified locally |
| `MiniMaxAI/MiniMax-M3-MXFP8` | `minimax/minimax-m3` | Disabled: no published price |

DeepSeek's published USD per million tokens: input $0.20, cached input $0.018,
output $0.40. The existing customer markup and integer token ledger apply.
Cache discounts apply only to usage explicitly reported as cached by upstream.
No new billing or settlement implementation is introduced.

Both non-streaming and streaming synthetic PONG requests succeeded, including
integer usage and the final `[DONE]` event. The Go adapter's opt-in live smoke
also passed. These are local integration checks, not production rollout evidence.

## Automatic Discovery

`scripts/pricing/providers/confidential_ai.py` joins the authenticated catalog
with the named input/cached-input/output columns on the public pricing page.
Exact decimal conversion, shared price-spike guards, canaries, manifest expiry,
and discovery coverage checks remain enabled. Hardware-hour price tables are
ignored. A model on the price page alone never creates a route.

M3 remains under an explicit missing-price hold, so this reviewed gap does not
block other providers' refreshes. When its exact price is published,
the same refresh can price and canary it. Publication requires a separately
reviewed gateway identity; discovery does not add it to the attested route.
The documented Flash 0731 release maps to the public Flash price; future dated
releases do not automatically inherit that price.

Flash 1214 requires the exact native ID in the authenticated catalog and a
ready, streaming text offer in the [provider feed](https://api.confidential.ai/v1/provider/models).
Its prompt, cached prompt and completion rates come from that offer in USD
per token, not from 1017. The operator hold prevents probing or serving the
new revision before the attested gateways are qualified. Verify the dated
model and endpoint on managed, no-fallback requests before publication.
Do not redirect calls for one revision to the other.

## Privacy Boundary

The public privacy policy promises zero prompt/completion retention and no
training on customer data. Operational/billing metadata are retained. This
provider-level ZDR policy alone does not qualify a route for Confidential.

The [September audit](confidential-ai-e2e-audit-2026-09-08.md) is historical.
The [October 22 review](confidential-ai-e2e-audit-2026-10-22.md) verified the
v0.15.15 release signature and fresh TLS-bound CPU proof against release pins,
including negative workload and route tests. That version's serving allowlist
permitted mutable helper scripts through unrestricted mounts.

The [v0.23.6 gateway integration](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1153)
restricts Confidential to managed text requests on
`deepseek/deepseek-v4.1-flash-1017@confidential-ai/prepaid`. The upstream ID
must be exactly `deepseek-ai/DeepSeek-V4.1-Flash-1017`. No images, BYOK,
other model revisions or Trusted routing. To select only this endpoint, set:

```json
{"provider":{"only":["confidential-ai"],"usage":"credits","min_privacy":"confidential","data_collection":"deny","allow_fallbacks":false}}
```

The gateway verifies a nonce-bound cluster proof against reviewed trust
anchors, worker configuration, policy history and routing pins. It checks
the actual serving TLS leaf before sending the API key or request. No
ordinary HTTPS fallback. The measured guest performs GPU checks at boot;
we trust the guest and admitted privileged workloads, not the host. This
is not a per-request GPU receipt or independent enumeration of every GPU.

## Release Order

The private keyfile variable is `CONFIDENTIAL_AI_API_KEY`; never commit its value.
The enclave uses `QUILL_CONFIDENTIAL_AI_SECRET`, with logical secret name
`trustedrouter-confidential-ai-api-key`. GCP, AWS and Azure provisioning use
independent local-source copies, not cross-cloud secret reads.

1. Provision the new secret using the existing per-cloud deployment tooling.
   Grant the GCP refresher its existing narrow per-secret accessor binding.
2. Deploy the companion enclave provider-registry change across serving regions.
   Verify the configured key and local/region smoke before publishing routes.
3. Merge/deploy the control-plane change, including the refresh credential.
4. Use the pinned request above in each region. Verify the exact provider,
   model, one attempt, privacy tier, usage and billing on JSON and streaming.
   Confirm the next hourly refresh and coverage gate pass. Withdraw the
   catalog qualification before reverting to a non-attested gateway.

Do not merge the new mandatory refresh-secret coordinate before provisioning it.
Do not treat the initial test key as evidence of production capacity or SLA.

### GCP Secret Creation Bootstrap

An authenticated project IAM administrator can grant the deployment identity
only `secretmanager.secrets.create` using the dry-run-by-default helper:

```sh
bash scripts/deploy/provider_secret_creator_iam.sh
bash scripts/deploy/provider_secret_creator_iam.sh --apply
```

This creates/binds `trustedRouterProviderSecretCreator` for `tr-deploy`. It does
not grant secret reads, version writes, deletes, or IAM management. Provision a
secret container first; an administrator must grant the deployment identity
`roles/secretmanager.secretVersionAdder` and `roles/secretmanager.secretAccessor`
on that specific secret, plus accessor for the intended workload identity,
before uploading the value with the existing helper. Never grant project-wide
Secret Manager Admin to fix a provider onboarding failure. This bootstrap is
deliberately not part of the deployment workflow: deploy cannot grant itself IAM.

## Sources

- Provider artwork: the official `https://confidential.ai/icon.png`, vendored
  locally; its social card uses the shared provider-card generator.
- [API reference](https://confidential.ai/docs/inference-api/reference)
- [Pricing](https://confidential.ai/pricing)
- [Privacy policy](https://confidential.ai/legal/privacy-policy)
- [Attestation](https://confidential.ai/docs/inference-api/attestation)
