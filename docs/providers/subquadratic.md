# Subquadratic (SubQ)

The authenticated [API catalog](https://api.subq.ai/v1/models) exposes SubQ
Savant chat models and the SubQ Snap decision model on GCP Credits-only routes:

- `subquadratic/subq-savant-1.4` (`subq-savant-1.4`, text-only chat, 4M context)
- `subquadratic/subq-savant-1.5` (`subq-savant-1.5`, text-only chat, 4M context)
- `subquadratic/subq-snap-1.3` (`subq-snap-1.3`, text-only decisions via `POST /v1/decide`, 393,216-token context, input-only billing)

There is no BYOK, Confidential, Trusted, or inference residency qualification.
Zero data retention is enabled on TrustedRouter's managed Subquadratic
organization since December 25, 2026 (confirmed the same day by `403
zero_data_retention` when attempting to create a stored conversation). As
documented in SubQ's [data retention policy](https://docs.subq.ai/using-the-api/data-retention/),
this covers our managed Chat Completions and Decisions routes, not other
accounts; the gateway also sends `store: false` on Snap requests. SubQ always
records model, token counts, and timing; content flagged for a possible
violation of its terms may be kept while it investigates, or longer when the
law requires; and content is not used for training.

Savant always reasons (`reasoning_effort: "none"` returns 400; `reasoning` in
stream chunks is encrypted) and requires `temperature` to be omitted or `1`
(the catalog omits `temperature` from `supported_parameters`). TrustedRouter
serves Savant as text-only because image input costs double and version 1.4
does not report image tokens. Snap is served as text-only decisions with free
output (`output_tokens` is always `0`).

The hourly refresh reads `/v1/models` and per-version pricing from
`https://docs.subq.ai/markdown/using-the-api/models.md`. It accepts only the
exact reviewed 50%-off launch sale tariff (Savant `$0.05/$0.005/$0.25`, Snap
`$0.02/$0`) or list tariff (Savant `$0.10/$0.01/$0.50`, Snap `$0.04/$0`) and
fails closed on anything else. While sale rates are active, the manifest sets
`pricing_valid_until` to `2026-12-28T07:59:00+00:00` (2026-12-27 23:59 PST),
and at or after that deadline the adapter switches automatically to list rates
even if the docs page still displays the sale. Rolling `-latest` aliases and
retired IDs (`subq-snap-1.1`, `subq-snap-1.2`, `subq-snap-preview`,
`subq-preview`, `subq-1p2-medium`) are excluded; unseen native IDs are recorded
as non-routable rows awaiting review and never inherit ZDR approval.

After the gateway release, verify streaming chat on Savant and a decision call
on Snap on each qualified GCP origin:

```json
{
  "model": "subquadratic/subq-savant-1.5",
  "provider": {"only": ["subquadratic"], "usage": "credits", "min_privacy": "zdr", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply with only PONG."}],
  "max_tokens": 512
}
```

Check the visible answer, one managed attempt, exact model match, measured
usage, ZDR admission, and rejection under Confidential or Trusted floors.
