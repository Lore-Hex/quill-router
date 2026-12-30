# Managed Open chat editions

These internally sourced API routes use Credits on the GCP gateways
(us-central1, us-east4, europe-west4 and us-west1). Text chat only. No BYOK,
paid tools, image input, priority tier, data-collection denial or privacy
guarantee beyond Open. A stronger request floor must not select them.

| Model | Native model | Upstream rate source |
| --- | --- | --- |
| `heabsy/qwen38-unc` | `qwen38-unc` | [Heabsy](https://heabsy.com/models), own EEA row, exact ID |
| `lebrel/deepseek-v4.1-flash-uncensored` | `lebrel/deepseek-v4.1-flash-uncensored` | [Lebrel](https://lebrel.ai/pricing), standard list rate, not a load-dependent drop |
| `openuncensored/deepseek-v4.1-flash-1214-uncensored` | `deepseek-v4.1-flash-1214-uncensored` | [OpenUncensored](https://api.openuncensored.com/v1/models/deepseek-v4.1-flash-1214-uncensored), own online host only, not the summary rate |
| `refuseless/glm-5.3-flash-abliterated` | `glm-5.3-flash-abliterated` | [Refuseless](https://api.refuseless.com/v1/models), authenticated USD per million token fields |

Lebrel is the ordinary Open endpoint. Its hostname does not establish
attestation, ZDR or end-to-end encryption. [Refuseless](https://refuseless.com/trust)
can use partner capacity. For OpenUncensored the gateway also requests a
single own-host route with no fallback and checks the serving headers before
returning the stream.

## Refresh and verification

Hourly discovery reads all pages. Unreviewed siblings stay out of serving
even if priced. Each selected model needs an exact input, cached input and
output rate. New or unhealthy routes must pass both the JSON and streaming
checks. Lebrel can send incremental meters from zero; the final meter must
be positive and consistent with the preceding updates.

After gateway and router release, check each qualified GCP region on
`POST /v1/chat/completions` with the model above, its provider slug in
`provider.only`, `usage: "credits"`, and `allow_fallbacks: false`. Verify
the exact route, a single managed attempt, visible text, usage and charge
in JSON and with streaming usage enabled. Check that ZDR requests reject
the same pin. A direct upstream check is not a production receipt.
