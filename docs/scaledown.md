# ScaleDown Task Models

ScaleDown offers four specialized text tasks through TrustedRouter's
`POST https://api.trustedrouter.com/v1/chat/completions`:

| Model | Task configuration |
|---|---|
| `scaledown/compress` | `context`, `prompt`, optional `scaledown.rate` |
| `scaledown/summarize` | `text`, optional `instructions` and `max_tokens` |
| `scaledown/extract` | `text`, `entities` mapping names to descriptions |
| `scaledown/classify` | `text`, `labels` with `name` and `rubric` |

Send the task configuration as a JSON string in **one user message**. Summarize
also accepts plain text. This first adapter supports text, not image blocks,
tools, multi-turn conversations, or `response_format`. These are task APIs, not
general chat models. Streaming returns the completed task result together;
the upstream does not stream individual tokens.
Choose a task model explicitly; these tasks do not participate in the generic
auto/cheap/fast model-selection pools or output-throughput benchmarks.

```python
import json
import os
from openai import OpenAI

client = OpenAI(
    api_key=os.environ["TRUSTEDROUTER_API_KEY"],
    base_url="https://api.trustedrouter.com/v1",
)
result = client.chat.completions.create(
    model="scaledown/extract",
    messages=[{"role": "user", "content": json.dumps({
        "text": "Acme launched Monday.",
        "entities": {"company": "The company name"},
    })}],
)
entities = json.loads(result.choices[0].message.content)["entities"]
print(entities)
```

Each model's catalog documentation includes an example task and response.
The content is a JSON object containing the native result. Usage is the exact
provider-reported **billable input count**, including provider-side task
preprocessing. `completion_tokens` is intentionally zero: ScaleDown charges
no output tokens, including for summaries. TrustedRouter credits and the
standard routing markup apply; BYOK is not supported. Consult the model page
for the current customer price.

The hourly refresh verifies [public pricing](https://scaledown.ai/#pricing)
and runs a small synthetic task against each of the four endpoints. A missing
price commitment ends the sale at once. A live route leaves sale after three
failed canaries in a row, as for every provider. Native task IDs
are explicit until ScaleDown supplies a working machine-readable catalog.

ScaleDown's [DPA](https://scaledown.ai/dpa) commits to no prompt/output storage,
no training, and US processing. Metadata-only operational logs may remain for
90 days. These routes are ZDR, **not confidential/E2EE**: there is no verified
hardware attestation or enclave-bound encrypted transport for this provider.

The provider logo is vendored unchanged from
`https://scaledown.ai/logo_actual.png`, the official homepage's favicon and
social-image asset, retrieved 2026-09-09.

## Toolcall

`scaledown/toolcall` is separate from the four tasks above. It selects one of
the functions you supply and returns arguments; your application executes it.
Use non-streaming Chat Completions with text messages and function tools. The
Credits price during [ScaleDown's December 2026 promotion](https://scaledown.ai/pricing/)
is **$0.01 per million input tokens**, TrustedRouter's minimum token rate.
At **12:00 a.m. Pacific on January 1, 2027** (08:00 UTC), the normal
**$0.05 per million input tokens** resumes. The input rate is locked at
authorization. **Output is free in both periods**, with no added per-call fee.
Unlike the four tasks, Toolcall reports the provider's actual
completion tokens, even though those tokens are free.

```json
{
  "model": "scaledown/toolcall",
  "provider": {"only": ["scaledown"], "allow_fallbacks": false},
  "stream": false,
  "messages": [{"role": "user", "content": "Select blue."}],
  "tools": [{"type": "function", "function": {"name": "select_label",
    "parameters": {"type": "object", "properties": {"label": {"type": "string"}},
      "required": ["label"]}}}],
  "tool_choice": "required"
}
```

BYOK and parallel tool calls are not supported. Region eligibility is limited
to the GCP gateway. The catalog refresh checks the
[Toolcall API rate](https://docs.scaledown.ai/api-reference/toolcall-overview)
and sends a tool-shaped canary independently of the legacy tasks.
