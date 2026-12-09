# Doubleword realtime

The supported route is `moonshotai/kimi-k3.1-pro@doubleword/prepaid`.
Its case-sensitive upstream ID is `moonshotai/Kimi-K3.1-Pro`. The gateway
sends Chat Completions to Doubleword's realtime API with
`service_tier: "priority"`. It does not use their batch, flex or playground
tariffs. Only text chat has been qualified. Muse Ember is not a Doubleword
alias.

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
claim. BYOK and additional models must not inherit this qualification.

The price refresh reads the exact active realtime tariff from the
authenticated catalog, including the cache-read multiplier. Ambiguous
tariffs and unsupported write charges fail the refresh. Doubleword also
publishes a [Kimi rate card](https://docs.doubleword.ai/inference-api/models/moonshotai-kimi-k3-1-pro).
The TrustedRouter endpoint listing is the source for customer Credits
prices, which include the managed-route markup.

Before publishing this manifest, verify the normal gateway release on all
four listed GCP regions. The control plane must not select it for AWS or
Azure gateways. After the catalog rollout, verify the public endpoint and
one pinned customer-path receipt: exact model/endpoint, Credits, one
upstream attempt, zero fallbacks, actual usage and settled cost.
