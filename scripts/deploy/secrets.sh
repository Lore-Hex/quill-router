#!/usr/bin/env bash
# Phase 3: push provider/OAuth/SES/Stripe secrets to Secret Manager and
# grant the Cloud Run runtime service account access to them. Reads
# values from $TR_LOCAL_KEYS_FILE (~/.quill_cloud_keys.private by default)
# or from the current shell environment.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/deploy/_lib.sh
source "${SCRIPT_DIR}/_lib.sh"

validate_synthetic_monitor_candidate() {
  local value="$1"
  local repo_root
  local -a python_cmd
  repo_root="$(cd "${SCRIPT_DIR}/../.." && pwd)"
  if [ -x "${repo_root}/.venv/bin/python" ]; then
    python_cmd=("${repo_root}/.venv/bin/python")
  elif command -v uv >/dev/null 2>&1; then
    python_cmd=(uv run python)
  else
    echo "ERROR: synthetic monitor validation requires the project venv or uv." >&2
    return 1
  fi
  log "validating synthetic monitor key against the dedicated production workspace"
  printf '%s' "$value" | (
    cd "$repo_root"
    TR_STORAGE_BACKEND=spanner-clickhouse \
      TR_GCP_PROJECT_ID="$PROJECT_ID" \
      TR_SPANNER_INSTANCE_ID="$SPANNER_INSTANCE_ID" \
      TR_SPANNER_DATABASE_ID="$SPANNER_DATABASE_ID" \
      PYTHONPATH=src:. \
      "${python_cmd[@]}" scripts/validate_synthetic_monitor_key.py
  ) >/dev/null
}

ensure_secret_from_env_file() {
  local env_name="$1"
  local secret_name="$2"
  shift 2 || true
  local value
  value="${!env_name:-}"
  if [ -z "$value" ]; then
    local alias
    for alias in "$@"; do
      value="${!alias:-}"
      if [ -n "$value" ]; then
        break
      fi
    done
  fi
  if [ -z "$value" ]; then
    value="$(read_key_file_var "$env_name" "$@")"
  fi
  if [ -z "$value" ]; then
    return 0
  fi
  if [ "$secret_name" = "trustedrouter-synthetic-monitor-api-key" ]; then
    validate_synthetic_monitor_candidate "$value"
  fi
  ensure_secret_value "$secret_name" "$value"
  log "uploaded secret ${secret_name}"
}

require_secret_from_env_file() {
  local env_name="$1"
  local secret_name="$2"
  shift 2 || true
  local value
  value="${!env_name:-}"
  if [ -z "$value" ]; then
    value="$(read_key_file_var "$env_name" "$@")"
  fi
  if [ -z "$value" ]; then
    if gc secrets describe "$secret_name" >/dev/null 2>&1; then
      log "using existing secret ${secret_name}"
      return 0
    fi
    echo "ERROR: ${env_name} is required for production deploy." >&2
    echo "Set it in ${KEY_FILE} or export ${env_name}, then re-run." >&2
    exit 1
  fi
  ensure_secret_value "$secret_name" "$value"
  log "uploaded secret ${secret_name}"
}

ensure_secret_from_prompt_file() {
  local secret_name="$1"
  local prompt_file="$2"
  local section="$3"
  local value
  if [ ! -f "$prompt_file" ]; then
    if gc secrets describe "$secret_name" >/dev/null 2>&1; then
      log "using existing prompt secret ${secret_name}"
    else
      log "WARN: prompt file ${prompt_file} missing; ${secret_name} not uploaded"
    fi
    return 0
  fi
  value="$(python3 - "$prompt_file" "$section" <<'PY'
from pathlib import Path
import re
import sys

path = Path(sys.argv[1])
section = sys.argv[2]
text = path.read_text()
match = re.search(
    rf"^##\s+{re.escape(section)}\s*$.*?```(?:text)?\s*\n(.*?)\n```",
    text,
    flags=re.M | re.S,
)
if not match:
    raise SystemExit(f"section not found: {section}")
print(match.group(1).strip())
PY
)"
  if [ -z "$value" ]; then
    echo "ERROR: ${prompt_file} section '${section}' is empty." >&2
    exit 1
  fi
  ensure_secret_value "$secret_name" "$value"
  log "uploaded prompt secret ${secret_name}"
}

