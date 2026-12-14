# Video generation

TrustedRouter exposes an asynchronous video API at `https://api.trustedrouter.com/v1`.
The request enters the attested gateway, reserves credits in integer microdollars,
and is submitted directly to the selected provider. Fixed-price routes use an
exact provider quote; token-billed routes reserve an upper bound and settle the
actual usage. TrustedRouter does not send video requests through OpenRouter.

## Launch models

| TrustedRouter model | Family | Default |
|---|---|---|
| `sand-ai/magi-2` | Sand AI MAGI-2 via fal | 5 seconds, 1080p, audio on |
| `bytedance/seedance-2.5` | Seedance 2.5 | 5 seconds, 720p |
| `bytedance/seedance-2.0-fast` | Seedance 2.0 Fast | 5 seconds, 720p |
| `bytedance/seedance-2.0` | Seedance 2.0 | 5 seconds, 720p |
| `lightricks/ltx-2.3-fast` | LTX 2.3 Fast | 6 seconds, 1080p |
| `lightricks/ltx-2.3` | LTX 2.3 | 6 seconds, 1080p |

`GET /v1/videos/models` is the source of truth for currently enabled models and
their supported parameters.

## MAGI-2 via fal

POST to `/v1/videos` with, for example:

```json
{"model":"sand-ai/magi-2","prompt":"A paper sailboat on a quiet lake.","duration":4,"generate_audio":false}
```

