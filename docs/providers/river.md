# River AI

The authenticated [API catalog](https://api.river.ai/v1/models) lists open-weight
inference models alongside training and unpriced models. TrustedRouter exposes
the following Credits-only routes on GCP:

- `river/river-1-base` (`river/River-1-Base`, single text prompt; see below)
- `z-ai/glm-5.3` (`GLM-5.3`, text only)
- `z-ai/glm-5.3-flash` (`zai-org/GLM-5.3-Flash`, text and images)
- `z-ai/glm-5.4` (`zai-org/GLM-5.4`, text and images)
- `qwen/qwen3.8-27b` (`Qwen/Qwen3.8-27B-FP8`, FP8, text and images)
- `qwen/qwen4-35b-a3b` (`Qwen/Qwen4-35B-A3B-FP8`, FP8, text and images)
- `deepseek/deepseek-v4.1-flash` (`deepseek-ai/DeepSeek-V4.1-Flash`, text and images)
- `deepseek/deepseek-v4.1-flash-1017` (`deepseek-ai/DeepSeek-V4.1-Flash-1017`, text and images)
- `deepseek/deepseek-v4.1-flash-1214` (`deepseek-ai/DeepSeek-V4.1-Flash-1214`, text and images)
- `moonshotai/kimi-k3` (`moonshotai/Kimi-K3`, text and images)
- `moonshotai/kimi-k3.1-pro` (`moonshotai/Kimi-K3.1-Pro`, text and images)
- `nvidia/nemotron-3.5-super-vl` (`nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4`, NVFP4, text and images)

There is no BYOK, ZDR, Confidential, Trusted, or residency qualification. Under
River AI's [API agreement](https://console.river.ai/terms), content may be kept
for up to 2 days and is not used for training.

The hourly refresh joins the authenticated `/v1/models` inventory with the
`inference` list from River AI's [public pricing API](https://console.river.ai/api/public/pricing)
(USD per million input, cached input, and output tokens). It ignores
`training_and_sampling` and `full_weight` entries, fails closed on missing,
duplicate, zero, malformed, or out-of-order (`cached > input`) rates or schema
changes, and runs a bounded streamed canary requiring exact model match and
usage. Apart from the explicitly priced base model below, unpriced models
(`Qwen/Qwen3.5-9B`, `river-code-reviewer-v1`) and any
newly discovered native IDs stay recorded as non-routable rows awaiting price
and gateway support.

## River-1-Base

This is a pretrained text continuation model, not an instruction-tuned chat
model. Send one user message to TrustedRouter's `POST /v1/chat/completions`.
The gateway sends its text without a template to [River's completions API](https://docs.river.ai/guides/inference-controls/#completions-api).
No system message, conversation history, images, tools or reasoning. The
1,048,576-token context includes up to 131,072 generated tokens. For example:

```json
{
  "model": "river/river-1-base",
  "provider": {"only": ["river"], "usage": "credits", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "def square(x):\n    return"}],
  "stream": true,
  "stream_options": {"include_usage": true},
  "max_tokens": 32
}
```

At launch River did not publish an inference price for this ID. The provisional
TrustedRouter rates are **$6.33 input, $0.633 cached input and $31.65 output**
per million tokens, including the usual 5.5% markup. The operator-set basis is
twice the highest rate in each column of River's January 1, 2027 inference
list ($6/$0.60/$30 after doubling), not a statement of River's charge.
The refresh prefers a published rate for the exact ID, subject to normal
validation and change controls. If a published price then disappears, refresh
fails instead of silently reverting to the estimate. New or returning base
routes must pass both raw JSON and streaming usage checks.

## Chat models

Images count toward input tokens and bill at the input rate. Reasoning arrives
in `reasoning_content` and counts toward `completion_tokens`. Quantization is
declared only where the native ID states it (`FP8`, `NVFP4`).

After the gateway release, test both streaming and non-streaming on each
qualified GCP origin with this request to `POST /v1/chat/completions`:

```json
{
  "model": "deepseek/deepseek-v4.1-flash",
  "provider": {"only": ["river"], "usage": "credits", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply with only PONG."}],
  "max_tokens": 512
}
```

Check the visible answer, exact native model match, one managed attempt,
measured usage (including reasoning tokens), and charge. Require rejection with
a ZDR or higher privacy floor, and require rejection of image input on
`z-ai/glm-5.3`.
