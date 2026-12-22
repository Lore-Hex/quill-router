# Model Aliases

`nyte/` is an alternate spelling of `trustedrouter/`. These four model IDs are
equivalent:

- `trustedrouter/auto`
- `trustedrouter/auto-routing`
- `nyte/auto`
- `nyte/auto-routing`

The same namespace alias applies to named models and primitives, for example
`nyte/socrates-2.0` and `trustedrouter/socrates-2.0`. It also applies to custom
`user-*` model IDs. It does not rename models, change versions, or create a new
routing policy. Privacy requirements, routing suffixes, and provider restrictions
are unchanged.

The catalog keeps one canonical entry and publishes accepted spellings in
`trustedrouter.aliases`. Model page links redirect to the canonical page.
Unknown names remain errors, never an implicit request for automatic routing.

## Switching from OpenRouter

Use your TrustedRouter key and base URL. For the models below you can keep
the OpenRouter `model` string, including in a model fallback list. Prices,
provider availability, and privacy settings are those of the canonical
TrustedRouter model, not OpenRouter's. Use
[`/v1/models`](https://trustedrouter.com/v1/models) to find canonical IDs
and their published `trustedrouter.aliases`.

To check one ID without reading the whole list, ask for its routes. It needs
no API key and takes either spelling:

```bash
curl -fsS https://trustedrouter.com/v1/models/deepseek/deepseek-chat/endpoints \
  | jq -r '[.data[].endpoint_id | split("@")[0]] | unique[]'
# deepseek/deepseek-v3
```

An accepted alias returns the canonical model's routes. The part of each
`endpoint_id` before the `@` is the canonical ID. An `author/slug` ID
with no routes, such as a misspelled one, returns an empty `data` list. There
is no single-model `GET /v1/models/{author}/{slug}`: it returns 404 for
canonical IDs and aliases alike, so use `/endpoints` or the list.

| Accepted OpenRouter ID | TrustedRouter model |
| --- | --- |
| `amazon/ergo-1.0` | [`amazon/ergo`](https://trustedrouter.com/models/amazon/ergo) |
| `deepseek/deepseek-chat` | [`deepseek/deepseek-v3`](https://trustedrouter.com/models/deepseek/deepseek-v3) |
| `deepseek/deepseek-chat-v3-0324` | [`deepseek/deepseek-v3-0324`](https://trustedrouter.com/models/deepseek/deepseek-v3-0324) |
| `deepseek/deepseek-chat-v3.1` | [`deepseek/deepseek-v3.1`](https://trustedrouter.com/models/deepseek/deepseek-v3.1) |
| `meta-llama/llama-4-scout` | [`meta-llama/llama-4-scout-17b-16e-instruct`](https://trustedrouter.com/models/meta-llama/llama-4-scout-17b-16e-instruct) |
| `meta/muse-glimmer-30b` | [`meta-models/muse-glimmer-30b`](https://trustedrouter.com/models/meta-models/muse-glimmer-30b) |
| `mistralai/mistral-large-4-0` | [`mistralai/mistral-large-4`](https://trustedrouter.com/models/mistralai/mistral-large-4) |
| `mistralai/mistral-medium-3-5` | [`mistralai/mistral-medium-3.5-128b`](https://trustedrouter.com/models/mistralai/mistral-medium-3.5-128b) |
| `mistralai/mistral-nemo` | [`mistralai/mistral-nemo-instruct-2407`](https://trustedrouter.com/models/mistralai/mistral-nemo-instruct-2407) |
| `mistralai/mistral-small-3.2-24b-instruct` | [`mistralai/mistral-small-3.2-24b-instruct-2506`](https://trustedrouter.com/models/mistralai/mistral-small-3.2-24b-instruct-2506) |
| `nousresearch/hermes-4-405b` | [`NousResearch/Hermes-4-405B`](https://trustedrouter.com/models/NousResearch/Hermes-4-405B) |
| `qwen/qwen-2.5-72b-instruct` | [`qwen/qwen2.5-72b-instruct`](https://trustedrouter.com/models/qwen/qwen2.5-72b-instruct) |
| `qwen/qwen-2.5-coder-32b-instruct` | [`qwen/qwen2.5-coder-32b-instruct`](https://trustedrouter.com/models/qwen/qwen2.5-coder-32b-instruct) |
| `qwen/qwen3-235b-a22b-2507` | [`qwen/qwen3-235b-a22b-instruct-2507`](https://trustedrouter.com/models/qwen/qwen3-235b-a22b-instruct-2507) |
| `qwen/qwen3-coder` | [`qwen/qwen3-coder-480b-a35b-instruct`](https://trustedrouter.com/models/qwen/qwen3-coder-480b-a35b-instruct) |

Only reviewed model identities are aliased. A similarly named checkpoint or
another provider's auto-router is not a substitute. This mapping does not
remove `:free`, `:batch`, or `:tee` to make a request succeed.