ensure_secret_from_env_file "ANTHROPIC_API_KEY" "trustedrouter-anthropic-api-key" "CLAUDE_API_KEY"
ensure_secret_from_env_file "OPENAI_API_KEY" "trustedrouter-openai-api-key" "CHATGPT_API_KEY"
# Sora cannot run under TrustedRouter's ZDR-enabled OpenAI organization. Keep
# video credentials separate so enabling Sora can never weaken text privacy.
ensure_secret_from_env_file "OPENAI_VIDEO_API_KEY" "trustedrouter-openai-video-api-key"
# Prefer the explicitly named AI Studio key. GEMINI_API_KEY remains a
# compatibility fallback for older environments and key files.
ensure_secret_from_env_file "GOOGLE_AI_STUDIO_KEY" "trustedrouter-gemini-api-key" "GEMINI_API_KEY"
ensure_secret_from_env_file "CEREBRAS_API_KEY" "trustedrouter-cerebras-api-key"
ensure_secret_from_env_file "TYPESAFE_API_KEY" "trustedrouter-typesafe-api-key"
ensure_secret_from_env_file "VERCEL_AI_GATEWAY_API_KEY" "trustedrouter-vercel-ai-gateway-api-key" "VERCEL_API_KEY"
ensure_secret_from_env_file "DEEPSEEK_API_KEY" "trustedrouter-deepseek-api-key"
ensure_secret_from_env_file "MISTRAL_API_KEY" "trustedrouter-mistral-api-key"
ensure_secret_from_env_file "KIMI_API_KEY" "trustedrouter-kimi-api-key" "MOONSHOT_API_KEY"
ensure_secret_from_env_file "ZAI_API_KEY" "trustedrouter-zai-api-key" "ZHIPU_API_KEY" "Z_AI_API_KEY"
ensure_secret_from_env_file "TOGETHER_API_KEY" "trustedrouter-together-api-key" "TOGETHERAI_API_KEY" "TOGETHER_AI_API_KEY"
ensure_secret_from_env_file "FIREWORKS_API_KEY" "trustedrouter-fireworks-api-key" "FIREWORKS_AI_API_KEY"
ensure_secret_from_env_file "DEEPINFRA_API_KEY" "trustedrouter-deepinfra-api-key"
# Cohere — embeddings only (native /v2/embed in the enclave). Reads
# COHERE_API_KEY from ~/.quill_cloud_keys.private. Runtime read access comes
# from the project-level secretAccessor binding (infra.sh), like every other
# provider secret.
ensure_secret_from_env_file "COHERE_API_KEY" "trustedrouter-cohere-api-key"
# Voyage AI — embeddings only (OpenAI-shaped /v1/embeddings in the enclave).
# Reads VOYAGE_API_KEY from ~/.quill_cloud_keys.private. Same project-level
# secretAccessor binding as every other provider secret.
ensure_secret_from_env_file "VOYAGE_API_KEY" "trustedrouter-voyage-api-key"
# Xiaomi MiMo — OpenAI-compatible chat (api.xiaomimimo.com/v1). Reads
# XIAOMI_API_KEY from ~/.quill_cloud_keys.private.
ensure_secret_from_env_file "XIAOMI_API_KEY" "trustedrouter-xiaomi-api-key"
# 2026-05 — six new backend providers. All OpenAI-compatible chat
# completions; the existing enclave OpenAI-shape adapter dispatches
# to whichever base URL the catalog selects per model.
ensure_secret_from_env_file "GROK_API_KEY" "trustedrouter-grok-api-key" "XAI_API_KEY"
ensure_secret_from_env_file "NOVITA_API_KEY" "trustedrouter-novita-api-key"
ensure_secret_from_env_file "PHALA_API_KEY" "trustedrouter-phala-api-key" "REDPILL_API_KEY"
# Phala's GPU-TEE-attested confidential AI tier (issued from
# cloud.phala.com dashboard). This is what the enclave actually
# routes against now via the `phala/<bare>` model id form per
# docs.phala.com/phala-cloud/confidential-ai. The plain
# trustedrouter-phala-api-key above is the upstream-pass-through
# redpill key (kept around for completeness; the enclave's
# QUILL_PHALA_SECRET default now points at the confidential one).
ensure_secret_from_env_file "PHALA_CONFIDENTIAL_API_KEY" "trustedrouter-phala-confidential-api-key"
ensure_secret_from_env_file "SILICON_FLOW_API_KEY" "trustedrouter-siliconflow-api-key" "SILICONFLOW_API_KEY"
ensure_secret_from_env_file "TINFOIL_API_KEY" "trustedrouter-tinfoil-api-key"
ensure_secret_from_env_file "NEAR_API_KEY" "trustedrouter-near-ai-api-key"
ensure_secret_from_env_file "VENICE_API_KEY" "trustedrouter-venice-api-key"
ensure_secret_from_env_file "NEBIUS_API_KEY" "trustedrouter-nebius-api-key" "NEBIUS_TOKEN_FACTORY_API_KEY"
ensure_secret_from_env_file "MINIMAX_API_KEY" "trustedrouter-minimax-api-key" "MINIMAX_TOKEN_PLAN_API_KEY"
ensure_secret_from_env_file "FRIENDLI_API_KEY" "trustedrouter-friendli-api-key"
ensure_secret_from_env_file "BASETEN_API_KEY" "trustedrouter-baseten-api-key"
ensure_secret_from_env_file "TELNYX_API_KEY" "trustedrouter-telnyx-api-key"
ensure_secret_from_env_file "VERIFF_API_KEY" "trustedrouter-veriff-api-key"
ensure_secret_from_env_file \
  "VERIFF_SHARED_SECRET_KEY" \
  "trustedrouter-veriff-shared-secret-key"
