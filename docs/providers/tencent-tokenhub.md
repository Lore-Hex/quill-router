# Tencent Cloud TokenHub

Provider slug: `tencent`.

TrustedRouter calls the Tencent Cloud Singapore/global OpenAI-compatible API
directly at `https://tokenhub-intl.tencentcloudmaas.com/v1`. It does not call
OpenRouter or the unrelated tokenhub.com service.

## HY4 General Release

`tencent/hy4` uses native ID `hy4`, distinct from `tencent/hy4-preview`.
Tencent's [model table](https://intl.cloud.tencent.com/document/product/1300/78934)
documents text/image input, text output, 1,048,576-token context, 65,536-token
output, tools, structured output, reasoning, and caching. Preview remains
text-only. No GA weights, precision, ZDR, or Confidential claim is inferred from
Preview or from the routing gateway's attestation.

The initial November 4 canary failed; its boolean result did not establish the
cause. A subsequent read of the matching managed account found HY4 inactive
with `INSUFFICIENT_BALANCE` and pay-as-you-go disabled. After the authorized
account fix, an independent read at 2026-11-05 18:00 UTC confirmed HY4 active.
Fresh bounded JSON (18:01 UTC) and streaming (18:06 UTC) acceptance checks both
passed with exact native model, expected output, normal completion and valid
integer usage. Each used 256 output tokens and native thinking defaults, with
no retries or fallback. Streaming also verified the terminal usage and done
events. No credentials or response contents were logged.

The manifest now enables HY4 for the normal router release path. These upstream
checks do not by themselves prove the router release is live; that requires
the normal production gates and routed acceptance checks. All pre-existing
manifest rows and operator holds remain unchanged. This is a scoped addition,
not a full provider refresh. The original provider-wide `generated_at` remains
unchanged so this addition does not extend other routes' freshness deadlines.
Routine Tencent discovery canaries require the
same nonnegative integer prompt/completion/total usage accounting as this
canary, in addition to the existing PONG check; they cannot activate the route
with a weaker acceptance check.

The [Singapore tariff](https://intl.cloud.tencent.com/document/product/1300/78937)
lists USD/M input 0.834, output 2.501, cache read 0.042. The November 4 notice
discounts GA HY4 inference by 50% through December 31, 2026 23:59:59 Beijing time.
The runtime uses the half-open interval `2026-11-03T16:00:00Z` through
`2026-12-31T16:00:00Z`: input 0.417, output **1.2505**, cache read 0.021, before
the normal TR markup. List prices stay in the manifest; authorization selects
and locks the applicable price, including across expiry. Preview is not discounted.

The refresh parser accepts the reviewed six/eight-column layouts, validates the
HY4 list tariff and promotion notice, and rejects unknown headers or schedules.
The HTML fallback excludes models with explicit cache-write charges. Only the
signed API qualifies the two Kimi contracts below. The Tencent
DeepSeek-V4.1-Flash-1017 scheduled row is also excluded
pending separate review; adding HY4 does not enable it or infer another route's
schedule. Existing Tencent time-of-day prices are unchanged.

TokenHub also labels `hy-decision-v0.1-flash` as Text. Its signed tariff has
zero output price. Exclude that exact ID from chat until its separate
decision contract is reviewed; ordinary chat still requires positive rates.

## Routing

Use a model ID from `GET /v1/models`, then pin Tencent explicitly:

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://api.trustedrouter.com/v1",
    api_key="YOUR_TRUSTEDROUTER_API_KEY",
)
stream = client.chat.completions.create(
    model="xiaomi/mimo-v2.6-flash",
    messages=[{"role": "user", "content": "Reply exactly PONG"}],
    max_tokens=128,
    stream=True,
    extra_body={"provider": {"only": ["tencent"], "allow_fallbacks": False}},
)
for event in stream:
    if event.choices:
        print(event.choices[0].delta.content or "", end="", flush=True)
