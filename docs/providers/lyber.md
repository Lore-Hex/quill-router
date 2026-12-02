# Lyber

Lyber's managed chat integration uses `https://api.lyber.ai/v1` and a
dedicated `LYBER_API_KEY`. Public IDs use the `lyber/` prefix to distinguish
these abliterated checkpoints from stock models. No BYOK, ZDR, Confidential
or attested-location claim is made. Downstream operators and cache retention
vary by model. Only text chat is qualified.

The [authenticated catalog](https://www.lyber.ai/docs/api/models/) publishes
versioned input, cached input and output prices in micro-USDC per million
tokens. [Reservation previews](https://www.lyber.ai/docs/api/credits/) quote a
temporary hold covering the model's full input context; this is not the final
token charge. New or unhealthy models must pass the normal canary. HY4 Flash
was not ready; Kimi is excluded pending enforcement of the verified
organization access requirement.

On December 2 the four reviewed model IDs passed direct synthetic JSON and
streaming checks for the model ID, output, finish reason and token usage.
Inkling subsequently failed a catalog admission canary and was not admitted by
that refresh. Direct calls do not establish TrustedRouter deployment.
