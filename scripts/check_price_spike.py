#!/usr/bin/env python3
"""Compare two catalog snapshots; fail on suspicious provider price spikes.

Used in `.github/workflows/refresh-prices.yml` between the
provider-direct refresh step and the auto-commit step. The hourly
auto-rollback already catches catalog-shape regressions, so this only
needs to defend against literal-2x parsing-bug spikes.

The safety decision compares the same provider endpoint over time, not a
model's aggregate headline. A model headline can legitimately jump when its
cheapest route disappears or when a new route has a different input/output
mix. Comparing headlines froze every provider refresh in July 2026 even though
no continuing provider endpoint changed price.

It compares what the same tokens cost: a rate of a prompt-length tier with
every rate that prompts of those lengths have now, whether tiers came, went or
moved, and cached input that no longer has a price of its own with what it is
then charged. Every other price a provider manifest states (per image, second,
minute or request, by size or resolution) is compared with itself.

Fails (exit 1) when, at the same stable provider endpoint:
  * prompt, completion OR cached-input cost rises by ≥ 2×; OR
  * one of them falls by ≥ 100×, including to 0 (a misread unit: per-1K or
    per-token prices read as per-1M); OR
  * both prompt and completion change to literal 0.

A verified real change of either size is approved per route, dimension and exact
old and new value in APPROVED_ENDPOINT_PRICE_TRANSITIONS. Both prices
going to 0 is not approvable that way; it always fails.

A rise below MAX_CONFIRMED_RATIO needs no such entry once the refresh has
confirmed it (scripts/pricing/price_rises.py). --confirmed-rises names the file
that lists those of this run, each by the same exact values.

Removed models are noted in --summary output. Individual removals do not
fail, but losing more than MAX_REMOVED_MODEL_FRACTION of the catalog's models
in one refresh does: that is an upstream outage, not retirements. On
2026-11-19 OpenRouter's /endpoints API 404'd and a refresh dropped 95 of 174
models; only exact-SHA CI stopped it.

Usage:
    python scripts/check_price_spike.py BEFORE.json AFTER.json
    python scripts/check_price_spike.py BEFORE.json AFTER.json --summary
    python scripts/check_price_spike.py BEFORE.json AFTER.json \
        --before-provider-manifests BEFORE_DIR \
        --after-provider-manifests AFTER_DIR \
        --confirmed-rises CONFIRMED.json
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Collection, Iterator
from decimal import Decimal
from pathlib import Path

from trusted_router.pricing import _customer_price, cache_token_prices_microdollars
from trusted_router.pricing_approvals import approved_dated_price_transition

DEFAULT_SPIKE_RATIO = 2.0  # 100% increase = ≥2× the previous value
# ≥100× cheaper fails. A misread unit is 1,000× (per 1K read as per 1M) or
# 1,000,000× (per token). Across all 213 published refreshes from 2026-08-21 to
# 2026-11-19, the largest real cut on a continuing route was ÷15 (a cached-input
# rate), and only six were ÷10 or more, so ÷100 leaves real cuts alone.
DEFAULT_DROP_RATIO = 100.0
# A larger rise is never confirmed without a person: cents read as dollars is
# ×100, and per 1M read as per 1K is ×1,000.
MAX_CONFIRMED_RATIO = Decimal(100)
MAX_REMOVED_MODEL_FRACTION = 0.2
MIN_REMOVED_MODELS_FOR_MASS_REMOVAL = 10

# Exact, provider-endpoint-scoped transitions confirmed against an upstream
# source. These approvals do not weaken the general spike gate: a different
# route, dimension, old value, or new value still fails closed.
APPROVED_ENDPOINT_PRICE_TRANSITIONS = frozenset(
    {
        # 2027-01-01: Google's half price for these ended on December 31, as its
        # price pages for Gemini and Vertex AI had announced. OpenRouter lists the
        # same new prices for Google, and api.atlascloud.ai states them for Atlas.
        # USD/M: $1.50 input, $7.50 output, $0.15 cached.
        *((route + cached, dim, Decimal(old), Decimal(new))
          for route in (
              "google/gemini-3.6-flash [google-ai-studio:google-ai-studio:google/gemini-3.6-flash]",
              "google/gemini-3.6-flash [google-ai-studio:google-ai-studio:gemini-3.6-flash]",
              "google/gemini-3.8-flash [google-ai-studio:google-ai-studio:google/gemini-3.8-flash]",
              "google/gemini-3.8-flash [google-ai-studio:google-ai-studio:gemini-3.8-flash]",
              "google/gemini-3.7-flash [google-vertex:google-vertex/global:google/gemini-3.7-flash]",
              "google/gemini-3.7-flash [google-vertex:google-vertex:gemini-3.7-flash]",
              "google/gemini-3.8-flash [google-vertex:google-vertex/global:google/gemini-3.8-flash]",
              "google/gemini-3.8-flash [google-vertex:google-vertex:gemini-3.8-flash]",
              "google/gemini-3.6-flash [atlas-cloud:atlas-cloud:google/gemini-3.6-flash]",
              "google/gemini-3.7-flash [atlas-cloud:atlas-cloud:google/gemini-3.7-flash]",
              "google/gemini-3.8-flash [atlas-cloud:atlas-cloud:google/gemini-3.8-flash]",
          )
          for cached, dim, old, new in (
              ("", "prompt", "7.5e-7", "1.5e-6"),
              ("", "completion", "3.75e-6", "7.5e-6"),
              (" cached-input", "prompt", "7.5e-8", "1.5e-7"),
          )),
        # 2027-01-01: api.atlascloud.ai, USD/M: $0.834 input, $2.501 output, $0.042
        # cached. The half-price sale that ended at Novita on 2026-12-30.
        ("tencent/hy4 [atlas-cloud:atlas-cloud:tencent/hy4]", "prompt", Decimal("4.17e-7"), Decimal("8.34e-7")),
        ("tencent/hy4 [atlas-cloud:atlas-cloud:tencent/hy4]", "completion", Decimal("1.2505e-6"), Decimal("2.501e-6")),
        ("tencent/hy4 [atlas-cloud:atlas-cloud:tencent/hy4] cached-input", "prompt", Decimal("2.1e-8"), Decimal("4.2e-8")),
        # 2026-12-30: authenticated api.novita.ai/openai/v1/models, USD/M: $0.834
        # input, $2.501 output, $0.042 cached. A half-price sale ended.
        ("tencent/hy4 [novita:novita:tencent/hy4]", "prompt", Decimal("4.17e-7"), Decimal("8.34e-7")),
        ("tencent/hy4 [novita:novita:tencent/hy4]", "completion", Decimal("1.2505e-6"), Decimal("2.501e-6")),
        ("tencent/hy4 [novita:novita:tencent/hy4] cached-input", "prompt", Decimal("2.1e-8"), Decimal("4.2e-8")),
        # 2026-12-29: www.morphllm.com/api/models/json, USD per token.
        ("deepseek/deepseek-v4.1-flash-1214 [morph:morph:morph-dsv41flash-1214]",
         "prompt", Decimal("2.9e-8"), Decimal("7.5e-8")),
        ("deepseek/deepseek-v4.1-flash-1214 [morph:morph:morph-dsv41flash-1214] cached-input",
         "prompt", Decimal("1e-9"), Decimal("4e-9")),
        # 2026-12-29: api.intelligence.io.solutions/api/v1/models, USD per token.
        ("deepseek/deepseek-v3.2 [io-net:io-net:deepseek/deepseek-v3.2]",
         "completion", Decimal("7.66667e-7"), Decimal("1.75e-6")),
        ("deepseek/deepseek-v3.2 [io-net:io-net:deepseek-ai/DeepSeek-V3.2]",
         "completion", Decimal("7.66667e-7"), Decimal("1.75e-6")),
        # 2026-12-29: authenticated api.primalabs.ai/v1/models, USD per token. All doubled.
        ("xiaomi/mimo-v2.6-pro [primalabs:primalabs/fp8:primalabs-ai/MiMo-V2.6-Pro]",
         "prompt", Decimal("7.92e-7"), Decimal("1.584e-6")),
        ("xiaomi/mimo-v2.6-pro [primalabs:primalabs/fp8:primalabs-ai/MiMo-V2.6-Pro]",
         "completion", Decimal("1.584e-6"), Decimal("3.168e-6")),
        ("xiaomi/mimo-v2.6-pro [primalabs:primalabs:primalabs-ai/MiMo-V2.6-Pro]",
         "prompt", Decimal("7.92e-7"), Decimal("1.584e-6")),
        ("xiaomi/mimo-v2.6-pro [primalabs:primalabs:primalabs-ai/MiMo-V2.6-Pro]",
         "completion", Decimal("1.584e-6"), Decimal("3.168e-6")),
        ("xiaomi/mimo-v2.6-pro [primalabs:primalabs:primalabs-ai/MiMo-V2.6-Pro] cached-input",
         "prompt", Decimal("7.2e-9"), Decimal("1.44e-8")),
        # 2026-12-29: authenticated inference.coralbricks.ai/v1/models, USD/M: $0.325 input.
        ("deepseek/deepseek-v4.1-flash [coralbricks:coralbricks:deepseek-v4.1-flash-fast]",
         "prompt", Decimal("1e-8"), Decimal("3.25e-7")),
        # https://www.upstage.ai/pricing/api: Solar Mini 4.5, Dec 16 UTC
        # through Jan 6. USD/M: $0.03 input, $0.12 output, $0.003 cached.
        ("upstage/solar-mini-4-5 [upstage:upstage:solar-mini-4-5]",
         "prompt", Decimal("1e-8"), Decimal("3e-8")),
        ("upstage/solar-mini-4-5 [upstage:upstage:solar-mini-4-5]",
         "completion", Decimal("4e-8"), Decimal("1.2e-7")),
        ("upstage/solar-mini-4-5 [upstage:upstage:solar-mini-4-5] cached-input",
         "prompt", Decimal("1e-9"), Decimal("3e-9")),
        # 2026-12-15: authenticated api.engy.ai/v1/models, USD per token.
        # Base and 1017 doubled. Cache reads are unchanged; 1214 is new.
        ("deepseek/deepseek-v4.1-flash [engy:engy:deepseek-v4.1-flash]",
         "prompt", Decimal("3e-8"), Decimal("6e-8")),
        ("deepseek/deepseek-v4.1-flash [engy:engy:deepseek-v4.1-flash]",
         "completion", Decimal("1.2e-7"), Decimal("2.4e-7")),
        ("deepseek/deepseek-v4.1-flash-1017 [engy:engy:deepseek-v4.1-flash-1017]",
         "prompt", Decimal("3e-8"), Decimal("6e-8")),
        ("deepseek/deepseek-v4.1-flash-1017 [engy:engy:deepseek-v4.1-flash-1017]",
         "completion", Decimal("1.2e-7"), Decimal("2.4e-7")),
        # 2026-12-15: inference.makora.com/v1/models (USD/token) and
        # llm.chutes.ai/v1/models (USD/M, TEE only). Only these exact
        # before/after values crossed the threshold, mostly cache reads.
        ("xiaomi/mimo-v2.6-flash-rl [makora:makora:XiaomiMiMo/MiMo-V2.6-Flash-RL]",
         "prompt", Decimal("1.4e-7"), Decimal("3e-7")),
        ("xiaomi/mimo-v2.6-flash-rl [makora:makora:XiaomiMiMo/MiMo-V2.6-Flash-RL] cached-input",
         "prompt", Decimal("3e-9"), Decimal("5e-8")),
        ("coder3101/gemma-4-31b-it-heretic [chutes:chutes:coder3101/gemma-4-31B-it-heretic-TEE]",
         "prompt", Decimal("1.2e-7"), Decimal("4e-7")),
        ("coder3101/gemma-4-31b-it-heretic [chutes:chutes:coder3101/gemma-4-31B-it-heretic-TEE]",
         "completion", Decimal("3.7e-7"), Decimal("1.2e-6")),
        ("coder3101/gemma-4-31b-it-heretic [chutes:chutes:coder3101/gemma-4-31B-it-heretic-TEE] cached-input",
         "prompt", Decimal("1.2e-8"), Decimal("2e-7")),
        ("google/gemma-4-31b-turbo [chutes:chutes:google/gemma-4-31B-turbo-TEE] cached-input",
         "prompt", Decimal("1.2e-8"), Decimal("7.08e-8")),
        ("qwen/qwen3.8-27b [chutes:chutes:Qwen/Qwen3.8-27B-TEE] cached-input",
         "prompt", Decimal("3.4e-9"), Decimal("1.632e-8")),
        ("z-ai/glm-5.1 [chutes:chutes:zai-org/GLM-5.1-TEE] cached-input",
         "prompt", Decimal("8.5e-8"), Decimal("1.7014e-7")),
        ("dealignai/glm-5.3-flash-uncensored [chutes:chutes:dealignai/GLM-5.3-Flash-UNCENSORED-TEE] cached-input",
         "prompt", Decimal("1.2e-8"), Decimal("7.6065e-8")),
        ("qwen/qwen3.5-27b [chutes:chutes:Qwen/Qwen3.5-27B-TEE] cached-input",
         "prompt", Decimal("1.8e-8"), Decimal("4.5e-8")),
        ("thinkingmachines/inkling-2-mini [chutes:chutes:thinkingmachines/Inkling-2-Mini-TEE] cached-input",
         "prompt", Decimal("2.41e-9"), Decimal("1.1399e-8")),
        ("qwen/qwen3.6-27b [chutes:chutes:Qwen/Qwen3.6-27B-TEE] cached-input",
         "prompt", Decimal("2.49e-8"), Decimal("9.462e-8")),
        # Verified 2026-12-27: https://llm.chutes.ai/v1/models gave these rates at
        # 05:42Z and again at 06:10Z, the same in both of its price fields.
        ("deepseek/deepseek-v4.1-flash-1214 [chutes:chutes:deepseek-ai/DeepSeek-V4.1-Flash-1214-TEE]",
         "prompt", Decimal("2e-7"), Decimal("6.5e-7")),
        ("deepseek/deepseek-v4.1-flash-1214 [chutes:chutes:deepseek-ai/DeepSeek-V4.1-Flash-1214-TEE]",
         "completion", Decimal("1.05e-6"), Decimal("3.35e-6")),
        ("deepseek/deepseek-v4.1-flash-1214 [chutes:chutes:deepseek-ai/DeepSeek-V4.1-Flash-1214-TEE] cached-input",
         "prompt", Decimal("2e-9"), Decimal("6.5e-9")),
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE]",
         "prompt", Decimal("1.5e-7"), Decimal("6e-7")),
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE]",
         "completion", Decimal("6e-7"), Decimal("2.4e-6")),
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE] cached-input",
         "prompt", Decimal("1.5e-8"), Decimal("6e-8")),
        ("dealignai/glm-5.3-flash-uncensored [chutes:chutes:dealignai/GLM-5.3-Flash-UNCENSORED-TEE]",
         "prompt", Decimal("1.65e-7"), Decimal("7e-7")),
        ("dealignai/glm-5.3-flash-uncensored [chutes:chutes:dealignai/GLM-5.3-Flash-UNCENSORED-TEE]",
         "completion", Decimal("5.5e-7"), Decimal("2.4e-6")),
        ("dealignai/glm-5.3-flash-uncensored [chutes:chutes:dealignai/GLM-5.3-Flash-UNCENSORED-TEE] cached-input",
         "prompt", Decimal("7.6065e-8"), Decimal("1.61e-7")),
        ("deepseek/deepseek-v3.2 [chutes:chutes:deepseek-ai/DeepSeek-V3.2-TEE]",
         "prompt", Decimal("2.6e-7"), Decimal("1.42e-6")),
        ("deepseek/deepseek-v3.2 [chutes:chutes:deepseek-ai/DeepSeek-V3.2-TEE]",
         "completion", Decimal("4.2e-7"), Decimal("4.7e-6")),
        ("deepseek/deepseek-v3.2 [chutes:chutes:deepseek-ai/DeepSeek-V3.2-TEE] cached-input",
         "prompt", Decimal("1.3e-7"), Decimal("2.982e-7")),
        # Verified 2026-12-18: https://llm.chutes.ai/v1/models and the model's page,
        # https://chutes.ai/app/chute/05541a55-e5aa-5b4e-baaa-afe391d06f0a, agree on
        # $0.06 input and $0.24 output; the feed gives $0.02838 cached input.
        ("thinkingmachines/inkling-2-mini [chutes:chutes:thinkingmachines/Inkling-2-Mini-TEE]",
         "prompt", Decimal("2.41e-8"), Decimal("6e-8")),
        ("thinkingmachines/inkling-2-mini [chutes:chutes:thinkingmachines/Inkling-2-Mini-TEE]",
         "completion", Decimal("9.65e-8"), Decimal("2.4e-7")),
        ("thinkingmachines/inkling-2-mini [chutes:chutes:thinkingmachines/Inkling-2-Mini-TEE] cached-input",
         "prompt", Decimal("1.1399e-8"), Decimal("2.838e-8")),
        ("orcarouter/qwen3.8-27b-uncensored [chutes:chutes:orcarouter/Qwen3.8-27B-Uncensored-TEE] cached-input",
         "prompt", Decimal("3.9e-9"), Decimal("3e-8")),
        # 2026-12-12: console.sakana.ai/pricing lists sakana-namazu-v1.0 at
        # $1.90 input / $0.30 cached input / $6.00 output per million, effective
        # Dec 1, 2026 10:00 JST (already in provider_lifecycle). Output (x1.5)
        # is under the gate; only input and cached input doubled.
        ("sakana-ai/sakana-namazu-v1.0 [sakana:sakana:sakana-namazu-v1.0]",
         "prompt", Decimal("9.5E-7"), Decimal("0.0000019")),
        ("sakana-ai/sakana-namazu-v1.0 [sakana:sakana:sakana-namazu-v1.0] cached-input",
         "prompt", Decimal("1.5E-7"), Decimal("3E-7")),
        # 2026-12-09: api.deepinfra.com/models/list and
        # deepinfra.com/inclusionAI/LingSante-3.1-air-VL agree: $0.12 input,
        # $0.36 output, $0.024 cached per million. Only the manifest has cache.
        ("inclusionai/lingsante-3.1-air-vl [deepinfra:deepinfra/fp4:inclusionAI/LingSante-3.1-air-VL]",
         "prompt", Decimal("6E-8"), Decimal("1.2E-7")),
        ("inclusionai/lingsante-3.1-air-vl [deepinfra:deepinfra/fp4:inclusionAI/LingSante-3.1-air-VL]",
         "completion", Decimal("1.8E-7"), Decimal("3.6E-7")),
        ("inclusionai/lingsante-3.1-air-vl [deepinfra:deepinfra:inclusionAI/LingSante-3.1-air-VL]",
         "prompt", Decimal("6E-8"), Decimal("1.2E-7")),
        ("inclusionai/lingsante-3.1-air-vl [deepinfra:deepinfra:inclusionAI/LingSante-3.1-air-VL]",
         "completion", Decimal("1.8E-7"), Decimal("3.6E-7")),
        ("inclusionai/lingsante-3.1-air-vl [deepinfra:deepinfra:inclusionAI/LingSante-3.1-air-VL] cached-input",
         "prompt", Decimal("1.2E-8"), Decimal("2.4E-8")),
        # 2026-12-05: Novita's /openai/v1/models agrees with novita.ai/pricing
        # on HY4 Flash ($0.07 input / $0.281 output / $0.003 cached per M).
        ("tencent/hy4-flash [novita:novita:tencent/hy4-flash]",
         "prompt", Decimal("3.5E-8"), Decimal("7E-8")),
        ("tencent/hy4-flash [novita:novita:tencent/hy4-flash]",
         "completion", Decimal("1.405E-7"), Decimal("2.81E-7")),
        ("tencent/hy4-flash [novita:novita:tencent/hy4-flash] cached-input",
         "prompt", Decimal("1.5E-9"), Decimal("3E-9")),
        # Makora's authenticated inference.makora.com/v1/models: only the
        # MiMo V2.6 Flash RL cache-read price crossed the threshold ($0.008/M).
        ("xiaomi/mimo-v2.6-flash-rl [makora:makora:XiaomiMiMo/MiMo-V2.6-Flash-RL] cached-input",
         "prompt", Decimal("4E-9"), Decimal("8E-9")),
        # 2026-12-06: Makora /v1/models confirms Qwen4-35B-A3B cache reads
        # at $0.006/M (was $0.003/M); ordinary input and output did not change.
        ("qwen/qwen4-35b-a3b [makora:makora:Qwen/Qwen4-35B-A3B] cached-input",
         "prompt", Decimal("3E-9"), Decimal("6E-9")),
        # Zro's public price table https://zro.moonmath.ai/docs/models and
        # https://zro.moonmath.ai/docs/models/abyss1, verified 2026-11-16:
        # Abyss 1 (the uncensored DeepSeek V4.1 Flash) is now billed at V4.1
        # Flash's $0.30 input / $1.10 output / $0.01 cache read per M, double
        # its $0.15 / $0.55 / $0.005 launch rates. Exactly 2x on every axis.
        (
            "zro/abyss1 [zro:zro:abyss1]",
            "prompt", Decimal("0.00000015"), Decimal("0.0000003"),
        ),
        (
            "zro/abyss1 [zro:zro:abyss1]",
            "completion", Decimal("0.00000055"), Decimal("0.0000011"),
        ),
        (
            "zro/abyss1 [zro:zro:abyss1] cached-input",
            "prompt", Decimal("0.000000005"), Decimal("0.00000001"),
        ),
        # IO's GET https://api.intelligence.io.solutions/api/v1/models, the
        # tariff source named by https://io.net/docs/guides/payment/io-intelligence-payments,
        # verified 2026-11-16 22:51Z and 23:03Z: DeepSeek-V4.1-Flash is
        # input=8.202e-7, output=3.3534e-6, cache_read=4.101e-7 USD/token, up
        # from 3.6e-7 / 1.44e-6 / 1.8e-7 (x2.28 / x2.33 / x2.28). IO reprices
        # often, so these are the exact observed values; the other 41 rows were
        # unchanged or moved under 2x. The snapshot uses the lowercase native ID.
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek/deepseek-v4.1-flash]",
            "prompt", Decimal("0.00000036"), Decimal("0.0000008202"),
        ),
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek/deepseek-v4.1-flash]",
            "completion", Decimal("0.00000144"), Decimal("0.0000033534"),
        ),
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek-ai/DeepSeek-V4.1-Flash]",
            "prompt", Decimal("0.00000036"), Decimal("0.0000008202"),
        ),
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek-ai/DeepSeek-V4.1-Flash]",
            "completion", Decimal("0.00000144"), Decimal("0.0000033534"),
        ),
        (
            "deepseek/deepseek-v4.1-flash "
            "[io-net:io-net:deepseek-ai/DeepSeek-V4.1-Flash] cached-input",
            "prompt", Decimal("0.00000018"), Decimal("0.0000004101"),
        ),
        # Regolo's public price list https://regolo.ai/pricing, verified
        # 2026-11-14: apertus-70b is EUR 1.00 input / EUR 3.40 output per M
        # (was EUR 0.40 / EUR 2.10). Only input reaches the 2x gate. The
        # refresher converts at the ECB reference rate; this pins the
        # 2026-11-13 fixing (USD 1.1052), current until the next ECB fixing
        # on Monday 2026-11-16. Other rates, routes and axes still hold.
        (
            "swiss-ai/apertus-70b-instruct [regolo:regolo:apertus-70b]",
            "prompt", Decimal("0.00000044688"), Decimal("0.0000011052"),
        ),
        # Authenticated https://api.intelligence.io.solutions/api/v1/models,
        # verified 2026-11-01: XiaomiMiMo/MiMo-V2.5 is $0.40 input,
        # $2.00 output and $0.20 cached per M. The existing snapshot uses
        # a lowercase native ID; the manifest preserves the API's casing.
        (
            "xiaomi/mimo-v2.5 [io-net:io-net:xiaomi/mimo-v2.5]",
            "prompt", Decimal("0.000000199"), Decimal("0.0000004"),
        ),
        (
            "xiaomi/mimo-v2.5 [io-net:io-net:xiaomi/mimo-v2.5]",
            "completion", Decimal("0.000000638"), Decimal("0.000002"),
        ),
        (
            "xiaomi/mimo-v2.5 [io-net:io-net:XiaomiMiMo/MiMo-V2.5]",
            "prompt", Decimal("0.000000199"), Decimal("0.0000004"),
        ),
        (
            "xiaomi/mimo-v2.5 [io-net:io-net:XiaomiMiMo/MiMo-V2.5]",
            "completion", Decimal("0.000000638"), Decimal("0.000002"),
        ),
        (
            "xiaomi/mimo-v2.5 [io-net:io-net:XiaomiMiMo/MiMo-V2.5] cached-input",
            "prompt", Decimal("0.0000000995"), Decimal("0.0000002"),
        ),
        # Authenticated https://api.inceptionlabs.ai/v1/models and
        # https://docs.inceptionlabs.ai/get-started/models, verified 2026-11-01:
        # Mercury 2.5 is $0.20 input / $0.75 output / $0.02 cached per M.
        # Mercury 3's separate launch promotion is unchanged.
        (
            "inception/mercury-2.5 [inception:inception:mercury-2.5]",
            "prompt",
            Decimal("0.00000004"),
            Decimal("0.0000002"),
        ),
        (
            "inception/mercury-2.5 [inception:inception:mercury-2.5]",
            "completion",
            Decimal("0.00000015"),
            Decimal("0.00000075"),
        ),
        (
            "inception/mercury-2.5 [inception:inception:mercury-2.5] cached-input",
            "prompt",
            Decimal("0.000000004"),
            Decimal("0.00000002"),
        ),
        # Authenticated https://api.akashml.com/v1/models, verified 2026-10-20:
        # Kimi K3 cache-read now equals its $1.20/M input price (was $0.30/M).
        # Other axes fell, and the native route identity is unchanged.
        (
            "moonshotai/kimi-k3 [akashml:akashml:moonshotai/Kimi-K3] cached-input",
            "prompt",
            Decimal("0.0000003"),
            Decimal("0.0000012"),
        ),
        # Tencent's Singapore USD table, verified 2026-10-12:
        # https://intl.cloud.tencent.com/document/product/1300/78937
        # Step 5 Preview is $1 input / $2.70 output / $0.05 cached per M.
        # Only approve the exact formerly stored output rate, not other routes.
        (
            "stepfun/step-5-preview [tencent:tencent:step-5-preview]",
            "completion",
            Decimal("0.00000027"),
            Decimal("0.0000027"),
        ),
        # TokenHub DescribeModelList and the Singapore console agree (2026-12-02):
        # $0.10/M cache read; the public table still shows $0.05/M.
        (
            "stepfun/step-5-preview [tencent:tencent:step-5-preview] cached-input",
            "prompt", Decimal("0.00000005"), Decimal("0.00000010"),
        ),
        # Featherless's authenticated GET https://api.featherless.ai/v1/models,
        # 2026-12-05 authenticated per-model details: these six continuing
        # input/output rates were individually approved. No cache or tier change.
        ("deepseek/deepseek-v3.2 [featherless:featherless:deepseek-ai/DeepSeek-V3.2]",
         "prompt", Decimal("2.64e-7"), Decimal("9e-7")),
        ("deepseek/deepseek-v3.2 [featherless:featherless:deepseek-ai/DeepSeek-V3.2]",
         "completion", Decimal("4.1e-7"), Decimal("1.6e-6")),
        ("xiaomi/mimo-v2.6-flash-mopd [featherless:featherless:XiaomiMiMo/MiMo-V2.6-Flash-MOPD]",
         "prompt", Decimal("1.5e-7"), Decimal("5e-7")),
        ("xiaomi/mimo-v2.6-flash-mopd [featherless:featherless:XiaomiMiMo/MiMo-V2.6-Flash-MOPD]",
         "completion", Decimal("4.2e-7"), Decimal("1e-6")),
        ("xiaomi/mimo-v2.6-flash-rl [featherless:featherless:XiaomiMiMo/MiMo-V2.6-Flash-RL]",
         "prompt", Decimal("1.078e-7"), Decimal("2.5e-7")),
        ("xiaomi/mimo-v2.6-flash-rl [featherless:featherless:XiaomiMiMo/MiMo-V2.6-Flash-RL]",
         "completion", Decimal("2.8e-7"), Decimal("8e-7")),
        # Prior, independently verified exception:
        # verified 2026-10-11: XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B reports
        # prompt=0.0000004312 and completion=0.00000112 USD/token (4x), with
        # model_class=qwen3_5-9b. Its docs describe niche-model multipliers:
        # https://featherless.ai/docs/request-pricing-and-credits
        # Snapshot and manifest checks use the same native route label.
        (
            "xiaomi/mimo-v2.6-distill-qwen-9b "
            "[featherless:featherless:XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B]",
            "prompt",
            Decimal("0.0000001078"),
            Decimal("0.0000004312"),
        ),
        (
            "xiaomi/mimo-v2.6-distill-qwen-9b "
            "[featherless:featherless:XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000112"),
        ),
        # Wafer's authenticated GET https://pass.wafer.ai/v1/models,
        # verified 2026-10-11, reports wafer.pricing in cents per million:
        # DeepSeek-V4.1-Flash input=30, output=120, cache_read=1 (600000 microcents);
        # Qwen3.8-27B input=42, output=255, cache_read=9 (8500000 microcents);
        # DeepSeek-V4-Flash-0423 input=14, output=28, cache_read=3 (2800000 microcents).
        # Snapshot and manifest checks use these same native route labels.
        (
            "deepseek/deepseek-v4.1-flash [wafer:wafer:DeepSeek-V4.1-Flash]",
            "completion",
            Decimal("0.0000006"),
            Decimal("0.0000012"),
        ),
        (
            "qwen/qwen3.8-27b [wafer:wafer:Qwen3.8-27B]",
            "prompt",
            Decimal("0.00000011"),
            Decimal("0.00000042"),
        ),
        (
            "deepseek/deepseek-v4-flash-0423 [wafer:wafer:DeepSeek-V4-Flash-0423]",
            "prompt",
            Decimal("0.00000007"),
            Decimal("0.00000014"),
        ),
        # NextBit's first-party GET https://api.nextbit256.com/v1/models,
        # verified 2026-09-14: exact deepseek:v4-flash-0731 per-token rates.
        # Cached input independently fell from $0.07/M to $0.012/M.
        (
            "deepseek/deepseek-v4-flash-0731 [nextbit:nextbit:deepseek:v4-flash-0731]",
            "prompt",
            Decimal("0.00000016"),
            Decimal("0.000000352"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 [nextbit:nextbit:deepseek:v4-flash-0731]",
            "completion",
            Decimal("0.0000003"),
            Decimal("0.000001056"),
        ),
        # IO's authenticated /models, verified 2026-09-14, reports USD/token:
        # input=3.15e-7, output=1.26e-6, cache_read=1.575e-7. Its official
        # pricing docs designate that endpoint as the current rate source:
        # https://io.net/docs/guides/payment/io-intelligence-payments
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek/deepseek-v4.1-flash]",
            "prompt",
            Decimal("0.00000015"),
            Decimal("0.000000315"),
        ),
        (
            "deepseek/deepseek-v4.1-flash [io-net:io-net:deepseek-ai/DeepSeek-V4.1-Flash]",
            "prompt",
            Decimal("0.00000015"),
            Decimal("0.000000315"),
        ),
        (
            "deepseek/deepseek-v4.1-flash "
            "[io-net:io-net:deepseek-ai/DeepSeek-V4.1-Flash] cached-input",
            "prompt",
            Decimal("0.000000003"),
            Decimal("0.0000001575"),
        ),
        # Launch-day docs defer Pro's Flash redirect to September 14.
        # Restore the exact Pro rates incorrectly lowered by the earlier notice.
        # https://api-docs.deepseek.com/quick_start/pricing/ (2026-09-10)
        (
            "deepseek/deepseek-v4-pro [deepseek:deepseek:deepseek-v4-pro]",
            "prompt",
            Decimal("0.00000015"),
            Decimal("0.00000066"),
        ),
        (
            "deepseek/deepseek-v4-pro [deepseek:deepseek:deepseek-v4-pro]",
            "completion",
            Decimal("0.0000006"),
            Decimal("0.00000198"),
        ),
        (
            "deepseek/deepseek-v4-pro [deepseek:deepseek:deepseek-v4-pro] cached-input",
            "prompt",
            Decimal("0.000000003"),
            Decimal("0.000000022"),
        ),
        # DeepSeek's first-party schedule effective 2026-08-16. The public
        # pricing table is the source of truth for both off-peak baselines:
        # https://api-docs.deepseek.com/quick_start/pricing/
        (
            "deepseek/deepseek-v4-flash [deepseek:deepseek:deepseek-v4-flash]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000066"),
        ),
        (
            "deepseek/deepseek-v4-pro [deepseek:deepseek:deepseek-v4-pro]",
            "completion",
            Decimal("0.00000087"),
            Decimal("0.00000198"),
        ),
        # GMI's public billing API changed the V4 Pro discount from roughly
        # 80% to 60%. Keep this approval pinned to the exact payable values:
        # https://console.gmicloud.ai/api/v1/billing/model_prices
        (
            "deepseek/deepseek-v4-pro "
            "[gmi:gmicloud/fp8:deepseek-ai/DeepSeek-V4-Pro]",
            "prompt",
            Decimal("0.000000347999"),
            Decimal("0.000000696"),
        ),
        (
            "deepseek/deepseek-v4-pro "
            "[gmi:gmicloud/fp8:deepseek-ai/DeepSeek-V4-Pro]",
            "completion",
            Decimal("0.000000695999"),
            Decimal("0.000001392"),
        ),
        # GMI's billing API now distinguishes the 0731 route from the cheaper
        # unversioned route. Pin the correction to this exact endpoint and
        # values so future GMI changes still stop publication for review.
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[gmi:gmi:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[gmi:gmi:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        # GMI currently emits the same endpoint with its deployment precision
        # in the tag. Approve that canonical live identity separately rather
        # than normalizing tags and accidentally widening this exception.
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[gmi:gmicloud/fp8:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[gmi:gmicloud/fp8:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        # GMI also reduced V4 Pro's cached-input discount. The public billing
        # API reports the exact old and new per-token values approved here.
        (
            "deepseek/deepseek-v4-pro "
            "[gmi:gmicloud/fp8:deepseek-ai/DeepSeek-V4-Pro] cached-input",
            "prompt",
            Decimal("0.000000044"),
            Decimal("0.000000145"),
        ),
        (
            "deepseek/deepseek-v4-pro "
            "[gmi:gmi:deepseek-ai/DeepSeek-V4-Pro] cached-input",
            "prompt",
            Decimal("0.000000044"),
            Decimal("0.000000145"),
        ),
        # Atlas's authenticated /v1/models feed distinguishes the cheap
        # unversioned route from the newer 0731 weights. The old snapshot had
        # inherited the unversioned rate; approve only the exact correction.
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[atlas-cloud:atlas-cloud:deepseek/deepseek-v4-flash-0731]",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[atlas-cloud:atlas-cloud:deepseek/deepseek-v4-flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        # Novita's authenticated catalog and current public pricing table both
        # list the 0731 revision separately from the cheaper unversioned route.
        # Its API has emitted the same SKU with both plain and FP8 endpoint tags,
        # so pin the exact transition under each canonical identity:
        # https://novita.ai/pricing
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[novita:novita:deepseek/deepseek-v4-flash-0731]",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[novita:novita:deepseek/deepseek-v4-flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[novita:novita/fp8:deepseek/deepseek-v4-flash-0731]",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[novita:novita/fp8:deepseek/deepseek-v4-flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        # Fireworks' announced 2026-08-22 price change for DeepSeek V4 Flash
        # 0731. The input increase remains below the generic 2x gate; pin the
        # completion transition exactly so a parser error still fails closed:
        # https://docs.fireworks.ai/serverless/pricing
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[fireworks:fireworks:accounts/fireworks/models/deepseek-v4-flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000066"),
        ),
        (
            "moonshotai/kimi-k3 [tinfoil:tinfoil:kimi-k3]",
            "prompt",
            Decimal("0.000002"),
            Decimal("0.000004"),
        ),
        (
            "moonshotai/kimi-k3 [tinfoil:tinfoil:kimi-k3]",
            "completion",
            Decimal("0.000006"),
            Decimal("0.00002"),
        ),
        # DigitalOcean's official pricing page currently publishes these
        # exact rates. Approve only the observed old-to-current transitions;
        # every other DigitalOcean increase remains guarded:
        # https://docs.digitalocean.com/products/inference/details/pricing/
        (
            "deepseek/deepseek-v3.2 [digitalocean:digitalocean:deepseek-3.2]",
            "prompt",
            Decimal("0.00000025"),
            Decimal("0.0000005"),
        ),
        (
            "deepseek/deepseek-v3.2 [digitalocean:digitalocean:deepseek-3.2]",
            "completion",
            Decimal("0.0000008"),
            Decimal("0.0000016"),
        ),
        (
            "deepseek/deepseek-v3.2 "
            "[digitalocean:digitalocean:deepseek-3.2] cached-input",
            "prompt",
            Decimal("0.000000075"),
            Decimal("0.00000015"),
        ),
        (
            "deepseek/deepseek-v4-flash "
            "[digitalocean:digitalocean:deepseek-4-flash]",
            "prompt",
            Decimal("0.000000068"),
            Decimal("0.00000014"),
        ),
        (
            "deepseek/deepseek-v4-pro "
            "[digitalocean:digitalocean:deepseek-v4-pro]",
            "prompt",
            Decimal("0.00000087"),
            Decimal("0.00000174"),
        ),
        (
            "deepseek/deepseek-v4-pro "
            "[digitalocean:digitalocean:deepseek-v4-pro]",
            "completion",
            Decimal("0.00000174"),
            Decimal("0.00000348"),
        ),
        (
            "deepseek/deepseek-v4-pro "
            "[digitalocean:digitalocean:deepseek-v4-pro] cached-input",
            "prompt",
            Decimal("0.000000174"),
            Decimal("0.000000348"),
        ),
        (
            "xiaomi/mimo-v2.5-pro [digitalocean:digitalocean:mimo-v2.5-pro]",
            "prompt",
            Decimal("0.0000004"),
            Decimal("0.0000008"),
        ),
        (
            "xiaomi/mimo-v2.5-pro [digitalocean:digitalocean:mimo-v2.5-pro]",
            "completion",
            Decimal("0.0000015"),
            Decimal("0.000003"),
        ),
        (
            "xiaomi/mimo-v2.5-pro "
            "[digitalocean:digitalocean:mimo-v2.5-pro] cached-input",
            "prompt",
            Decimal("0.00000008"),
            Decimal("0.00000016"),
        ),
        (
            "z-ai/glm-5.2 [digitalocean:digitalocean:glm-5.2]",
            "prompt",
            Decimal("0.0000007"),
            Decimal("0.0000014"),
        ),
        (
            "z-ai/glm-5.2 [digitalocean:digitalocean:glm-5.2]",
            "completion",
            Decimal("0.0000022"),
            Decimal("0.0000044"),
        ),
        (
            "z-ai/glm-5.2 [digitalocean:digitalocean:glm-5.2] cached-input",
            "prompt",
            Decimal("0.000000105"),
            Decimal("0.00000021"),
        ),
        # IO.NET's authenticated model catalog is the provider-owned source
        # used by the hourly adapter. The dashboard documentation confirms
        # that model-specific prices are published in the Models UI/API:
        # https://io.net/docs/guides/intelligence/exploring-ai-models
        # Re-read 2026-10-11 from the authenticated /api/v1/models catalog:
        # Pro 0813 cache reads are $0.462/M, up from $0.14/M. This approval
        # is confined to that exact transition; other price jumps still fail.
        (
            "deepseek/deepseek-v4-pro-0813 "
            "[io-net:io-net:deepseek-ai/DeepSeek-V4-Pro-0813] cached-input",
            "prompt",
            Decimal("0.00000014"),
            Decimal("0.000000462"),
        ),
        (
            "mistralai/mistral-nemo-instruct-2407 "
            "[io-net:io-net:mistralai/Mistral-Nemo-Instruct-2407]",
            "prompt",
            Decimal("0.000000029667"),
            Decimal("0.0000000635"),
        ),
        (
            "mistralai/mistral-nemo-instruct-2407 "
            "[io-net:io-net:mistralai/Mistral-Nemo-Instruct-2407] cached-input",
            "prompt",
            Decimal("0.000000014834"),
            Decimal("0.00000003175"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[io-net:io-net:zai-org/GLM-5.3-Flash] cached-input",
            "prompt",
            Decimal("0.00000003"),
            Decimal("0.000000075"),
        ),
        # The five groups below were verified 2026-12-17 against each provider's own
        # prices. One held row freezes a provider's whole manifest: Relace kept
        # listing Kimi K3 after Relace withdrew it.
        # https://docs.relace.ai/docs/open-models/quickstart.md: 0.14 / 0.28, 0.028 cached.
        ("deepseek/deepseek-v4-flash-0731 [relace:relace:deepseek-ai/DeepSeek-V4-Flash-0731]",
         "prompt", Decimal("7e-8"), Decimal("1.4e-7")),
        ("deepseek/deepseek-v4-flash-0731 [relace:relace:deepseek-ai/DeepSeek-V4-Flash-0731]",
         "completion", Decimal("1.4e-7"), Decimal("2.8e-7")),
        ("deepseek/deepseek-v4-flash-0731 [relace:relace:deepseek-ai/DeepSeek-V4-Flash-0731] cached-input",
         "prompt", Decimal("1.4e-8"), Decimal("2.8e-8")),
        # https://lyceum.technology/pricing: these six rows doubled.
        ("deepseek/deepseek-v4-flash-0731 [lyceum:lyceum:deepseek/deepseek-v4-flash-0731]",
         "prompt", Decimal("1.25e-7"), Decimal("2.5e-7")),
        ("deepseek/deepseek-v4-flash-0731 [lyceum:lyceum:deepseek/deepseek-v4-flash-0731]",
         "completion", Decimal("1.5e-7"), Decimal("3e-7")),
        ("deepseek/deepseek-v4-flash-0731 [lyceum:lyceum:deepseek/deepseek-v4-flash-0731] cached-input",
         "prompt", Decimal("3e-8"), Decimal("6e-8")),
        ("deepseek/deepseek-v4.1-flash-1017 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1017]",
         "prompt", Decimal("1.65e-7"), Decimal("3.3e-7")),
        ("deepseek/deepseek-v4.1-flash-1017 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1017]",
         "completion", Decimal("6.5e-7"), Decimal("1.3e-6")),
        ("deepseek/deepseek-v4.1-flash-1017 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1017] cached-input",
         "prompt", Decimal("1.65e-8"), Decimal("3.3e-8")),
        ("deepseek/deepseek-v4.1-flash-1214 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1214]",
         "prompt", Decimal("1.65e-7"), Decimal("3.3e-7")),
        ("deepseek/deepseek-v4.1-flash-1214 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1214]",
         "completion", Decimal("6.5e-7"), Decimal("1.3e-6")),
        ("deepseek/deepseek-v4.1-flash-1214 [lyceum:lyceum:deepseek/deepseek-v4.1-flash-1214] cached-input",
         "prompt", Decimal("1.65e-8"), Decimal("3.3e-8")),
        ("moonshotai/kimi-k3.1-pro [lyceum:lyceum:moonshotai/kimi-k3.1-pro]",
         "prompt", Decimal("1e-6"), Decimal("2e-6")),
        ("moonshotai/kimi-k3.1-pro [lyceum:lyceum:moonshotai/kimi-k3.1-pro]",
         "completion", Decimal("5e-6"), Decimal("1e-5")),
        ("moonshotai/kimi-k3.1-pro [lyceum:lyceum:moonshotai/kimi-k3.1-pro] cached-input",
         "prompt", Decimal("1e-7"), Decimal("2e-7")),
        ("z-ai/glm-5.3 [lyceum:lyceum:z-ai/glm-5.3]",
         "prompt", Decimal("7e-7"), Decimal("1.4e-6")),
        ("z-ai/glm-5.3 [lyceum:lyceum:z-ai/glm-5.3]",
         "completion", Decimal("2.2e-6"), Decimal("4.4e-6")),
        ("z-ai/glm-5.3 [lyceum:lyceum:z-ai/glm-5.3] cached-input",
         "prompt", Decimal("1.3e-7"), Decimal("2.6e-7")),
        ("z-ai/glm-5.3-flash [lyceum:lyceum:z-ai/glm-5.3-flash]",
         "prompt", Decimal("1e-7"), Decimal("2e-7")),
        ("z-ai/glm-5.3-flash [lyceum:lyceum:z-ai/glm-5.3-flash]",
         "completion", Decimal("2.5e-7"), Decimal("5e-7")),
        ("z-ai/glm-5.3-flash [lyceum:lyceum:z-ai/glm-5.3-flash] cached-input",
         "prompt", Decimal("2.5e-8"), Decimal("5e-8")),
        # https://api.intelligence.io.solutions/api/v1/models: cache reads are now half
        # the input rate on these rows; only gpt-oss-20b input also reached 2x.
        ("openai/gpt-oss-20b [io-net:io-net:openai/gpt-oss-20b]",
         "prompt", Decimal("5.5e-8"), Decimal("1.1e-7")),
        ("openai/gpt-oss-20b [io-net:io-net:openai/gpt-oss-20b] cached-input",
         "prompt", Decimal("2.75e-8"), Decimal("5.5e-8")),
        ("amazon/ergo [io-net:io-net:Amazon-FMR/Ergo] cached-input",
         "prompt", Decimal("3e-8"), Decimal("4.75e-7")),
        ("moonshotai/kimi-k3.1-pro [io-net:io-net:moonshotai/Kimi-K3.1-Pro] cached-input",
         "prompt", Decimal("2e-7"), Decimal("1.6762e-6")),
        ("qwen/qwen4-35b-a3b [io-net:io-net:Qwen/Qwen4-35B-A3B] cached-input",
         "prompt", Decimal("3e-9"), Decimal("3.3e-8")),
        ("thinkingmachines/inkling-2-mini [io-net:io-net:thinkingmachines/inkling-2-mini] cached-input",
         "prompt", Decimal("2e-8"), Decimal("5.85e-8")),
        # https://telnyx.com/pricing/inference-api: 0.30 / 1.20, 0.006 cached.
        ("deepseek/deepseek-v4.1-flash-1214 [telnyx:telnyx:deepseek-ai/DeepSeek-V4.1-Flash-1214]",
         "completion", Decimal("2e-7"), Decimal("1.2e-6")),
        # https://api.venice.ai/api/v1/models: 2 / 10, 0.20 cached.
        ("obliteratus/kimi-k3.1-pro-obliterated [venice:venice:obliteratus-kimi-k3-1-pro]",
         "prompt", Decimal("1e-6"), Decimal("2e-6")),
        ("obliteratus/kimi-k3.1-pro-obliterated [venice:venice:obliteratus-kimi-k3-1-pro]",
         "completion", Decimal("5e-6"), Decimal("1e-5")),
        ("obliteratus/kimi-k3.1-pro-obliterated [venice:venice:obliteratus-kimi-k3-1-pro] cached-input",
         "prompt", Decimal("1e-7"), Decimal("2e-7")),
        # Verified 2026-11-24 against https://www.siliconflow.com/models and
        # https://www.siliconflow.com/pricing: Kimi-K2.5 is $0.50 input /
        # $0.15 cached input / $2.50 output per M, up from 0.45 / 0.07 / 2.25.
        # Only cached input reaches the 2x gate (x2.14). This hold kept every
        # SiliconFlow row, including newly priced ones, at its committed state.
        (
            "moonshotai/kimi-k2.5 [siliconflow:siliconflow:moonshotai/Kimi-K2.5] cached-input",
            "prompt",
            Decimal("0.00000007"),
            Decimal("0.00000015"),
        ),
        # Verified 2026-09-22 against https://www.siliconflow.com/pricing:
        # Gemma 4 31B realtime USD/M = 0.75 input / 0.25 cached / 1.00 output.
        # Approve only the observed old-to-new endpoint rates, not future jumps.
        (
            "google/gemma-4-31b-it [siliconflow:siliconflow/fp8:google/gemma-4-31B-it]",
            "prompt",
            Decimal("0.00000013"),
            Decimal("0.00000075"),
        ),
        (
            "google/gemma-4-31b-it [siliconflow:siliconflow/fp8:google/gemma-4-31B-it]",
            "completion",
            Decimal("0.0000004"),
            Decimal("0.000001"),
        ),
        (
            "google/gemma-4-31b-it [siliconflow:siliconflow:google/gemma-4-31B-it]",
            "prompt",
            Decimal("0.00000013"),
            Decimal("0.00000075"),
        ),
        (
            "google/gemma-4-31b-it [siliconflow:siliconflow:google/gemma-4-31B-it]",
            "completion",
            Decimal("0.0000004"),
            Decimal("0.000001"),
        ),
        # Inceptron's authenticated /v1/models on 2026-11-20, USD per input token.
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[inceptron:inceptron:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "prompt",
            Decimal("6.2E-8"),
            Decimal("1.3E-7"),
        ),
        (
            "z-ai/glm-5.3 [inceptron:inceptron:zai-org/GLM-5.3]",
            "prompt",
            Decimal("2.445E-7"),
            Decimal("1.05E-6"),
        ),
        # Verified in Inceptron's authenticated catalog on 2026-09-22:
        # https://api.inceptron.io/v1/models, pricing.input_cache_reads=4E-8
        # dollars/token (0.04 USD/M). Prompt=6E-8, completion=3E-7 unchanged.
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[inceptron:inceptron:deepseek-ai/DeepSeek-V4-Flash-0731] cached-input",
            "prompt",
            Decimal("0.00000002"),
            Decimal("0.00000004"),
        ),
        # SiliconFlow's public prices, verified 2026-09-09, per million
        # tokens (input / cached input / output): Flash-0731 0.22 / 0.014 / 0.66;
        # Flash-Vision-Exp 0.44 / 0.028 / 1.32. Pin only these observed spikes:
        # https://siliconflow.com/pricing
        # These rates match the DeepSeek first-party schedule effective
        # 2026-08-16 used for the existing GMI approvals:
        # https://api-docs.deepseek.com/quick_start/pricing/
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[siliconflow:siliconflow/fp8:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000066"),
        ),
        (
            "deepseek/deepseek-v4-flash-0731 "
            "[siliconflow:siliconflow:deepseek-ai/DeepSeek-V4-Flash-0731]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000066"),
        ),
        (
            "deepseek/deepseek-v4-flash-vision-exp "
            "[siliconflow:siliconflow/fp8:deepseek-ai/DeepSeek-V4-Flash-Vision-Exp]",
            "prompt",
            Decimal("0.00000013"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-vision-exp "
            "[siliconflow:siliconflow/fp8:deepseek-ai/DeepSeek-V4-Flash-Vision-Exp]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        (
            "deepseek/deepseek-v4-flash-vision-exp "
            "[siliconflow:siliconflow:deepseek-ai/DeepSeek-V4-Flash-Vision-Exp]",
            "prompt",
            Decimal("0.00000013"),
            Decimal("0.00000044"),
        ),
        (
            "deepseek/deepseek-v4-flash-vision-exp "
            "[siliconflow:siliconflow:deepseek-ai/DeepSeek-V4-Flash-Vision-Exp]",
            "completion",
            Decimal("0.00000028"),
            Decimal("0.00000132"),
        ),
        # Z.ai's public GLM-5.3-Flash list prices, verified 2026-09-09:
        # $0.15 input / $0.03 cached input / $0.50 output per million tokens.
        # Novita and Telnyx ended a 50% promotion; the new rates equal list.
        # Pin each exact endpoint, including the separate cached-input keys:
        # https://docs.z.ai/guides/overview/pricing
        (
            "z-ai/glm-5.3-flash "
            "[novita:novita/fp8:z-ai/glm-5.3-flash]",
            "prompt",
            Decimal("0.000000075"),
            Decimal("0.00000015"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[novita:novita/fp8:z-ai/glm-5.3-flash]",
            "completion",
            Decimal("0.00000025"),
            Decimal("0.0000005"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[novita:novita:zai-org/glm-5.3-flash]",
            "prompt",
            Decimal("0.000000075"),
            Decimal("0.00000015"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[novita:novita:zai-org/glm-5.3-flash]",
            "completion",
            Decimal("0.00000025"),
            Decimal("0.0000005"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[novita:novita:zai-org/glm-5.3-flash] cached-input",
            "prompt",
            Decimal("0.000000015"),
            Decimal("0.00000003"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[telnyx:telnyx:zai-org/GLM-5.3-Flash]",
            "prompt",
            Decimal("0.000000075"),
            Decimal("0.00000015"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[telnyx:telnyx:zai-org/GLM-5.3-Flash]",
            "completion",
            Decimal("0.00000025"),
            Decimal("0.0000005"),
        ),
        (
            "z-ai/glm-5.3-flash "
            "[telnyx:telnyx:zai-org/GLM-5.3-Flash] cached-input",
            "prompt",
            Decimal("0.000000015"),
            Decimal("0.00000003"),
        ),
        # Wafer's first-party GET https://pass.wafer.ai/v1/models, verified
        # 2026-09-27 in cents per million: GLM-5.3-Flash input 43, cache read
        # 5 for DeepSeek-V4.1-Flash and 24 for DeepSeek-V4-Pro. The operator
        # accepted the repricing on 2026-09-27.
        (
            "z-ai/glm-5.3-flash [wafer:wafer:GLM-5.3-Flash]",
            "prompt",
            Decimal("0.0000001"),
            Decimal("0.00000043"),
        ),
        (
            "deepseek/deepseek-v4.1-flash [wafer:wafer:DeepSeek-V4.1-Flash] cached-input",
            "prompt",
            Decimal("0.00000001"),
            Decimal("0.00000005"),
        ),
        (
            "deepseek/deepseek-v4-pro [wafer:wafer:DeepSeek-V4-Pro] cached-input",
            "prompt",
            Decimal("0.00000003"),
            Decimal("0.00000024"),
        ),
        # Wafer's feed moved this cache read to 17 cents per million by
        # 2026-09-27 17:43Z, inside the same accepted repricing.
        (
            "deepseek/deepseek-v4-pro [wafer:wafer:DeepSeek-V4-Pro] cached-input",
            "prompt",
            Decimal("0.00000003"),
            Decimal("0.00000017"),
        ),
        # Routes held by the hourly refresh on 2026-11-19 (run 44627483513).
        # Values are the run's exact before/after strings in USD/token.
        #
        # Atlas Cloud's public price list
        # https://www.atlascloud.ai/pricing/models?q=gpt-6-sol-codex and model
        # page https://www.atlascloud.ai/models/openai/gpt-6-sol-codex,
        # verified 2026-11-19: GPT 6 Sol Codex input $2, output $10 and cache
        # read $0.2 per 1M tokens (below 272K billable input tokens).
        (
            "openai/gpt-6-sol-codex [atlas-cloud:atlas-cloud:openai/gpt-6-sol-codex]",
            "prompt", Decimal("1E-7"), Decimal("0.000002"),
        ),
        (
            "openai/gpt-6-sol-codex [atlas-cloud:atlas-cloud:openai/gpt-6-sol-codex]",
            "completion", Decimal("5E-7"), Decimal("0.00001"),
        ),
        (
            "openai/gpt-6-sol-codex "
            "[atlas-cloud:atlas-cloud:openai/gpt-6-sol-codex] cached-input",
            "prompt", Decimal("1E-8"), Decimal("2E-7"),
        ),
        # GMI's public billing API
        # https://console.gmicloud.ai/api/v1/billing/model_prices, verified
        # 2026-11-19: google/gemini-4-argon (effectiveAt 2026-11-11T02:11Z)
        # lists originInputPrice=4000000, originOutputPrice=20000000 and
        # originCacheReadPrice=200000 microdollars per 1M tokens, with a 50%
        # promotion (2000000 / 10000000 / 100000). gmi.py publishes the greater
        # of the promotional and origin list prices (#699). The snapshot and
        # manifest print the same route text, so one entry covers both.
        (
            "google/gemini-4-argon [gmi:gmi:google/gemini-4-argon]",
            "prompt", Decimal("0.000002"), Decimal("0.000004"),
        ),
        (
            "google/gemini-4-argon [gmi:gmi:google/gemini-4-argon]",
            "completion", Decimal("0.00001"), Decimal("0.00002"),
        ),
        (
            "google/gemini-4-argon [gmi:gmi:google/gemini-4-argon] cached-input",
            "prompt", Decimal("1E-7"), Decimal("2E-7"),
        ),
        # NextBit's public model table https://www.nextbit256.com/modelos and
        # unauthenticated GET https://api.nextbit256.com/v1/models and
        # https://eu.api.nextbit256.com/v1/models, verified 2026-11-19:
        # Gemma 3 12B (gemma3:12b-it) is $0.350 input / $0.450 output per M
        # ("Precios en dólares (USD)"), present on the EU endpoint. Cache read
        # $0.050 is unchanged. The EU snapshot uses the canonical model ID.
        (
            "google/gemma-3-12b-it [nextbit:nextbit:gemma3:12b-it]",
            "prompt", Decimal("7.5E-8"), Decimal("3.5E-7"),
        ),
        (
            "google/gemma-3-12b-it [nextbit:nextbit:gemma3:12b-it]",
            "completion", Decimal("1.5E-7"), Decimal("4.5E-7"),
        ),
        (
            "google/gemma-3-12b-it [nextbit-eu:nextbit-eu:google/gemma-3-12b-it]",
            "prompt", Decimal("7.5E-8"), Decimal("3.5E-7"),
        ),
        (
            "google/gemma-3-12b-it [nextbit-eu:nextbit-eu:google/gemma-3-12b-it]",
            "completion", Decimal("1.5E-7"), Decimal("4.5E-7"),
        ),
        (
            "google/gemma-3-12b-it [nextbit-eu:nextbit-eu:gemma3:12b-it]",
            "prompt", Decimal("7.5E-8"), Decimal("3.5E-7"),
        ),
        (
            "google/gemma-3-12b-it [nextbit-eu:nextbit-eu:gemma3:12b-it]",
            "completion", Decimal("1.5E-7"), Decimal("4.5E-7"),
        ),
        # Wafer's unauthenticated GET https://pass.wafer.ai/v1/models, verified
        # 2026-11-19: cache_read_microcents_per_million is 1200000 for
        # DeepSeek-V4.1-Flash and 800000 for DeepSeek-V4.1-Flash-1017
        # ($0.012 and $0.008 per M). Input and output did not move.
        (
            "deepseek/deepseek-v4.1-flash [wafer:wafer:DeepSeek-V4.1-Flash] cached-input",
            "prompt", Decimal("6E-9"), Decimal("1.2E-8"),
        ),
        (
            "deepseek/deepseek-v4.1-flash-1017 "
            "[wafer:wafer:DeepSeek-V4.1-Flash-1017] cached-input",
            "prompt", Decimal("3E-9"), Decimal("8E-9"),
        ),
        # Makora's authenticated GET https://inference.makora.com/v1/models,
        # the account's billable prices, as read by the 2026-11-28 01:12Z
        # refresh, and OpenRouter's public listing of Makora's endpoints
        # (GET https://openrouter.ai/api/v1/models/<model>/endpoints, provider
        # "Makora"), verified 2026-11-28 03:40Z. The two agree on every value:
        # Kimi K3 is $1.00 input and $0.50 cache read per M (was $0.36 and
        # $0.16); GLM 5.3 is $1.50 input and $0.26 cache read (was $0.18 and
        # $0.125); Gemma 4 26B A4B output is $0.28 (was $0.10). Makora's other
        # prices moved under 2x. Until these were approved the refresh kept
        # Makora's 2026-11-05 manifest, which also kept its new models out.
        (
            "moonshotai/kimi-k3 [makora:makora:moonshotai/kimi-k3]",
            "prompt", Decimal("3.6E-7"), Decimal("0.000001"),
        ),
        (
            "moonshotai/kimi-k3 [makora:makora:moonshotai/Kimi-K3]",
            "prompt", Decimal("3.6E-7"), Decimal("0.000001"),
        ),
        (
            "moonshotai/kimi-k3 [makora:makora:moonshotai/Kimi-K3] cached-input",
            "prompt", Decimal("1.6E-7"), Decimal("5E-7"),
        ),
        (
            "z-ai/glm-5.3 [makora:makora:z-ai/glm-5.3]",
            "prompt", Decimal("1.8E-7"), Decimal("0.0000015"),
        ),
        (
            "z-ai/glm-5.3 [makora:makora:zai-org/GLM-5.3]",
            "prompt", Decimal("1.8E-7"), Decimal("0.0000015"),
        ),
        (
            "z-ai/glm-5.3 [makora:makora:zai-org/GLM-5.3] cached-input",
            "prompt", Decimal("1.25E-7"), Decimal("2.6E-7"),
        ),
        (
            "google/gemma-4-26b-a4b-it [makora:makora:google/gemma-4-26B-A4B]",
            "completion", Decimal("1E-7"), Decimal("2.8E-7"),
        ),
        # Read by hand on 2026-12-26. USD per M: input, output, cached.
        # GET https://llm.chutes.ai/v1/models (needs no key): $0.15, $0.60,
        # $0.015; it was $0.056, $0.225, $0.0028.
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE]",
         "prompt", Decimal("5.6E-8"), Decimal("1.5E-7")),
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE]",
         "completion", Decimal("2.25E-7"), Decimal("6E-7")),
        ("tencent/hy4.1-flash [chutes:chutes:tencent/Hy4.1-Flash-TEE] cached-input",
         "prompt", Decimal("2.8E-9"), Decimal("1.5E-8")),
        # GET https://api.inceptron.io/v1/models (needs no key): input $0.30,
        # was $0.15. Output and cached input did not double.
        ("deepseek/deepseek-v4.1-flash-1017 [inceptron:inceptron:deepseek-ai/DeepSeek-V4.1-Flash-1017]",
         "prompt", Decimal("1.5E-7"), Decimal("3E-7")),
        # GET https://api.intelligence.io.solutions/api/v1/models (needs no
        # key): cached input $0.15, was $0.04.
        ("meta-models/muse-glimmer-1.5-30b [io-net:io-net:meta-models/Muse-Glimmer-1.5-30B] cached-input",
         "prompt", Decimal("4E-8"), Decimal("1.5E-7")),
        # https://lyceum.technology/resources/pricing/: $1.40, $4.40, $0.30; it
        # was $0.70, $2.20, $0.15.
        ("z-ai/glm-5.4 [lyceum:lyceum:z-ai/glm-5.4]",
         "prompt", Decimal("7E-7"), Decimal("0.0000014")),
        ("z-ai/glm-5.4 [lyceum:lyceum:z-ai/glm-5.4]",
         "completion", Decimal("0.0000022"), Decimal("0.0000044")),
        ("z-ai/glm-5.4 [lyceum:lyceum:z-ai/glm-5.4] cached-input",
         "prompt", Decimal("1.5E-7"), Decimal("3E-7")),
        # Prima Labs' own GET /v1/models, which its docs call the price of
        # record: input $1.40, was $0.189. One rate for all three routes.
        ("moonshotai/kimi-k3.1-pro [primalabs:primalabs/fast:primalabs-ai/Kimi-K3.1-Pro]",
         "prompt", Decimal("1.89E-7"), Decimal("0.0000014")),
        ("moonshotai/kimi-k3.1-pro [primalabs:primalabs/mxfp4:primalabs-ai/Kimi-K3.1-Pro]",
         "prompt", Decimal("1.89E-7"), Decimal("0.0000014")),
        ("moonshotai/kimi-k3.1-pro [primalabs:primalabs:primalabs-ai/Kimi-K3.1-Pro]",
         "prompt", Decimal("1.89E-7"), Decimal("0.0000014")),
    }
)


RoutePrices = dict[str, dict[str, str]]
PricePair = tuple[RoutePrices, RoutePrices]
# One rate's change: its route, "prompt" or "completion", and the exact values.
Change = tuple[str, str, Decimal, Decimal]
CACHED_SUFFIX = " cached-input"
_TOKEN_ROUTE = re.compile(r"\S+ \[\S+\]")
# A manifest row's token prices, each compared with its own side or tier.
TOKEN_PRICES = frozenset(
    {"input_token_price_per_m", "output_token_price_per_m", "cached_input_token_price_per_m", "price_tiers"})
MICRODOLLARS_PER_M = Decimal(10**12)  # in dollars per token
# Two lengths this close are one length, written "up to" or "under", in
# thousands or in 1,024s, in millions or in 1,048,576s.
SAME_LENGTH = Decimal("1.05")


def _load(path: Path) -> dict[str, dict[str, str]]:
    """Return {model_id: {"prompt": str, "completion": str}} from a snapshot file."""
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, str]] = {}
    for model in snapshot.get("models", []):
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        pricing = model.get("pricing") or {}
        if not isinstance(model_id, str) or not isinstance(pricing, dict):
            continue
        out[model_id] = {
            "prompt": str(pricing.get("prompt") or "0"),
            "completion": str(pricing.get("completion") or "0"),
        }
    return out


def _endpoint_key(model_id: str, endpoint: dict[str, object]) -> str | None:
    provider = endpoint.get("tr_provider_slug") or endpoint.get("provider_name")
    upstream_model = endpoint.get("model_id")
    tag = endpoint.get("tag") or ""
    if not isinstance(provider, str) or not provider:
        return None
    if not isinstance(upstream_model, str) or not upstream_model:
        return None
    return f"{model_id} [{provider}:{tag}:{upstream_model}]"


def _load_endpoints(path: Path) -> dict[str, dict[str, str]]:
    """Return prices keyed by a stable model/provider/native-id route."""
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, str]] = {}
    for model in snapshot.get("models", []):
        if not isinstance(model, dict) or not isinstance(model.get("id"), str):
            continue
        model_id = model["id"]
        for endpoint in model.get("endpoints") or []:
            if not isinstance(endpoint, dict):
                continue
            key = _endpoint_key(model_id, endpoint)
            pricing = endpoint.get("pricing") or {}
            if key is None or not isinstance(pricing, dict):
                continue
            out[key] = {
                "prompt": str(pricing.get("prompt") or "0"),
                "completion": str(pricing.get("completion") or "0"),
            }
            if pricing.get("input_cache_read") is not None:
                out[key + CACHED_SUFFIX] = {"prompt": str(pricing["input_cache_read"]), "completion": "0"}
            tiers = zip(pricing.get("prompt_tiers") or (), pricing.get("completion_tiers") or (), strict=False)
            for prompt, completion in tiers:
                label = _manifest_tier_label(prompt.get("max_prompt_tokens"), location=key)
                tier = f"{key} tier[{label}]"
                out[tier] = {"prompt": str(prompt.get("prompt") or "0"),
                             "completion": str(completion.get("completion") or "0")}
                if prompt.get("input_cache_read") is not None:
                    out[tier + CACHED_SUFFIX] = {"prompt": str(prompt["input_cache_read"]), "completion": "0"}
    return out


def _manifest_price(
    value: object,
    *,
    scale: Decimal,
    location: str,
) -> str:
    """Normalize a provider-manifest rate to snapshot dollars per token."""
    if isinstance(value, bool):
        raise ValueError(f"{location}: price must be a non-negative number")
    try:
        parsed = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{location}: price must be a non-negative number") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError(f"{location}: price must be a non-negative number")

    # Provider manifests store microdollars per million tokens. A few legacy
    # manifests carry an explicit multiplier to reach that unit. Normalize to
    # the OpenRouter snapshot's dollars-per-token representation so approved
    # exact transitions and diagnostics remain comparable across both inputs.
    return str((parsed * scale) / Decimal("1000000000000"))


def _provider_manifest_paths(directory: Path) -> tuple[Path, ...]:
    if not directory.is_dir():
        raise ValueError(f"provider manifest directory is missing: {directory}")
    paths = tuple(sorted(directory.glob("*.json")))
    if not paths:
        raise ValueError(f"provider manifest directory has no JSON files: {directory}")
    return paths


def _manifest_scale(raw: dict[str, object], path: Path) -> Decimal:
    scale_value = raw.get(
        "price_scale_to_microdollars_per_million_tokens",
        1,
    )
    if isinstance(scale_value, bool):
        raise ValueError(f"provider manifest has an invalid price scale: {path}")
    try:
        scale = Decimal(str(scale_value))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"provider manifest has an invalid price scale: {path}") from exc
    if not scale.is_finite() or scale <= 0:
        raise ValueError(f"provider manifest has an invalid price scale: {path}")
    return scale


def _add_manifest_rate_pair(
    out: dict[str, dict[str, str]],
    *,
    key: str,
    pricing: dict[str, object],
    scale: Decimal,
    location: str,
    required: bool,
) -> None:
    has_prompt = "input_token_price_per_m" in pricing
    has_completion = "output_token_price_per_m" in pricing
    if not has_prompt and not has_completion:
        if required or "cached_input_token_price_per_m" in pricing:
            raise ValueError(f"{location} must publish both input and output prices")
        return
    if not has_prompt or not has_completion:
        raise ValueError(f"{location} must publish both input and output prices")
    if key in out:
        raise ValueError(f"duplicate provider-manifest rate: {key}")
    out[key] = {
        "prompt": _manifest_price(
            pricing["input_token_price_per_m"],
            scale=scale,
            location=f"{location}.input_token_price_per_m",
        ),
        "completion": _manifest_price(
            pricing["output_token_price_per_m"],
            scale=scale,
            location=f"{location}.output_token_price_per_m",
        ),
    }

    if "cached_input_token_price_per_m" not in pricing:
        return
    cached_key = f"{key}{CACHED_SUFFIX}"
    if cached_key in out:
        raise ValueError(f"duplicate provider-manifest rate: {cached_key}")
    out[cached_key] = {
        "prompt": _manifest_price(
            pricing["cached_input_token_price_per_m"],
            scale=scale,
            location=f"{location}.cached_input_token_price_per_m",
        ),
        # Reuse check() without weakening its prompt-or-completion semantics.
        # Cached input has one billable dimension, so the unused side is zero.
        "completion": "0",
    }


def _manifest_tier_label(value: object, *, location: str) -> str:
    if value is None:
        return "uncapped"
    if isinstance(value, bool):
        raise ValueError(f"{location}: tier threshold must be a positive integer")
    try:
        threshold = Decimal(str(value))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"{location}: tier threshold must be a positive integer"
        ) from exc
    if (
        not threshold.is_finite()
        or threshold <= 0
        or threshold != threshold.to_integral_value()
    ):
        raise ValueError(f"{location}: tier threshold must be a positive integer")
    return f"max={int(threshold)}"


def _add_other_prices(
    out: dict[str, dict[str, str]],
    *,
    key: str,
    row: dict[str, object],
    scale: Decimal,
    location: str,
) -> None:
    """Every number a row states under a name with "price" in it, besides the
    token prices and tiers above: per image, second, minute or request, by size
    or resolution, or for a settlement. Found by name and not from a list, so
    the first refresh that carries a new kind of price has it compared from the
    next one on. In dollars per token where the field is per million tokens,
    and in dollars otherwise."""
    def prices(value: object, at: str) -> Iterator[tuple[str, object]]:
        if isinstance(value, dict):
            for name, inner in value.items():
                yield from prices(inner, f"{at}.{name}" if at else str(name))
        elif isinstance(value, list):
            for index, inner in enumerate(value):
                yield from prices(inner, f"{at}[{index}]")
        elif "price" in at and isinstance(value, (int, float)) and not isinstance(value, bool):
            yield at, value

    rest = {name: value for name, value in row.items() if name not in TOKEN_PRICES}
    for at, value in prices(rest, ""):
        unit = scale if "per_m" in at else Decimal(10**6)
        out[f"{key} {at}"] = {"prompt": _manifest_price(value, scale=unit, location=f"{location}.{at}"),
                              "completion": "0"}


def _load_provider_manifests(directory: Path) -> dict[str, dict[str, str]]:
    """Return every explicit rate from all supplemental provider manifests.

    The loader is intentionally strict: once the workflow opts into manifest
    comparison, a missing directory, malformed JSON, partial price pair, or
    duplicate stable route is an input failure rather than an empty successful
    comparison. Unpriced discovery/tombstone rows are skipped because they do
    not publish a token rate to compare.
    """
    out: dict[str, dict[str, str]] = {}
    for path in _provider_manifest_paths(directory):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read provider manifest {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"provider manifest must be an object: {path}")
        provider = raw.get("provider")
        if not isinstance(provider, str) or not provider:
            raise ValueError(f"provider manifest has no provider slug: {path}")
        toolcall_feed = path.name == "scaledown_toolcall.json"
        if provider != ("scaledown" if toolcall_feed else path.stem):
            raise ValueError(
                f"provider manifest slug {provider!r} does not match {path.name}"
            )
        rows = raw.get("models")
        if not isinstance(rows, list):
            raise ValueError(f"provider manifest has no models list: {path}")
        if toolcall_feed and not (len(rows) == 1 and isinstance(rows[0], dict)
                                  and rows[0].get("id") == "scaledown/toolcall"
                                  and rows[0].get("upstream_id") == "toolcall"):
            raise ValueError(f"{path}: expected exactly the native ScaleDown Toolcall row")

        scale = _manifest_scale(raw, path)

        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"{path}: models[{index}] must be an object")
            model_id = row.get("id")
            if not isinstance(model_id, str) or not model_id:
                raise ValueError(f"{path}: models[{index}] has no model id")
            upstream_model = row.get("upstream_id") or model_id
            if not isinstance(upstream_model, str) or not upstream_model:
                raise ValueError(f"{path}: models[{index}] has no upstream id")
            tag = row.get("tag") or provider
            if not isinstance(tag, str) or not tag:
                raise ValueError(f"{path}: models[{index}] has an invalid tag")
            key = f"{model_id} [{provider}:{tag}:{upstream_model}]"
            location = f"{path}: models[{index}]"
            _add_manifest_rate_pair(
                out,
                key=key,
                pricing=row,
                scale=scale,
                location=location,
                required=False,
            )

            _add_other_prices(out, key=key, row=row, scale=scale, location=location)

            raw_tiers = row.get("price_tiers")
            if raw_tiers is None:
                continue
            if not isinstance(raw_tiers, list) or not raw_tiers:
                raise ValueError(f"{location}.price_tiers must be a non-empty list")
            for tier_index, tier in enumerate(raw_tiers):
                tier_location = f"{location}.price_tiers[{tier_index}]"
                if not isinstance(tier, dict):
                    raise ValueError(f"{tier_location} must be an object")
                tier_label = _manifest_tier_label(
                    tier.get("max_prompt_tokens"),
                    location=tier_location,
                )
                _add_manifest_rate_pair(
                    out,
                    key=f"{key} tier[{tier_label}]",
                    pricing=tier,
                    scale=scale,
                    location=tier_location,
                    required=True,
                )
    return out


def _to_decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except Exception:  # noqa: BLE001
        return Decimal("0")


def _split(route: str) -> tuple[str, str, bool]:
    """A rate's route, its tier label ("" for the headline), and whether it is
    the price of cached input."""
    base, _, tier = route.removesuffix(CACHED_SUFFIX).partition(" tier[")
    return base, tier.removesuffix("]"), route.endswith(CACHED_SUFFIX)


def _tiers(prices: RoutePrices) -> dict[str, list[tuple[Decimal, Decimal, str]]]:
    """Of each route with a price by prompt length: above how many tokens and up
    to how many each tier applies, and its label."""
    bounds: dict[str, list[tuple[Decimal, str]]] = {}
    for route in prices:
        base, tier, cached = _split(route)
        if tier and not cached:
            upto = Decimal("Infinity") if tier == "uncapped" else Decimal(tier.removeprefix("max="))
            bounds.setdefault(base, []).append((upto, tier))
    out: dict[str, list[tuple[Decimal, Decimal, str]]] = {}
    for base, found in bounds.items():
        over = Decimal(0)
        for upto, tier in sorted(found):
            out.setdefault(base, []).append((over, upto, tier))
            over = upto
    return out


def _stated(after: RoutePrices, base: str, tier: str, cached: bool) -> dict[str, str] | None:
    """The rate for one tier, or for the headline. A route that states no price
    for cached input charges its share of the input price, all of it for most
    providers."""
    route = f"{base} tier[{tier}]" if tier else base
    if cached and (rate := after.get(route + CACHED_SUFFIX)) is not None:
        return rate
    sold = after.get(route)
    if not cached or sold is None:
        return sold
    read, _write = cache_token_prices_microdollars(
        route_provider(route) or "", int(_to_decimal(sold["prompt"]) * MICRODOLLARS_PER_M))
    return {"prompt": str(read / MICRODOLLARS_PER_M), "completion": "0"}


def _now(
    route: str,
    after: RoutePrices,
    before_tiers: dict[str, list[tuple[Decimal, Decimal, str]]],
    after_tiers: dict[str, list[tuple[Decimal, Decimal, str]]],
) -> list[dict[str, str]]:
    """What the tokens that were sold at this rate cost now: a rate for every
    tier that covers prompts as long. Tiers may have come, gone or moved. None:
    the route is not sold any more."""
    base, tier, cached = _split(route)
    old, new = before_tiers.get(base), after_tiers.get(base)
    if tier:
        assert old is not None
        over, upto = next((over, upto) for over, upto, label in old if label == tier)
        shared = [(max(low, over), min(high, upto), label) for low, high, label in new or [(Decimal(0), Decimal("Infinity"), "")]]
        # A tier with the same end is the same tier, however little of it is left.
        labels = ([label for low, high, label in shared if high > low * SAME_LENGTH or (label == tier and high > low)]
                  or [label for low, high, label in shared if high > low])
    elif old or not new:
        # The headline of a route with tiers is its first tier's price, and
        # may leave the cached price to the tiers.
        labels = [new[0][2] if new and cached and base + CACHED_SUFFIX not in after else ""]
    else:
        labels = [label for _, _, label in new]
    rates = [_stated(after, base, label, cached) for label in labels]
    return [rate for rate in rates if rate is not None]


def _with_cached(before: RoutePrices, after: RoutePrices) -> RoutePrices:
    """The rates before, and what cached input cost on each route that states a
    price for it only now: its provider's share of the input price."""
    out = dict(before)
    tiered = _tiers(before)
    stated = {_split(route)[0] for route in after if route.endswith(CACHED_SUFFIX)}
    for route in before:
        base, tier, cached = _split(route)
        if base in stated and not cached and route + CACHED_SUFFIX not in before and (tier or base not in tiered):
            rate = _stated(before, base, tier, True)
            assert rate is not None
            out[route + CACHED_SUFFIX] = rate
    return out


