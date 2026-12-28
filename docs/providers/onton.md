# Onton

The only listed identity is `stealth/eliza-quark@stealth/prepaid`. It
uses Credits, text chat and streaming, via the four GCP gateway regions.
The listing exception is specific to this model at **Open**. No BYOK,
zero-retention, attestation, image, file, tool or structured-output claim.
The [provider's general privacy policy](https://www.iubenda.com/privacy-policy/77537026/full-legal)
does not establish zero retention of inference prompts or outputs.
Never substitute the base model: it returned a different model ID.

Discovery reads the authenticated catalog. Both introductory upstream prices
must be explicitly zero. The provider sponsors both input and output:
the customer price is $0, without the usual retail floor. The former name
`stealth/red-dolphin` resolves to the free route on new requests; prior
authorizations retain their original price. A paid tariff needs new review. Newly
discovered IDs and the base model remain unavailable.

Only the gateway translates to `onton/ontology-neural`. Never expose the
native ID as a second route, redirect, documentation link or model alias.
Keep the native discovery and expiry checks, and preserve old receipts.

Release the gateway before the catalog. Check `GET /v1/models/stealth/eliza-quark/endpoints`
and send a synthetic text request to `POST /v1/chat/completions`:

```json
{
  "model": "stealth/eliza-quark",
  "provider": {"only": ["stealth"], "usage": "credits", "allow_fallbacks": false},
  "messages": [{"role": "user", "content": "Reply exactly PONG."}],
  "max_tokens": 32
}
```

Require the exact preview model, a single managed Stealth attempt, expected text and
reconciled usage at zero cost. Confirm that stricter privacy floors exclude it.
