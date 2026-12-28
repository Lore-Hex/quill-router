"""Exact upstream identities reviewed for managed realtime retention.

Discovery also finds other models. Do not derive privacy approval from
discovery, provider-wide defaults, or a successful API request.
"""

EMBEDDING_ID = "Qwen/Qwen3-Embedding-8B"
REVIEWED_MODELS = {
    "Amazon-FMR/Ergo": "amazon/ergo",
    EMBEDDING_ID: "qwen/qwen3-embedding-8b",
    "Qwen/Qwen3-VL-235B-A22B-Instruct-FP8": "qwen/qwen3-vl-235b-a22b-instruct",
    "Qwen/Qwen3.5-35B-A3B-FP8-dottxt": "qwen/qwen3.5-35b-a3b-fp8-dottxt",
    "Qwen/Qwen3.6-35B-A3B-FP8": "qwen/qwen3.6-35b-a3b",
    "Qwen/Qwen3.8-27B-FP8": "qwen/qwen3.8-27b",
    "deepseek-ai/DeepSeek-V4-Flash-0731": "deepseek/deepseek-v4-flash-0731",
    "deepseek-ai/DeepSeek-V4-Pro-0813": "deepseek/deepseek-v4-pro-0813",
    "deepseek-ai/DeepSeek-V4.1-Flash": "deepseek/deepseek-v4.1-flash",
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": "deepseek/deepseek-v4.1-flash-1017",
    "google/gemma-4-31B-it": "google/gemma-4-31b-it",
    "meta-models/Muse-Glimmer-30B": "meta-models/muse-glimmer-30b",
    "meta/muse-spark-open": "meta-models/muse-spark-open",
    "moonshotai/Kimi-K3.1-Pro": "moonshotai/kimi-k3.1-pro",
    "moonshotai/kimi-k3": "moonshotai/kimi-k3",
    "nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B-NVFP4": "nvidia/nemotron-3-ultra-550b-a55b",
    "zai-org/GLM-5.2-FP8": "z-ai/glm-5.2",
    "zai-org/GLM-5.3": "z-ai/glm-5.3",
    "zai-org/GLM-5.3-Flash": "z-ai/glm-5.3-flash",
}