class Rise(str):
    """The failure line of a rise that the refresh may confirm, with its change."""

    change: Change

    def __new__(cls, line: str, change: Change) -> Rise:
        value = super().__new__(cls, line)
        value.change = change
        return value


def rise_ratio(route: str, before: Decimal, now: Decimal) -> Decimal:
    """How many times the old price the new one is; 0 for most prices that were 0."""
    if before == 0 and route.endswith(CACHED_SUFFIX):
        # A customer pays the least charge for cached input that the
        # provider gives away.
        return Decimal(_customer_price(int(now * MICRODOLLARS_PER_M))) / _customer_price(0)
    return now / before if before > 0 else Decimal(0)


def _compare(
    route: str, prev: dict[str, str], cur: dict[str, str], spike: Decimal, drop: Decimal,
    confirmed: Collection[Change] | None = None,
) -> list[str]:
    """Why one rate's change must not be published unseen. CONFIRMED is None for
    a rate whose rises only a person may approve."""
    failures: list[str] = []
    prev_p, cur_p = _to_decimal(prev["prompt"]), _to_decimal(cur["prompt"])
    prev_c, cur_c = _to_decimal(prev["completion"]), _to_decimal(cur["completion"])
    approved_pair = approved_dated_price_transition(
        route,
        (prev_p * 10**12, prev_c * 10**12),
        (cur_p * 10**12, cur_c * 10**12),
    )
    both_zeroed = prev_p > 0 and prev_c > 0 and cur_p == 0 and cur_c == 0
    for dim, prv, curv in (("prompt", prev_p, cur_p), ("completion", prev_c, cur_c)):
        # Literal 2× spike on either dimension.
        ratio = rise_ratio(route, prv, curv)
        change = (route, dim, prv, curv)
        if ratio >= spike and not (approved_pair or change in APPROVED_ENDPOINT_PRICE_TRANSITIONS):
            line = f"{route} {dim}: {prv} → {curv} (×{ratio:.2f} ≥ ×{spike})"
            if confirmed is None or ratio >= MAX_CONFIRMED_RATIO:
                failures.append(line)
            elif change not in confirmed:
                failures.append(Rise(line, change))
        # A ≥100× drop on either dimension, including to 0: the signature of a
        # misread unit (a per-1K or per-token price read as per-1M is 1,000× or
        # 1,000,000× too low), which would under-bill silently. A real cut that
        # large is approved the same way as a spike.
        if (prv > 0 and curv * drop <= prv and not both_zeroed
                and not (approved_pair or (route, dim, prv, curv) in APPROVED_ENDPOINT_PRICE_TRANSITIONS)):
            size = f"÷{prv / curv:.2f}" if curv else "to 0"
            failures.append(f"{route} {dim}: {prv} → {curv} ({size} ≥ ÷{drop})")
    # Both dimensions zeroed out.
    if both_zeroed:
        failures.append(
            f"{route}: both prompt and completion went to 0 "
            f"(was prompt={prev_p}, completion={prev_c})"
        )
    return failures


