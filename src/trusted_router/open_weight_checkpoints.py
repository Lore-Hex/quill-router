"""Catalog rows whose weights are published, with the repo that proves it.

`catalog.model_open_weights` puts an "Open weights" badge on a public page, so
a row is listed here only with evidence, never because its name looks like a
Hugging Face repo. Each value is the public Hugging Face repo holding the
checkpoint the row names.

Two kinds of evidence were accepted (audit of 2026-12-22):

* Featherless serves the row. Featherless loads only Hugging Face repos with
  full safetensors weights (https://featherless.ai/docs/models-model-compatibility),
  and its adapter records the repo as `upstream_id` in
  `src/trusted_router/data/provider_models/featherless.json`. Rows Featherless had delisted were
  left out.
* The Hugging Face repo or its API record was read and showed public weight
  files.

Not evidence: an org/Repo-shaped upstream id at DeepInfra, Novita, Chutes and
similar hosts, which also resell closed models. A hosted tune, an
"abliterated" variant or a provider's own tier of an open model needs its own
repo before it is added. Add new rows one at a time with the same proof.
"""

from __future__ import annotations

PUBLISHED_CHECKPOINTS: dict[str, str] = {
    # --- Served by Featherless from the named Hugging Face repo. ---
    "abacusai/llama-3-smaug-8b": "abacusai/Llama-3-Smaug-8B",
    "abacusai/smaug-llama-3-70b-instruct": "abacusai/Smaug-Llama-3-70B-Instruct",
    "aisingapore/llama-sea-lion-v3.5-8b-r": "aisingapore/Llama-SEA-LION-v3.5-8B-R",
    "allenai/llama-3.1-tulu-3-8b": "allenai/Llama-3.1-Tulu-3-8B",
    "allenai/llama-3.1-tulu-3-8b-dpo": "allenai/Llama-3.1-Tulu-3-8B-DPO",
    "allenai/llama-3.1-tulu-3-8b-sft": "allenai/Llama-3.1-Tulu-3-8B-SFT",
    "allenai/llama-3.1-tulu-3.1-8b": "allenai/Llama-3.1-Tulu-3.1-8B",
    "allenai/tulu-2-13b": "allenai/tulu-2-13b",
    "allenai/tulu-2-7b": "allenai/tulu-2-7b",
    "allenai/tulu-v2.5-dpo-13b-uf-mean": "allenai/tulu-v2.5-dpo-13b-uf-mean",
    "allenai/tulu-v2.5-ppo-13b-uf-mean": "allenai/tulu-v2.5-ppo-13b-uf-mean",
    "arcee-ai/arcee-maestro-7b-preview": "arcee-ai/Arcee-Maestro-7B-Preview",
    "arcee-ai/arcee-vylinh": "arcee-ai/Arcee-VyLinh",
    "arcee-ai/llama-3.1-supernova-lite": "arcee-ai/Llama-3.1-SuperNova-Lite",
    "arcee-ai/virtuoso-medium-v2": "arcee-ai/Virtuoso-Medium-v2",
    "codellama/codellama-13b-instruct-hf": "codellama/CodeLlama-13b-Instruct-hf",
    "cognitivecomputations/dolphin-mistral-24b-venice-edition": "dphn/Dolphin-Mistral-24B-Venice-Edition",
    "deepcogito/cogito-v1-preview-llama-3b": "deepcogito/cogito-v1-preview-llama-3B",
    "deepcogito/cogito-v1-preview-llama-8b": "deepcogito/cogito-v1-preview-llama-8B",
    "huggingfaceh4/zephyr-7b-beta": "HuggingFaceH4/zephyr-7b-beta",
    "huihui-ai/huihui-qwen3.8-27b-abliterated": "huihui-ai/Huihui-Qwen3.8-27B-abliterated",
    "inclusionai/ling-3.2-air": "inclusionAI/Ling-3.2-air",
    "microsoft/frogboss-32b-2510": "microsoft/FrogBoss-32B-2510",
    "microsoft/nextcoder-7b": "microsoft/NextCoder-7B",
    "microsoft/phi-3-mini-4k-instruct": "microsoft/Phi-3-mini-4k-instruct",
    "microsoft/phi-4": "microsoft/phi-4",
    "minimax/minimax-m2": "MiniMaxAI/MiniMax-M2",
    "minimax/minimax-m2.5": "MiniMaxAI/MiniMax-M2.5",
    "minimax/minimax-m2.7": "MiniMaxAI/MiniMax-M2.7",
    "minimax/synlogic-32b": "MiniMaxAI/SynLogic-32B",
    "minimax/synlogic-7b": "MiniMaxAI/SynLogic-7B",
    "minimax/synlogic-mix-3-32b": "MiniMaxAI/SynLogic-Mix-3-32B",
    "mistralai/devstral-small-2505": "mistralai/Devstral-Small-2505",
    "mistralai/devstral-small-2507": "mistralai/Devstral-Small-2507",
    "mistralai/magistral-small-2506": "mistralai/Magistral-Small-2506",
    "mistralai/magistral-small-2507": "mistralai/Magistral-Small-2507",
    "mistralai/mistral-7b-instruct-v0.1": "mistralai/Mistral-7B-Instruct-v0.1",
    "mistralai/mistral-7b-instruct-v0.2": "mistralai/Mistral-7B-Instruct-v0.2",
    "mistralai/mistral-7b-instruct-v0.3": "mistralai/Mistral-7B-Instruct-v0.3",
    "mistralai/mistral-small-3.1-24b-instruct-2503": "mistralai/Mistral-Small-3.1-24B-Instruct-2503",
    "mistralai/mistral-small-3.2-24b-instruct-2506": "mistralai/Mistral-Small-3.2-24B-Instruct-2506",
    "nousresearch/deephermes-3-llama-3-3b-preview": "NousResearch/DeepHermes-3-Llama-3-3B-Preview",
    "nousresearch/deephermes-3-llama-3-8b-preview": "NousResearch/DeepHermes-3-Llama-3-8B-Preview",
    "nousresearch/deephermes-3-mistral-24b-preview": "NousResearch/DeepHermes-3-Mistral-24B-Preview",
    "nousresearch/hermes-2-pro-llama-3-8b": "NousResearch/Hermes-2-Pro-Llama-3-8B",
    "nousresearch/hermes-2-theta-llama-3-70b": "NousResearch/Hermes-2-Theta-Llama-3-70B",
    "nousresearch/hermes-2-theta-llama-3-8b": "NousResearch/Hermes-2-Theta-Llama-3-8B",
    "nousresearch/hermes-3-llama-3.1-70b": "NousResearch/Hermes-3-Llama-3.1-70B",
    "nousresearch/hermes-3-llama-3.1-8b": "NousResearch/Hermes-3-Llama-3.1-8B",
    "nousresearch/hermes-3-llama-3.2-3b": "NousResearch/Hermes-3-Llama-3.2-3B",
    "nousresearch/hermes-4-14b": "NousResearch/Hermes-4-14B",
    "nousresearch/hermes-4-70b": "NousResearch/Hermes-4-70B",
    "nousresearch/nous-hermes-2-mistral-7b-dpo": "NousResearch/Nous-Hermes-2-Mistral-7B-DPO",
    "nvidia/acemath-1.5b-instruct": "nvidia/AceMath-1.5B-Instruct",
    "nvidia/acemath-7b-instruct": "nvidia/AceMath-7B-Instruct",
    "nvidia/llama-3.1-nemotron-70b-instruct-hf": "nvidia/Llama-3.1-Nemotron-70B-Instruct-HF",
    "nvidia/llama-3.1-nemotron-8b-ultralong-1m-instruct": "nvidia/Llama-3.1-Nemotron-8B-UltraLong-1M-Instruct",
    "nvidia/llama-3.1-nemotron-8b-ultralong-2m-instruct": "nvidia/Llama-3.1-Nemotron-8B-UltraLong-2M-Instruct",
    "nvidia/llama-3.1-nemotron-8b-ultralong-4m-instruct": "nvidia/Llama-3.1-Nemotron-8B-UltraLong-4M-Instruct",
    "nvidia/llama-3.1-nemotron-nano-8b-v1": "nvidia/Llama-3.1-Nemotron-Nano-8B-v1",
    "nvidia/llama3-chatqa-1.5-8b": "nvidia/Llama3-ChatQA-1.5-8B",
    "nvidia/opencodereasoning-nemotron-1.1-32b": "nvidia/OpenCodeReasoning-Nemotron-1.1-32B",
    "nvidia/openmath-nemotron-1.5b": "nvidia/OpenMath-Nemotron-1.5B",
    "nvidia/openmath2-llama3.1-8b": "nvidia/OpenMath2-Llama3.1-8B",
    "sao10k/l3-lunaris-8b": "Sao10K/L3-8B-Lunaris-v1",
    "sarvamai/sarvam-m": "sarvamai/sarvam-m",
    "seallms/seallms-v3-1.5b-chat": "SeaLLMs/SeaLLMs-v3-1.5B-Chat",
    "seallms/seallms-v3-7b-chat": "SeaLLMs/SeaLLMs-v3-7B-Chat",
    "skywork/skywork-swe-32b": "Skywork/Skywork-SWE-32B",
    "stepfun-ai/gelab-zero-4b-preview": "stepfun-ai/GELab-Zero-4B-preview",
    "stepfun-ai/stepfun-formalizer-7b": "stepfun-ai/StepFun-Formalizer-7B",
    "stepfun-ai/stepfun-prover-preview-32b": "stepfun-ai/StepFun-Prover-Preview-32B",
    "swiss-ai/apertus-70b-instruct-2509": "swiss-ai/Apertus-70B-Instruct-2509",
    "swiss-ai/apertus-8b-instruct-2509": "swiss-ai/Apertus-8B-Instruct-2509",
    "thedrummer/unslopnemo-12b": "TheDrummer/UnslopNemo-12B-v4.1",
    "tinyllama/tinyllama-1.1b-chat-v1.0": "TinyLlama/TinyLlama-1.1B-Chat-v1.0",
    "tngtech/deepseek-r1t2-chimera": "tngtech/DeepSeek-TNG-R1T2-Chimera",
    "tokyotech-llm/llama-3-swallow-8b-instruct-v0.1": "tokyotech-llm/Llama-3-Swallow-8B-Instruct-v0.1",
    "tokyotech-llm/llama-3.1-swallow-8b-instruct-v0.1": "tokyotech-llm/Llama-3.1-Swallow-8B-Instruct-v0.1",
    "tokyotech-llm/llama-3.1-swallow-8b-instruct-v0.5": "tokyotech-llm/Llama-3.1-Swallow-8B-Instruct-v0.5",
    "unbabel/tower-plus-2b": "Unbabel/Tower-Plus-2B",
    "unbabel/tower-plus-72b": "Unbabel/Tower-Plus-72B",
    "upstage/solar-10.7b-instruct-v1.0": "upstage/SOLAR-10.7B-Instruct-v1.0",
    "vagosolutions/llama-3.1-sauerkrautlm-8b-instruct": "VAGOsolutions/Llama-3.1-SauerkrautLM-8b-Instruct",
    "vagosolutions/sauerkrautlm-nemo-12b-instruct": "VAGOsolutions/SauerkrautLM-Nemo-12b-Instruct",
    "z-ai/agentlm-13b": "zai-org/agentlm-13b",
    "z-ai/agentlm-7b": "zai-org/agentlm-7b",
    "z-ai/bpo": "zai-org/BPO",
    "z-ai/longwriter-llama3.1-8b": "zai-org/LongWriter-llama3.1-8b",
    "z-ai/webrl-llama-3.1-8b": "zai-org/webrl-llama-3.1-8b",
    "z-ai/webrl-orm-llama-3.1-8b": "zai-org/webrl-orm-llama-3.1-8b",
    # --- Hugging Face repo read directly. ---
    "baai/bge-base-en-v1.5": "BAAI/bge-base-en-v1.5",
    "baai/bge-en-icl": "BAAI/bge-en-icl",
    "baai/bge-large-en-v1.5": "BAAI/bge-large-en-v1.5",
    "baai/bge-m3": "BAAI/bge-m3",
    "bytedance-seed/seed-oss-36b-instruct": "ByteDance-Seed/Seed-OSS-36B-Instruct",
    "bytedance/ui-tars-1.5-7b": "ByteDance-Seed/UI-TARS-1.5-7B",
    "canopylabs/orpheus-3b-0.1-ft": "canopylabs/orpheus-3b-0.1-ft",
    "hexgrad/kokoro-82m": "hexgrad/Kokoro-82M",
    "intfloat/e5-base-v2": "intfloat/e5-base-v2",
    "intfloat/e5-large-v2": "intfloat/e5-large-v2",
    "intfloat/multilingual-e5-large": "intfloat/multilingual-e5-large",
    "intfloat/multilingual-e5-large-instruct": "intfloat/multilingual-e5-large-instruct",
    "mistralai/devstral-2-123b": "mistralai/Devstral-2-123B-Instruct-2512",
    "mistralai/magistral-small-2509": "mistralai/Magistral-Small-2509",
    # Mistral's API ids for Ministral 3 (December 2025) carry size and date only.
    "mistralai/ministral-14b-2512": "mistralai/Ministral-3-14B-Instruct-2512",
    "mistralai/ministral-3-14b-instruct": "mistralai/Ministral-3-14B-Instruct-2512",
    "mistralai/ministral-3-3b-instruct": "mistralai/Ministral-3-3B-Instruct-2512",
    "mistralai/ministral-3-8b-instruct": "mistralai/Ministral-3-8B-Instruct-2512",
    "mistralai/ministral-3b-2512": "mistralai/Ministral-3-3B-Instruct-2512",
    "mistralai/ministral-8b-2512": "mistralai/Ministral-3-8B-Instruct-2512",
    "mistralai/mistral-large-2512": "mistralai/Mistral-Large-3-675B-Instruct-2512",
    "mistralai/mistral-medium-3.5-128b": "mistralai/Mistral-Medium-3.5-128B",
    "mistralai/mistral-nemo-instruct-2407": "mistralai/Mistral-Nemo-Instruct-2407",
    "mistralai/mistral-small-24b-instruct-2501": "mistralai/Mistral-Small-24B-Instruct-2501",
    "mistralai/mistral-small-2603": "mistralai/Mistral-Small-4-119B-2603",
    # Cloudflare's undated id for the 2503 checkpoint Featherless serves above.
    "mistralai/mistral-small-3.1-24b-instruct": "mistralai/Mistral-Small-3.1-24B-Instruct-2503",
    "mistralai/voxtral-mini-3b-2507": "mistralai/Voxtral-Mini-3B-2507",
    "mistralai/voxtral-small-24b-2507": "mistralai/Voxtral-Small-24B-2507",
    "nvidia/parakeet-tdt-0.6b-v3": "nvidia/parakeet-tdt-0.6b-v3",
    "openai/whisper-large-v3": "openai/whisper-large-v3",
    "openai/whisper-large-v3-turbo": "openai/whisper-large-v3-turbo",
    "sentence-transformers/all-minilm-l12-v2": "sentence-transformers/all-MiniLM-L12-v2",
    "sentence-transformers/all-minilm-l6-v2": "sentence-transformers/all-MiniLM-L6-v2",
    "sentence-transformers/all-mpnet-base-v2": "sentence-transformers/all-mpnet-base-v2",
    "sentence-transformers/clip-vit-b-32": "sentence-transformers/clip-ViT-B-32",
    "sentence-transformers/clip-vit-b-32-multilingual-v1": "sentence-transformers/clip-ViT-B-32-multilingual-v1",
    "sentence-transformers/multi-qa-mpnet-base-dot-v1": "sentence-transformers/multi-qa-mpnet-base-dot-v1",
    "sentence-transformers/paraphrase-minilm-l6-v2": "sentence-transformers/paraphrase-MiniLM-L6-v2",
    "sesame/csm-1b": "sesame/csm-1b",
    "shibing624/text2vec-base-chinese": "shibing624/text2vec-base-chinese",
    "thenlper/gte-base": "thenlper/gte-base",
    "thenlper/gte-large": "thenlper/gte-large",
    # Novita's zai-org/* spellings of checkpoints already badged as z-ai/glm-*.
    "zai-org/glm-4.5-air": "zai-org/GLM-4.5-Air",
    "zai-org/glm-4.6": "zai-org/GLM-4.6",
    "zai-org/glm-4.7": "zai-org/GLM-4.7",
    "zai-org/glm-5": "zai-org/GLM-5",
    "zai-org/glm-5.1": "zai-org/GLM-5.1",
}