# Cloudflare Turnstile widget secret (wallet email-verification human check).
# The runtime reads it through the project-level accessor role; no grant.
ensure_secret_from_env_file \
  "TURNSTILE_SECRET_KEY" \
  "trustedrouter-turnstile-secret" \
  "TR_TURNSTILE_SECRET_KEY"
ensure_secret_from_env_file "THINKING_MACHINES_API_KEY" "trustedrouter-thinking-machines-api-key" "TINKER_API_KEY"
ensure_secret_from_env_file "WAFER_API_KEY" "trustedrouter-wafer-api-key"
ensure_secret_from_env_file "CRUSOE_API_KEY" "trustedrouter-crusoe-api-key"
ensure_secret_from_env_file "MAKORA_API_KEY" "trustedrouter-makora-api-key" "MAKORA_OPTIMIZE_TOKEN"
ensure_secret_from_env_file "ALIBABA_API_KEY" "trustedrouter-alibaba-api-key" "DASHSCOPE_API_KEY" "ALIYUN_API_KEY"
ensure_secret_from_env_file "LTX_API_KEY" "trustedrouter-ltx-api-key"
ensure_secret_from_env_file "RUNWAY_API_KEY" "trustedrouter-runway-api-key"
ensure_secret_from_env_file "KLING_API_KEY" "trustedrouter-kling-api-key"
ensure_secret_from_env_file "CHUTES_API_KEY" "trustedrouter-chutes-api-key"
ensure_secret_from_env_file "DIGITAL_OCEAN_API_KEY" "trustedrouter-digitalocean-api-key"
ensure_secret_from_env_file "CLOUDFLARE_WORKERS_AI_API_TOKEN" "trustedrouter-cloudflare-workers-ai-api-token"
ensure_secret_from_env_file "INCEPTRON_API_KEY" "trustedrouter-inceptron-api-key"
ensure_secret_from_env_file "MORPH_API_KEY" "trustedrouter-morph-api-key"
ensure_secret_from_env_file "ATLAS_CLOUD_API_KEY" "trustedrouter-atlas-cloud-api-key"
ensure_secret_from_env_file "STREAMLAKE_API_KEY" "trustedrouter-streamlake-api-key"
ensure_secret_from_env_file "NEUROMETRIC_API_KEY" "trustedrouter-neurometric-api-key"
ensure_secret_from_env_file "ENGY_API_KEY" "trustedrouter-engy-api-key"
ensure_secret_from_env_file "PEARL_RESEARCH_API_KEY" "trustedrouter-pearl-api-key"
ensure_secret_from_env_file "STEPFUN_API_KEY" "trustedrouter-stepfun-api-key"
ensure_secret_from_env_file "RELACE_API_KEY" "trustedrouter-relace-api-key"
ensure_secret_from_env_file "RECRAFT_API_KEY" "trustedrouter-recraft-api-key"
ensure_secret_from_env_file "BFL_API_KEY" "trustedrouter-bfl-api-key"
ensure_secret_from_env_file "DECART_API_KEY" "trustedrouter-decart-api-key"
ensure_secret_from_env_file "NVIDIA_NIM_API_KEY" "trustedrouter-nvidia-nim-api-key"
ensure_secret_from_env_file "WANDB_API_KEY" "trustedrouter-wandb-api-key"
ensure_secret_from_env_file "NSCALE_API_KEY" "trustedrouter-nscale-api-key"
ensure_secret_from_env_file "REGOLO_API_KEY" "trustedrouter-regolo-api-key"
ensure_secret_from_env_file "LYCEUM_API_KEY" "trustedrouter-lyceum-api-key"
ensure_secret_from_env_file "BEDROCK_API_KEY" "trustedrouter-bedrock-api-key"
ensure_secret_from_env_file "ELEVEN_LABS_API_KEY" "trustedrouter-elevenlabs-api-key"
ensure_secret_from_env_file "GREENFERENCE_API_KEY" "trustedrouter-greenference-api-key"
ensure_secret_from_env_file "HIXTUBE_API_KEY" "trustedrouter-hixtube-api-key"
ensure_secret_from_env_file "MUNA_API_KEY" "trustedrouter-muna-api-key"
ensure_secret_from_env_file "NEGBETA_API_KEY" "trustedrouter-negbeta-api-key"
ensure_secret_from_env_file "GENERAL_REASONING_API_KEY" "trustedrouter-general-reasoning-api-key"
ensure_secret_from_env_file "ONTON_API_KEY" "trustedrouter-onton-api-key"
ensure_secret_from_env_file "PARTICLE_API_KEY" "trustedrouter-particle-api-key"
ensure_secret_from_env_file "PRIMA_LABS_API_KEY" "trustedrouter-primalabs-api-key"
ensure_secret_from_env_file "LIQUID_API_KEY" "trustedrouter-liquid-api-key"
ensure_secret_from_env_file "LYBER_API_KEY" "trustedrouter-lyber-api-key"
ensure_secret_from_env_file "DOUBLEWORD_API_KEY" "trustedrouter-doubleword-api-key"
ensure_secret_from_env_file "HETZNER_API_KEY" "trustedrouter-hetzner-api-key"
ensure_secret_from_env_file "LITHOS_API_KEY" "trustedrouter-lithosai-api-key"
ensure_secret_from_env_file "HEABSY_API_KEY" "trustedrouter-heabsy-api-key"
ensure_secret_from_env_file "REFUSELESS_API_KEY" "trustedrouter-refuseless-api-key"
ensure_secret_from_env_file "LEBREL_API_KEY" "trustedrouter-lebrel-api-key"
ensure_secret_from_env_file "OPENUNCENSORED_API_KEY" "trustedrouter-openuncensored-api-key"
ensure_secret_from_env_file "RIVER_API_KEY" "trustedrouter-river-api-key"
ensure_secret_from_env_file "SUBQ_API_KEY" "trustedrouter-subquadratic-api-key"
ensure_secret_from_env_file "CORALBRICKS_API_KEY" "trustedrouter-coralbricks-api-key"
ensure_secret_from_env_file "BOUNDLESS_API_KEY" "trustedrouter-boundless-api-key"
ensure_secret_from_env_file "ZRO_API_KEY" "trustedrouter-zro-api-key"
ensure_secret_from_env_file "SYSTEM1MODELS_GLOBAL_API_KEY" "trustedrouter-system1models-global-api-key"
ensure_secret_from_env_file "SYSTEM1MODELS_EU_API_KEY" "trustedrouter-system1models-eu-api-key"
ensure_secret_from_env_file "PRIVATEMODE_API_KEY" "trustedrouter-privatemode-api-key"
ensure_secret_from_env_file "CONFIDENTIAL_AI_API_KEY" "trustedrouter-confidential-ai-api-key"
ensure_secret_from_env_file "SCALEDOWN_API_KEY" "trustedrouter-scaledown-api-key"
ensure_secret_from_env_file "UPSTAGE_API_KEY" "trustedrouter-upstage-api-key"
ensure_secret_from_env_file "SAIL_RESEARCH_API_KEY" "trustedrouter-sail-research-api-key"
ensure_secret_from_env_file "REKA_API_KEY" "trustedrouter-reka-api-key" "REKA_PERSONALAPI_KEY"
ensure_secret_from_env_file "NEXTBIT_API_KEY" "trustedrouter-nextbit-api-key"
ensure_secret_from_env_file "NEXTBIT_API_KEY" "trustedrouter-nextbit-eu-api-key"
ensure_secret_from_env_file "AKASHML_API_KEY" "trustedrouter-akashml-api-key"
ensure_secret_from_env_file "MANCER_API_KEY" "trustedrouter-mancer-api-key"
ensure_secret_from_env_file "ABLITERATE_API_KEY" "trustedrouter-abliterate-api-key"
ensure_secret_from_env_file "ABLITERATION_API_KEY" "trustedrouter-abliteration-api-key"
ensure_secret_from_env_file "META_API_KEY" "trustedrouter-meta-api-key"
ensure_secret_from_env_file "AION_LABS_API_KEY" "trustedrouter-aion-labs-api-key"
ensure_secret_from_env_file "SAMBANOVA_API_KEY" "trustedrouter-sambanova-api-key"
ensure_secret_from_env_file "ARCEE_API_KEY" "trustedrouter-arcee-api-key"
ensure_secret_from_env_file "INCEPTION_API_KEY" "trustedrouter-inception-api-key"
ensure_secret_from_env_file "PERCEPTRON_INC_API_KEY" "trustedrouter-perceptron-inc-api-key"
ensure_secret_from_env_file "IONET_API_KEY" "trustedrouter-io-net-api-key" "IO_NET_API_KEY"
ensure_secret_from_env_file "SCALEWAY_SECRET_KEY" "trustedrouter-scaleway-api-key"
ensure_secret_from_env_file "FEATHERLESS_API_KEY" "trustedrouter-featherless-api-key"
ensure_secret_from_env_file "JINA_API_KEY" "trustedrouter-jina-api-key"
ensure_secret_from_env_file "SAKANA_API_KEY" "trustedrouter-sakana-api-key"
ensure_secret_from_env_file "PERPLEXITY_API_KEY" "trustedrouter-perplexity-api-key"
ensure_secret_from_env_file "KREA_API_KEY" "trustedrouter-krea-api-key"
ensure_secret_from_env_file "FAL_API_KEY" "trustedrouter-fal-api-key"
ensure_secret_from_env_file "BYTEPLUS_API_KEY" "trustedrouter-byteplus-api-key"
ensure_secret_from_env_file "TENCENT_API_KEY" "trustedrouter-tencent-tokenhub-api-key"
ensure_secret_from_env_file \
  "AZURE_API_KEY" \
  "trustedrouter-azure-api-key" \
  "AZURE_FOUNDRY_API_KEY"