```

Tencent availability is model-specific. A model appearing in Tencent's global
catalog does not mean our account's inference service is activated. The refresh
intersects the authenticated online catalog, documented chat capabilities, exact
Singapore USD prices and a successful PONG canary. Failed models stay disabled.
No newly retiring model or image/video/audio/embedding service is added to
the chat catalog. Vendor Direct aliases are excluded rather than
collapsed into Tencent-hosted routes with different prices.

## Singapore additions

The December 26 account activation is not a routing entitlement. The signed
refresh checks language models and text embeddings independently:

* Tencent serves HY4.1 Flash as `hy4-flash` and HY-MT3 Pro, Plus and Lite
  as `hy-mt2-pro`, `hy-mt2-plus` and `hy-mt2-lite`. Keep the actual API IDs.
* DeepSeek V4.1 Flash 1214 has its own checked Singapore tariff. Off-peak
  USD/M input, output and cached input are 0.15, 0.60 and 0.003. Peak is
  exactly twice each rate. The separate 1017 hold remains in force.
* Kimi K3.1 Pro and Highspeed must each report a single USD token tariff,
  with a five-minute cache write at input price and a one-hour write at
  twice input price. No alias or other provider inherits that contract.
* `tencent/kinfra-text-embedding-0.6b` (1,024 dimensions) and
  `tencent/kinfra-text-embedding-4b` (2,560) use
  [POST /v1/embeddings](https://www.tencentcloud.com/document/product/1300/81297)
  and charge for text input only. Tencent limits a single string to 2,000
  characters. A new or returning route must yield the expected finite vector
  and matching positive token counts.

* `tencent/kinfra-vl-embedding-2b` (2,048) and
  `tencent/kinfra-vl-embedding-8b` (4,096) accept **one text input** on
  TrustedRouter. The [gateway adapter](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1400)
  sends one text part to `/embeddings/multimodal` and requires the entire
  reported usage to be text. A list of parts would produce one fused vector,
  not one vector per input. No image or video inputs are supported.

All four embeddings require the measured adapter on the serving GCP gateways. It requests
floats upstream and converts to base64 locally when requested by the SDK.

The [HY Image 3.5 GA endpoint](https://www.tencentcloud.com/document/product/1300/83708)
is separate from Preview. `tencent/hy-image-v3.5` requires the
[GA gateway adapter](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1401)
and supports one standard 1024x1024 PNG, text input and managed credits only.
The Singapore tariff is $1.60/M tokens, 15,000 tokens per output ($0.024
before router fees). Two independent GA calls returned matching counters
and the same upstream version. The gateway rejects partial or multiple
outputs and checks the exact artifact host without forwarding credentials.

[Seedream](https://www.tencentcloud.com/document/product/1300/83710) on Tencent
has a different contract than the BytePlus 2K JPEG route. The
[gateway adapter](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1403)
requires a single inline 1024x1024 PNG, text only (600 characters maximum)
and managed credits. `tencent/seedream-image-v5.0-flash` uses 11,250 TokenHub
tokens ($0.018) and `tencent/seedream-image-v5.5` uses 12,500 ($0.020)
before fees. The signed Singapore tariff, upstream checkpoint, meter and
actual dimensions must match. Roll the measured adapter out before catalog
publication. Do not infer support for image edits or larger resolutions.

### TokenHub media profiles

The [media gateway](https://github.com/Lore-Hex/quill-cloud-proxy/pull/1410)
must be serving before these Credits-only routes are published. Use the
`tencent/` prefix and, to test a single provider, set
`"provider":{"only":["tencent"],"allow_fallbacks":false}`. These are
standard routes, not Confidential, ZDR or E2EE routes.

* `POST /v1/images`: HiDream O1 1.5 (generation and edit), MiniMax H3 and H3
  Highspeed, Kling V4 and V4 Long, and WAND Vega Image 2.0 Flash. Submit one
  source image for HiDream edit. Use the resolution and format advertised
  by `GET /v1/images/models`. Long images are not square.
* `POST /v1/videos`: Kling V4, V4 Flash and V4.5 Preview; MiniMax H3 Highspeed
  and Lite; PixVerse V6 Max and V7; Vidu Q3, Q3 Pro, Q3 Turbo and Q4 Preview;
  WAND Vega 1.0 Lite, [1.0 RTC](https://cloud.tencent.com.cn/document/product/1823/142371),
  1.5 Lite, 1.8 Flash, Flash HW and Flash HWP; Vega Motion 1.0 Lite.
  Each has one tested 16:9 profile in `GET /v1/videos/models`. Supply a first
  frame for Vidu Q3 and Q4 Preview. Poll the returned job URL, then retrieve
  the content. Do not resubmit to poll.
* `POST /v1/audio/music`: [Mureka 9.5](https://www.tencentcloud.com/document/product/1300/85441)
  returns one instrumental MP3. Example:
  `{"model":"tencent/mureka-music-v9.5","input":"Soft ambient synth and glass percussion."}`
  The rate is 93,750 TokenHub units per track ($0.15 upstream, $0.15825
  including the router fee), not a speech character rate. Music shares the
  audio check rotation with speech and transcription. The probe checks MP3
  data and the exact charge and does not retry a paid generation automatically.

Image and video reservations cover the profile limit. Bill the validated
TokenHub units actually returned, not the reservation or a per-second
approximation ($1.60/M upstream, $1.688/M including the router fee). The
normal image and video check rotations include the source-image fixtures.
Do not publish a service on activation alone. Kling effects and Vega Music
still need verified TokenHub contracts. [Previs](https://www.tencentcloud.com/document/product/1300/86392)
has separate planning, cache and cloud rendering charges that cannot be
quoted or reconciled as a flat video tariff.

The release-specific `deepseek/deepseek-v4-pro-0813` leaf also stays disabled
for Tencent: its already-published combo presets pin a fixed provider set.
Do not change those immutable presets as part of provider discovery.

## Pricing and privacy

Prices refresh through the regular catalog job. MiniMax M3's lower input tier
includes 512,000 tokens; the higher tier starts at 512,001. Tencent changed
[billing tier units](https://www.tencentcloud.com/announce/detail/101622) on
November 24, 2026 (Beijing time). This does not change model context limits.
Tencent's scheduled DeepSeek routes use weekday peak windows of
09:00 to 12:00 and 14:00 to 18:00 in Asia/Shanghai. Peak prices are twice off-peak,
including cached inputs. The applicable customer rate is locked at authorization,
so crossing a boundary during streaming does not reprice settlement.

The Singapore ingress has global resource scheduling. It is not a Singapore-only
inference guarantee. Tencent upstream ZDR, confidential compute and E2EE are not
claimed. TrustedRouter's attested router is a separate boundary.

## Operations

The prepaid key is stored in Secret Manager as
`trustedrouter-tencent-tokenhub-api-key` and supplied to the enclave as
the secret pointer `QUILL_TENCENT_SECRET`. The operator keyfile and pricing
refresh use `TENCENT_API_KEY`. Do not place it in a public manifest or
application log.
The shared direct-provider registry controls bootstrap and cloud deployment
wiring. Deploy gateway support before publishing a newly enabled provider.

A `402` with code `401006` was observed during HY4 onboarding. Tencent's error
table associates that code with service/model mapping but documents HTTP400;
the status discrepancy alone does not identify the cause. Inspect the matching
account's endpoint state and spendable balance before changing configuration.
Enable only the authorized pay-as-you-go services in the matching Singapore site.
Do not purchase reserved throughput or dedicated instances for catalog canaries.

The small discovery canaries use the models' native thinking defaults. In the
September 29 checks, GLM 5.3 and Kimi 2.7 Code routes rejected explicit
`thinking: {"type": "disabled"}` while their ordinary calls succeeded.

## Sources

* [API hosts and authenticated catalog](https://www.tencentcloud.com/document/product/1300/78941)
* [Model capabilities and context windows](https://www.tencentcloud.com/document/product/1300/78934)
* [Regional pricing](https://www.tencentcloud.com/document/product/1300/78937)
* [Service activation](https://www.tencentcloud.com/document/product/1300/83717)
* [OpenAI protocol and errors](https://www.tencentcloud.com/document/product/1300/80632)
