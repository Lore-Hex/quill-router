# Who reads the direct-provider API keys in Secret Manager.
#
# The GCP enclave fleet (quill-cloud-proxy tools/deploy-gcp-mig.sh, WORKLOAD_SA
# quill-workload) reads every provider key its VM metadata names, and its
# rollout refuses to start unless each named secret grants that account
# roles/secretmanager.secretAccessor (tools/verify-gcp-runtime-secret-access.py).
# These grants used to be added by hand, one per new provider, so a provider
# missing its binding blocked every GCP deploy at the preflight.
#
# direct_provider_secret_ids is the one list of those keys. Both readers below
# iterate it, and the hourly price refresh's provider keys
# (ci_prices_secret_ids in infra/ci_identities.tf) must be drawn from it too: a
# precondition there and tests/test_ci_identities.py fail when one is not.
#
# Source of the list: the secret names in quill-cloud-proxy's
# tools/deploy-gcp-mig.sh (QUILL_*_SECRET defaults and the
# configure_optional_provider_secret calls) and the SecretName fields of
# enclave-go/internal/directproviders/providers.go, less what is not a
# provider credential (prompts, device keys, the internal gateway token, the
# ACME account key). A new provider key is added here in the same change that
# adds it to the enclave, after scripts/deploy/secrets.sh creates the secret:
# a binding on a missing secret fails the apply. Named by the enclave but not yet
# created, so left out until they exist:
#   trustedrouter-baidu-api-key, trustedrouter-darkbloom-api-key,
#   trustedrouter-fal-standby-api-key, trustedrouter-huggingface-api-key,
#   trustedrouter-minimax-standby-api-key, trustedrouter-riverflow-api-key,
#   trustedrouter-vultr-api-key
#
# Every binding is google_secret_manager_secret_iam_member, which adds one member
# and leaves the secret's other readers alone. Grants that already exist by
# hand are adopted without an import: creating an existing member is a no-op.

