# Managed Open chat editions

These internally sourced API routes use Credits on the GCP gateways
(us-central1, us-east4, europe-west4 and us-west1). Text chat only. No BYOK,
paid tools, image input, priority tier, data-collection denial or privacy
guarantee beyond Open. A stronger request floor must not select them.

Two direct OpenUncensored models also accept client-defined function tools
and automatic or named `tool_choice` on Chat Completions:
`openuncensored/nemochonk-nano-95b-a7b-uncensored` and
`openuncensored/nemochonk-nano-95b-a7b-uncensored-thinking`.
The client runs the function and returns the result as a text tool message.
The refresh checks the pinned host's tool flag, not the aggregate listing.
This does not enable hosted search or other server-side tools.

The four launch examples below are regression checks, not a list of allowed models.
For the current list see [Heabsy](/providers/heabsy), [Lebrel](/providers/lebrel),
[OpenUncensored](/providers/openuncensored) and [Refuseless](/providers/refuseless).

| Model | Native model | Upstream rate source |
| --- | --- | --- |
| `heabsy/qwen38-unc` | `qwen38-unc` | [Heabsy](https://heabsy.com/models), own EEA row, exact ID |
| `lebrel/deepseek-v4.1-flash-uncensored` | `lebrel/deepseek-v4.1-flash-uncensored` | [Lebrel](https://lebrel.ai/pricing), standard list rate, not a load-dependent drop |
| `openuncensored/deepseek-v4.1-flash-1214-uncensored` | `deepseek-v4.1-flash-1214-uncensored` | [OpenUncensored](https://api.openuncensored.com/v1/models/deepseek-v4.1-flash-1214-uncensored), own online host only, not the summary rate |
| `refuseless/glm-5.3-flash-abliterated` | `glm-5.3-flash-abliterated` | [Refuseless](https://api.refuseless.com/v1/models), authenticated USD per million token fields |

Lebrel is the ordinary Open endpoint. Its hostname does not establish
attestation, ZDR or end-to-end encryption. [Refuseless](https://refuseless.com/trust)
lists its abliterated editions on its own fleet but may use partner capacity
at peak load. Do not list its partner-only models. Heabsy must mark an offer
as served by Heabsy itself in the EEA, UK or US. The API's `owned_by` field
also covers resales and is not sufficient. OpenUncensored must have a configured online
own-host offer; request only that host with no fallback, and verify model,
host and single-attempt headers. Only Lebrel's own editions qualify, not
its routed third-party catalog. Recheck hosting on every refresh, even for
models that previously passed.

## Refresh and verification

Hourly discovery reads all pages. Each new text model needs an unambiguous
native ID, context limits and an exact input, cached input and output rate.
Do not infer alias rates, substitute another host's rates or flatten a peak
schedule. Refuseless promotions use the active tariff, not the regular one.
New, returning or unhealthy routes rotate through up to six checks per
provider per hour. A rate limit stops that provider's batch. Routes stay
held until they pass both JSON and streaming checks with actual usage.
Lebrel can send incremental meters from zero; the final meter must
be positive and consistent with the preceding updates.

After gateway and router release, check each qualified GCP region on
`POST /v1/chat/completions` with the model above, its provider slug in
`provider.only`, `usage: "credits"`, and `allow_fallbacks: false`. Verify
the exact route, a single managed attempt, visible text, usage and charge
in JSON and with streaming usage enabled. Check that ZDR requests reject
the same pin. A direct upstream check is not a production receipt.
