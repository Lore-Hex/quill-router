# Prime Intellect inventory (not activated)

The [Prime Inference API](https://www.primeintellect.ai/inference) distinguishes
Prime Hosted from Prime Gateway. Preserve the original case and the service
class for each upstream model. To inspect the public inventory without a key:

```sh
uv run python -m scripts.pricing.prime_intellect_inventory
```

This reader does not publish models, make inference calls, grant key scopes,
or write prices. Price fields are upstream USD per **million** tokens, not TR
retail rates. An explicit zero output tariff is not a missing price. Missing
cache pricing is not a zero cache rate. Task metadata distinguishes chat,
decisions, transcription, embeddings, and reranking. An unspecified task
needs separate evidence before selecting an API path or advertising features.

Before registering customer routes:

1. Verify that the account terms cover routing and billing API traffic for
   each proposed serving class. API key permissions and a successful model-list
   request do not establish this. See the [Platform Terms, sections 4 and
   5](https://www.primeintellect.ai/terms-of-service) and, for an Online
   Order, [MSA Exhibit A](https://www.primeintellect.ai/online-msa).
2. Verify a funded inference account using bounded synthetic traffic. An
   insufficient-funds response is a stop condition, not a reason to grant
   compute or admin permissions or try the whole inventory.
3. Qualify model identity, modality, supported endpoint, metering (including
   audio units and cache charges), and actual production privacy policy.
   Do not inherit confidentiality, ZDR, or a geography from a model's
   other routes.
4. Deploy gateway support before publishing the corresponding routes. Verify
   a pinned, no-fallback TR request and its settled usage before reporting
   a route live.