locals {
  direct_provider_secret_ids = [
    "quill-openrouter-key",
    "trustedrouter-abliterate-api-key",
    "trustedrouter-abliteration-api-key",
    "trustedrouter-aion-labs-api-key",
    "trustedrouter-akashml-api-key",
    "trustedrouter-alibaba-api-key",
    "trustedrouter-anthropic-api-key",
    "trustedrouter-arcee-api-key",
    "trustedrouter-atlas-cloud-api-key",
    "trustedrouter-azure-api-key",
    "trustedrouter-baseten-api-key",
    "trustedrouter-bedrock-api-key",
    "trustedrouter-bfl-api-key",
    "trustedrouter-boundless-api-key",
    "trustedrouter-byteplus-api-key",
    "trustedrouter-cerebras-api-key",
    "trustedrouter-chutes-api-key",
    "trustedrouter-cloudflare-workers-ai-api-token",
    "trustedrouter-cohere-api-key",
    "trustedrouter-confidential-ai-api-key",
    "trustedrouter-context-dev-api-key",
    "trustedrouter-coralbricks-api-key",
    "trustedrouter-crusoe-api-key",
    "trustedrouter-databricks-host",
    "trustedrouter-databricks-token",
    "trustedrouter-databricks-unity-token",
    "trustedrouter-decart-api-key",
    "trustedrouter-deepinfra-api-key",
    "trustedrouter-deepseek-api-key",
    "trustedrouter-digitalocean-api-key",
    "trustedrouter-doubleword-api-key",
    "trustedrouter-elevenlabs-api-key",
    "trustedrouter-engy-api-key",
    "trustedrouter-exa-api-key",
    "trustedrouter-fal-api-key",
    "trustedrouter-featherless-api-key",
    "trustedrouter-fireworks-api-key",
    "trustedrouter-fortanix-api-key",
    "trustedrouter-friendli-api-key",
    "trustedrouter-gemini-api-key",
    "trustedrouter-general-reasoning-api-key",
    "trustedrouter-gmi-api-key",
    "trustedrouter-greenference-api-key",
    "trustedrouter-grok-api-key",
    "trustedrouter-heabsy-api-key",
    "trustedrouter-hetzner-api-key",
    "trustedrouter-hixtube-api-key",
    "trustedrouter-inception-api-key",
    "trustedrouter-inceptron-api-key",
    "trustedrouter-io-net-api-key",
    "trustedrouter-jina-api-key",
    "trustedrouter-juice-api-key",
    "trustedrouter-kimi-api-key",
    "trustedrouter-kling-api-key",
    "trustedrouter-krea-api-key",
    "trustedrouter-lebrel-api-key",
    "trustedrouter-lightning-api-key",
    "trustedrouter-liquid-api-key",
    "trustedrouter-lithosai-api-key",
    "trustedrouter-ltx-api-key",
    "trustedrouter-lyber-api-key",
    "trustedrouter-lyceum-api-key",
    "trustedrouter-makora-api-key",
    "trustedrouter-mancer-api-key",
    "trustedrouter-maple-api-key",
    "trustedrouter-meta-api-key",
    "trustedrouter-minimax-api-key",
    "trustedrouter-mistral-api-key",
    "trustedrouter-morph-api-key",
    "trustedrouter-muna-api-key",
    "trustedrouter-near-ai-api-key",
    "trustedrouter-nebius-api-key",
    "trustedrouter-negbeta-api-key",
    "trustedrouter-neurometric-api-key",
    "trustedrouter-nextbit-api-key",
    "trustedrouter-nextbit-eu-api-key",
    "trustedrouter-novita-api-key",
    "trustedrouter-nscale-api-key",
    "trustedrouter-nvidia-nim-api-key",
    "trustedrouter-onton-api-key",
    "trustedrouter-openai-api-key",
    "trustedrouter-openuncensored-api-key",
    "trustedrouter-parasail-api-key",
    "trustedrouter-particle-api-key",
    "trustedrouter-pearl-api-key",
    "trustedrouter-perceptron-inc-api-key",
    "trustedrouter-perplexity-api-key",
    "trustedrouter-phala-confidential-api-key",
    "trustedrouter-primalabs-api-key",
    "trustedrouter-privatemode-api-key",
    "trustedrouter-recraft-api-key",
    "trustedrouter-refuseless-api-key",
    "trustedrouter-regolo-api-key",
    "trustedrouter-reka-api-key",
    "trustedrouter-relace-api-key",
    "trustedrouter-river-api-key",
    "trustedrouter-runway-api-key",
    "trustedrouter-sail-research-api-key",
    "trustedrouter-sakana-api-key",
    "trustedrouter-sambanova-api-key",
    "trustedrouter-scaledown-api-key",
    "trustedrouter-scaleway-api-key",
    "trustedrouter-siliconflow-api-key",
    "trustedrouter-stepfun-api-key",
    "trustedrouter-streamlake-api-key",
    "trustedrouter-subquadratic-api-key",
    "trustedrouter-system1models-eu-api-key",
    "trustedrouter-system1models-global-api-key",
    "trustedrouter-telluvian-api-key",
    "trustedrouter-telnyx-api-key",
    "trustedrouter-tencent-tokenhub-api-key",
    "trustedrouter-thinking-machines-api-key",
    "trustedrouter-tinfoil-api-key",
    "trustedrouter-together-api-key",
    "trustedrouter-typesafe-api-key",
    "trustedrouter-upstage-api-key",
    "trustedrouter-venice-api-key",
    "trustedrouter-vercel-ai-gateway-api-key",
    "trustedrouter-voyage-api-key",
    "trustedrouter-wafer-api-key",
    "trustedrouter-wandb-api-key",
    "trustedrouter-xiaomi-api-key",
    "trustedrouter-zai-api-key",
    "trustedrouter-zero-g-api-key",
    "trustedrouter-zro-api-key",
  ]

  # The accounts granted every key above, from the reader inventory in
  # infra/secret_reader_alert.tf.
  direct_provider_secret_readers = {
    enclave_workload = local.secret_readers["enclave_workload"]
    deploy           = local.secret_readers["deploy"]
  }
}

resource "google_secret_manager_secret_iam_member" "direct_provider_secret_reader" {
  for_each = {
    for pair in setproduct(keys(local.direct_provider_secret_readers), local.direct_provider_secret_ids) :
    "${pair[0]}/${pair[1]}" => { reader = pair[0], secret_id = pair[1] }
    # These keys are bootstrapped inside the measured workload; deploy needs no key bytes.
    if !(pair[0] == "deploy" && contains(["trustedrouter-perceptron-inc-api-key", "trustedrouter-doubleword-api-key", "trustedrouter-hetzner-api-key", "trustedrouter-lithosai-api-key", "trustedrouter-onton-api-key", "trustedrouter-general-reasoning-api-key", "trustedrouter-river-api-key", "trustedrouter-subquadratic-api-key", "trustedrouter-heabsy-api-key", "trustedrouter-refuseless-api-key", "trustedrouter-lebrel-api-key", "trustedrouter-openuncensored-api-key"], pair[1]))
  }

  project   = local.gcp_project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.direct_provider_secret_readers[each.value.reader]}"
}