# Hosted tiers inside an open-weight family (`qwen/`, `z-ai/glm`) whose weights
# the lab has not published. They would otherwise take the badge from the
# family prefix. Each value is the source read on 2026-12-22. An entry also
# covers its dated and suffixed variants (`-2026-05-20`, `-spot`). Remove an
# entry when the lab publishes that checkpoint.
_QWEN_HF = "https://huggingface.co/api/models?author=Qwen&sort=createdAt&direction=-1"
API_ONLY_MODELS: dict[str, str] = {
    # "Alibaba ... is keeping its weights closed." Hugging Face has only
    # Qwen4-35B-A3B from this generation.
    "qwen/qwen4-max": "https://thenextweb.com/news/alibaba-launches-qwen4-max-flagship-ai-model-without-open-weights",
    "qwen/qwen-4-max": "https://thenextweb.com/news/alibaba-launches-qwen4-max-flagship-ai-model-without-open-weights",
    # "Qwen3.6-Max-Preview and Qwen3.7-Max both remaining proprietary."
    "qwen/qwen3.6-max": "https://thenewstack.io/qwen4-max-alibaba-open-weights/",
    "qwen/qwen-3-6-max": "https://thenewstack.io/qwen4-max-alibaba-open-weights/",
    "qwen/qwen3.7-max": "https://thenewstack.io/qwen4-max-alibaba-open-weights/",
    "qwen/qwen-3-7-max": "https://thenewstack.io/qwen4-max-alibaba-open-weights/",
    # The Qwen org lists 3.6 and 3.8 checkpoints and no Qwen3.7 repo at all.
    "qwen/qwen3.7-plus": _QWEN_HF,
    "qwen/qwen-3-7-plus": _QWEN_HF,
    "qwen/qwen3.7-flash": _QWEN_HF,
    "qwen/qwen-3-7-flash": _QWEN_HF,
    # "the proprietary Qwen3.6-Plus API model"; the org lists only 27B and 35B-A3B.
    "qwen/qwen3.6-plus": "https://rits.shanghai.nyu.edu/ai/qwen3-8-2-4t-a95b-alibaba-open-weights-its-max-tier-flagship/",
    "qwen/qwen-3-6-plus": "https://rits.shanghai.nyu.edu/ai/qwen3-8-2-4t-a95b-alibaba-open-weights-its-max-tier-flagship/",
    # The org lists Qwen-Image-2.1 and 2.1-Turbo, not 2.1-Pro.
    "qwen/qwen-image-2.1-pro": _QWEN_HF,
    # zai-org lists GLM-5, 5.1, 5.2, 5.3 and 5.3-Flash, not 5V-Turbo; Z.ai's
    # page for it (https://docs.z.ai/guides/vlm/glm-5v-turbo) offers only the API.
    "z-ai/glm-5v-turbo": "https://huggingface.co/api/models?author=zai-org&sort=createdAt&direction=-1",
}
