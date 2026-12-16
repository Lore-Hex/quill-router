"""What the attested gateway verifies about each confidential upstream provider.

Public, hand-maintained mirror of quill-cloud-proxy@fa58bba9 (enclave-go). Every
row describes a check the gateway runs before it forwards a request, and every
gap is one a reader would want to know before trusting that route. Keep it
conservative: a row may only claim what the cited gateway source does.

``tests/test_upstream_verification.py`` fails when a provider the catalog marks
as confidential compute has no row here, so new confidential providers must be
described before they ship. Rendered at /trust/providers and
/trust/providers.json.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

GATEWAY_REPO = "https://github.com/Lore-Hex/quill-cloud-proxy"
GATEWAY_COMMIT = "fa58bba9246111654080bd45f3385f0824073920"
REGISTRY_AS_OF = "2026-12-16"

# Gateway-wide limits that apply to every row below.
COMMON_GAPS: tuple[str, ...] = (
    "The TrustedRouter gateway decrypts your request inside its own attested "
    "workload before forwarding it. Encryption is end to end to the gateway, "
    "then from the gateway to the provider, not from your client to the model.",
    "On GCP the gateway proves itself with a Google Confidential Space token, "
    "which is Google's signed verdict about the hardware, not the raw Intel "
    "TDX quote. The Azure gateway serves its raw AMD SEV-SNP report.",
    "A verification proves what the provider was running when it was checked. "
    "It says nothing on its own about the provider's retention policy.",
)


@dataclass(frozen=True)
class SourceRef:
    label: str
    path: str  # path inside quill-cloud-proxy at GATEWAY_COMMIT

    @property
    def url(self) -> str:
        return f"{GATEWAY_REPO}/blob/{GATEWAY_COMMIT}/{self.path}"


@dataclass(frozen=True)
class UpstreamVerification:
    provider: str
    name: str
    scope: str
    verified: tuple[str, ...]
    cadence: str
    trust_root: str
    fails_closed: bool
    signed_verdict: bool
    policy: str | None
    gaps: tuple[str, ...]
    sources: tuple[SourceRef, ...]

    @property
    def verified_by_gateway(self) -> bool:
        return bool(self.verified)

    def as_json(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "name": self.name,
            "scope": self.scope,
            "verified_by_gateway": self.verified_by_gateway,
            "verified": list(self.verified),
            "cadence": self.cadence,
            "trust_root": self.trust_root,
            "fails_closed": self.fails_closed,
            "signed_verdict_in_receipt": self.signed_verdict,
            "receipt_policy": self.policy,
            "gaps": list(self.gaps),
            "sources": [{"label": s.label, "url": s.url} for s in self.sources],
        }


_LLM = "enclave-go/internal/llm"

UPSTREAM_VERIFICATIONS: tuple[UpstreamVerification, ...] = (
    UpstreamVerification(
        provider="tinfoil",
        name="Tinfoil",
        scope="All Tinfoil routes.",
        verified=(
            "AMD SEV-SNP attestation report of Tinfoil's confidential model router.",
            "The router's code measurement against Tinfoil's Sigstore-signed GitHub release.",
            "Two independent fetch paths must agree before the router is trusted.",
            "Every TLS connection to Tinfoil is pinned to the key bound in that attestation.",
        ),
        cadence=(
            "Full verification re-runs every 10 minutes. Each request checks the "
            "current verification is valid and each TLS handshake checks the key pin."
        ),
        trust_root="AMD (VCEK chain), Sigstore, Tinfoil's GitHub releases",
        fails_closed=True,
        signed_verdict=True,
        policy="tinfoil-snp-dual-source-v1",
        gaps=(
            "Attests Tinfoil's router, not the individual model enclave behind it. "
            "Tinfoil has said it is redesigning this.",
            "Accepts any measurement Tinfoil publishes in a signed release; "
            "TrustedRouter does not pin an allowlist of code versions.",
        ),
        sources=(
            SourceRef("Tinfoil verifier", f"{_LLM}/tinfoil_attest.go"),
            SourceRef("Attestation sidecar", "enclave-go/sidecar/main.go"),
        ),
    ),
    UpstreamVerification(
        provider="chutes",
        name="Chutes",
        scope="Chutes TEE models in the gateway's confidential route list.",
        verified=(
            "Intel TDX quote for the serving instance, bound to a fresh 32-byte "
            "nonce from the gateway and to the instance's end-to-end encryption key.",
            "The instance's measurements against a list pinned in the gateway image.",
            "The instance's NVIDIA GPU attestation, checked through NVIDIA's NRAS service.",
            "The request is encrypted to that instance's attested key (ML-KEM).",
        ),
        cadence=(
            "Per instance and key, reused for up to 2 minutes; fresh evidence "
            "whenever a client asks for provider evidence to be stapled."
        ),
        trust_root="Intel (TDX), NVIDIA (NRAS), measurement list pinned by TrustedRouter",
        fails_closed=True,
        signed_verdict=True,
        policy="chutes-tdx-nvidia-e2e-v1",
        gaps=(
            "GPU verification relies on NVIDIA's remote NRAS service.",
            "The pinned measurements are the ones Chutes publishes.",
            "Not on TrustedRouter's Trusted operator list.",
        ),
        sources=(
            SourceRef("Chutes E2EE client", f"{_LLM}/chutes_e2ee.go"),
            SourceRef("Chutes verifier", "enclave-go/sidecar/chutes_verify.go"),
        ),
    ),
    UpstreamVerification(
        provider="near-ai",
        name="NEAR AI",
        scope="NEAR AI routes.",
        verified=(
            "Intel TDX quote bound to a fresh nonce and to the live TLS key of each connection.",
            "Pinned compose hash and deployment log for the serving workload.",
            "NVIDIA GPU attestation for the serving machine.",
        ),
        cadence="Per connection, reused for up to 2 minutes.",
        trust_root="Intel (TDX), NVIDIA, policy pinned by TrustedRouter",
        fails_closed=True,
        signed_verdict=False,
        policy=None,
        gaps=(
            "The verdict is not yet carried in TrustedRouter's signed receipt.",
        ),
        sources=(
            SourceRef("NEAR AI adapter", f"{_LLM}/near_ai.go"),
            SourceRef("NEAR AI verifier", "enclave-go/sidecar/near_ai_verify.go"),
        ),
    ),
    UpstreamVerification(
        provider="privatemode",
        name="Privatemode",
        scope="Privatemode routes.",
        verified=(
            "Edgeless Systems' Privatemode proxy runs inside the measured gateway "
            "image with a manifest embedded at build time, and verifies the "
            "Privatemode deployment before it releases encryption keys.",
        ),
        cadence="Before each key release, by the Privatemode proxy.",
        trust_root="Privatemode proxy and manifest, both part of the gateway image digest",
        fails_closed=True,
        signed_verdict=False,
        policy=None,
        gaps=(
            "Verification is delegated to Privatemode's own proxy; TrustedRouter "
            "does not re-verify it or record when it last passed.",
            "The verdict is not yet carried in TrustedRouter's signed receipt.",
        ),
        sources=(
            SourceRef("Privatemode client", "enclave-go/internal/privatemode/client.go"),
            SourceRef("Privatemode adapter", f"{_LLM}/privatemode.go"),
        ),
    ),
    UpstreamVerification(
        provider="maple",
        name="Maple",
        scope="Maple-managed models only; no bring-your-own-key.",
        verified=(
            "AWS Nitro attestation document of Maple's front enclave, with PCR0 "
            "checked against a pin or Maple's signed release history.",
        ),
        cadence="Per request.",
        trust_root="AWS Nitro, Maple's signed release history",
        fails_closed=True,
        signed_verdict=False,
        policy=None,
        gaps=(
            "Attests Maple's front enclave; the workers behind it are trusted through Maple.",
            "The verdict is not yet carried in TrustedRouter's signed receipt.",
        ),
        sources=(
            SourceRef("Maple client", "enclave-go/internal/maple/client.go"),
            SourceRef("Maple adapter", f"{_LLM}/maple.go"),
        ),
    ),
    UpstreamVerification(
        provider="phala",
        name="Phala",
        scope="One managed embedding route.",
        verified=(
            "Intel TDX attestation with a fresh nonce and a pinned TLS key.",
            "Phala's signed receipt on each response.",
        ),
        cadence="Attestation reused for up to 1 minute; receipt checked per response.",
        trust_root="Intel (TDX), key pinned by TrustedRouter",
        fails_closed=True,
        signed_verdict=False,
        policy=None,
        gaps=(
            "Covers the embedding route only.",
            "The verdict is not yet carried in TrustedRouter's signed receipt.",
        ),
        sources=(SourceRef("Phala adapter", f"{_LLM}/phala_gcp.go"),),
    ),
    UpstreamVerification(
        provider="confidential-ai",
        name="Confidential AI",
        scope="One managed text model.",
        verified=(
            "The provider's attestation through an isolated verifier, against a "
            "pinned policy hash and a minimum revision.",
        ),
        cadence="Verdict reused for up to 1 minute.",
        trust_root="Policy pinned by TrustedRouter",
        fails_closed=True,
        signed_verdict=False,
        policy=None,
        gaps=(
            "No provider-side end-to-end encryption.",
            "The verdict is not yet carried in TrustedRouter's signed receipt.",
        ),
        sources=(SourceRef("Confidential AI adapter", f"{_LLM}/confidential_ai.go"),),
    ),
    UpstreamVerification(
        provider="zero-g",
        name="0G",
        scope="0G routes.",
        verified=(),
        cadence="Not verified by TrustedRouter.",
        trust_root="None",
        fails_closed=False,
        signed_verdict=False,
        policy=None,
        gaps=("TrustedRouter does not verify 0G's attestation.",),
        sources=(),
    ),
)

# Providers in the catalog's confidential-compute set that are not upstreams
# the gateway forwards to. TrustedRouter's own gateway is covered on /trust.
NOT_UPSTREAM_PROVIDERS = frozenset({"trustedrouter"})

VERIFY_YOURSELF: tuple[tuple[str, str], ...] = (
    (
        "Ask for a signed receipt",
        "Send X-Inference-Receipt with a fresh nonce. On Tinfoil and Chutes the "
        "receipt names the policy above and when the provider was verified; add "
        "X-Upstream-Attestation: true to get the provider's own evidence stapled.",
    ),
    (
        "Verify the receipt",
        "Check the receipt signature against /trust/receipt-keys.json, then the "
        "gateway itself on /trust.",
    ),
)


def by_provider() -> dict[str, UpstreamVerification]:
    return {row.provider: row for row in UPSTREAM_VERIFICATIONS}


def upstream_verification_payload() -> dict[str, Any]:
    return {
        "as_of": REGISTRY_AS_OF,
        "gateway_repo": GATEWAY_REPO,
        "gateway_commit": GATEWAY_COMMIT,
        "common_gaps": list(COMMON_GAPS),
        "providers": [row.as_json() for row in UPSTREAM_VERIFICATIONS],
    }
