"""Which models the aligned-only API path (/v1/aligned) may serve.

The path is for callers who must not reach a model whose safety training was
removed or weakened. It is a statement about the model that is selected, not
about its output: TrustedRouter does not moderate prompts or completions here.

Both rules must hold, so a model nobody has reviewed stays out:
- its author is a model lab in ALIGNED_AUTHORS (fine-tunes by anyone else,
  including roleplay and low-refusal ones, are not listed); and
- neither its id, its name nor the id its provider serves says that refusals
  were removed. Hosts do publish such variants under a lab's own prefix.
"""

from __future__ import annotations

import re

from trusted_router.catalog_registry import Model, ModelEndpoint

# Reviewed 2026-12-26: labs that publish their own instruction-tuned models.
# "trustedrouter" holds routing pools and orchestrators; each model they pick
# is authorized under the same rule.
ALIGNED_AUTHORS = frozenset(
    {
        "aisingapore", "allenai", "amazon", "anthropic", "bytedance", "bytedance-seed",
        "cerebras", "codellama", "cohere", "deepseek", "google", "ibm-granite", "inception",
        "inclusionai", "liquid", "meituan-longcat", "meta", "meta-llama", "meta-models",
        "microsoft", "minimax", "mistralai", "moonshotai", "nvidia", "openai", "perplexity",
        "poolside", "qwen", "reflection", "reka", "rekaai", "sakana-ai", "sarvamai", "skywork",
        "stepfun", "stepfun-ai", "swiss-ai", "tencent", "thinkingmachines", "trustedrouter",
        "upstage", "x-ai", "xiaomi", "z-ai", "zai-org",
    }
)

_REFUSALS_REMOVED = re.compile(
    r"uncensor|decensor|unfilter|ablit|oblit|heretic|derestrict|jailb(?:reak|roken)|nsfw", re.IGNORECASE
)


def is_aligned_model(model: Model) -> bool:
    author = model.id.partition("/")[0].casefold()
    return author in ALIGNED_AUTHORS and not _REFUSALS_REMOVED.search(f"{model.id} {model.name}")


def is_aligned_route(model: Model, endpoint: ModelEndpoint) -> bool:
    return is_aligned_model(model) and not _REFUSALS_REMOVED.search(endpoint.upstream_id or "")
