# Onton

The only public identity is `stealth/red-dolphin@stealth/prepaid`. It
uses Credits, text chat and streaming, via the four GCP gateway regions.
The listing exception is specific to this model at **Open**. No BYOK,
zero-retention, attestation, image, file, tool or structured-output claim.
Never substitute the base model: it returned a different model ID.

Discovery reads the authenticated catalog. Both introductory upstream prices
are zero; the ordinary retail floor is $0.01 per million input tokens and
$0.01 per million output tokens. A paid tariff needs new review. Newly
discovered IDs and the base model remain unavailable.

Only the gateway translates to `onton/ontology-neural`. Never expose the
native ID as a second route, redirect, documentation link or model alias.
Keep the native discovery and expiry checks, and preserve old receipts.

Release the gateway before the catalog. Check `GET /v1/models/stealth/red-dolphin/endpoints`
and send a synthetic text request to `POST /v1/chat/completions`:

```json
{
  "model": "stealth/red-dolphin",
  "provider": {"only": ["stealth"], "usage": "credits", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply exactly PONG."}],
  "max_tokens": 32
}
```

Require the exact preview model, a single managed Stealth attempt, expected text and
reconciled usage and cost. Confirm that stricter privacy floors exclude it.
