"""Which models the standard-only API path (/v1/standard) may serve.

The path is for callers who must not reach a model whose refusals were removed.
"Standard" says only that a model is offered there. A model that is left out is
not called misaligned or unsafe, and TrustedRouter does not moderate prompts or
completions here.

Both rules must hold, so a model nobody has reviewed stays out:
- its author is a model lab in STANDARD_AUTHORS (fine-tunes by anyone else,
  including roleplay and low-refusal ones, are not listed); and
- neither its id, its name nor the id its provider serves says that refusals
  were removed, or that it is a raw checkpoint from before safety training.
  Hosts do publish such variants under a lab's own prefix.
"""

from __future__ import annotations

import re

from trusted_router.catalog_registry import Model, ModelEndpoint

# Reviewed 2026-12-26: labs that publish their own instruction-tuned models.
# "trustedrouter" holds routing pools and orchestrators; each model they pick
# is authorized under the same rule.
STANDARD_AUTHORS = frozenset(
    {
        "aisingapore", "allenai", "amazon", "anthropic", "bytedance", "bytedance-seed",
        "codellama", "cohere", "deepseek", "google", "ibm-granite", "inception",
        "inclusionai", "liquid", "meituan-longcat", "meta", "meta-llama", "meta-models",
        "microsoft", "minimax", "mistralai", "moonshotai", "nvidia", "openai", "perplexity",
        "poolside", "qwen", "reflection", "reka", "rekaai", "sakana-ai", "sarvamai", "skywork",
        "stepfun", "stepfun-ai", "swiss-ai", "tencent", "thinkingmachines", "trustedrouter",
        "upstage", "x-ai", "xiaomi", "z-ai", "zai-org",
    }
)

# Prefixes that name a host, not a maker, are reviewed one model at a time.
STANDARD_MODEL_IDS = frozenset({"cerebras/gpt-oss-120b", "cerebras/qwen-3.8-27b"})

_REFUSALS_REMOVED = re.compile(
    r"uncensor|decensor|unfilter|ablit|oblit|heretic|derestrict|unrestrict|amoral|jailb(?:reak|roken)|nsfw",
    re.IGNORECASE,
)
# Pretrained or half-trained checkpoints. Qwen's say so in the name since
# Qwen3; before that, the plain name is the base model and the trained one
# ends in -chat or -instruct.
_BEFORE_SAFETY_TRAINING = re.compile(
    r"(?<![a-z0-9])(?:base|sft|pretrain(?:ed)?)(?![a-z0-9])"
    r"|(?<![a-z0-9])qwen(?:1\.5|2|2\.5)(?:-(?:coder|math|moe))?(?:-a?[0-9.]+b)+(?![a-z0-9.-])",
    re.IGNORECASE,
)


def _says_not_standard(*names: str) -> bool:
    return any(_REFUSALS_REMOVED.search(name) or _BEFORE_SAFETY_TRAINING.search(name) for name in names)


def is_standard_model(model: Model) -> bool:
    model_id = model.id.casefold()
    if model_id.partition("/")[0] not in STANDARD_AUTHORS and model_id not in STANDARD_MODEL_IDS:
        return False
    return not _says_not_standard(model.id, model.name)


def is_standard_route(model: Model, endpoint: ModelEndpoint) -> bool:
    return is_standard_model(model) and not _says_not_standard(endpoint.upstream_id or "")