def _failures(
    before: RoutePrices, after: RoutePrices, spike_ratio: float, drop_ratio: float,
    confirmed: Collection[Change] = (),
) -> Iterator[tuple[str, list[dict[str, str]], list[str]]]:
    """Each rate, what the same tokens cost now, and why that must not be
    published unseen."""
    spike, drop = Decimal(str(spike_ratio)), Decimal(str(drop_ratio))
    before_tiers, after_tiers = _tiers(before), _tiers(after)
    for route, prev in before.items():
        now = _now(route, after, before_tiers, after_tiers)
        base, tier, cached = _split(route)
        if not tier and base in before_tiers:
            # The first tier's price, said again: one change takes one approval.
            first = f"{base} tier[{before_tiers[base][0][2]}]" + CACHED_SUFFIX * cached
            if before.get(first) == prev:
                also = _now(first, after, before_tiers, after_tiers)
                if all(cur in also for cur in now):
                    yield route, now, []
                    continue
        # A confirmation is for a route's one price per token, as its provider
        # states it. A price per request, image and so on has its name after the route.
        plain = (_TOKEN_ROUTE.fullmatch(base) is not None and route in after
                 and base not in before_tiers and base not in after_tiers)
        found = [failure for cur in now
                 for failure in _compare(route, prev, cur, spike, drop, confirmed if plain else None)]
        yield route, now, list(dict.fromkeys(found))


