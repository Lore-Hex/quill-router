# Google Decisions

Google AI Studio lists `gemini-decision-1` with the `createDecision` method.
TrustedRouter's model ID is `google/gemini-decision-1`. The integration targets
`POST /v1/decide`, not Chat Completions or Vertex. Initial support is text
and structured JSON state, with boolean, choice, or score questions. The
Google adapter sends one request to the native Decisions API. It does not
support streaming, images, or BYOK.

The Standard paid tariff is $0.10 per million input tokens and no output charge.
The standard router markup makes the Credits rate $0.1055 per million input
tokens. Billing uses the upstream input count, not the number of answers.
This is an ordinary AI Studio route, not a ZDR or Confidential endpoint.

Discovery alone does not activate the route. Keep the manifest held until the
gateway release is qualified; verify the exact Google AI Studio prepaid endpoint
and its single-attempt receipt before reporting production availability.

Sources: [Google Decisions API](https://aistudio.google.com/api-reference/decisions)
and [model and pricing](https://aistudio.google.com/docs/models/gemini-decision-1#pricing).