ensure_secret_from_env_file "ZERO_G_API_KEY" "trustedrouter-zero-g-api-key"
# Dedicated read-only ClickHouse credential for the private provider portal.
# It is intentionally distinct from trustedrouter-clickhouse-password, which
# can ingest data. Generate once with:
#   openssl rand -base64 48
ensure_secret_from_env_file \
  "TR_PROVIDER_ANALYTICS_CLICKHOUSE_PASSWORD" \
  "trustedrouter-clickhouse-provider-read-password"
if ! gc secrets describe trustedrouter-clickhouse-control-read-password >/dev/null 2>&1; then
  ensure_secret_value trustedrouter-clickhouse-control-read-password "$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(48))
PY
)"
  log "generated secret trustedrouter-clickhouse-control-read-password"
fi

SYNTH_PROMPTS_FILE="${TR_SYNTH_PROMPTS_FILE:-${HOME}/.trustedrouter_synth_prompts_v1.md}"
SYNTH_CODE_PROMPTS_FILE="${TR_SYNTH_CODE_PROMPTS_FILE:-/Users/jperla/claude/fusion-code-prompts-v1.md}"
SOCRATES_PROMPTS_FILE="${TR_SOCRATES_PROMPTS_FILE:-${HOME}/.trustedrouter_socrates_prompts_v1.md}"
ATHENA_PROMPTS_FILE="${TR_ATHENA_PROMPTS_FILE:-${HOME}/.trustedrouter_athena_prompts_v1.md}"
ensure_secret_from_prompt_file "trustedrouter-synth-panel-prompt-v1" "$SYNTH_PROMPTS_FILE" "Panel Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-synth-synthesis-prompt-v1" "$SYNTH_PROMPTS_FILE" "Synthesis Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-synth-code-panel-prompt-v1" "$SYNTH_CODE_PROMPTS_FILE" "Panel Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-synth-code-synthesis-prompt-v1" "$SYNTH_CODE_PROMPTS_FILE" "Synthesis Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-socrates-worker-prompt-v1" "$SOCRATES_PROMPTS_FILE" "Worker Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-socrates-advisor-prompt-v1" "$SOCRATES_PROMPTS_FILE" "Advisor Prompt V1"
ensure_secret_from_prompt_file "trustedrouter-athena-worker-prompt-v1" "$ATHENA_PROMPTS_FILE" "Worker Prompt V1"