def check(
    before: RoutePrices,
    after: RoutePrices,
    spike_ratio: float = DEFAULT_SPIKE_RATIO,
    drop_ratio: float = DEFAULT_DROP_RATIO,
    confirmed: Collection[Change] = (),
) -> tuple[list[str], list[str], list[str]]:
    """Return (failures, changes, removed).

    failures: list of human-readable reasons why the workflow should fail
    changes: list of price-change lines (for --summary)
    removed: list of model ids present in before but not after
    """
    failures: list[str] = []
    changes: list[str] = []
    removed: list[str] = []
    for route, now, found in _failures(before, after, spike_ratio, drop_ratio, confirmed):
        if not now:
            removed.append(route)
        failures.extend(found)
        prev_p, prev_c = (_to_decimal(before[route][dim]) for dim in ("prompt", "completion"))
        for cur in now:
            cur_p, cur_c = _to_decimal(cur["prompt"]), _to_decimal(cur["completion"])
            if prev_p == cur_p and prev_c == cur_c:
                continue
            direction_p = "+" if cur_p > prev_p else "-" if cur_p < prev_p else "="
            direction_c = "+" if cur_c > prev_c else "-" if cur_c < prev_c else "="
            changes.append(
                f"{route}: prompt {prev_p}{direction_p}{cur_p}, "
                f"completion {prev_c}{direction_c}{cur_c}"
            )
    return failures, changes, removed


