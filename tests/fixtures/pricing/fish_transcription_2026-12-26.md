| Model Name | Price through December 31, 2026 (USD) | Price from January 1, 2027 (USD) |
| - | - | - |
| `transcribe-2-pro` (recommended) | \$0.06 / audio hour (launch price) | \$0.16 / audio hour |
| `transcribe-1-pro` | \$0.36 / audio hour | \$0.36 / audio hour |
| `transcribe-1` | \$0.36 / audio hour | Retired: served and billed as `transcribe-2-pro` |
| `transcribe-stream-2` (Realtime ASR, recommended) | \$0.12 / session hour (launch price) | \$0.26 / session hour |
| Pro speaker diarization (`results.diarization_mode: "pro"` add-on for `transcribe-stream-2`) | +\$0.06 / session hour | +\$0.06 / session hour |
| `transcribe-stream-1` (Realtime ASR) | \$0.36 / session hour | \$0.36 / session hour |

For recordings, we recommend `transcribe-2-pro`, which handles multi-speaker conversations (speaker markers and speaker turns), long recordings, and inline emotion cues, and adds language hints, written or spoken numbers, a verbatim option, and key terms. All three file models use the [Speech to Text API](https://docs.fish.audio/api-reference/endpoint/openapi-v1/speech-to-text.md). Send the `model: transcribe-2-pro` or `model: transcribe-1-pro` HTTP header to select a Pro model; a request whose `model` header is missing or not an exact match is served and billed as `transcribe-1`. See [Transcribe 2](https://docs.fish.audio/developer-guide/models-pricing/models/transcribe-2.md).

Through December 31, 2026 (until January 1, 2027, 00:00 PT / 08:00 UTC), `transcribe-2-pro` is billed at a launch promotion price of \$0.06 / audio hour. From then on, it is billed at the list price of \$0.16 / audio hour.