ensure_secret_from_env_file "TR_SYNTHETIC_MONITOR_API_KEY" "trustedrouter-synthetic-monitor-api-key" "SYNTHETIC_MONITOR_API_KEY"
ensure_secret_from_env_file "SENTRY_DSN" "trustedrouter-sentry-dsn"

# Credentials used by the hourly pricing refresh GHA workflow. Values are
# pushed to Secret Manager like every other TR secret. The GHA WIF service
# account receives access only to the individual secrets it needs.
ensure_secret_from_env_file "TR_API_KEY_FOR_SELF_HEAL" "trustedrouter-tr-api-key-for-self-heal"
TR_DEPLOY_SA="${TR_DEPLOY_SA:-tr-deploy@${PROJECT_ID}.iam.gserviceaccount.com}"

grant_tr_deploy_secret_access() {
  local secret_name="$1"
  if ! gc secrets describe "$secret_name" >/dev/null 2>&1; then
    return
  fi
  log "granting ${TR_DEPLOY_SA} accessor on ${secret_name}"
  gc secrets add-iam-policy-binding "$secret_name" \
    --member="serviceAccount:${TR_DEPLOY_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --quiet >/dev/null \
    || log "WARN: per-secret binding for ${secret_name} returned non-zero"
}

grant_tr_deploy_secret_access "trustedrouter-tr-api-key-for-self-heal"
grant_tr_deploy_secret_access "trustedrouter-together-api-key"
grant_tr_deploy_secret_access "trustedrouter-parasail-api-key"
grant_tr_deploy_secret_access "trustedrouter-lightning-api-key"
grant_tr_deploy_secret_access "trustedrouter-gmi-api-key"
grant_tr_deploy_secret_access "trustedrouter-deepinfra-api-key"
grant_tr_deploy_secret_access "trustedrouter-phala-confidential-api-key"
grant_tr_deploy_secret_access "trustedrouter-siliconflow-api-key"
grant_tr_deploy_secret_access "trustedrouter-venice-api-key"
grant_tr_deploy_secret_access "trustedrouter-openai-api-key"
grant_tr_deploy_secret_access "trustedrouter-grok-api-key"
grant_tr_deploy_secret_access "trustedrouter-deepseek-api-key"
grant_tr_deploy_secret_access "trustedrouter-mistral-api-key"
grant_tr_deploy_secret_access "trustedrouter-zai-api-key"
grant_tr_deploy_secret_access "trustedrouter-cerebras-api-key"
grant_tr_deploy_secret_access "trustedrouter-kimi-api-key"
grant_tr_deploy_secret_access "trustedrouter-fireworks-api-key"
grant_tr_deploy_secret_access "trustedrouter-gemini-api-key"
grant_tr_deploy_secret_access "trustedrouter-novita-api-key"
grant_tr_deploy_secret_access "trustedrouter-nebius-api-key"
grant_tr_deploy_secret_access "trustedrouter-minimax-api-key"
grant_tr_deploy_secret_access "trustedrouter-crusoe-api-key"
grant_tr_deploy_secret_access "trustedrouter-friendli-api-key"
grant_tr_deploy_secret_access "trustedrouter-baseten-api-key"
grant_tr_deploy_secret_access "trustedrouter-telnyx-api-key"
grant_tr_deploy_secret_access "trustedrouter-veriff-api-key"
grant_tr_deploy_secret_access "trustedrouter-veriff-shared-secret-key"
grant_tr_deploy_secret_access "trustedrouter-wafer-api-key"
grant_tr_deploy_secret_access "trustedrouter-alibaba-api-key"
grant_tr_deploy_secret_access "trustedrouter-makora-api-key"
grant_tr_deploy_secret_access "trustedrouter-chutes-api-key"
grant_tr_deploy_secret_access "trustedrouter-near-ai-api-key"
grant_tr_deploy_secret_access "trustedrouter-digitalocean-api-key"
grant_tr_deploy_secret_access "trustedrouter-cloudflare-workers-ai-api-token"
grant_tr_deploy_secret_access "trustedrouter-inceptron-api-key"
grant_tr_deploy_secret_access "trustedrouter-morph-api-key"
grant_tr_deploy_secret_access "trustedrouter-atlas-cloud-api-key"
grant_tr_deploy_secret_access "trustedrouter-streamlake-api-key"
grant_tr_deploy_secret_access "trustedrouter-neurometric-api-key"
grant_tr_deploy_secret_access "trustedrouter-engy-api-key"
grant_tr_deploy_secret_access "trustedrouter-confidential-ai-api-key"
grant_tr_deploy_secret_access "trustedrouter-scaledown-api-key"
grant_tr_deploy_secret_access "trustedrouter-pearl-api-key"
grant_tr_deploy_secret_access "trustedrouter-stepfun-api-key"
grant_tr_deploy_secret_access "trustedrouter-relace-api-key"
grant_tr_deploy_secret_access "trustedrouter-recraft-api-key"
grant_tr_deploy_secret_access "trustedrouter-bfl-api-key"
grant_tr_deploy_secret_access "trustedrouter-decart-api-key"
grant_tr_deploy_secret_access "trustedrouter-nvidia-nim-api-key"
grant_tr_deploy_secret_access "trustedrouter-wandb-api-key"
grant_tr_deploy_secret_access "trustedrouter-io-net-api-key"
grant_tr_deploy_secret_access "trustedrouter-abliterate-api-key"
grant_tr_deploy_secret_access "trustedrouter-abliteration-api-key"
grant_tr_deploy_secret_access "trustedrouter-meta-api-key"
grant_tr_deploy_secret_access "trustedrouter-tencent-tokenhub-api-key"
grant_tr_deploy_secret_access "trustedrouter-scaleway-api-key"
grant_tr_deploy_secret_access "trustedrouter-regolo-api-key"
grant_tr_deploy_secret_access "trustedrouter-lyceum-api-key"
grant_tr_deploy_secret_access "trustedrouter-bedrock-api-key"
grant_tr_deploy_secret_access "trustedrouter-elevenlabs-api-key"
grant_tr_deploy_secret_access "trustedrouter-greenference-api-key"
grant_tr_deploy_secret_access "trustedrouter-hixtube-api-key"
grant_tr_deploy_secret_access "trustedrouter-muna-api-key"
grant_tr_deploy_secret_access "trustedrouter-negbeta-api-key"
grant_tr_deploy_secret_access "trustedrouter-particle-api-key"
grant_tr_deploy_secret_access "trustedrouter-primalabs-api-key"
grant_tr_deploy_secret_access "trustedrouter-liquid-api-key"
grant_tr_deploy_secret_access "trustedrouter-lyber-api-key"
grant_tr_deploy_secret_access "trustedrouter-coralbricks-api-key"
grant_tr_deploy_secret_access "trustedrouter-boundless-api-key"
grant_tr_deploy_secret_access "trustedrouter-zro-api-key"
grant_tr_deploy_secret_access "trustedrouter-system1models-global-api-key"
grant_tr_deploy_secret_access "trustedrouter-system1models-eu-api-key"
grant_tr_deploy_secret_access "trustedrouter-privatemode-api-key"
grant_tr_deploy_secret_access "trustedrouter-featherless-api-key"
grant_tr_deploy_secret_access "trustedrouter-jina-api-key"
grant_tr_deploy_secret_access "trustedrouter-sakana-api-key"
grant_tr_deploy_secret_access "trustedrouter-perplexity-api-key"
grant_tr_deploy_secret_access "trustedrouter-krea-api-key"
grant_tr_deploy_secret_access "trustedrouter-fal-api-key"
grant_tr_deploy_secret_access "trustedrouter-byteplus-api-key"
# Authenticated hourly discovery for the former runtime-only providers was
# approved by the operator on 2026-09-27; the refresh workflow reads these the
# same way it reads every other provider key above.
grant_tr_deploy_secret_access "trustedrouter-upstage-api-key"
grant_tr_deploy_secret_access "trustedrouter-sail-research-api-key"
grant_tr_deploy_secret_access "trustedrouter-reka-api-key"
grant_tr_deploy_secret_access "trustedrouter-nextbit-api-key"
grant_tr_deploy_secret_access "trustedrouter-nextbit-eu-api-key"
grant_tr_deploy_secret_access "trustedrouter-akashml-api-key"
grant_tr_deploy_secret_access "trustedrouter-mancer-api-key"
grant_tr_deploy_secret_access "trustedrouter-nscale-api-key"
grant_tr_deploy_secret_access "trustedrouter-aion-labs-api-key"
grant_tr_deploy_secret_access "trustedrouter-sambanova-api-key"
grant_tr_deploy_secret_access "trustedrouter-arcee-api-key"
grant_tr_deploy_secret_access "trustedrouter-inception-api-key"
grant_tr_deploy_secret_access "trustedrouter-zero-g-api-key"
grant_tr_deploy_secret_access "trustedrouter-clickhouse-control-read-password"
grant_tr_deploy_secret_access "trustedrouter-adyen-test-api-key"
grant_tr_deploy_secret_access "trustedrouter-adyen-test-client-key"
grant_tr_deploy_secret_access "trustedrouter-adyen-test-hmac-key"
grant_tr_deploy_secret_access "trustedrouter-adyen-test-reference-key"
grant_tr_deploy_secret_access "trustedrouter-twenty-api-key"
grant_tr_deploy_secret_access "trustedrouter-routable-api-token"
grant_tr_deploy_secret_access "trustedrouter-routable-webhook-secret"
grant_tr_deploy_secret_access "trustedrouter-routable-company-id"
grant_tr_deploy_secret_access "trustedrouter-routable-team-member-id"
grant_tr_deploy_secret_access "trustedrouter-routable-withdraw-from-account-id"