def mass_removal_failure(
    before: dict[str, dict[str, str]],
    removed: list[str],
    max_fraction: float = MAX_REMOVED_MODEL_FRACTION,
) -> str | None:
    """Reason to fail when one refresh removes too large a share of models."""
    if (
        len(removed) >= MIN_REMOVED_MODELS_FOR_MASS_REMOVAL
        and len(removed) > len(before) * max_fraction
    ):
        return (
            f"{len(removed)}/{len(before)} catalog models removed in one refresh "
            f"(limit {max_fraction:.0%}); an upstream catalog source is likely "
            "returning partial data"
        )
    return None


class SpikingRoute(str):
    """A failing route key that also carries the gate's reasons.

    It compares, hashes and sorts as the plain route key. ``reasons`` holds
    check()'s failure lines without the route prefix, for example
    ``prompt: 0.000001 → 0.000003 (×3.00 ≥ ×2.0)``, so a held provider's
    report shows the exact values an approval must name. ``rises`` holds the
    changes themselves when every failure is a rise that can be confirmed, and
    is empty when one of them is for a person to approve.
    """

    reasons: tuple[str, ...]
    rises: tuple[Change, ...]

    def __new__(cls, route: str, reasons: tuple[str, ...] = (), rises: tuple[Change, ...] = ()) -> SpikingRoute:
        value = super().__new__(cls, route)
        value.reasons = reasons
        value.rises = rises
        return value


