# Managed Claude on Bedrock Runtime

Gateway PR [#630](https://github.com/Lore-Hex/quill-cloud-proxy/pull/630)
adds the native Runtime adapter. Activation is tracked in control-plane PR
[#2162](https://github.com/Lore-Hex/quill-router/pull/2162) and requires the
regional qualification below. The exact US profiles in
`BEDROCK_RUNTIME_PROFILES` are independent of the existing Mantle catalog.
The original five passed live streaming through the adapter on October 29, 2026.

## Claude 5.6

[Sonnet 5.6](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-5-6.html)
uses `us.anthropic.claude-sonnet-5-6` for text chat and streaming. Only the
four GCP gateway regions qualify for this profile, which requires
[gateway #1305](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1305).
The gateway region is not the inference region. To use only this managed
route, send:

```json
{"model":"anthropic/claude-sonnet-5.6","messages":[{"role":"user","content":"Hello"}],"provider":{"only":["amazon-bedrock"],"usage":"credits","min_privacy":"zdr","data_collection":"deny","allow_fallbacks":false}}
```

[Opus 5.6](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-5-6.html)
is price discovery only on Bedrock. Marketplace access does not establish
account approval to serve it with retention `none`.

## Privacy boundary

The managed Runtime account has retention `none` in us-east-1, us-east-2 and
us-west-2. The gateway verifies all three before every request and refuses
missing, unknown or unavailable policy evidence. The reviewed canonical/profile
pairs alone qualify for ZDR; BYOK, Mantle, global profiles and future models do
not inherit that claim. This is not confidential compute or E2EE.

## Client-side function tools

On the managed US Runtime profiles for Claude [Haiku 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-5-5.html),
[Sonnet 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-5-5.html)
and [Opus 5.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-opus-5-5.html),
send OpenAI-style `tools` to `/v1/chat/completions`. Omit `tool_choice` or use
`"auto"`; do not rely on forcing a particular function. These profiles also
accept image inputs. To require ZDR and pin Bedrock, include:

```json
{"provider":{"min_privacy":"zdr","only":["amazon-bedrock"],"allow_fallbacks":false}}
```

The client runs the function. Send the assistant's tool call and a matching
`role: "tool"` result back with the same provider settings. The inference
retention policy does not apply to external services called by the client.

## Pricing and discovery

The Bedrock refresh joins the reviewed Runtime profiles to
the public AWS **Geo and In-region Cross-region Inference** standard token
table, explicitly excluding global, batch and provisioned-capacity tables.
Decimal prices come from the AWS pricing widget's regional USD artifacts.
Missing, duplicate or changed price units fail publication closed.
Each refresh checks the regional retention controls and runs one bounded PONG
canary per Runtime profile. Inference is never retried automatically.

Haiku 5.5 uses the standard tier through exactly 100,000 total prompt tokens,
including cache reads and writes; above that the entire request uses the high
tier. The five-minute cache-write rate is 1.25 times
input. One-hour writes remain rejected by the gateway. Boundary tests compare
the frozen ledger calculation to an independent decimal oracle without changing
the shared ledger's existing half-up rounding.

## Release gate

`bedrock_gateway_regions` intersects Runtime qualification with any
model-specific gateway restriction.
Before qualification, manifest rows stay `runtime-enclave-rollout-pending`
and catalog admission removes them. Authorization and snapshots require an
explicitly qualified gateway region; an unknown or missing origin fails closed.
An ordinary control-plane catch-up must not make an older Mantle-only gateway
receive Runtime traffic. Preserve the existing Mantle region restrictions.

After the gateway release, add only verified serving regions, refresh the affected
rows, run strict-ZDR and non-streaming/streaming/cache billing probes, and deploy
through the normal multi-cloud coordinator. Keep one healthy cloud unchanged.

Sources: [AWS pricing](https://aws.amazon.com/bedrock/pricing/),
[retention](https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html),
[Haiku limits and price boundary](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-haiku-5-5.html).