# Axiom logging — ship structured logs to a dedicated dataset for
# slice-and-dice analysis (request_id correlation, rate-limit hits,
# analytics write failures, etc.). The runtime SA reads
# AXIOM_API_TOKEN from Secret Manager; the dataset name is plain
# config and lives in env, not in Secret Manager.
ensure_secret_from_env_file "AXIOM_API_TOKEN" "trustedrouter-axiom-api-token" "AXIOM_TOKEN" "AXIOM_API_KEY"
require_secret_from_env_file "STRIPE_SECRET_KEY" "trustedrouter-stripe-secret-key" "STRIPE_KEY"
require_secret_from_env_file "STRIPE_WEBHOOK_SECRET" "trustedrouter-stripe-webhook-secret"

# OAuth + SES secrets — independently optional. Push to Secret Manager only
# when the local keys file (or env) supplies a value; production fail-closed
# rule treats half-configured providers as a hard error.
ensure_secret_from_env_file "GOOGLE_CLIENT_ID" "trustedrouter-google-client-id"
ensure_secret_from_env_file "GOOGLE_CLIENT_SECRET" "trustedrouter-google-client-secret"
ensure_secret_from_env_file \
  "GOOGLE_ALIAS_CREDENTIALS_JSON" \
  "trustedrouter-google-alias-credentials-json"
