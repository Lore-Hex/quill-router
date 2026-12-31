# Maple confidential inference

The managed route uses the measured Transport V2 adapter with fixed front-enclave
and dedicated-worker policy. Production activation requires qualification in
every admitted GCP, AWS and Azure gateway region; preparing a catalog or secret
does not satisfy that requirement. Release evidence and regional completion
checks are tracked in [gateway PR #624](https://github.com/Lore-Hex/quill-cloud-proxy/pull/624)
and [activation PR #2162](https://github.com/Lore-Hex/quill-router/pull/2162).
Provider slug `maple`, legal name Maple Privacy Labs Inc. Maple must never be
added to `OPENAI_COMPATIBLE_PROVIDERS`: its managed Credits adapter uses
Transport V2, not bearer-only OpenAI HTTP.

## Initial model (retired December 21, 2026)

| TR ID | Native ID | Input USD/M | Cached input USD/M | Output USD/M |
| --- | --- | ---: | ---: | ---: |
| `dealignai/deepseek-v4.1-flash-1017-uncensored` | `deepseek-v4-1-flash-1017-uncensored` | 0.65 | 0.13 | 1.45 |

The canonical ID names the author of the immutable weights in the reviewed
i02 deployment, not the inference host. It does not alias stock DeepSeek.
Maple now redirects this upstream name to another checkpoint. Keep the old
tariff for history, but do not dispatch it or alias it to the new weights.

### Trusted operator scope (reviewed December 28, 2026)

Only the three managed text routes in [gateway #1310](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1310)
qualify on their existing GCP gateways: stock 1214 (i03), uncensored 1214
(i04) and Inkling 2 Small Uncensored (i02). Each must still independently
qualify for Confidential. No Ergo, retired 1017, BYOK or future identities.

This renews [the operator review](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1308)
for that subset. The front runs on AWS Nitro under [AWS facility controls](https://aws.amazon.com/trust-center/data-center/our-controls/).
The front verifies the dedicated workers, whose physical custody remains
with their hosting operators. We rely on Maple's production signing
authority and the attested front to enforce the worker choice. We have
not independently audited the facilities or received per-request GPU proofs.
The [provider page](https://trustedrouter.com/providers/maple) showed
99.98% aggregate uptime at review, with all three routes active. Prior
pin drift and upstream retirements are reasons to keep the exact-identity,
attestation, availability and no-downgrade gates, including on fallback.

The public [Maple provider page](https://trustedrouter.com/providers/maple#maple-api)
and [model page](https://trustedrouter.com/models/benthecarman/deepseek-v4.1-flash-1214-uncensored#maple-api)
include the same copyable Chat Completions example whenever the qualified route
is published. It requires `provider.only=["maple"]`, `allow_fallbacks=false` and
`min_privacy="confidential"`, uses a TrustedRouter key rather than a Maple key,
and requests streaming token/cost usage and route metadata. It does not imply
that a regional gateway pins the downstream GPU's location.

### Historical 1017 evidence only

Precision metadata names the mixed **FP8 + FP4 experts** configuration, with
`fp8_ds_mla` KV cache. The evidence is the dedicated worker at
`76a8e5fdaa7dbade1640025829ba0bfeae7a3495` and the pinned Dealign weight config
at `c19ca5ca4eaeb79d29fdf08aea8327da95b1116a`. This is source-backed precision
metadata, not a new per-request precision receipt or a claim about stock DeepSeek.

Prices were checked against <https://maple.ai/pricing> on 2026-10-28.
The [model documentation](https://maple.ai/docs/proxy/models) advertises a
1,048,576-token shared context and image/tool/reasoning support. The first pilot
is text Chat Completions only; advertised capabilities are not live-test results.
Do not merge this checkpoint into a stock DeepSeek alias or automatically route
it through a different model. At the source revision below it uses Maple i02;
stock `deepseek-v4-1-flash` can use shared Tinfoil as well as Maple i01.

The operator instructed shipping on October 28 without waiting for an account
debit export. Charge actual reported tokens at the published rates above; do
not invent a customer credit-rounding fee or USD 0.001 minimum. The pilot offer
mentioned provider credit rounding, so actual provider-debit reconciliation
remains unverified. Complimentary credits are not a zero upstream cost. Cached
input receives the discounted rate only when reported as cached by the provider.
The manifest stores upstream cost, not retail. TR's existing 5.5% markup yields
retail USD/M rates of 0.68575 input, 0.13715 cached input and 1.52975 output.
No additional Maple-specific fixed fee or request minimum is added.

## Access and terms

Create a dedicated ordinary account at <https://app.maple.ai/> and put its
inference key in the operator keyfile as `MAPLE_API_KEY`. Share only the account
email or ID with `support@maple.ai`, never the key. The operator supplied
`MAPLE_API_KEY` after the initial check. Authenticated encrypted discovery and
JSON/SSE PONG probes passed for the requested uncensored model, with integer
usage. On October 29 separate key copies were provisioned to GCP Secret Manager
and AWS Secrets Manager (Dublin primary, Paris replica InSync), with read-back
verification. Azure bundle `8df3ba4381d74315b2d1c696e63e839d` was sealed/uploaded,
preserving all 83 prior entries and adding Maple. Azure releases must pin that
reviewed bundle (or a separately reviewed superset), attest the generated policy,
and publish the signed measurements before admitting traffic.

The dedicated account dashboard confirms Pro through November 28, 2026, with
no purchased extra credits. It does not show per-request debits or the remaining
included allowance. The operator confirmed resale permission and zero API
prompt/response retention on October 28, 2026.
The [public terms](https://maple.ai/terms), sections 3.4-3.5, describe renewal
and trial conversion; section 5.4 restricts competing services. The operator's
pilot confirmation is recorded above; do not start or renew a paid subscription.

The [privacy policy](https://maple.ai/privacy) distinguishes encrypted saved
conversations from API operational usage data. It is not, by itself, evidence
that this specific API route meets TR's strict ZDR or confidential requirements.
The candidate's scoped privacy metadata must not be deployed before the
reviewed serving path is qualified in every admitted gateway region.

Catalog admission distinguishes control-plane locations from gateway origins.
AWS deploys with native `TR_PRIMARY_REGION=eu-west-1` or `eu-west-3`, and Azure
uses `uaenorth`; catalog publication maps these to their already-qualified
namespaced gateway regions. The GCP control plane in `southamerica-east1`
publishes the qualified GCP fleet's catalog even though no gateway runs there.
These catalog-only mappings do not qualify new inference origins: authorization
still requires an explicit origin from the exact reviewed gateway allowlist.
Unknown regions, an empty qualified fleet, and stock/BYOK Maple remain excluded.

The authenticated gateway protocol also reports native region names: AWS's
parent bootstrap sends `eu-west-1`/`eu-west-3`, and Azure's measured configuration
sets `QUILL_AZURE_REGION` to `uaenorth`/`australiaeast`. Admission and routing
snapshots accept each of these exact wire names only while its corresponding
namespaced fleet is qualified. These aliases do not admit another location,
infer a missing request origin, or expand the legacy Mantle adapter. Removing a
fleet's qualification removes both names. A live AWS synthetic request exposed
this separate authorization mismatch after catalog publication was repaired.

## Encrypted path

- Backend: `https://enclave.trymaple.ai`.
- Logical operations: `GET /v1/models`, `POST /v1/chat/completions`.
- Wire operations: `/v2/session` and encrypted `/v2/request`.
- Reviewed source reference: MaplePrivacyLabs/Maple commit
  `c668d817dceec5c2e7390de7c68a581c88ea2eea`.
- [Transport V2 specification](https://github.com/MaplePrivacyLabs/Maple/blob/c668d817dceec5c2e7390de7c68a581c88ea2eea/services/opensecret/docs/transport-v2-protocol.md).
- [Dedicated model routing and worker policy](https://github.com/MaplePrivacyLabs/Maple/blob/c668d817dceec5c2e7390de7c68a581c88ea2eea/services/opensecret/src/maple_inference.rs).

The companion gateway's `enclave-go/maple-transport` authenticates the front
enclave and binds session keys with the pinned SDK. Its serving policy accepts
the SDK's embedded production measurements and TR's independently reproduced
measurement. On GCP and Azure it also accepts Maple's signed production
measurement history; the AWS tunnel allows only the static set. That history
is vendor-signed, not an independent TR reproduction of each entry. GPU/model
identity additionally depends on the reviewed, enforced downstream i02 policy,
not just a successful front-enclave handshake.

Maple's [published measurement approval](https://github.com/MaplePrivacyLabs/Maple/commit/942efea0bfcbb7523d320186404dcb4cd8f27c0a)
identifies backend source `7957ce78ad8eee7a173a9d877ff6e320876894c8` and
[release run 40226283053](https://github.com/MaplePrivacyLabs/Maple/actions/runs/40226283053)
for the pinned front measurement. This vendor record identified the reproduction
target; it did not replace independent build verification. The SDK uses a
dependency-only patch to remove an affected dependency version; its required
security scan passes without exclusions. Cloud-image and independent-source
checks remain mandatory for confidential activation and subsequent updates.

Independent front-image reproduction completed on October 29 using the exact
source and pinned Determinate Nix with sandbox fallback disabled. The entire
233,941,161-byte EIF matches SHA-256
`9702de6b825bb024d843fb840bf1c638ca7443bbd6ba49f93d14f6e6dfc60e23` and approved
PCR0 `ada74c7aa10cbde75f83d7ec674cc4fc4a4cf9cc555e367189fbec332dffa985c6082ae4647fd50242a590bf9cd1d3f0`.
All kernel/initramfs bytes and PCR1/PCR2 match too. The earlier discrepancy was
Nix silently falling back outside its sandbox. Full evidence, downstream i02
verification, and negative tests are recorded in gateway PR #624 and its
`docs/providers/maple.md`. Reproduction is not production rollout evidence.

The proxy/SDK must run inside TR's measured environment. A host-side plaintext
proxy, direct bearer request, disabled verification, shared unscoped cache root,
or generic HTTP fallback is not an acceptable workaround. Namespace cached
prompts by TR workspace; the ordinary proxy uses one process-wide cache root
and therefore cannot simply be dropped into a multi-tenant gateway unchanged.

## Promotion checklist

1. Confirm the dedicated account identity and verify the non-renewing grant,
   reseller terms and API content-retention commitment.
2. Run positive and changed-PCR negative qualification, then reproduce the
   front enclave measurement and review the downstream dedicated worker pins.
3. Integrate the SDK within the measured image, with isolated cache roots,
   redacted errors, bounded streams, and no automatic inference replay.
4. Pass discovery, JSON/SSE output, real integer/cache usage, missing/wrong-key,
   model/plan errors, truncated/error streams and normal billing-oracle tests.
   Track the unavailable provider debit export separately, as authorized above.
5. Add cloud-local secrets and release through GCP/AWS/Azure CI, trust and
   coordinated rollout gates, preserving a healthy cloud. Test every serving region.
6. Only then add the priced live manifest and gateway eligibility. Attach
   evidence before publishing privacy, residency, vision or tool-support claims.

The price parser now participates in the shared 14-day stale-manifest expiry
policy. Neither a successful price refresh nor a held manifest enables customer
traffic; the attested gateway rollout must qualify first.

## Catalog expansion inventory (2026-11-15)

Discovery now records all nine chat models in Maple's
[published catalog](https://maple.ai/docs/proxy/models), with their current
[token prices](https://maple.ai/pricing), plus the documented embedding alias.
This inventory is **not a production activation**. The only qualified route
remains the managed text-only uncensored DeepSeek workload described above.

The eight new chat rows, including `moonshotai/kimi-k3.1-pro`, are held with
`attested-enclave-qualification-pending`. Maple's reported image, tool and
reasoning capabilities describe those held rows, not verified TR support.
The embedding alias is held without invented prices or a versioned weights
identity: encrypted embedding support and pricing remain unqualified.
Automatic model aliases and unrecognized new IDs fail discovery review.

On 2026-11-19 discovery added a tenth chat row, `inkling-2-small` as
`thinkingmachines/inkling-2-small`, after the unrecognized ID failed the hourly
refresh. Maple's [model library](https://maple.ai/learn/models) lists it under
Thinking Machines Lab's open-weight family. It is held with
`attested-enclave-qualification-pending` like the other eight inventory rows.

On 2026-12-04 Maple added `inkling-2-small-uncensored`, a distinct
[Ben Carman checkpoint](https://huggingface.co/benthecarman/Inkling-2-Small-uncensored).
Inventory it as `benthecarman/inkling-2-small-uncensored`, not the stock model.
Maple lists 1,048,576 context tokens versus 524,288 for stock, and separate
pricing rows for both. Its [front-end source](https://github.com/MaplePrivacyLabs/Maple/blob/2be0c80d78e2072c47ded673a6789745e9b5bd4d/services/opensecret/src/maple_inference.rs)
pins the uncensored model's i02 worker to v0.9.0. That upstream pin is not
a verified TR gateway release. Both Maple routes remain held in inventory.

Before activating another row, review its exact downstream route and privacy
boundary, extend the measured encrypted adapter with exact model-response
checks, verify billing/cache/capability behavior with bounded canaries, and
complete the normal full CI, trust and guarded deployment gates. Kimi and
shared Tinfoil/Continuum routes must not inherit the dedicated uncensored
worker's Confidential qualification. Refreshing prices cannot clear these holds.

### DeepSeek V4.1 Flash 1214 Uncensored tools (2026-12-22 UTC)

Only the managed `benthecarman/deepseek-v4.1-flash-1214-uncensored` route
uses dedicated i04. The [vendor table](https://maple.ai/docs/proxy/models)
must still explicitly report tool calls on this exact worker. The encrypted
Transport V2 test verified an automatic function call, its matching result
with a random label and a named call. The named call finished with `stop`.
Require [gateway #1313](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1313)
in all four admitted GCP regions before publishing the catalog. The adapter
validates the call before normalizing the finish at authenticated EOF.
No parallel controls, images, reasoning controls, BYOK, tier or region
changes. Stock 1214 and the 1017 checkpoint do not inherit this capability.

### Inkling 2 Small Uncensored tools (2026-12-12 UTC)

Maple retires this model on January 2, 2027 (notice of December 30, 2026).

The dedicated i02 route is distinct from stock Inkling on Tinfoil. Maple's
[capability table](https://maple.ai/docs/proxy/models) reports tool calls on
`inkling-2-small-uncensored`. The pinned Transport V2 helper verified automatic
selection of a synthetic function, a follow-up with its matching result,
and a named function call. The named call has a valid ID and arguments but
finishes with `stop`. Require gateway support for validating that call and
normalizing its finish **after authenticated EOF** in every admitted region
before releasing the catalog change. No BYOK, other worker, additional region,
Trusted tier, image, reasoning-control or parallel-call qualification follows.

### Amazon Ergo (2026-12-01)

For `amazon/ergo` (native `ergo`),
Maple's [reviewable adapter](https://github.com/MaplePrivacyLabs/Maple/blob/693d4a20e2d516140a6de2d2194822b86a90b7f9/services/opensecret/src/maple_inference.rs)
pins i03 to [inference-ergo v0.2.0](https://github.com/MaplePrivacyLabs/inference-ergo/releases/tag/v0.2.0).
Catalog discovery records its advertised 1,048,576-token context, text-only
inputs and USD/M rates (1.00 input, 0.10 cached input, 3.00 output).

Ergo's managed Transport V2 route is qualified separately from DeepSeek.
The pinned i03 worker can select a function automatically and accept its
result on a subsequent turn. For a named function it can return a call ID
and complete arguments with a native finish reason of `stop`. The gateway
must expose this as `tool_calls` only after validating the call and completing
the authenticated stream. Deploy that adapter to the admitted Ergo regions
before publishing `tools` and `tool_choice`. This is not qualification for
parallel tool calls, images, BYOK, or other Maple models.

`amazon/ergo` is the canonical stock model across providers. The legacy
`amazon-fmr/ergo` request ID resolves to it; the corresponding model page
redirects. This alias does not include Lyber's abliterated checkpoint.
