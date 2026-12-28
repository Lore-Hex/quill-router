# Subquadratic (SubQ)

The authenticated [API catalog](https://api.subq.ai/v1/models) exposes SubQ
Savant chat models and the SubQ Snap decision model on GCP Credits-only routes:

- `subquadratic/subq-savant-1.4` (`subq-savant-1.4`, text-only chat, 4M context)
- `subquadratic/subq-savant-1.5` (`subq-savant-1.5`, text-only chat, 4M context)
- `subquadratic/subq-snap-1.3` (`subq-snap-1.3`, text-only decisions via `POST /v1/decide`, 393,216-token context, input-only billing)

There is no BYOK, strict ZDR, Confidential, Trusted, or inference residency
qualification. Zero data retention is enabled on TrustedRouter's managed
Subquadratic organization since 2026-12-25 (confirmed the same day by `403
zero_data_retention` when attempting to create a stored conversation). As
documented in SubQ's [data retention policy](https://docs.subq.ai/using-the-api/data-retention/),
this covers our managed Chat Completions and Decisions routes, not other
accounts; the gateway also sends `store: false` on Snap requests. SubQ always
records model, token counts, and timing; content flagged for a potential
violation of SubQ's Terms or Usage Policy is the exception and may be kept
while SubQ investigates, or longer when the law requires. Because of that
flagged-content exception, our reviewed managed routes are tracked in the
**No-store** tier (`min_privacy: "no_store"`), **not strict ZDR** (refused at
`min_privacy: "zdr"` and excluded from `trustedrouter/zdr`). Per SubQ's
[Terms of Service](https://subq.ai/terms), Customer Content is not used to
train or improve SubQ's foundational models.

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
fails closed on anything else. While sale rates are active, each row at a sale
tariff carries its own `pricing_valid_until` set to `2027-01-04T01:00:00+00:00`
(2027-01-03 17:00 PST, the end that <https://subq.ai/pricing> gives; the docs page
still showed the first end, December 27, when SubQ extended the sale), rows at list price carry none, and kept rows retain
their own deadline. At or after that deadline the adapter switches
automatically to list rates even if the docs page still displays the sale.
Rolling `-latest` aliases and retired IDs (`subq-snap-1.1`, `subq-snap-1.2`,
`subq-snap-preview`, `subq-preview`, `subq-1p2-medium`) are excluded; unseen
native IDs are recorded as non-routable rows awaiting review and never gain
the No-store label (nor does BYOK).

After the gateway release, verify streaming chat on Savant and a decision call
on Snap on each qualified GCP origin:

```json
{
  "model": "subquadratic/subq-savant-1.5",
  "provider": {"only": ["subquadratic"], "usage": "credits", "min_privacy": "no_store", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply with only PONG."}],
  "max_tokens": 512
}
```

Check the visible answer, one managed attempt, exact model match, measured
usage, No-store admission, and rejection under ZDR, Confidential, or Trusted
floors.
