# River AI

The authenticated [API catalog](https://api.river.ai/v1/models) lists open-weight
inference models alongside training and unpriced models. TrustedRouter exposes
the eleven gateway-supported Credits-only chat routes on GCP:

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
usage. Unpriced models (`Qwen/Qwen3.5-9B`, `river-code-reviewer-v1`) and any
newly discovered native IDs stay recorded as non-routable rows awaiting price
and gateway support.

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