ensure_secret_from_env_file "GITHUB_CLIENT_ID" "trustedrouter-github-client-id"
ensure_secret_from_env_file "GITHUB_CLIENT_SECRET" "trustedrouter-github-client-secret"
ensure_secret_from_env_file \
  "GITHUB_ALIAS_CREDENTIALS_JSON" \
  "trustedrouter-github-alias-credentials-json"
# SES email credentials only; not used for AWS hosting or failover.
ensure_secret_from_env_file "AWS_ACCESS_KEY_ID" "trustedrouter-aws-access-key-id"
ensure_secret_from_env_file "AWS_SECRET_ACCESS_KEY" "trustedrouter-aws-secret-access-key"
ensure_secret_from_env_file "PAYPAL_CLIENT_ID" "trustedrouter-paypal-client-id"
ensure_secret_from_env_file "PAYPAL_CLIENT_SECRET" "trustedrouter-paypal-client-secret"
ensure_secret_from_env_file "PAYPAL_WEBHOOK_ID" "trustedrouter-paypal-webhook-id"
ensure_secret_from_env_file "TWENTY_API_KEY" "trustedrouter-twenty-api-key"
ensure_secret_from_env_file "ROUTABLE_API_TOKEN" "trustedrouter-routable-api-token"
ensure_secret_from_env_file \
  "ROUTABLE_WEBHOOK_SECRET" "trustedrouter-routable-webhook-secret"