def failing_route_reasons(
    before: RoutePrices,
    after: RoutePrices,
    spike_ratio: float = DEFAULT_SPIKE_RATIO,
    drop_ratio: float = DEFAULT_DROP_RATIO,
) -> dict[str, list[str]]:
    """Each route that fails on its own, with check()'s failure lines for it."""
    return {route: found for route, _, found in _failures(before, after, spike_ratio, drop_ratio) if found}


def failing_routes(
    before: dict[str, dict[str, str]],
    after: dict[str, dict[str, str]],
    spike_ratio: float = DEFAULT_SPIKE_RATIO,
    drop_ratio: float = DEFAULT_DROP_RATIO,
) -> set[str]:
    """Routes that fail on their own: check() applied one continuing route at a time."""
    return set(failing_route_reasons(before, after, spike_ratio, drop_ratio))


def route_provider(route: str) -> str | None:
    """The provider slug of a "model [provider:tag:upstream]" route, or None for a bare model id."""
    _, bracketed, rest = route.partition(" [")
    return rest.split(":", 1)[0] if bracketed else None


def route_pairs(
    before: Path,
    after: Path,
    before_provider_manifests: Path | None = None,
    after_provider_manifests: Path | None = None,
) -> tuple[PricePair, PricePair | None]:
    """The before/after price maps whose spikes fail the gate.

    Snapshot prices are compared per endpoint when both snapshots carry endpoint
    pricing, otherwise per model. Manifest routes are compared when both
    directories are given. Unusable manifest input raises ValueError.
    """
    before_endpoints = _load_endpoints(before)
    after_endpoints = _load_endpoints(after)
    if before_endpoints and after_endpoints:
        snapshot_pair = (before_endpoints, after_endpoints)
    else:
        # Keep the utility useful for compact fixtures and older snapshots that
        # predate endpoint pricing.
        snapshot_pair = (_load(before), _load(after))
    snapshot_pair = (_with_cached(*snapshot_pair), snapshot_pair[1])
    if before_provider_manifests is None or after_provider_manifests is None:
        return snapshot_pair, None
    before_manifest_names = {
        path.name for path in _provider_manifest_paths(before_provider_manifests)
    }
    after_manifest_names = {
        path.name for path in _provider_manifest_paths(after_provider_manifests)
    }
    missing_manifests = sorted(before_manifest_names - after_manifest_names)
    if missing_manifests:
        raise ValueError(
            "provider manifests disappeared after refresh: " + ", ".join(missing_manifests)
        )
    manifests_now = _load_provider_manifests(after_provider_manifests)
    manifests = (_with_cached(_load_provider_manifests(before_provider_manifests), manifests_now), manifests_now)
    return _said_once(snapshot_pair, manifests), manifests


