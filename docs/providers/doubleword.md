# Doubleword realtime

The managed GCP gateway uses the exact, case-sensitive upstream ID in each
authorized Credits route. For example, `moonshotai/kimi-k3.1-pro@doubleword/prepaid`
uses `moonshotai/Kimi-K3.1-Pro`. Chat Completions and the input-only
`qwen/qwen3-embedding-8b` embeddings route use the realtime API with
`service_tier: "priority"`. It does not use their batch, flex or playground
tariffs. The chat integration is text-only. Muse Spark Open and Muse Glimmer
are not aliases of Muse Ember. [Flint](https://docs.doubleword.ai/inference-api/models/recursivesi-flint)
requires dedicated capacity after its December 9 promotion and is excluded.

For a provider-pinned request, use:

```json
{
  "model": "moonshotai/kimi-k3.1-pro",
  "messages": [{"role": "user", "content": "Say hello."}],
  "provider": {
    "only": ["doubleword"],
    "usage": "credits",
    "min_privacy": "zdr",
    "data_collection": "deny",
    "allow_fallbacks": false
  }
}
```

The pin selects Doubleword as TrustedRouter's upstream. Doubleword can use
ZDR-compatible subprocessors. The [ZDR DPA](https://doubleword.ai/zdr-dpa/)
covers the enabled organization account. It permits transient in-memory
caching and operational metadata, and excludes highly sensitive personal
data. There is no provider-side E2EE, attestation or inference residency
claim. BYOK and newly discovered IDs do not inherit this qualification.
Only reviewed canonical/upstream pairs in `trusted_router.doubleword` are
eligible for strict ZDR.

The scheduled refresh reads the full authenticated inventory and the exact
active realtime tariff including the cache-read multiplier. Newly discovered
chat IDs must pass an identity, content and usage canary. Embeddings use a
separate vector and input-count check, outside the chat pricing index.
Ambiguous rates fail the refresh. Only [implicit caching](https://docs.doubleword.ai/inference-api/prompt-caching)
is supported: a miss bills ordinary input, and an upstream cached token bills
the discounted rate. The gateway rejects explicit write markers and TTLs.
See also the [public rate card](https://docs.doubleword.ai/inference-api/models).
The TrustedRouter endpoint listing is the source for customer Credits
prices, which include the managed-route markup.

Before publishing this manifest, verify the normal gateway release on all
four listed GCP regions. The control plane must not select it for AWS or
Azure gateways. After the catalog rollout, verify the public endpoint and
one pinned customer-path receipt: exact model/endpoint, Credits, one
upstream attempt, zero fallbacks, actual usage and settled cost.