ensure_secret_from_env_file "ROUTABLE_COMPANY_ID" "trustedrouter-routable-company-id"
ensure_secret_from_env_file \
  "ROUTABLE_TEAM_MEMBER_ID" "trustedrouter-routable-team-member-id"
ensure_secret_from_env_file \
  "ROUTABLE_WITHDRAW_FROM_ACCOUNT_ID" \
  "trustedrouter-routable-withdraw-from-account-id"
ensure_secret_from_env_file "ADYEN_API_KEY" "trustedrouter-adyen-test-api-key"
ensure_secret_from_env_file "ADYEN_CLIENT_KEY" "trustedrouter-adyen-test-client-key"
ensure_secret_from_env_file "ADYEN_HMAC_KEY" "trustedrouter-adyen-test-hmac-key"
ensure_secret_from_env_file \
  "ADYEN_REFERENCE_KEY" "trustedrouter-adyen-test-reference-key"
if ! gc secrets describe trustedrouter-internal-gateway-token >/dev/null 2>&1; then
  ensure_secret_value trustedrouter-internal-gateway-token "$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(48))
PY
)"
  log "generated secret trustedrouter-internal-gateway-token"
fi
if ! gc secrets describe trustedrouter-observer-internal-token >/dev/null 2>&1; then
  ensure_secret_value trustedrouter-observer-internal-token "$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(48))
PY
)"
  log "generated secret trustedrouter-observer-internal-token"
fi
# A copied billing token would silently undo the surface split. Compare values
# without logging either secret and fail before the rollout can consume them.
_observer_token_check="$(gc secrets versions access latest \
  --secret=trustedrouter-observer-internal-token)"
_gateway_token_check="$(gc secrets versions access latest \
  --secret=trustedrouter-internal-gateway-token)"
if [ "$_observer_token_check" = "$_gateway_token_check" ]; then
  echo "ERROR: observer internal token must differ from billing gateway token" >&2
  exit 1
fi
unset _observer_token_check _gateway_token_check

# Runtime-SA project-level IAM bindings live in infra.sh (Phase 1
# bootstrap, run as a project Owner). Calling projects.setIamPolicy
# requires roles/resourcemanager.projectIamAdmin, which the deploy SA
# (tr-deploy@) deliberately does not have — granting it would let any
# CI run mutate project IAM. secrets.sh runs as tr-deploy@ for secret
# rotation, so it cannot do project-level bindings.