def _said_once(snapshots: PricePair, manifests: PricePair) -> PricePair:
    """The snapshot's side without the changes of a cached price that the
    manifest states too: the same model, provider and tier, the same price
    before and the same price now. The two files spell the upstream id their own
    way, and one change takes one approval, by the manifest's name. A change
    that differs in any of these stays."""
    def changes(pair: PricePair) -> Iterator[tuple[str, tuple[object, ...]]]:
        before, after = pair
        tiers = _tiers(before), _tiers(after)
        for route, prev in before.items():
            base, tier, cached = _split(route)
            if cached and (now := _now(route, after, *tiers)):
                yield route, (base.partition(" [")[0], route_provider(base), tier,
                              *(_to_decimal(rate["prompt"]) for rate in (prev, *now)))
    stated = {change for _, change in changes(manifests)}
    again = {route for route, change in changes(snapshots) if change in stated}
    before, after = snapshots
    return {route: rate for route, rate in before.items() if route not in again}, after


def spiking_providers(
    before: Path,
    after: Path,
    before_provider_manifests: Path | None = None,
    after_provider_manifests: Path | None = None,
    spike_ratio: float = DEFAULT_SPIKE_RATIO,
    drop_ratio: float = DEFAULT_DROP_RATIO,
) -> dict[str | None, list[str]]:
    """Failing routes (spikes and drops) grouped by provider slug; None collects routes without one.

    Each route is a SpikingRoute whose ``reasons`` name the before and after
    values that failed.
    """
    snapshot_pair, manifest_pair = route_pairs(
        before, after, before_provider_manifests, after_provider_manifests
    )
    grouped: dict[str | None, list[str]] = {}
    for pair in (snapshot_pair, manifest_pair):
        if pair is None:
            continue
        for route, failures in sorted(failing_route_reasons(*pair, spike_ratio, drop_ratio).items()):
            reasons = tuple(failure.removeprefix(route).lstrip(" :") for failure in failures)
            rises = tuple(failure.change for failure in failures if isinstance(failure, Rise))
            grouped.setdefault(route_provider(route), []).append(
                SpikingRoute(route, reasons, rises if len(rises) == len(failures) else ()))
    return grouped