At $0.12 per requested second including the video fee, this costs $0.48.
The output is 1080p for 4 to 30 seconds. A text prompt is required. Optionally
send a first frame (and optionally a last frame) in `frame_images`, or
`input_references` with up to ten images, one video and one audio clip.
Do not mix frames with references. The optional seed is an unsigned 32-bit
integer. The gateway retrieves the MP4 from fal's media host without forwarding
the API key. TrustedRouter opts out of fal's request history and requests
[24-hour expiry for the generated file](https://fal.ai/docs/documentation/model-apis/media-expiration).
This is not a zero-retention route. It is not available on AWS Nitro.

## Direct BytePlus Seedance

Seedance 2.5, 2.0 and 2.0 Fast are available directly through BytePlus ModelArk.
Seedance is closed-weight, so BytePlus is its only route. These routes support text or a first-frame image, 4-15 seconds,
and 480p or 720p. Seedance 2.5 and 2.0 also support 1080p on the direct BytePlus
route with the resolution-aware enclave upgrade; 2.0 Fast stops at 720p.
Video/audio references, last-frame input, reference-image sets, and 4K are not
supported on these direct routes.

```json
{
  "model": "bytedance/seedance-2.5",
  "provider": {"only": ["byteplus"]},
  "prompt": "A slow camera pan across a sunlit mountain landscape",
  "duration": 4,
  "resolution": "480p",
  "aspect_ratio": "16:9"
}
```

BytePlus bills generated **video output tokens**, not prompt text tokens or a
fixed fee per second. The route's per-million-token price is frozen when the job
is authorized, using the requested resolution. Before router markup, Seedance
2.5 costs $10.70/M at 480p/720p and $11.70/M at 1080p; Seedance 2.0 costs
$7.00/M and $7.70/M respectively. Fast costs $5.60/M at 480p/720p. These are
list rates for text or first-frame image input; temporary discounts do not apply.
A conservative credit reservation is released at settlement;
only the completed task's actual output tokens are charged. Polling a completed
job does not charge again. Its response includes the final token usage and cost.

## Create and download

```bash
curl https://api.trustedrouter.com/v1/videos \
  -H "Authorization: Bearer $TRUSTEDROUTER_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: launch-video-001" \
  -d '{
    "model": "bytedance/seedance-2.5",
    "prompt": "A camera glides through a quiet neon city at night",
    "duration": 5,
    "resolution": "720p",
    "aspect_ratio": "16:9"
  }'
```

The create call returns `202 Accepted`:

```json
{
  "id": "job-...",
  "polling_url": "/v1/videos/job-...",
  "status": "pending"
}
```

Poll until `status` is `completed`, then stream the first URL in
`unsigned_urls`:

```bash
curl -H "Authorization: Bearer $TRUSTEDROUTER_API_KEY" \
  https://api.trustedrouter.com/v1/videos/job-.../content \
  --output result.mp4
```

The first successful full download ends access through TrustedRouter and
subsequent content requests return `410 Gone`. Where supported, TrustedRouter
requests provider deletion on download or after 24 hours. For MAGI-2, the
provider file expires separately as described above. Status and billing
metadata remain available without retaining the prompt or generated media.

## Image and reference input

Use `frame_images` for image-to-video:

```json
{
  "model": "bytedance/seedance-2.0-fast",
  "prompt": "The subject turns toward the camera as the light changes",
  "frame_images": [
    {"frame_type": "first_frame", "image_url": "https://example.com/start.jpg"}
  ]
}
```

Models advertising reference support also accept `input_references` with
`type` set to `image`, `audio`, or `video`. References must be HTTPS URLs or
base64 data URLs. Local, private-network, and cloud-metadata URLs are rejected.

## Billing and privacy

- For fixed-price routes, the gateway asks the provider for a content-free quote
  before sending the prompt or references upstream. The exact quote plus
  TrustedRouter's 20% video fee is reserved and settled as integer microdollars.
- For token-billed BytePlus routes, the catalog price already includes the
  applicable markup. Settlement uses the actual output tokens at the authorized
  tariff, without adding a second fixed-price fee. Missing or out-of-bound usage
  fails closed. Floating point values never touch the credit ledger.
- Retries with the same `Idempotency-Key` reuse the original authorization and
  job instead of generating and billing twice.
- The TrustedRouter control plane stores only job, provider, timing, and billing
  metadata. It never receives or stores prompts, reference media, generated
  bytes, or provider download URLs.
- The launch provider temporarily stores generated media while the asynchronous
  job is pending and until download or the 24-hour cleanup deadline. These
  routes are not advertised as provider E2EE or provider ZDR.

### Internal resolution tariff contract

The enclave sends `video_resolution: "480p" | "720p" | "1080p"` on
`POST /v1/internal/gateway/authorize` with `route_type: "videos"` and the job's
output-token ceiling in `max_tokens` (the existing output-limit aliases also
work). The router filters unsupported token-billed endpoints and uses the
selected resolution rate for both the credit hold and frozen settlement tariff.
Fixed-quote endpoints such as Venice retain their existing pricing.

A successful response includes `data.video_tariff_resolution` equal to the
requested resolution. The enclave must require this acknowledgment before
dispatching 1080p to BytePlus. The router change can deploy first: requests
without `video_resolution` retain their existing pricing, snapshots, and response
shape, and receive no acknowledgment. Idempotent retries return the frozen
acknowledgment. For keyed `route_type: videos` requests naming catalog video
models and carrying the enclave's `request_fingerprint`, the compatibility
guarantee is:

1. An identical retry replays at every supported writer version, including
   main-era catalog authorizations, through both authorize and replay-lookup.
   The incoming fingerprint body is compared with main's hash after the same
   request metadata normalization used by authorization (including attribution
   and tags).
2. A retry differing only in enclave-derived execution fields replays for
   authorizations made by this version. Those fields are `video_resolution`;
   `max_tokens`, `max_output_tokens`, and `max_completion_tokens`;
   `additional_cost_reservation_microdollars`; and supplied versus chosen
   execution `region`. This version excludes these fields from the video hash.
   For main-era authorizations, compatibility is limited to these exact
   reconstruction forms: region exactly as supplied on the retry (including
   explicit `""` or an unconfigured value), the stored execution region, or
   omission; each token alias independently absent, equal to the frozen
   snapshot's `output_token_limit`, or equal to the incoming alias value;
   resolution absent or equal to the frozen `video_tariff_resolution`; and
   the quote omitted, as main already did for video fingerprints. A job without
   a snapshot uses the historical fixed-quote token sentinel `1`. These forms
   also cover the earlier resolution-only exclusion. Every reconstructed body
   must match the stored hash exactly; no stored hashes are rewritten.
3. Any other difference within the same workspace, API key and idempotency-key
   scope returns HTTP 409 and moves no money. The enclave fingerprint binds
   content and options, including prompt, seed, duration and caller resolution.
   The router additionally binds model, original caller provider policy and all
   other normalized identity fields. Caller region restrictions inside provider
   policy remain bound. Different caller scopes never recover each other's
   authorizations; they have separate idempotency namespaces.

Custom-model and user-provided-model video requests follow main's authorization
path. The requested model string alone is classified with `is_custom_model_id`
and `is_user_provided_model_id`; there is no live lookup to choose the path.
Model preparation and routing validation run at main's position before hashing
and replay. Requests carrying `video_resolution` retain main's early lookup at
that point, before live candidate selection or user-model slot acquisition.
Without a resolution, creator requests retain main's later replay path; the
expanded pre-preparation lookup is catalog-only. Preparation injects the current
model ID/revision, routes a custom wrapper to its base model, and forces Credits policy, including
main's overwriting of inconsistent explicit `custom_model_id` or
`custom_model_revision`. The later legacy lookup and typed transaction retain
main's direct-equality-or-legacy-match behavior. Derived video fields and their
bounded legacy forms above still apply to the prepared fingerprint body.
A retry while its model is disabled, inactive, off the clock, or user-model
dispatch is disabled receives main's error before replay. Recovering these
requests while the model is unavailable is a non-goal. This change does not
strengthen main's prepared identity equivalence: a custom wrapper and a base
model request with the same explicit wrapper fields can replay the same hold,
including a typed transaction race, just as on main.

`POST /internal/gateway/video/replay-lookup` serves catalog video models only.
The enclave resolves video models from its own catalog and never sends custom
or user-provided IDs. Either ID form returns HTTP 400 (`bad_request`) after
internal authentication and before any API-key, authorization, or other store
read. This endpoint only returns existing authorization identity: a miss is
`found: false`, and it never reserves money or grants dispatch authority.

Non-goals: this is not arbitrary historical-body recovery or policy equivalence.
For example, a main-era hash containing a previously supplied unconfigured
region cannot be recovered after changing that region if the original value is
neither supplied on retry nor the stored execution region. Historical redundant
alias values not recoverable from the incoming values or frozen limit, and a
historical resolution missing from both the incoming identical body and frozen
snapshot, are not guessed. Changing `provider.only`, provider ordering,
`estimated_input_tokens`, tags or attribution is not an execution-only change;
changing the enclave fingerprint also conflicts. Other route types retain their
existing fingerprint rules. Replay neither creates a missing video job nor
provides fresh dispatch authority.

Concurrency non-goal: on legacy stores, the window between the later replay
lookup and `create_gateway_authorization` remains non-atomic. Main already has
this window for every route type; closing it is outside this change. The replay
and no-additional-hold guarantees above apply when the winner commits before
that later lookup, including during the loser's routing. Typed (Spanner) storage
arbitrates concurrent admission atomically. Legacy admission retains main's
key-limit hold, credit hold, and authorization creation with its existing error
handling and separate store transactions.

For example, a fixed-quote Venice authorization with token limits of `1` can
replay after the enclave sends `400000` and `video_resolution: "1080p"` because
BytePlus became eligible. Replay returns the winner's original authorization,
snapshot, route and hold without additional escrow or an invented tariff
acknowledgment when the winner is visible to either replay lookup. Settlement
uses only the frozen tariff, even after catalog changes or removal of the frozen
provider.

Operational precondition: the enclave changes introducing derived values,
Lore-Hex/quill-cloud-proxy#465 and #468, deploy **only after this router version
is live**. This bounded reconstruction is not a substitute for that rollout
order.

The authenticated enclave may send `X-Quill-Video-Allowed-Providers` on this
endpoint for video requests only. It supplies derived capability constraints
(for example, `byteplus` for seeded Seedance), never a public caller header.
The router accepts one header value of at most 4096 characters, containing
1–64 distinct, comma-separated, known canonical provider IDs matching
`[a-z0-9]+(?:-[a-z0-9]+)*`. Spaces and tabs around IDs are allowed; empty
members, duplicates, repeated header fields, and use on another route type
return HTTP 400 (`bad_request`). Catalog membership (including rejection of
aliases and unknown IDs) is checked only after a replay miss: removing a
provider must not prevent recovery of a frozen authorization. Absence preserves
existing routing. The header stays outside the authorization body and persisted
logical identity; the original caller `provider` policy remains fingerprinted.

Every keyed catalog video request carrying `request_fingerprint` looks up and validates
the existing authorization before live capability, tariff, or provider filtering.
Valid retries return the original hold with `idempotent_replay: true`, including
across header rollout, changed capability lists, or execution regions. A replay
grants no fresh dispatch authority and cannot recreate a missing job. On a miss,
the header intersects the effective caller policy (`only`, `ignore`, and nonempty
`order` when fallbacks are disabled) before route selection. All selected,
fallback, and frozen routes obey that intersection; no eligible route returns a
4xx before any funds are reserved. After an early miss, every legacy-store
request still performs the later replay lookup before either hold. Typed
(Spanner) storage retains its atomic duplicate arbitration.

An invalid resolution or its use on any other route returns HTTP 400
(`bad_request`). If resolution filtering removes every candidate, authorization
returns HTTP 400 (`provider_not_supported`). Token endpoints without a resolution
table retain their base rate only for 480p/720p.
