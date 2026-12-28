# General Reasoning

The [API catalog](https://api.gr.inc/v1/models) lists one native model:
`relic-y2k-20b-chat`. The [model card](https://huggingface.co/GeneralReasoning/Relic-Y2K-20B-Chat)
describes a 131,072-token context and a December 1999 knowledge cutoff.
Use the Open, Credits-only route on GCP for text chat. There is no BYOK,
ZDR, Confidential, Trusted, or residency qualification.

The hourly refresh reads the public inventory and [Relic pricing](https://www.gr.inc/releases/relic).
The flat upstream rates are $0.10/M input and $0.30/M output. There is no
separate cache rate in the offer. Unknown IDs stay unpriced and unroutable;
a changed tariff or a new billing contract requires review. The API key
belongs only to the gateway, not to the refresh job.

The December 17 direct checks returned `relic-y2k-20b-chat/lc7chat-s3r400-step425`
in both response formats. The gateway verifies this exact resolved checkpoint
on every chunk, including usage. A changed checkpoint needs requalification.
The native usage total already includes reasoning in completion tokens.

After the gateway release, test both streaming and non-streaming on each
qualified origin with this request to `POST /v1/chat/completions`:

```json
{
  "model": "general-reasoning/relic-y2k-20b-chat",
  "provider": {"only": ["general-reasoning"], "usage": "credits", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply exactly PONG."}],
  "max_tokens": 512
}
```

Check the visible answer, one managed attempt, model, measured usage and charge.
A small output limit may be exhausted entirely by reasoning. Require rejection
with a ZDR or higher privacy floor.