def read_confirmed_rises(path: Path | None) -> frozenset[Change]:
    """The rises this run's refresh confirmed; none when it wrote no file."""
    if path is None or not path.exists():
        return frozenset()
    try:
        return frozenset((str(route), str(dim), Decimal(old), Decimal(new))
                         for route, dim, old, new in json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, ArithmeticError) as exc:
        raise ValueError(f"cannot read confirmed rises {path}: {exc!r}") from exc


def _summary_line(changes: list[str], removed: list[str]) -> str:
    n_changed = len(changes)
    if n_changed == 0 and not removed:
        return "no price changes"
    parts = [f"{n_changed} prices changed"]
    if removed:
        parts.append(f"{len(removed)} models removed")
    return ", ".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument(
        "--summary",
        action="store_true",
        help="emit a one-line summary suitable for the commit body",
    )
    parser.add_argument(
        "--spike-ratio",
        type=float,
        default=DEFAULT_SPIKE_RATIO,
        help=f"fail when after/before >= this (default {DEFAULT_SPIKE_RATIO})",
    )
    parser.add_argument(
        "--drop-ratio",
        type=float,
        default=DEFAULT_DROP_RATIO,
        help=f"fail when before/after >= this, or a price falls to 0 (default {DEFAULT_DROP_RATIO})",
    )
    parser.add_argument(
        "--before-provider-manifests",
        type=Path,
        help="directory of supplemental provider manifests before refresh",
    )
    parser.add_argument(
        "--after-provider-manifests",
        type=Path,
        help="directory of supplemental provider manifests after refresh",
    )
    parser.add_argument(
        "--confirmed-rises",
        type=Path,
        help="rises the refresh confirmed (scripts/pricing/price_rises.py); a missing file is none",
    )
    args = parser.parse_args(argv)

    if (args.before_provider_manifests is None) != (
        args.after_provider_manifests is None
    ):
        print(
            "PRICE SPIKE INPUT ERROR: both provider-manifest directories are required",
            file=sys.stderr,
        )
        return 2
    if not (math.isfinite(args.drop_ratio) and args.drop_ratio > 1):
        print("PRICE SPIKE INPUT ERROR: --drop-ratio must be a finite number greater than 1", file=sys.stderr)
        return 2

    try:
        confirmed = read_confirmed_rises(args.confirmed_rises)
        snapshot_pair, manifest_pair = route_pairs(
            args.before,
            args.after,
            args.before_provider_manifests,
            args.after_provider_manifests,
        )
    except ValueError as exc:
        print(f"PRICE SPIKE INPUT ERROR: {exc}", file=sys.stderr)
        return 2
    before_models = _load(args.before)
    _headline_failures, changes, removed = check(
        before_models, _load(args.after), args.spike_ratio, args.drop_ratio
    )
    failures, _snapshot_changes, _snapshot_removed = check(
        *snapshot_pair, args.spike_ratio, args.drop_ratio, confirmed
    )
    if mass_removal := mass_removal_failure(before_models, removed):
        failures.append(mass_removal)
    if manifest_pair is not None:
        provider_failures, provider_changes, provider_removed = check(
            *manifest_pair, args.spike_ratio, args.drop_ratio, confirmed
        )
        failures.extend(provider_failures)
        changes.extend(provider_changes)
        removed.extend(provider_removed)

    if args.summary:
        print(_summary_line(changes, removed))
        # Surface the actual per-model deltas (old → new), not just the
        # count — these land in the commit body + the Actions run summary
        # so a price change is VISIBLE without diffing the snapshot by hand.
        # (Drift-visibility fix: previously only the count was emitted, so
        # any sub-2x change was effectively silent.)
        for line in changes:
            print(line)
        if removed:
            print(f"removed: {', '.join(removed[:20])}" + (
                f" (+{len(removed) - 20} more)" if len(removed) > 20 else ""
            ))
        if failures:
            print("PRICE SPIKE FAILURES:")
            for line in failures:
                print(f"  {line}")
        return 1 if failures else 0

    for line in changes:
        print(line)
    if removed:
        print(f"removed ({len(removed)}): {', '.join(removed[:10])}" + (
            f" ... and {len(removed) - 10} more" if len(removed) > 10 else ""
        ))
    if failures:
        print("", file=sys.stderr)
        print("PRICE SPIKE FAILURES:", file=sys.stderr)
        for line in failures:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
