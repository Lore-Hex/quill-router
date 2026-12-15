# Astorias onboarding

Status: held, including managed and BYOK. A priced model or a working Bearer
key does not establish Confidential eligibility. Do not use the generic
Astorias API as a fallback from the dedicated endpoint.

## Discovery and direct tests

Run `python -m scripts.qualify_astorias_catalog` with the partner credential
provided via the process environment. The check validates the dedicated
partner catalog against the provider contract. It prints model IDs, not
credentials, partner rates, response content, or verification records. It
does not feed the hourly public price refresh or enable traffic.

On December 1 the dedicated catalog passed for GLM 5.3 Flash, GLM 5.3 Flash
Abliterated and Kimi K3.1 Pro Abliterated. One synthetic GLM Flash JSON call
and one SSE call returned the exact model and expected visible output, with
integer token usage, request IDs and normal completion. The SSE call ended
with `[DONE]`. These tests used the onboarding credential.

On December 2 the production credential was staged in GCP Secret Manager.
It authenticated to the dedicated Contract 2.1 catalog for all three models.
One synthetic JSON request and one SSE request to the dedicated endpoint
both returned HTTP 200 for `z-ai/glm-5.3-flash`, with the expected output,
request IDs, normal completion and consistent token counts. SSE ended with
`[DONE]`. Neither test went through TrustedRouter or verified customer billing
or Confidential eligibility. The other models and advanced capabilities have
not been inference-tested.

## Evidence needed to launch

1. Reconcile production account billing and model scope with the partner
   catalog and TrustedRouter retail billing. A successful inference request
   does not verify charges. Do not commit partner rates.
2. Obtain a documented challenge/report API or reference verifier and the
   independently approved workload release, measurements and model weights.
   Verify fresh CPU and GPU evidence for the exact serving release and model
   in the claimed `us-north-1` deployment. A region declaration is not proof.
3. Verify that the attested workload holds the inference key: bind the report
   to the TLS session carrying the request or encrypt to a key in the report.
   Review the path through proxies and from ingress to inference. Reject stale,
   mismatched or missing proofs before sending content; never downgrade.
4. Resolve the dedicated route's retention terms: whether security/abuse
   exceptions can retain content, whether KV data or offloads survive request
   completion, and the isolation and deletion boundaries for those caches.
   [Privacy policy](https://astorias.ai/legal/privacy) and
   [terms](https://astorias.ai/legal/terms) are not hardware evidence.
5. After guarded deployment, use the exact managed model and provider, with
   Confidential required and no fallback. Verify attribution, usage, billing,
   JSON and streaming through TrustedRouter, and verify failure on an
   ineligible route. Qualify only the model, region and key path tested.

Provider dashboard access is separate from serving eligibility. Use the normal
scoped viewer grant and authenticated sign-in; never use a provider API key
as a dashboard credential.
