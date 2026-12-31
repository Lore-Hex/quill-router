"""Effective-dated provider model retirements and announced price changes.

Live provider catalog refreshes remain the normal source of truth. This module
handles provider announcements with a precise future cutover so routing and
billing do not depend on an hourly refresh landing at exactly the right second.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

from trusted_router.provider_contracts import DEEPSEEK_FLASH_1214

# Test-only clock override, e.g. TR_LIFECYCLE_CLOCK_OVERRIDE=2027-01-01T00:00:00Z.
# Every effective-dated cutover below is a scheduled change of behaviour: a
# test that fixtures a soon-to-retire id passes right up to the announced
# minute and then turns main red with no code change (Wafer, 2026-08-17 00:00
# UTC, CI run 31980690855). CI runs the suite a second time with this clock
# pinned past the latest cutover so that class of test fails on the pull
# request that introduces it. The override is honoured ONLY under pytest or
# with TR_ENVIRONMENT=test; anywhere else it is ignored so a stray variable
# can never move routing or billing off the real clock.
LIFECYCLE_CLOCK_OVERRIDE_ENV = "TR_LIFECYCLE_CLOCK_OVERRIDE"

PHALA_JULY_2026_EFFECTIVE_AT = datetime(2026, 7, 29, 18, 0, tzinfo=UTC)
DATABRICKS_INKLING_RETIREMENT_AT = datetime(2026, 10, 30, 0, 0, tzinfo=UTC)
TOGETHER_MINIMAX_M27_RETIREMENT_AT = datetime(2026, 7, 27, 0, 0, tzinfo=UTC)
TOGETHER_SEPTEMBER_2026_RETIREMENT_AT = datetime(2026, 9, 14, 0, 0, tzinfo=UTC)
TOGETHER_OCTOBER_22_RETIREMENT_AT = datetime(2026, 10, 22, 0, 0, tzinfo=UTC)
OPENAI_SORA_RETIREMENT_AT = datetime(2026, 9, 24, 0, 0, tzinfo=UTC)
OPENAI_SEPTEMBER_28_RETIREMENT_AT = datetime(2026, 9, 28, 0, 0, tzinfo=UTC)
OPENAI_OCTOBER_23_RETIREMENT_AT = datetime(2026, 10, 23, 0, 0, tzinfo=UTC)
GOOGLE_AI_STUDIO_VEO_PREVIEW_RETIREMENT_AT = datetime(2026, 10, 22, 0, 0, tzinfo=UTC)
GOOGLE_AI_STUDIO_GEMINI_35_FLASH_RETIREMENT_AT = datetime(2026, 10, 10, 0, 0, tzinfo=UTC)
GOOGLE_AI_STUDIO_GEMINI_37_FLASH_RETIREMENT_AT = datetime(2026, 10, 9, 0, 0, tzinfo=UTC)
FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT = datetime(2026, 9, 25, 0, 0, tzinfo=UTC)
BASETEN_JULY_2026_RETIREMENT_AT = datetime(2026, 7, 25, 0, 0, tzinfo=UTC)
BASETEN_SEPTEMBER_2026_RETIREMENT_AT = datetime(2026, 9, 26, 0, 0, tzinfo=UTC)
TINFOIL_KIMI_K26_RETIREMENT_AT = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)
TINFOIL_GLM52_RETIREMENT_AT = datetime(2026, 9, 10, 0, 0, tzinfo=UTC)
TINFOIL_DEEPSEEK_V4_FLASH_RETIREMENT_AT = datetime(2026, 9, 15, 0, 0, tzinfo=UTC)
NEAR_AI_SEPTEMBER_2026_RETIREMENT_AT = datetime(2026, 9, 11, 13, 0, tzinfo=UTC)
NEAR_AI_DEEPSEEK_V4_FLASH_RETIREMENT_AT = datetime(2026, 9, 17, 13, 0, tzinfo=UTC)
VENICE_DEEPSEEK_V4_FLASH_RETIREMENT_AT = datetime(2026, 9, 15, 0, 0, tzinfo=UTC)
PARASAIL_AUGUST_2026_RETIREMENT_AT = datetime(2026, 8, 4, 0, 0, tzinfo=UTC)
FRIENDLI_QWEN3_235B_RETIREMENT_AT = datetime(2026, 8, 5, 0, 0, tzinfo=UTC)
FRIENDLI_K_EXAONE_236B_RETIREMENT_AT = datetime(2026, 8, 20, 0, 0, tzinfo=UTC)
FRIENDLI_K_EXAONE_2_RETIREMENT_AT = datetime(2026, 9, 6, 0, 0, tzinfo=UTC)
FRIENDLI_MINIMAX_M25_RETIREMENT_AT = datetime(2026, 10, 22, 0, 0, tzinfo=UTC)
FRIENDLI_DEEPSEEK_V32_RETIREMENT_AT = datetime(2026, 10, 24, 0, 0, tzinfo=UTC)
CRUSOE_NEMOTRON_3_ULTRA_RETIREMENT_AT = datetime(2026, 7, 28, 18, 0, tzinfo=UTC)
CRUSOE_SEPTEMBER_2026_RETIREMENT_AT = datetime(2026, 9, 13, 4, 0, tzinfo=UTC)
WAFER_AUGUST_2026_RETIREMENT_AT = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
WAFER_KIMI_K26_RETIREMENT_AT = datetime(2026, 9, 18, 19, 0, tzinfo=UTC)
DEEPINFRA_TERMINUS_RETIREMENT_AT = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
DEEPINFRA_QWEN3_235B_THINKING_RETIREMENT_AT = datetime(
    2026, 8, 24, 0, 0, tzinfo=UTC
)
DEEPINFRA_KIMI_K25_RETIREMENT_AT = datetime(2026, 9, 7, 0, 0, tzinfo=UTC)
DEEPINFRA_SEPTEMBER_10_RETIREMENT_AT = datetime(2026, 9, 10, 0, 0, tzinfo=UTC)
DEEPINFRA_MIMO_V25_RETIREMENT_AT = datetime(2026, 9, 29, 0, 0, tzinfo=UTC)
DEEPINFRA_LING_30_FLASH_FIN_RETIREMENT_AT = datetime(2026, 10, 9, 0, 0, tzinfo=UTC)
DEEPINFRA_QWEN3_MAX_THINKING_RETIREMENT_AT = datetime(2026, 10, 10, 0, 0, tzinfo=UTC)
DEEPINFRA_GRANITE_42_RETIREMENT_AT = datetime(2026, 10, 18, 0, 0, tzinfo=UTC)
DEEPINFRA_INKLING_RETIREMENT_AT = datetime(2026, 10, 22, 0, 0, tzinfo=UTC)
DEEPINFRA_GPT_OSS_120B_TURBO_RETIREMENT_AT = datetime(2026, 10, 20, 0, 0, tzinfo=UTC)
SCALEWAY_GLM_52_RETIREMENT_AT = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)
DEEPINFRA_HERMES_3_405B_RETIREMENT_AT = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
DEEPINFRA_MYTHOMAX_RETIREMENT_AT = datetime(2026, 10, 29, 0, 0, tzinfo=UTC)
TOGETHER_NOVEMBER_6_RETIREMENT_AT = datetime(2026, 11, 6, 0, 0, tzinfo=UTC)
TOGETHER_QWEN38_24T_RETIREMENT_AT = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)
DIGITALOCEAN_NOVEMBER_9_RETIREMENT_AT = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
DIGITALOCEAN_NOVEMBER_23_RETIREMENT_AT = datetime(2026, 11, 23, 0, 0, tzinfo=UTC)
NEBIUS_NOVEMBER_9_RETIREMENT_AT = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
# Decision Models (Passau, CET): pinned ids answer through 30 Nov 2026 and
# return 410 from 1 Dec; retire at 1 Dec 00:00 CET.
DECISIONMODELS_PINNED_S1_PRO_RETIREMENT_AT = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)
# They extended s1-pro-3 (read 2026-12-26 in their catalog: "available through at
# least 27 January 2027", retires_at 2027-01-28).
DECISIONMODELS_S1_PRO_3_RETIREMENT_AT = datetime(2027, 1, 27, 23, 0, tzinfo=UTC)
# Anthropic retires claude-sonnet-4-5 on 30 Nov 2026 at 9AM PT (PST, UTC-8).
ANTHROPIC_SONNET_45_RETIREMENT_AT = datetime(2026, 11, 30, 17, 0, tzinfo=UTC)
# Anthropic retires claude-opus-4-5 on 22 Jan 2027 at 12PM PT (PST, UTC-8).
ANTHROPIC_OPUS_45_RETIREMENT_AT = datetime(2027, 1, 22, 20, 0, tzinfo=UTC)
# Confidential.ai deprecates DeepSeek V4.1 Flash 1017 on Friday 25 Dec 2026 (date only, so 00:00 UTC).
CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
# Fireworks deprecates these serverless models on Tuesday 19 Jan 2027 (date only, so 00:00 UTC).
FIREWORKS_JANUARY_19_2027_RETIREMENT_AT = datetime(2027, 1, 19, 0, 0, tzinfo=UTC)
MISTRAL_MEDIUM_35_RETIREMENT_AT = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
# Mistral's models page (checked 2026-11-07) deprecates Voxtral TTS 26.03 on
# 10/31/2026 and retires it on 4/30/2027 (date-only, so 00:00 UTC).
MISTRAL_VOXTRAL_TTS_2603_RETIREMENT_AT = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
# Mistral's models page (checked 2026-11-28) deprecates Mistral Large 3
# (mistral-large-2512) and Voxtral Mini Transcribe 2 (voxtral-mini-2602) on
# Oct 31, 2026 and retires both on Apr 30, 2027 (date-only, so 00:00 UTC).
MISTRAL_LARGE_2512_RETIREMENT_AT = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
MISTRAL_VOXTRAL_MINI_2602_RETIREMENT_AT = datetime(2027, 4, 30, 0, 0, tzinfo=UTC)
# AI Studio redirects gemini-2.5-flash to 3.5 Flash-Lite on 1 Dec 2026 (date only).
GOOGLE_AI_STUDIO_GEMINI_25_FLASH_RETIREMENT_AT = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
# AI Studio redirects gemini-4-argon to gemini-4-carbon on 15 Dec 2026 (date only).
GOOGLE_AI_STUDIO_GEMINI_4_ARGON_RETIREMENT_AT = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
# Lyceum redirects kimi-k2.7-code to kimi-k3 from 4 Nov 2026 (date only).
LYCEUM_KIMI_K27_CODE_RETIREMENT_AT = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)
# Friendli drops GLM-5.1 from its Model APIs at 00:00 UTC on 20 Nov 2026.
FRIENDLI_GLM_51_RETIREMENT_AT = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
# Friendli drops GLM-5.2 from its Model APIs at 00:00 UTC on 28 Dec 2026.
FRIENDLI_GLM_52_RETIREMENT_AT = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
# Tinfoil deprecates kimi-k3 on 12 Nov 2026 (date only) for kimi-k3-1-pro.
TINFOIL_KIMI_K3_RETIREMENT_AT = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)
# Cloudflare Workers AI deprecates older catalog models on 20 Nov 2026 (date only).
CLOUDFLARE_WORKERS_AI_NOV_20_RETIREMENT_AT = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
# DeepInfra deprecates inclusionAI/Ling-3.1-flash on 15 Nov 2026 (date only) and redirects it.
DEEPINFRA_LING_31_FLASH_RETIREMENT_AT = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
# Tencent TokenHub decommissions hy4-preview from 00:00:00 Beijing Time (UTC+8) on
# 7 Dec 2026, i.e. 2026-12-06 16:00 UTC; the notice recommends migrating to hy4.
TENCENT_HY4_PREVIEW_RETIREMENT_AT = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
# Atlas Cloud retires tencent/hy4-preview on 6 Dec 2026 at 16:00 UTC (the notice's
# own time zone); the notice names tencent/hy4 as the replacement.
ATLAS_HY4_PREVIEW_RETIREMENT_AT = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
# Tencent TokenHub decommissions hy3 from 00:00:00 Beijing Time (UTC+8) on
# 30 Dec 2026, i.e. 2026-12-29 16:00 UTC; the notice recommends hy4-flash.
TENCENT_HY3_RETIREMENT_AT = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
# Tencent TokenHub decommissions step-5-preview from 00:00:00 Beijing Time (UTC+8)
# on 3 Jan 2027, i.e. 2027-01-02 16:00 UTC; the notice's successor is step-5.
TENCENT_STEP_5_PREVIEW_RETIREMENT_AT = datetime(2027, 1, 2, 16, 0, tzinfo=UTC)
# Tencent TokenHub decommissions kimi-k2.6, kimi-k2.7-code and
# kimi-k2.7-code-highspeed from 00:00:00 Beijing Time (UTC+8) on 7 Jan 2027,
# i.e. 2027-01-06 16:00 UTC.
TENCENT_KIMI_K2_RETIREMENT_AT = datetime(2027, 1, 6, 16, 0, tzinfo=UTC)
# Tencent TokenHub decommissions deepseek-v4.1-flash-1017 and
# deepseek-v4.1-flash from 00:00:00 Beijing Time (UTC+8) on 22 Jan 2027,
# i.e. 2027-01-21 16:00 UTC; the latest DeepSeek model it names is
# deepseek-v4.1-flash-1214.
TENCENT_DEEPSEEK_V41_FLASH_RETIREMENT_AT = datetime(2027, 1, 21, 16, 0, tzinfo=UTC)
# DeepInfra deprecates tencent/Hy4-preview on 27 Nov 2026 (date only) and redirects it to Hy4.
DEEPINFRA_HY4_PREVIEW_RETIREMENT_AT = datetime(2026, 11, 27, 0, 0, tzinfo=UTC)
# DeepInfra deprecates nvidia/Nemotron-Content-Safety-3.5 on 30 Nov 2026 (date
# only, so 00:00 UTC); its public model metadata says 02:35 UTC that day.
DEEPINFRA_NEMOTRON_CONTENT_SAFETY_35_RETIREMENT_AT = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
# DeepInfra deprecates ibm-granite/granite-4.2-8b on 3 Dec 2026 (date only, so
# 00:00 UTC) and then redirects it to Qwen/Qwen3.5-9B.
DEEPINFRA_GRANITE_42_8B_RETIREMENT_AT = datetime(2026, 12, 3, 0, 0, tzinfo=UTC)
# DeepInfra deprecates Sao10K/L3.1-70B-Euryale-v2.2 and
# Sao10K/L3-8B-Lunaris-v1-Turbo on 1 Dec 2026 (date only, so 00:00 UTC) and
# then redirects them to different Llama weights under the old ids. The
# notices arrived 2026-11-30 21:45 and 21:54 UTC, about two hours before the
# cutover; the redirect makes 00:00 UTC the cutover, not a later refusal.
DEEPINFRA_SAO10K_RETIREMENT_AT = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
# DeepInfra deprecates microsoft/phi-4 on 31 Dec 2026 (date only, so 00:00
# UTC) and then redirects it to google/gemma-4-26B-A4B-it under the old id.
DEEPINFRA_PHI_4_RETIREMENT_AT = datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
# DeepInfra deprecates inclusionAI/Ling-3.0-flash and Ling-3.0-flash-VL on
# 15 Dec 2026 (date only, so 00:00 UTC; its public model metadata says 02:08
# UTC that day) and then redirects both to inclusionAI/Ling-3.2-flash.
DEEPINFRA_LING_30_FLASH_RETIREMENT_AT = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
# DeepInfra retires inclusionAI/LingSante-3.1-air-VL at 21:31 UTC on 10 Jan 2027.
DEEPINFRA_LINGSANTE_31_AIR_VL_RETIREMENT_AT = datetime(2027, 1, 10, 21, 31, tzinfo=UTC)
# DeepInfra deprecates nace-ai/drex-max and drex-max-finance at 06:27 UTC on
# 19 Dec 2026 (its public model list: deprecated 1797661632 / 1797661637) and
# then redirects both to the different model nace-ai/drex-max-v2.
DEEPINFRA_DREX_MAX_RETIREMENT_AT = datetime(2026, 12, 19, 6, 27, tzinfo=UTC)
# DeepInfra deprecates thinkingmachines/Inkling-Small at 14:22 UTC on 24 Dec
# 2026 (its public model list: deprecated 1798122140, 20 seconds later) and
# then redirects it to the different model thinkingmachines/Inkling-2-Small.
DEEPINFRA_INKLING_SMALL_RETIREMENT_AT = datetime(2026, 12, 24, 14, 22, tzinfo=UTC)
# DeepInfra deprecates inclusionAI/Ling-3.2-flash at 09:32 UTC on 4 Jan 2027
# (its public model list: deprecated 1799055152, 32 seconds later) and then
# redirects it to the different model inclusionAI/Ling-3.3-flash.
DEEPINFRA_LING_32_FLASH_RETIREMENT_AT = datetime(2027, 1, 4, 9, 32, tzinfo=UTC)
# DeepInfra deprecates tencent/Hy4-flash at 02:20 UTC on 5 Jan 2027 (its public
# model list: deprecated 1799115647, 47 seconds later) and then redirects it to
# the different model tencent/Hy4.1-flash.
DEEPINFRA_HY4_FLASH_RETIREMENT_AT = datetime(2027, 1, 5, 2, 20, tzinfo=UTC)
# Decart's December 2026 changelog retires Lucy Image 2 (lucy-image-2 and its
# aliases) with no replacement image-editing model; POST
# /v1/generate/lucy-image-2 returns HTTP 410 Gone. The hourly refresh still
# saw the image row at 2026-12-10 14:28 UTC and first logged it missing at
# 16:26 UTC; cut over conservatively at 14:29 UTC.
DECART_LUCY_IMAGE_2_RETIREMENT_AT = datetime(2026, 12, 10, 14, 29, tzinfo=UTC)
# Tinfoil deprecates nomic-embed-text on 15 Dec 2026 (date only, so 00:00 UTC).
TINFOIL_NOMIC_EMBED_TEXT_RETIREMENT_AT = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
# Boundless's November 24 notices stop serving 18 models on Thursday 26 Nov
# 2026 at 23:59 UTC (the first named eight; the follow-up lists all 18).
BOUNDLESS_NOV_26_RETIREMENT_AT = datetime(2026, 11, 26, 23, 59, tzinfo=UTC)
# Baseten's November 25 notice (changelog dated November 20) deprecates
# five Model APIs at 5pm PT on
# December 23, 2026. Daylight saving time ended on November 1, so that is
# 17:00 PST (UTC-8), i.e. 2026-12-24 01:00 UTC.
BASETEN_DECEMBER_2026_RETIREMENT_AT = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
# Thinking Machines' Tinker newsletter of 25 November retires six models on
# 14 December 2026 (date only, so 00:00 UTC conservatively).
THINKINGMACHINES_DECEMBER_14_RETIREMENT_AT = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
# Together's November 25 notice deprecates openai/gpt-oss-120b on its serverless
# API on 9 December 2026 (date only, so 00:00 UTC conservatively).
TOGETHER_DECEMBER_9_RETIREMENT_AT = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
# Databricks' November 10 notice retires GLM 5.2 on 4 Feb 2027 (date only, so
# 00:00 UTC conservatively); GLM 5.3 is the recommended replacement.
DATABRICKS_GLM_52_RETIREMENT_AT = datetime(2027, 2, 4, 0, 0, tzinfo=UTC)
# Databricks' December 29 notice retires "Llama-3-8b" on 31 Jan 2027 (date only,
# so 00:00 UTC conservatively); gpt-oss-20b is the recommended replacement.
DATABRICKS_LLAMA_31_8B_RETIREMENT_AT = datetime(2027, 1, 31, 0, 0, tzinfo=UTC)
# OpenAI's November 11 reminder shuts down GPT-5, GPT-5 mini, GPT-5 nano, GPT-5
# pro, o3 and o3-pro on 11 Dec 2026 (date only, so 00:00 UTC conservatively).
OPENAI_GPT5_O3_RETIREMENT_AT = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
# The direct OpenAI snapshots from the October 14 notice, not Azure.
OPENAI_GPT4O_GPT41_RETIREMENT_AT = datetime(2027, 1, 14, 0, 0, tzinfo=UTC)
# OpenAI's deprecations page section "2026-10-01: GPT-5.3-Codex, GPT-5.1,
# GPT-5.4-Nano" shuts these down on 1 Apr 2027 (date only, so 00:00 UTC
# conservatively). No email notice was found.
OPENAI_GPT51_GPT53_CODEX_GPT54_NANO_RETIREMENT_AT = datetime(2027, 4, 1, 0, 0, tzinfo=UTC)
# Sail Research's November 12 notice retires openai/gpt-oss-120b on
# 19 Nov 2026 (date only, so 00:00 UTC conservatively); requests then fail.
SAIL_GPT_OSS_120B_RETIREMENT_AT = datetime(2026, 11, 19, 0, 0, tzinfo=UTC)
# Atlas Cloud's November 13 notice takes MiniMax M3 and M2.7 offline at the
# end of Friday 2026-11-13 Pacific Time, i.e. midnight PST (08:00 UTC Nov 14).
ATLAS_MINIMAX_RETIREMENT_AT = datetime(2026, 11, 14, 8, 0, tzinfo=UTC)
# NVIDIA NIM's HTTP 410 for meta/llama-guard-4-12b states its exact end of
# life, 2026-11-16T09:00:00Z (first seen by the route probe 2026-11-17).
NVIDIA_NIM_LLAMA_GUARD_4_RETIREMENT_AT = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
# Fortanix's 2026-11-21 notice suspends its GLM-5.3-Flash H200/TDX endpoint
# "from 11/27 for 4-6 weeks" while it moves to B200 hardware (date only, so
# 00:00 UTC). TEMPORARY: Fortanix expects to return around early January 2027;
# re-admit the route then by deleting its _Retirement entry below.
FORTANIX_GLM_53_FLASH_SUSPENSION_AT = datetime(2026, 11, 27, 0, 0, tzinfo=UTC)
# 2026-11-06 19:00 UTC: Novita, Tinfoil and Chutes no longer list these routes
# in their public model APIs; the hourly refresh already marks them dark.
NOVEMBER_6_DELISTED_RETIREMENT_AT = datetime(2026, 11, 6, 19, 0, tzinfo=UTC)
# 2026-11-26 05:00 UTC: SambaNova's and Fireworks' model APIs no longer list
# these routes. The hourly refresh has marked them dark since 2026-11-17 and
# 2026-11-21, and still did in its runs on either side of this instant
# (2026-11-26 03:28 and 05:28 UTC).
NOVEMBER_26_DELISTED_RETIREMENT_AT = datetime(2026, 11, 26, 5, 0, tzinfo=UTC)
# SiliconFlow withdrew Step 3.5 Flash without notice on api.siliconflow.com.
# From 2026-11-29 04:24 UTC it answered HTTP 401/403, upstream code 30003
# "Model disabled", for stepfun-ai/Step-3.5-Flash alone (four consecutive
# refusals); no other SiliconFlow route alerted, so the account is fine and
# the model was withdrawn. SiliconFlow's China-platform release notes
# (https://docs.siliconflow.cn/en/release-notes/overview, read 2026-11-29),
# entry 2026.11.03, list stepfun-ai/Step-3.5-Flash among the models taken
# offline on 2026-11-16; the international release notes carry no such entry
# and its model page still listed the model. Stop at the first refusal.
SILICONFLOW_STEP_35_FLASH_RETIREMENT_AT = datetime(2026, 11, 29, 4, 24, tzinfo=UTC)
# SiliconFlow's Dec 21 notice gives Dec 31 only. Midnight UTC is our
# conservative assumption, not a provider-specified time.
SILICONFLOW_FLASH_1017_RETIREMENT_AT = datetime(2026, 12, 31, tzinfo=UTC)
# PrimaLabs' December 30 notice: Wednesday, January 6, 2027 at 10:00 AM PT.
PRIMALABS_MIMO_V26_PRO_RETIREMENT_AT = datetime(2027, 1, 6, 18, 0, tzinfo=UTC)
# Maple's December 30 notice says to switch "before January 2, 2027", without a
# time. Midnight UTC is our conservative assumption.
MAPLE_INKLING_UNCENSORED_RETIREMENT_AT = datetime(2027, 1, 2, tzinfo=UTC)
# 2026-10-30 10:00 PDT: Crusoe redirects four serverless models to replacements.
CRUSOE_OCTOBER_30_RETIREMENT_AT = datetime(2026, 10, 30, 17, 0, tzinfo=UTC)
TELNYX_NOVEMBER_2_RETIREMENT_AT = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
# Telnyx announced January 15 only; midnight UTC is our conservative assumption.
TELNYX_KIMI_K3_RETIREMENT_AT = datetime(2027, 1, 15, tzinfo=UTC)
INCEPTION_MERCURY_2_RETIREMENT_AT = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
# Inception shut down its whole API "after December 28, 2026" (date only). Its
# last answer to our key was at 17:08 UTC on the 29th; every chat request since got 401.
INCEPTION_SHUTDOWN_AT = datetime(2026, 12, 29, 0, 0, tzinfo=UTC)
DEEPINFRA_LLAMA_31_70B_TURBO_RETIREMENT_AT = datetime(2026, 11, 3, 0, 0, tzinfo=UTC)
DEEPINFRA_STEP_5_PREVIEW_RETIREMENT_AT = datetime(2026, 11, 4, 0, 0, tzinfo=UTC)
# 2027-01-19 10:00 UTC+8: Model Studio stops serving legacy Qwen3.5 models.
ALIBABA_QWEN35_RETIREMENT_AT = datetime(2027, 1, 19, 2, 0, tzinfo=UTC)
# 2027-03-01 00:00 UTC+8: Model Studio stops inference for selected legacy models.
ALIBABA_MARCH_2027_RETIREMENT_AT = datetime(2027, 2, 28, 16, 0, tzinfo=UTC)
# 2026-10-14 18:00 UTC+8: Xiaomi starts serving V2.6 weights at V2.6 prices.
XIAOMI_MIMO_V25_RETIREMENT_AT = datetime(2026, 10, 14, 10, 0, tzinfo=UTC)
GOOGLE_VERTEX_GEMINI_36_FLASH_RETIREMENT_AT = datetime(2026, 11, 19, 0, 0, tzinfo=UTC)
GOOGLE_VERTEX_GEMINI_37_FLASH_RETIREMENT_AT = datetime(2027, 1, 28, 0, 0, tzinfo=UTC)
NEBIUS_AUGUST_2026_RETIREMENT_AT = datetime(2026, 8, 31, 0, 0, tzinfo=UTC)
CEREBRAS_GEMMA4_SHARED_RETIREMENT_AT = datetime(2026, 9, 3, 0, 0, tzinfo=UTC)
NOVITA_LING_30_TINY_RETIREMENT_AT = datetime(2026, 8, 13, 15, 0, tzinfo=UTC)
NOVITA_MIMO_V25_RETIREMENT_AT = datetime(2026, 10, 23, 0, 0, tzinfo=UTC)
NOVITA_MINIMAX_M27_RETIREMENT_AT = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
ARCEE_TRINITY_LARGE_THINKING_RETIREMENT_AT = datetime(2026, 10, 26, 0, 0, tzinfo=UTC)
ALIBABA_OCTOBER_2026_RETIREMENT_AT = datetime(2026, 10, 9, 16, 0, tzinfo=UTC)
AZURE_COMMAND_A_PLUS_RETIREMENT_AT = datetime(2026, 10, 16, 0, 0, tzinfo=UTC)
# Foundry's Cohere-command-a: 15 Feb 2027 (date only, so 00:00 UTC).
AZURE_COMMAND_A_RETIREMENT_AT = datetime(2027, 2, 15, 0, 0, tzinfo=UTC)
# Nebius Token Factory Serverless: 21 Dec 2026 (date only, so 00:00 UTC).
NEBIUS_DECEMBER_21_RETIREMENT_AT = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
# Crusoe serverless GLM 5.3: Thursday 24 Dec 2026 at 9:00 AM PT (PST, UTC-8).
CRUSOE_GLM_53_RETIREMENT_AT = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
WANDB_OCTOBER_2026_RETIREMENT_AT = datetime(2026, 10, 5, 0, 0, tzinfo=UTC)
NSCALE_NOVEMBER_2026_RETIREMENT_AT = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
# https://docs.nscale.com/docs/ai-services/models (read 2026-11-16): "These
# changes take effect on 11 December 2026", date only, so 00:00 UTC as above.
NSCALE_DECEMBER_2026_RETIREMENT_AT = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
# Enforcement starts at the public-doc observation; the exact earlier
# Scaleway end-of-life dates are not recorded in this repository.
SCALEWAY_OCTOBER_2026_RETIREMENT_AT = datetime(2026, 10, 7, 0, 0, tzinfo=UTC)
# October 30 00:00 KST (UTC+09).
UPSTAGE_OCTOBER_2026_RETIREMENT_AT = datetime(2026, 10, 29, 15, 0, tzinfo=UTC)
# Enforcement starts at the confirmed observation, not an invented upstream
# deprecation date: all three IDs returned UnavailableModel on October 3.
STREAMLAKE_OCTOBER_2026_RETIREMENT_AT = datetime(2026, 10, 3, 20, 0, tzinfo=UTC)
# The live API returned UnavailableModel at this observation even though its
# public catalog still listed the model. This is not an upstream cutover claim.
STREAMLAKE_QWEN3_CODER_NEXT_RETIREMENT_AT = datetime(2026, 10, 12, 16, 4, tzinfo=UTC)
# From this observation on the live API answered HTTP 400 "The requested model
# has been deprecated and is no longer available" (last success 2026-10-06).
# Observation-dated, like the two above; not an upstream cutover claim.
STREAMLAKE_QWEN3_235B_INSTRUCT_RETIREMENT_AT = datetime(2026, 10, 10, 19, 39, tzinfo=UTC)
# The NIM error supplies its exact EOL. Streamlake supplies no date, so use
# the confirmed production rejection observation rather than inventing one.
NVIDIA_NIM_KIMI_K3_RETIREMENT_AT = datetime(2026, 10, 15, 8, 0, tzinfo=UTC)
STREAMLAKE_QWEN3_VL_235B_RETIREMENT_AT = datetime(2026, 10, 16, 22, 1, tzinfo=UTC)
# Direct authenticated inference confirmed UnavailableModel at this time.
# This is our enforcement observation, not an announced upstream cutover.
STREAMLAKE_QWEN3_30B_THINKING_RETIREMENT_AT = datetime(2026, 10, 25, 17, 17, tzinfo=UTC)
# Direct authenticated inference returned UnavailableModel at this observation.
STREAMLAKE_QWEN3_VL_THINKING_RETIREMENT_AT = datetime(2026, 10, 28, 13, 3, tzinfo=UTC)
# From December 30 19:07 UTC every probe was refused with HTTP 400 "The requested
# model has been deprecated and is no longer available" (last success 16:39 UTC).
# Its public catalog still lists the model. Dated by our sixth refusal in a row,
# when the route was taken off sale; not an upstream cutover claim.
STREAMLAKE_KIMI_K27_CODE_RETIREMENT_AT = datetime(2026, 12, 31, 18, 59, tzinfo=UTC)
DEEPSEEK_V4_PRICING_EFFECTIVE_AT = datetime(2026, 8, 16, 16, 0, tzinfo=UTC)
DEEPSEEK_V41_FLASH_EFFECTIVE_AT = datetime(2026, 9, 10, 4, 0, tzinfo=UTC)
# The launch-day pricing page supersedes the earlier email: Pro remains
# V4 Pro 0813 at its own prices until September 14, 12:00 Beijing time.
DEEPSEEK_V4_PRO_REDIRECT_AT = datetime(2026, 9, 14, 4, 0, tzinfo=UTC)
DEEPSEEK_WEEKEND_OFF_PEAK_EFFECTIVE_AT = datetime(
    2026, 8, 22, 16, 0, tzinfo=UTC
)
FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT = datetime(
    2026, 8, 22, 12, 0, tzinfo=UTC
)
FIREWORKS_AUGUST_2026_RETIREMENT_AT = datetime(2026, 8, 27, 0, 0, tzinfo=UTC)
# console.sakana.ai/pricing (2026-11-07): sakana-namazu-v1.0 token prices
# rise "From Dec 1, 2026, 10:00 JST" (01:00 UTC).
SAKANA_NAMAZU_DEC_2026_PRICING_EFFECTIVE_AT = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
# OpenAI's 2026-11-23 email: GPT-5.6 Sol's promotional pricing "will remain
# available through November 30, 2026"; "Starting December 1" Standard is $5
# input, $0.50 cached input and $30 output per million tokens up to 272K input
# tokens. The public model page (developers.openai.com/api/docs/models/
# gpt-5.6-sol, read 2026-11-23) shows the $4 / $0.40 / $20 promotion as a 20%
# input and 33% output reduction (from $5 / $30), "available until November
# 30, 2026", and prices >272K-input prompts at 2x input and 1.5x output for
# the whole request. No time or zone was given, so 00:00 UTC as for every
# other date-only notice in this module. That is the earliest reading of
# "December 1" (UTC midnight; Pacific midnight is 08:00 UTC), so TrustedRouter
# never bills the promotion after OpenAI's switch.
OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
FIREWORKS_QWEN37_RETIREMENT_AT = datetime(2026, 9, 4, 0, 0, tzinfo=UTC)
XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT = datetime(
    2026, 9, 8, 0, 0, tzinfo=timezone(timedelta(hours=8), "Asia/Shanghai")
)

# DeepSeek prices direct V4 traffic at twice the off-peak rate during these
# half-open UTC windows. Keep them as seconds since midnight so boundary
# behavior is independent of locale, daylight-saving time, and date.
DEEPSEEK_V4_PEAK_WINDOWS_UTC = (
    (1 * 60 * 60, 4 * 60 * 60),
    (6 * 60 * 60, 10 * 60 * 60),
)
_BEIJING_TIME = timezone(timedelta(hours=8), "Asia/Shanghai")


@dataclass(frozen=True)
class ProviderPrice:
    prompt_microdollars_per_million_tokens: int
    completion_microdollars_per_million_tokens: int
    prompt_cached_microdollars_per_million_tokens: int | None = None


# Model Studio Frankfurt, Global scope. Rounded independently, not a 2x
# multiplier. The hourly adapter checks both periods, their hours and the cache
# tariff. The peak hours are Tencent's, _tencent_period; until 2026-12 they were
# 08:00 to 22:00 every day.
ALIBABA_FLASH_1214_PRICES = {
    "peak": ProviderPrice(283_000, 1_131_000, 6_000),
    "off_peak": ProviderPrice(141_000, 565_000, 3_000),
}


# Tencent Singapore prices its own routes independently of DeepSeek direct.
# The refresh adapter verifies these against the official regional table.
TENCENT_OFF_PEAK_PRICES = {
    DEEPSEEK_FLASH_1214: ProviderPrice(150_000, 600_000, 3_000),
    "deepseek/deepseek-v4.1-flash": ProviderPrice(150_000, 600_000, 3_000),
    "deepseek/deepseek-v4-flash-0731": ProviderPrice(220_000, 660_000, 7_000),
    "deepseek/deepseek-v4-pro-0813": ProviderPrice(660_000, 1_980_000, 22_000),
}

# Tencent's November 4 notice discounts GA HY4 only, not HY4 Preview.
# Store list prices in the manifest; lock the applicable rate at authorization.
TENCENT_HY4_PROMOTION_START_AT = datetime(2026, 11, 4, tzinfo=_BEIJING_TIME).astimezone(UTC)
TENCENT_HY4_PROMOTION_END_AT = datetime(2027, 1, 1, tzinfo=_BEIJING_TIME).astimezone(UTC)
TENCENT_HY4_LIST_PRICE = ProviderPrice(834_000, 2_501_000, 42_000)
TENCENT_HY4_PROMOTION_PRICE = ProviderPrice(417_000, 1_250_500, 21_000)

# Midnight Pacific on December 1 and January 1 (both PST). The reviewed
# Toolcall manifest keeps its list rate; only authorizations in this window change.
SCALEDOWN_TOOLCALL_PROMOTION_START_AT = datetime(2026, 12, 1, 8, tzinfo=UTC)
SCALEDOWN_TOOLCALL_PROMOTION_END_AT = datetime(2027, 1, 1, 8, tzinfo=UTC)


def _toolcall_promotion(at: datetime) -> bool:
    return SCALEDOWN_TOOLCALL_PROMOTION_START_AT <= at < SCALEDOWN_TOOLCALL_PROMOTION_END_AT


def _tencent_period(at: datetime) -> str:
    """The peak hours of Tencent and Alibaba, Monday to Friday in Beijing.

    Chinese public holidays are off-peak at both all day. They are billed as
    the weekday they fall on: no calendar of them is kept here.
    """
    local = at.astimezone(_BEIJING_TIME)
    return "peak" if local.weekday() < 5 and (9 <= local.hour < 12 or 14 <= local.hour < 18) else "off_peak"


_DEEPSEEK_V4_FLASH_MODEL_IDS = frozenset(
    {
        "deepseek/deepseek-flash",
        DEEPSEEK_FLASH_1214,
        "deepseek/deepseek-v4-flash",
        # This TrustedRouter alias resolves to the same first-party
        # `deepseek-v4-flash` upstream id and therefore the same bill.
        "deepseek/deepseek-v4-flash-0731",
    }
)
_DEEPSEEK_V4_PRICES = {
    "flash": {
        "legacy": ProviderPrice(140_000, 280_000, 2_800),
        "off_peak": ProviderPrice(220_000, 660_000, 7_000),
        "peak": ProviderPrice(440_000, 1_320_000, 14_000),
    },
    "pro": {
        "legacy": ProviderPrice(435_000, 870_000, 3_625),
        "off_peak": ProviderPrice(660_000, 1_980_000, 22_000),
        "peak": ProviderPrice(1_320_000, 3_960_000, 44_000),
    },
}
_DEEPSEEK_V41_FLASH_PRICES = {
    "off_peak": ProviderPrice(150_000, 600_000, 3_000),
    "peak": ProviderPrice(300_000, 1_200_000, 6_000),
}

_FIREWORKS_DSV4_FLASH_0731_MODEL_ID = "deepseek/deepseek-v4-flash-0731"
_FIREWORKS_DSV4_FLASH_0731_PRICES = {
    "legacy": ProviderPrice(140_000, 280_000, 28_000),
    "new": ProviderPrice(220_000, 660_000, 7_000),
}

_SAKANA_NAMAZU_MODEL_ID = "sakana-ai/sakana-namazu-v1.0"
_SAKANA_NAMAZU_PRICES = {
    "legacy": ProviderPrice(950_000, 4_000_000, 150_000),
    "new": ProviderPrice(1_900_000, 6_000_000, 300_000),
}


@dataclass(frozen=True)
class ProviderLongContextPrice:
    """Upstream rates for prompts above `above_prompt_tokens` input tokens.

    Kept apart from ProviderPrice so the announced short-context rates keep
    their established shape (model-change snapshots serialize ProviderPrice).
    """

    above_prompt_tokens: int
    price: ProviderPrice


_OPENAI_GPT56_SOL_MODEL_ID = "openai/gpt-5.6-sol"
_OPENAI_GPT56_SOL_SHORT_CONTEXT_MAX_PROMPT_TOKENS = 272_000
_OPENAI_GPT56_SOL_PRICES = {
    "promotion": ProviderPrice(4_000_000, 20_000_000, 400_000),
    "standard": ProviderPrice(5_000_000, 30_000_000, 500_000),
}
# >272K input: 2x input (and cached input), 1.5x output, as published for
# both the promotion ($8 / $0.80 / $30) and Standard ($10 / $1 / $45).
_OPENAI_GPT56_SOL_LONG_CONTEXT_PRICES = {
    "promotion": ProviderPrice(8_000_000, 30_000_000, 800_000),
    "standard": ProviderPrice(10_000_000, 45_000_000, 1_000_000),
}


@dataclass(frozen=True)
class _Retirement:
    provider: str
    model_ids: frozenset[str]
    upstream_ids: frozenset[str]
    effective_at: datetime
    replacement_model_ids: tuple[str, ...] = ()

    @property
    def notice_id(self) -> str:
        # One provider cutover remains the same event if its model list or
        # replacement advice is corrected before deployment.
        return f"{self.provider}:{self.effective_at.astimezone(UTC).isoformat()}"


def provider_retirements() -> tuple[_Retirement, ...]:
    """Announced cutovers, including future entries, for operational notices."""
    return _RETIREMENTS


_RETIREMENTS = (
    # TEMPORARY suspension, not an end of life. Fortanix suspends the
    # GLM-5.3-Flash H200/TDX endpoint (native ID GLM-5.3-Flash, the one
    # endpoint behind both the public fortanix/glm-5.3-flash route and the
    # operator-only trustedrouter/fortanix-test route) from 2026-11-27 for 4-6
    # weeks while it moves to B200 hardware. Fortanix is the only provider of
    # fortanix/glm-5.3-flash, so that model is unroutable during the
    # suspension; z-ai/glm-5.3-flash and its other providers are unaffected.
    # Expected back around early January 2027: delete this entry to re-admit
    # the routes once Fortanix confirms the B200 endpoint and a paid-path
    # canary passes (re-check fortanix_launch's tariff, context window and
    # location facts, which may change with the new hardware).
    _Retirement(
        provider="fortanix",
        # The operator-only trustedrouter/fortanix-test route is suspended
        # through the shared native ID; it is not named here because model_ids
        # feed the public model_changes history.
        model_ids=frozenset({"fortanix/glm-5.3-flash"}),
        upstream_ids=frozenset({"GLM-5.3-Flash"}),
        effective_at=FORTANIX_GLM_53_FLASH_SUSPENSION_AT,
    ),
    # Databricks' date-only PAYGO retirement notice; do not silently substitute
    # its suggested GLM/Kimi replacements or retire other providers' Inkling.
    # https://docs.databricks.com/aws/en/machine-learning/retired-models-policy
    _Retirement(
        provider="databricks",
        model_ids=frozenset({"thinkingmachines/inkling"}),
        upstream_ids=frozenset({"databricks-inkling"}),
        effective_at=DATABRICKS_INKLING_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3", "moonshotai/kimi-k3"),
    ),
    # Official FAQ observed 2026-10-19 marks these retired even though the
    # list API still advertises them. Other providers are unaffected.
    # https://platform.minimax.io/docs/faq/models
    _Retirement(
        provider="minimax",
        model_ids=frozenset({
            "minimax/minimax-m2", "minimax/minimax-m2.1",
            "minimax/minimax-m2.1-highspeed", "minimax/minimax-m2.5",
            "minimax/minimax-m2.5-highspeed", "minimax/minimax-m2.7",
            "minimax/minimax-m2.7-highspeed",
        }),
        upstream_ids=frozenset({
            "MiniMax-M2", "MiniMax-M2.1", "MiniMax-M2.1-highspeed",
            "MiniMax-M2.5", "MiniMax-M2.5-highspeed", "MiniMax-M2.7",
            "MiniMax-M2.7-highspeed",
        }),
        effective_at=datetime(2026, 10, 19, tzinfo=UTC),
    ),
    # The supported-models page checked on 2026-10-07 states these models
    # are already past end of life. Use that fixed observation date rather
    # than inventing earlier dates or waiting for the catalog bot to delist.
    # https://www.scaleway.com/en/docs/generative-apis/reference-content/supported-models/
    _Retirement(
        provider="scaleway",
        model_ids=frozenset({
            "mistralai/pixtral-12b-2409",
            "qwen/qwen3-coder-30b-a3b-instruct",
        }),
        upstream_ids=frozenset({
            "pixtral-12b-2409",
            "qwen3-coder-30b-a3b-instruct",
        }),
        effective_at=SCALEWAY_OCTOBER_2026_RETIREMENT_AT,
    ),
    # Upstage's public model pages checked on 2026-10-07 retire Solar Pro 2
    # and 3 on October 30 KST. Solar Pro 4 remains a distinct model; never
    # substitute it for either explicitly requested model.
    # https://console.upstage.ai/docs/models/solar-pro-2
    # https://console.upstage.ai/docs/models/solar-pro-3
    _Retirement(
        provider="upstage",
        model_ids=frozenset({"upstage/solar-pro2", "upstage/solar-pro3"}),
        upstream_ids=frozenset({"solar-pro2", "solar-pro3"}),
        effective_at=UPSTAGE_OCTOBER_2026_RETIREMENT_AT,
    ),
    # Nscale's Serverless notices of October 2 and October 6 retire these
    # exact ids "between 2-4 November 2026" and ask customers to switch "by
    # 2 November 2026". No time or zone was given, so stop at the earliest
    # named date, 00:00 UTC. Only Nscale routes retire; the embedding model
    # and other providers' routes are unaffected, and the recommended
    # replacements are quoted to customers, never substituted.
    # Oct 2 notice: retired 2-4 November with no replacement named.
    _Retirement(
        provider="nscale",
        model_ids=frozenset({
            "black-forest-labs/flux.1-schnell",
            "deepseek/deepseek-r1-distill-llama-8b",
            "deepseek/deepseek-r1-distill-qwen-14b",
            "deepseek/deepseek-r1-distill-qwen-7b",
            "mistralai/devstral-small-2505",
            "mistralai/mixtral-8x22b-instruct-v0.1",
            "moonshotai/kimi-k2.5",
            "nvidia/nemotron-3-nano-30b-a3b-bf16",
            "qwen/qwen2.5-coder-3b-instruct",
            "qwen/qwen2.5-coder-7b-instruct",
            "qwen/qwen3-235b-a22b",
            "qwen/qwen3-4b-thinking-2507",
        }),
        upstream_ids=frozenset({
            "black-forest-labs/FLUX.1-schnell",
            "deepseek-ai/DeepSeek-R1-Distill-Llama-8B",
            "deepseek-ai/DeepSeek-R1-Distill-Qwen-14B",
            "deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
            "mistralai/Devstral-Small-2505",
            "mistralai/mixtral-8x22b-instruct-v0.1",
            "moonshotai/Kimi-K2.5",
            "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-BF16",
            "Qwen/Qwen2.5-Coder-3B-Instruct",
            "Qwen/Qwen2.5-Coder-7B-Instruct",
            "Qwen/Qwen3-235B-A22B",
            "Qwen/Qwen3-4B-Thinking-2507",
        }),
        effective_at=NSCALE_NOVEMBER_2026_RETIREMENT_AT,
    ),
    # Oct 6 notice: GLM 5.3 recommended.
    _Retirement(
        provider="nscale",
        model_ids=frozenset({
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
        }),
        upstream_ids=frozenset({
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
        }),
        effective_at=NSCALE_NOVEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    # Oct 6 notice: Qwen 3.8-27B recommended.
    _Retirement(
        provider="nscale",
        model_ids=frozenset({
            "qwen/qwen3-4b-instruct-2507",
            "qwen/qwen3-32b",
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "qwen/qwen3-8b",
            "qwen/qwen2.5-coder-32b-instruct",
            "qwen/qwen3-14b",
            "meta-llama/llama-3.1-8b-instruct",
        }),
        upstream_ids=frozenset({
            "Qwen/Qwen3-4B-Instruct-2507",
            "Qwen/Qwen3-32B",
            "meta-llama/Llama-4-Scout-17B-16E-Instruct",
            "Qwen/Qwen3-8B",
            "Qwen/Qwen2.5-Coder-32B-Instruct",
            "Qwen/Qwen3-14B",
            "meta-llama/Llama-3.1-8B-Instruct",
        }),
        effective_at=NSCALE_NOVEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    # Oct 6 notice: Qwen3.8 Flash Next recommended.
    _Retirement(
        provider="nscale",
        model_ids=frozenset({
            "qwen/qwen3-235b-a22b-instruct-2507",
        }),
        upstream_ids=frozenset({
            "Qwen/Qwen3-235B-A22B-Instruct-2507",
        }),
        effective_at=NSCALE_NOVEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-flash-next",),
    ),
    # Nscale's serverless page (URL and read date at the constant): on 11
    # December 2026 Qwen3.8-Flash-Next-FP8 and Qwen3-Embedding-8B are
    # "Retired from serverless" and Mistral-Large-3-675B-Instruct-2512-NVFP4
    # "Moves to dedicated models". Every Nscale route here is serverless, so
    # all three stop. No specific replacement is named, and none is
    # substituted; GLM 5.3 and Qwen3.8-27B remain.
    _Retirement(
        provider="nscale",
        model_ids=frozenset({
            "qwen/qwen3.8-flash-next-fp8",
            "qwen/qwen3-embedding-8b",
            "mistralai/mistral-large-3-675b-instruct-2512-nvfp4",
        }),
        upstream_ids=frozenset({
            "Qwen/Qwen3.8-Flash-Next-FP8",
            "Qwen/Qwen3-Embedding-8B",
            "mistralai/Mistral-Large-3-675B-Instruct-2512-NVFP4",
        }),
        effective_at=NSCALE_DECEMBER_2026_RETIREMENT_AT,
    ),
    # SiliconFlow stopped serving Step 3.5 Flash without a notice to TR
    # (evidence at the constant). Only SiliconFlow's prepaid and BYOK routes
    # retire; Featherless keeps serving stepfun-ai/step-3.5-flash and StepFun's
    # own stepfun/step-3.5-flash routes are a separate model id. No
    # replacement is named, and none is substituted.
    _Retirement(
        provider="siliconflow",
        model_ids=frozenset({"stepfun-ai/step-3.5-flash"}),
        upstream_ids=frozenset({"stepfun-ai/Step-3.5-Flash"}),
        effective_at=SILICONFLOW_STEP_35_FLASH_RETIREMENT_AT,
    ),
    _Retirement(
        provider="siliconflow",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash-1017"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4.1-Flash-1017"}),
        effective_at=SILICONFLOW_FLASH_1017_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1214",),
    ),
    _Retirement(
        provider="primalabs",
        model_ids=frozenset({"xiaomi/mimo-v2.6-pro"}),
        upstream_ids=frozenset({"primalabs-ai/MiMo-V2.6-Pro"}),
        effective_at=PRIMALABS_MIMO_V26_PRO_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1214",),
    ),
    _Retirement(
        provider="maple",
        model_ids=frozenset({"benthecarman/inkling-2-small-uncensored"}),
        upstream_ids=frozenset({"inkling-2-small-uncensored"}),
        effective_at=MAPLE_INKLING_UNCENSORED_RETIREMENT_AT,
        replacement_model_ids=(
            "benthecarman/deepseek-v4.1-flash-1214-uncensored", "thinkingmachines/inkling-2-small",
        ),
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({
            "kwaipilot/kat-coder-pro-v2",
            "kwaipilot/kat-coder-air-v2.5",
            "kwaipilot/kat-coder-pro-v2.5",
        }),
        upstream_ids=frozenset({
            "kat-coder-pro-v2", "kat-coder-air-v2.5", "kat-coder-pro-v2.5",
        }),
        effective_at=STREAMLAKE_OCTOBER_2026_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({"qwen/qwen3-coder-next"}),
        upstream_ids=frozenset({"qwen3-coder-next"}),
        effective_at=STREAMLAKE_QWEN3_CODER_NEXT_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({"qwen/qwen3-235b-a22b-instruct-2507"}),
        upstream_ids=frozenset({"Qwen3-235B-A22B-Instruct-2507"}),
        effective_at=STREAMLAKE_QWEN3_235B_INSTRUCT_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({
            "qwen/qwen3-vl-235b-a22b-instruct",
            "qwen/qwen3-235b-a22b-thinking-2507",
            "qwen/qwen3-30b-a3b-instruct-2507",
        }),
        upstream_ids=frozenset({
            "Qwen3-VL-235B-A22B-Instruct",
            "Qwen3-235B-A22B-Thinking-2507",
            "Qwen3-30B-A3B-Instruct-2507",
        }),
        effective_at=STREAMLAKE_QWEN3_VL_235B_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({"qwen/qwen3-30b-a3b-thinking-2507"}),
        upstream_ids=frozenset({"Qwen3-30B-A3B-Thinking-2507"}),
        effective_at=STREAMLAKE_QWEN3_30B_THINKING_RETIREMENT_AT,
    ),
    _Retirement(
        provider="nvidia-nim",
        model_ids=frozenset({"moonshotai/kimi-k3"}),
        upstream_ids=frozenset({"moonshotai/kimi-k3"}),
        effective_at=NVIDIA_NIM_KIMI_K3_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({"qwen/qwen3-vl-235b-a22b-thinking"}),
        upstream_ids=frozenset({"Qwen3-VL-235B-A22B-Thinking"}),
        effective_at=STREAMLAKE_QWEN3_VL_THINKING_RETIREMENT_AT,
    ),
    _Retirement(
        provider="streamlake",
        model_ids=frozenset({"moonshotai/kimi-k2.7-code"}),
        upstream_ids=frozenset({"Kimi-K2.7-Code"}),
        effective_at=STREAMLAKE_KIMI_K27_CODE_RETIREMENT_AT,
    ),
    # W&B's September notice gives October 5 without a time zone. Stop at
    # 00:00 UTC conservatively, only for these exact Serverless Inference ids.
    # Dated DeepSeek releases and other providers are unaffected; never
    # substitute different weights for an explicitly requested model.
    # https://docs.wandb.ai/inference/models#deprecated-models
    _Retirement(
        provider="wandb",
        model_ids=frozenset({
            "deepseek/deepseek-v4-pro",
            "deepseek/deepseek-v4-flash",
            "ibm-granite/granite-4.1-8b",
            "jetbrains/mellum2-12b-a2.5b-instruct",
            "meta-llama/llama-3.1-70b-instruct",
            "openpipe/qwen3-14b-instruct",
            "qwen/qwen3.6-27b",
            "qwen/qwen3.5-35b-a3b",
            "qwen/qwen3-30b-a3b-instruct-2507",
        }),
        upstream_ids=frozenset({
            "deepseek-ai/DeepSeek-V4-Pro",
            "deepseek-ai/DeepSeek-V4-Flash",
            "ibm-granite/granite-4.1-8b",
            "JetBrains/Mellum2-12B-A2.5B-Instruct",
            "meta-llama/Llama-3.1-70B-Instruct",
            "OpenPipe/Qwen3-14B-Instruct",
            "Qwen/Qwen3.6-27B",
            "Qwen/Qwen3.5-35B-A3B",
            "Qwen/Qwen3-30B-A3B-Instruct-2507",
        }),
        effective_at=WANDB_OCTOBER_2026_RETIREMENT_AT,
    ),
    # Microsoft publishes a date, not a time; stop at 00:00 UTC conservatively.
    # The suggested Hugging Face replacements require managed compute and are
    # not interchangeable serverless routes. Keep the existing conformance hold.
    # https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule
    _Retirement(
        provider="azure",
        model_ids=frozenset({"cohere/command-a-plus-05-2026"}),
        upstream_ids=frozenset({
            "Cohere-command-a-plus-05-2026", "cohere-command-a-plus-05-2026",
        }),
        effective_at=AZURE_COMMAND_A_PLUS_RETIREMENT_AT,
    ),
    # Microsoft's December 8 notice retires Foundry's Cohere-command-a on 15
    # February 2027 (date only, so 00:00 UTC): existing deployments stop working,
    # which includes customers' own (BYOK). It is deprecated but still served
    # from 15 December 2026, so nothing changes here before the retirement. No
    # replacement is quoted: the notice names none, Microsoft's published
    # Command A Plus options need managed compute, and TR routes no other
    # Command A (Cohere's own Command R models are an older generation).
    _Retirement(
        provider="azure",
        model_ids=frozenset({"cohere/command-a"}),
        upstream_ids=frozenset({"Cohere-command-a", "cohere-command-a"}),
        effective_at=AZURE_COMMAND_A_RETIREMENT_AT,
    ),
    # Nebius's December 10 notice retires these Token Factory Serverless models
    # on 21 December 2026 (date only, so 00:00 UTC). Dedicated endpoints are
    # unaffected and other providers' routes stay. The notice names no
    # per-model replacement. Its three Nemotron models need no entry: earlier
    # entries already removed their Nebius routes (Ultra and Nano on 31
    # August, Super on 9 November).
    _Retirement(
        provider="nebius",
        model_ids=frozenset({
            "google/gemma-3-27b-it",
            "NousResearch/Hermes-4-405B",
            "zai-org/GLM-5.2",
            "z-ai/glm-5.2",
            "MiniMaxAI/MiniMax-M3",
            "minimax/minimax-m3",
        }),
        upstream_ids=frozenset({
            "google/gemma-3-27b-it",
            "NousResearch/Hermes-4-405B",
            "zai-org/GLM-5.2",
            "MiniMaxAI/MiniMax-M3",
        }),
        effective_at=NEBIUS_DECEMBER_21_RETIREMENT_AT,
    ),
    # Crusoe's December 10 notice deprecates serverless Z.ai GLM 5.3 at 9:00 AM
    # PT on 24 December 2026 and then routes its requests to GLM 5.4 at GLM
    # 5.4's price. Retire Crusoe's route instead of accepting the
    # substitution. Its GLM 5.3 Flash is not named and stays, as do other
    # providers' GLM 5.3 routes.
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"z-ai/glm-5.3"}),
        upstream_ids=frozenset({"zai-org/GLM-5.3"}),
        effective_at=CRUSOE_GLM_53_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.4",),
    ),
    # Account-scoped ARM model catalog, Microsoft-Decision-1 version 1,
    # deprecation.inference, verified 2026-10-12. Do not silently upgrade.
    _Retirement(
        provider="azure",
        model_ids=frozenset({"microsoft/microsoft-decision-1"}),
        upstream_ids=frozenset({"Microsoft-Decision-1", "tr-decision-1"}),
        effective_at=datetime(2027, 2, 4, tzinfo=UTC),
    ),
    # Notices give dates without an exact time; stop at 00:00 UTC conservatively.
    # OpenAI: https://developers.openai.com/api/docs/deprecations
    # Together canceled its September 29 V4 Flash 0731 retirement; its October
    # 8 notice retires that route on October 22 instead (see below). V4.1
    # remains a distinct model, never a redirect.
    _Retirement(
        provider="openai",
        model_ids=frozenset({
            "openai/gpt-3.5-turbo-instruct", "openai/babbage-002",
            "openai/davinci-002", "openai/gpt-3.5-turbo-1106",
        }),
        upstream_ids=frozenset({
            "gpt-3.5-turbo-instruct", "babbage-002", "davinci-002", "gpt-3.5-turbo-1106",
        }),
        effective_at=OPENAI_SEPTEMBER_28_RETIREMENT_AT,
    ),
    # OpenAI's October 23 shutdown includes the aliases listed in its official
    # deprecation table. Retiring only snapshots left gpt-3.5-turbo routable
    # even while the provider explicitly returned "has been deprecated".
    # https://developers.openai.com/api/docs/deprecations#2026-04-22-legacy-gpt-model-snapshots
    _Retirement(
        provider="openai",
        model_ids=frozenset({
            "openai/gpt-3.5-turbo-0125", "openai/gpt-4-0613", "openai/gpt-4-turbo",
            "openai/gpt-4.1-nano", "openai/gpt-4o-2024-05-13",
            "openai/gpt-3.5-turbo", "openai/gpt-3.5-turbo-completions",
            "openai/gpt-4", "openai/gpt-4-0613-completions", "openai/gpt-4-completions",
            "openai/gpt-4-1106-preview", "openai/gpt-4-turbo-2024-04-09",
            "openai/gpt-4-turbo-completions", "openai/gpt-4.1-nano-2025-04-14",
            "openai/gpt-image-1", "openai/ft-o4-mini-2025-04-16",
        }),
        upstream_ids=frozenset({
            "gpt-3.5-turbo-0125", "gpt-4-0613", "gpt-4-turbo", "gpt-4.1-nano",
            "gpt-4o-2024-05-13", "openai/gpt-4o-2024-05-13",
            "gpt-3.5-turbo", "gpt-3.5-turbo-completions",
            "gpt-4", "gpt-4-0613-completions", "gpt-4-completions",
            "gpt-4-1106-preview", "gpt-4-turbo-2024-04-09", "gpt-4-turbo-completions",
            "gpt-4.1-nano-2025-04-14", "gpt-image-1", "ft-o4-mini-2025-04-16",
        }),
        effective_at=OPENAI_OCTOBER_23_RETIREMENT_AT,
    ),
    # The same notice shuts down o1-2024-12-17, o1-pro-2025-03-19,
    # o3-mini-2025-01-31 and o4-mini-2025-04-16. Each is the only snapshot
    # behind its undated alias, so the alias routes stop working with them.
    _Retirement(
        provider="openai",
        model_ids=frozenset({
            "openai/o1", "openai/o1-pro", "openai/o3-mini", "openai/o4-mini",
        }),
        upstream_ids=frozenset({
            "o1", "o1-pro", "o3-mini", "o4-mini",
            "o1-2024-12-17", "o1-pro-2025-03-19", "o3-mini-2025-01-31", "o4-mini-2025-04-16",
        }),
        effective_at=OPENAI_OCTOBER_23_RETIREMENT_AT,
    ),
    # OpenAI's March 24 notice, read late on December 27: the Sora 2 models and
    # the whole Videos API shut down on September 24, with no replacement.
    # https://developers.openai.com/api/docs/deprecations
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/sora-2", "openai/sora-2-pro"}),
        upstream_ids=frozenset({
            "sora-2", "sora-2-pro",
            "sora-2-2025-10-06", "sora-2-2025-12-08", "sora-2-pro-2025-10-06",
        }),
        effective_at=OPENAI_SORA_RETIREMENT_AT,
    ),
    # Google AI Studio's October 8 notice deprecates the Veo 3.1 and Gemini
    # Omni previews in the Gemini API on 2026-10-22 (date only, so 00:00 UTC).
    # Retire only the AI Studio preview routes; Venice's Veo routes stay. The
    # named successor, gemini-omni-1.1-flash, is not in the catalog.
    _Retirement(
        provider="google-ai-studio",
        model_ids=frozenset({"google/veo-3.1", "google/veo-3.1-fast"}),
        upstream_ids=frozenset({
            "veo-3.1-generate-preview", "veo-3.1-fast-generate-preview",
            "veo-3.1-lite-generate-preview", "gemini-omni-flash-preview",
        }),
        effective_at=GOOGLE_AI_STUDIO_VEO_PREVIEW_RETIREMENT_AT,
    ),
    # Google AI Studio's October 10 notice: gemini-3.5-flash "has been
    # deprecated" in the Gemini API and every call is now served by Gemini 3.6
    # Flash. Retire the AI Studio routes from the start of that day (no time
    # given) instead of selling 3.6 weights as 3.5. Vertex, GMI and Atlas
    # Cloud still serve 3.5 Flash and are unaffected.
    _Retirement(
        provider="google-ai-studio",
        model_ids=frozenset({"google/gemini-3.5-flash"}),
        upstream_ids=frozenset({"gemini-3.5-flash"}),
        effective_at=GOOGLE_AI_STUDIO_GEMINI_35_FLASH_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-3.6-flash",),
    ),
    # AI Studio's October 9 notice redirects 3.7 to 3.8. Retire the old
    # identity rather than silently substitute weights. Vertex's distinct
    # retirement date remains January 28, 2027.
    _Retirement(
        provider="google-ai-studio",
        model_ids=frozenset({"google/gemini-3.7-flash"}),
        upstream_ids=frozenset({"gemini-3.7-flash"}),
        effective_at=GOOGLE_AI_STUDIO_GEMINI_37_FLASH_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-3.8-flash",),
    ),
    # Baseten's September 13 notice: September 25 at 17:00 PDT is September
    # 26 at 00:00 UTC. These exact shared Model API ids retire; the distinct
    # DeepSeek V4 Pro 0813 route, dedicated deployments and other providers
    # are not named. Never replace a pinned model with different weights.
    # https://www.baseten.co/resources/changelog/model-api-deprecation-glm-47-kimi-k27-kimi-k26-inkling-inkling-small-deepseek-v4/
    _Retirement(
        provider="baseten",
        model_ids=frozenset({
            "z-ai/glm-4.7",
            "moonshotai/kimi-k2.7-code",
            "moonshotai/kimi-k2.6",
            "thinkingmachines/inkling-1m",
            "thinkingmachines/inkling-small",
            "deepseek/deepseek-v4-pro",
        }),
        upstream_ids=frozenset({
            "zai-org/GLM-4.7",
            "moonshotai/Kimi-K2.7-Code",
            "moonshotai/Kimi-K2.6",
            "thinkingmachines/inkling",
            "thinkingmachines/inkling-small",
            "deepseek-ai/DeepSeek-V4-Pro",
        }),
        effective_at=BASETEN_SEPTEMBER_2026_RETIREMENT_AT,
    ),
    # Baseten's November 25 notice (and its public changelog entry "Model API
    # deprecation notice for December 23rd"): DeepSeek V4.1 Flash, DeepSeek
    # V4.1 Flash Fast, DeepSeek V4 Flash 0731, GLM 5.2 Fast and Nemotron 3
    # Ultra are deprecated at 5pm PT on December 23 (17:00 PST = 2026-12-24
    # 01:00 UTC), after which the ids return errors. Each name is the
    # display_name of exactly one Baseten manifest row; the Fast variants are
    # separate Model API ids, not service tiers. The dated DeepSeek V4.1 Flash
    # 1017 (and 1017 Fast) routes are not named and stay. GLM 5.2 Fast and
    # DeepSeek V4.1 Flash Fast have no other live provider, so they leave the
    # catalog at the cutoff; the rest stay on other providers.
    # https://www.baseten.co/resources/changelog/model-api-deprecations-december-23-2026/
    # Replacements are the changelog's own, quoted only where like-for-like or
    # newer; never substituted.
    _Retirement(
        provider="baseten",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash", "deepseek/deepseek-v4-flash-0731"}),
        upstream_ids=frozenset({
            "deepseek-ai/DeepSeek-V4.1-Flash",
            "deepseek-ai/DeepSeek-V4-Flash-0731",
        }),
        effective_at=BASETEN_DECEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    _Retirement(
        provider="baseten",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash-fast"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4.1-Flash-Fast"}),
        effective_at=BASETEN_DECEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017-fast",),
    ),
    _Retirement(
        provider="baseten",
        model_ids=frozenset({"z-ai/glm-5.2-fast"}),
        upstream_ids=frozenset({"zai-org/GLM-5.2-Fast"}),
        effective_at=BASETEN_DECEMBER_2026_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3-fast",),
    ),
    # The changelog suggests Nemotron 3.5 Super VL (120B) for Nemotron 3 Ultra
    # (550B). A smaller tier is not a like-for-like swap, so none is quoted.
    _Retirement(
        provider="baseten",
        model_ids=frozenset({"nvidia/nemotron-3-ultra-550b-a55b"}),
        upstream_ids=frozenset({"nvidia/NVIDIA-Nemotron-3-Ultra-550B-A55B"}),
        effective_at=BASETEN_DECEMBER_2026_RETIREMENT_AT,
    ),
    # Thinking Machines' Tinker newsletter of 25 November retires Inkling (first
    # generation), GPT-OSS-20b, Nemotron-3-Ultra-550B-A55B-BF16, Qwen3-8B,
    # Qwen3.5-35B-A3B-Base and Qwen3.5-9B-Base "on Dec 14" with no time given,
    # so 00:00 UTC. TrustedRouter routes only Inkling of those through Tinker
    # (its serverless sampler id); the other five have no Tinker route. Inkling
    # Small, Inkling 2 Small and GLM 5.3 are not named and stay. No replacement
    # is quoted: Inkling 2 Small is different weights, not a like-for-like swap.
    # Tinker is Inkling's last live host, so it leaves the catalog at the cutoff.
    _Retirement(
        provider="thinkingmachines",
        model_ids=frozenset({"thinkingmachines/inkling"}),
        upstream_ids=frozenset({"thinkingmachines/Inkling:peft:262144:sampling-nvfp4"}),
        effective_at=THINKINGMACHINES_DECEMBER_14_RETIREMENT_AT,
    ),
    # Venice's September notice replaces deepseek-v4-flash with the separate
    # deepseek-v4-1-flash model on September 15. No time zone was specified;
    # use 00:00 UTC. The notice does not identify the dated or fast variants.
    # Never redirect explicit V4 requests to different V4.1 weights.
    _Retirement(
        provider="venice",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek-v4-flash"}),
        effective_at=VENICE_DEEPSEEK_V4_FLASH_RETIREMENT_AT,
    ),
    # The first-party rolling aliases cease to identify these exact weights.
    # Retire only the dated leaves, not the rolling aliases or other providers.
    # Published combo versions stay frozen; never replace their Pro with Flash.
    _Retirement(
        provider="deepseek",
        model_ids=frozenset({
            "deepseek/deepseek-v4-flash-0731",
        }),
        upstream_ids=frozenset(),
        effective_at=DEEPSEEK_V41_FLASH_EFFECTIVE_AT,
    ),
    _Retirement(
        provider="deepseek",
        model_ids=frozenset({"deepseek/deepseek-v4-pro-0813"}),
        upstream_ids=frozenset(),
        effective_at=DEEPSEEK_V4_PRO_REDIRECT_AT,
    ),
    # Friendli's September 4 notice specifies September 6 00:00 UTC
    # (September 5 17:00 PDT). Only the shared Model API is retiring;
    # dedicated endpoints and equivalent models on other providers survive.
    # Discovery already delisted this route. The clock guard additionally
    # protects stale processes and prevents a later feed from resurrecting it.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"lgai-exaone/k-exaone-2.0-750b-a37b"}),
        upstream_ids=frozenset({"LGAI-EXAONE/K-EXAONE-2.0-750B-A37B"}),
        effective_at=FRIENDLI_K_EXAONE_2_RETIREMENT_AT,
    ),
    # NEAR announced both GLM retirements for 2026-09-11 13:00 UTC. Do not
    # silently substitute the suggested GLM 5.3 Flash: its direct workload
    # requires separate attestation review. Other providers are unaffected.
    _Retirement(
        provider="near-ai",
        model_ids=frozenset({"z-ai/glm-5.1", "z-ai/glm-5.2"}),
        upstream_ids=frozenset({"zai-org/GLM-5.1-FP8", "z-ai/glm-5.2"}),
        effective_at=NEAR_AI_SEPTEMBER_2026_RETIREMENT_AT,
    ),
    # NEAR's separate DeepSeek notice specifies September 17 at 13:00 UTC.
    # Its GLM migration recommendation is not a same-model alias and cannot
    # inherit the retired workload's attestation pins.
    _Retirement(
        provider="near-ai",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4-Flash"}),
        effective_at=NEAR_AI_DEEPSEEK_V4_FLASH_RETIREMENT_AT,
    ),
    # Xiaomi announced that the limited-beta MiMo V2.5 Pro UltraSpeed Model
    # API ends on 2026-09-08 in UTC+08. No exact hour or replacement was
    # provided, so retire conservatively at the start of that local date.
    # This is provider-specific: regular MiMo V2.5 Pro and equivalent models
    # served elsewhere are unaffected.
    _Retirement(
        provider="xiaomi",
        model_ids=frozenset({"xiaomi/mimo-v2.5-pro-ultraspeed"}),
        upstream_ids=frozenset({"mimo-v2.5-pro-ultraspeed"}),
        effective_at=XIAOMI_MIMO_V25_PRO_ULTRASPEED_RETIREMENT_AT,
    ),
    # Xiaomi's October 9 notice: from 2026-10-14 18:00 UTC+8 its API serves
    # MiMo V2.6 weights (billed at V2.6 rates) for the V2.5 ids, and from
    # October 21 10:00 UTC+8 the ids error. Retire at the substitution, not
    # the hard shutoff: a pinned V2.5 request must never get V2.6. Only
    # Xiaomi's direct routes; DeepInfra and other hosts keep their V2.5.
    _Retirement(
        provider="xiaomi",
        model_ids=frozenset({"xiaomi/mimo-v2.5-pro"}),
        upstream_ids=frozenset({"mimo-v2.5-pro"}),
        effective_at=XIAOMI_MIMO_V25_RETIREMENT_AT,
        replacement_model_ids=("xiaomi/mimo-v2.6-pro",),
    ),
    _Retirement(
        provider="xiaomi",
        model_ids=frozenset({"xiaomi/mimo-v2.5"}),
        upstream_ids=frozenset({"mimo-v2.5"}),
        effective_at=XIAOMI_MIMO_V25_RETIREMENT_AT,
        replacement_model_ids=("xiaomi/mimo-v2.6-flash",),
    ),
    # Fireworks announced that these Serverless routes retire on 2026-08-27.
    # The two Kimi retirements apply only to the separately billed Fast
    # routers; standard Kimi K2.6 and Kimi K2.7 Code remain available. The
    # notice did not specify a time zone, so use 00:00 UTC conservatively.
    # Dedicated deployments and equivalent routes on other providers are
    # unaffected.
    _Retirement(
        provider="fireworks",
        model_ids=frozenset(
            {
                "minimax/minimax-m2.7",
                "openai/gpt-oss-20b",
                "moonshotai/kimi-k2.6-fast",
                "moonshotai/kimi-k2.7-code-fast",
                "deepseek/deepseek-v4-pro",
            }
        ),
        upstream_ids=frozenset(
            {
                "accounts/fireworks/models/minimax-m2p7",
                "accounts/fireworks/models/gpt-oss-20b",
                "accounts/fireworks/routers/kimi-k2p6-turbo",
                "accounts/fireworks/routers/kimi-k2p7-code-fast",
                "accounts/fireworks/models/deepseek-v4-pro",
            }
        ),
        effective_at=FIREWORKS_AUGUST_2026_RETIREMENT_AT,
    ),
    # Fireworks extended Qwen 3.7 Plus Serverless through 2026-09-04 and
    # named Qwen 3.8 Max as its replacement. Keep this separate from the
    # August cutover so the route is not removed a week early.
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({"qwen/qwen3.7-plus"}),
        upstream_ids=frozenset({"accounts/fireworks/models/qwen3p7-plus"}),
        effective_at=FIREWORKS_QWEN37_RETIREMENT_AT,
    ),
    # Fireworks' September 12 notice retires these shared Serverless routes,
    # including Fast and US-only variants, on September 25. No time zone was
    # given: use 00:00 UTC conservatively. Dedicated deployments are separate
    # products, not these catalog routes. Replacements are distinct models,
    # never aliases that may silently change a caller's requested checkpoint.
    # https://docs.fireworks.ai/updates/changelog#2026-09-12
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({
            "deepseek/deepseek-v4-flash-0731",
            "deepseek/deepseek-v4-pro-0813",
            "deepseek/deepseek-v4-flash-vision-exp",
            "z-ai/glm-5.2",
            "z-ai/glm-5.2-fast",
            "meta-models/muse-glimmer-30b",
            "moonshotai/kimi-k2.6",
            "moonshotai/kimi-k2.7-code",
        }),
        upstream_ids=frozenset({
            "accounts/fireworks/models/deepseek-v4-flash-0731",
            "accounts/fireworks/models/deepseek-v4-pro-0813",
            "accounts/fireworks/models/deepseek-v4-flash-vision-exp",
            "accounts/fireworks/models/glm-5p2",
            "accounts/fireworks/routers/glm-5p2-fast",
            "accounts/fireworks/models/muse-glimmer-30b",
            "accounts/fireworks/models/kimi-k2p6",
            "accounts/fireworks/models/kimi-k2p7-code",
        }),
        effective_at=FIREWORKS_SEPTEMBER_2026_RETIREMENT_AT,
    ),
    # Confidential.ai's December 23 notice: DeepSeek V4.1 Flash 1017 is
    # deprecated on Friday, December 25 and requests to the 1017 ID then stop
    # working; the replacement is DeepSeek V4.1 Flash 1214. No time given, so
    # 00:00 UTC. Retire only Confidential.ai's route; other providers' 1017
    # routes stay. TrustedRouter has no Confidential.ai 1214 route yet (held
    # until the attested gateway and exact-model probes pass), so the
    # replacement is quoted, never substituted.
    _Retirement(
        provider="confidential-ai",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash-1017"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4.1-Flash-1017"}),
        effective_at=CONFIDENTIAL_AI_FLASH_1017_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1214",),
    ),
    # Fireworks' December 23 notice deprecates these serverless models on
    # Tuesday, January 19, 2027 (no time, so 00:00 UTC). Only the exact
    # serverless routes named are retired: the -spot routers and dedicated
    # deployments are separate products, and other providers' routes stay.
    # TrustedRouter does not route "DeepSeek V4.1 Flash US"
    # (accounts/fireworks/routers/deepseek-v4p1-flash-us) through Fireworks.
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({"minimax/minimax-m3"}),
        upstream_ids=frozenset({"accounts/fireworks/models/minimax-m3"}),
        effective_at=FIREWORKS_JANUARY_19_2027_RETIREMENT_AT,
        replacement_model_ids=("minimax/minimax-m3.1-flash", "minimax/minimax-m4"),
    ),
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({"qwen/qwen3.8-max"}),
        upstream_ids=frozenset({"accounts/fireworks/models/qwen3p8-max"}),
        effective_at=FIREWORKS_JANUARY_19_2027_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen4-max",),
    ),
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({"deepseek/deepseek-v4p1-flash"}),
        upstream_ids=frozenset({"accounts/fireworks/models/deepseek-v4p1-flash"}),
        effective_at=FIREWORKS_JANUARY_19_2027_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1214",),
    ),
    # Qwen3 Embedding 8B and Qwen3 Reranker 8B move to on-demand deployments;
    # Ember-1 and Rune leave serverless with no replacement.
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({
            "qwen/qwen3-embedding-8b",
            "fireworks/qwen3-reranker-8b",
            "fireworks/ember-1",
            "fireworks/rune",
        }),
        upstream_ids=frozenset({
            "accounts/fireworks/models/qwen3-embedding-8b",
            "accounts/fireworks/models/qwen3-reranker-8b",
            "accounts/fireworks/models/ember-1",
            "accounts/fireworks/models/rune",
        }),
        effective_at=FIREWORKS_JANUARY_19_2027_RETIREMENT_AT,
    ),
    # Cerebras announced that Qwen 3.8 27B replaces Gemma 4 31B on its
    # Shared Tier on 2026-09-03. The notice did not specify a time zone, so
    # retire the shared route conservatively at 00:00 UTC. Gemma remains
    # available through separately provisioned Cerebras dedicated endpoints;
    # TrustedRouter's prepaid Cerebras route uses the Shared Tier.
    _Retirement(
        provider="cerebras",
        model_ids=frozenset(
            {
                "google/gemma-4-31b-it",
                "cerebras/gemma-4-31b",
            }
        ),
        upstream_ids=frozenset({"gemma-4-31b"}),
        effective_at=CEREBRAS_GEMMA4_SHARED_RETIREMENT_AT,
    ),
    # Nebius announced that these Token Factory Serverless routes retire on
    # 2026-08-31. The notice did not specify a time zone, so use 00:00 UTC as
    # the conservative cutover. Keep this provider-scoped: equivalent model
    # checkpoints remain routable through other providers that still serve
    # them. The announcement did not name replacements.
    _Retirement(
        provider="nebius",
        model_ids=frozenset(
            {
                "nvidia/nemotron-3-ultra-550b-a55b",
                "Qwen/Qwen3-32B",
                "NousResearch/Hermes-4-70B",
                "meta-llama/Llama-3.3-70B-Instruct",
                "Qwen/Qwen2.5-VL-72B-Instruct",
                "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B",
                "MiniMaxAI/MiniMax-M2.5",
                "nvidia/Nemotron-3-Nano-Omni",
                "deepseek/deepseek-v4-flash",
                "nvidia/Cosmos3-Super-Reasoner",
                "Qwen/Qwen3-Next-80B-A3B-Thinking",
                "nvidia/Llama-3_1-Nemotron-Ultra-253B-v1",
            }
        ),
        upstream_ids=frozenset(
            {
                "nvidia/Nemotron-3-Ultra-550b-a55b",
                "Qwen/Qwen3-32B",
                "NousResearch/Hermes-4-70B",
                "meta-llama/Llama-3.3-70B-Instruct",
                "Qwen/Qwen2.5-VL-72B-Instruct",
                "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B",
                "MiniMaxAI/MiniMax-M2.5",
                "nvidia/Nemotron-3-Nano-Omni",
                "deepseek-ai/DeepSeek-V4-Flash",
                "nvidia/Cosmos3-Super-Reasoner",
                "Qwen/Qwen3-Next-80B-A3B-Thinking",
                "nvidia/Llama-3_1-Nemotron-Ultra-253B-v1",
            }
        ),
        effective_at=NEBIUS_AUGUST_2026_RETIREMENT_AT,
    ),
    # Alibaba Cloud Model Studio is consolidating its previously announced
    # retirements at 2026-10-10 00:00 UTC+08. The original DeepSeek V4 Flash
    # preview aliases retire at the same instant in favor of the dated 0731 GA
    # routes. Keep this provider-scoped: the same open-weight models remain
    # routable through other healthy providers. Alibaba explicitly canceled
    # retirement for qwen-vl-ocr, qwen-mt-image, and the named
    # ASR/live-translation routes, so none appear here.
    _Retirement(
        provider="alibaba",
        model_ids=frozenset(
            {
                "deepseek/deepseek-r1",
                "deepseek/deepseek-r1-0528",
                "deepseek/deepseek-r1-distill-qwen-7b",
                "deepseek/deepseek-r1-distill-qwen-14b",
                "deepseek/deepseek-r1-distill-qwen-32b",
                "deepseek/deepseek-v3",
                "deepseek/deepseek-v3.1",
                "deepseek/deepseek-v3.2",
                "deepseek/deepseek-v3.2-exp",
                "deepseek/deepseek-v4-flash",
                "deepseek/deepseek-v4-flash-us",
                "minimax/minimax-m2.1",
                "moonshotai/kimi-k2-instruct",
                "moonshotai/kimi-k2-thinking",
                "qwen/qwen3-8b",
                "qwen/qwen3-14b",
                "qwen/qwen3-30b-a3b",
                "qwen/qwen3-30b-a3b-instruct-2507",
                "qwen/qwen3-30b-a3b-thinking-2507",
                "qwen/qwen3-32b",
                "qwen/qwen3-235b-a22b",
                "qwen/qwen3-235b-a22b-instruct-2507",
                "qwen/qwen3-235b-a22b-thinking-2507",
                "qwen/qwen3-coder-30b-a3b-instruct",
                "qwen/qwen3-coder-480b-a35b-instruct",
                "qwen/qwen3-coder-next",
                "qwen/qwen3-coder-plus",
                "qwen/qwen3-coder-plus-2025-07-22",
                "qwen/qwen3-coder-plus-2025-09-23",
                "qwen/qwen3-max",
                "qwen/qwen3-max-2025-09-23",
                "qwen/qwen3-max-2026-01-23",
                "qwen/qwen3-max-preview",
                "qwen/qwen3-next-80b-a3b-instruct",
                "qwen/qwen3-next-80b-a3b-thinking",
                "qwen/qwen3-vl-8b-instruct",
                "qwen/qwen3-vl-8b-thinking",
                "qwen/qwen3-vl-30b-a3b-instruct",
                "qwen/qwen3-vl-30b-a3b-thinking",
                "qwen/qwen3-vl-32b-instruct",
                "qwen/qwen3-vl-32b-thinking",
                "qwen/qwen3-vl-235b-a22b-instruct",
                "qwen/qwen3-vl-235b-a22b-thinking",
                "qwen/qwen3-vl-flash",
                "qwen/qwen3-vl-flash-2025-10-15",
                "qwen/qwen3-vl-flash-2026-01-22",
                "qwen/qwen3.6-max-preview",
                "qwen/qwen-mt-turbo",
                "z-ai/glm-4.6",
                "z-ai/glm-4.7",
            }
        ),
        upstream_ids=frozenset(
            {
                "deepseek-r1",
                "deepseek-r1-0528",
                "deepseek-r1-distill-qwen-7b",
                "deepseek-r1-distill-qwen-14b",
                "deepseek-r1-distill-qwen-32b",
                "deepseek-v3",
                "deepseek-v3.1",
                "deepseek-v3.2",
                "deepseek-v3.2-exp",
                "deepseek-v4-flash",
                "deepseek-v4-flash-us",
                "MiniMax-M2.1",
                "Moonshot-Kimi-K2-Instruct",
                "kimi-k2-thinking",
                "qwen3-8b",
                "qwen3-14b",
                "qwen3-30b-a3b",
                "qwen3-30b-a3b-instruct-2507",
                "qwen3-30b-a3b-thinking-2507",
                "qwen3-32b",
                "qwen3-235b-a22b",
                "qwen3-235b-a22b-instruct-2507",
                "qwen3-235b-a22b-thinking-2507",
                "qwen3-coder-30b-a3b-instruct",
                "qwen3-coder-480b-a35b-instruct",
                "qwen3-coder-next",
                "qwen3-coder-plus",
                "qwen3-coder-plus-2025-07-22",
                "qwen3-coder-plus-2025-09-23",
                "qwen3-max",
                "qwen3-max-2025-09-23",
                "qwen3-max-2026-01-23",
                "qwen3-max-preview",
                "qwen3-next-80b-a3b-instruct",
                "qwen3-next-80b-a3b-thinking",
                "qwen3-vl-8b-instruct",
                "qwen3-vl-8b-thinking",
                "qwen3-vl-30b-a3b-instruct",
                "qwen3-vl-30b-a3b-thinking",
                "qwen3-vl-32b-instruct",
                "qwen3-vl-32b-thinking",
                "qwen3-vl-235b-a22b-instruct",
                "qwen3-vl-235b-a22b-thinking",
                "qwen3-vl-flash",
                "qwen3-vl-flash-2025-10-15",
                "qwen3-vl-flash-2026-01-22",
                "qwen3.6-max-preview",
                "qwen-mt-turbo",
                "glm-4.6",
                "glm-4.7",
            }
        ),
        effective_at=ALIBABA_OCTOBER_2026_RETIREMENT_AT,
    ),
    # Novita's time-limited free-trial Ling 3.0 Tiny route retired at the
    # provider's exact announced UTC cutover. There is no replacement model.
    _Retirement(
        provider="novita",
        model_ids=frozenset({"inclusionai/ling-3.0-tiny"}),
        upstream_ids=frozenset({"inclusionai/ling-3.0-tiny"}),
        effective_at=NOVITA_LING_30_TINY_RETIREMENT_AT,
    ),
    # DeepInfra announced that its DeepSeek V3.1 Terminus route retires on
    # 2026-08-17 and that subsequent requests will be redirected to DeepSeek
    # V4 Flash 0731. TrustedRouter must not silently substitute a different
    # model, so retire only DeepInfra's endpoint at the conservative 00:00 UTC
    # boundary. Terminus routes on other providers remain eligible.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"deepseek/deepseek-v3.1-terminus"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V3.1-Terminus"}),
        effective_at=DEEPINFRA_TERMINUS_RETIREMENT_AT,
    ),
    # DeepInfra announced that Qwen3-235B-A22B-Thinking-2507 retires on
    # 2026-08-24 and that requests will subsequently redirect to
    # Qwen3.6-35B-A3B. Do not accept that silent model substitution: retire
    # only DeepInfra's old route while preserving the requested checkpoint on
    # other providers. The notice did not specify a time zone, so use 00:00 UTC
    # conservatively. The replacement remains independently routable.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"qwen/qwen3-235b-a22b-thinking-2507"}),
        upstream_ids=frozenset({"Qwen/Qwen3-235B-A22B-Thinking-2507"}),
        effective_at=DEEPINFRA_QWEN3_235B_THINKING_RETIREMENT_AT,
    ),
    # DeepInfra announced that Kimi K2.5 retires on 2026-09-07 and that its
    # API will redirect subsequent requests to Kimi K3. Those are different
    # checkpoints, so TrustedRouter must not accept the provider's silent
    # substitution. Retire only DeepInfra's K2.5 route at 00:00 UTC, the
    # conservative boundary for a notice without a time zone. K2.5 remains
    # eligible through providers that still serve it, and K3 remains an
    # independently selectable model.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"moonshotai/kimi-k2.5"}),
        upstream_ids=frozenset({"moonshotai/Kimi-K2.5"}),
        effective_at=DEEPINFRA_KIMI_K25_RETIREMENT_AT,
    ),
    # These DeepInfra IDs redirect to different checkpoints after September 10.
    # Retire only the announced routes, at conservative 00:00 UTC because the
    # notices omit a time zone. Replacements are separately selectable; do not
    # change pinned model semantics or include the unannounced M2.7 Turbo.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"z-ai/glm-4.7-flash", "z-ai/glm-5", "minimax/minimax-m2.7"}),
        upstream_ids=frozenset({"zai-org/GLM-4.7-Flash", "zai-org/GLM-5", "MiniMaxAI/MiniMax-M2.7"}),
        effective_at=DEEPINFRA_SEPTEMBER_10_RETIREMENT_AT,
    ),
    # DeepInfra redirects MiMo V2.5 to different V2.6 Flash weights on
    # September 29. Use 00:00 UTC conservatively; no time zone was announced.
    # Block canonical and legacy IDs, not Pro or other providers' V2.5 routes.
    # https://deepinfra.com/XiaomiMiMo/MiMo-V2.5
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"xiaomi/mimo-v2.5", "xiaomimimo/mimo-v2.5"}),
        upstream_ids=frozenset({"XiaomiMiMo/MiMo-V2.5"}),
        effective_at=DEEPINFRA_MIMO_V25_RETIREMENT_AT,
    ),
    # DeepInfra's October 6 notice deprecates Ling 3.0 Flash Fin on 2026-10-09
    # and redirects later requests to the different Ling 3.0 Flash VL weights.
    # Use 00:00 UTC conservatively; no time or time zone was announced. Retire
    # only DeepInfra's route; GMI's Fin route and the VL model stay routable.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"inclusionai/ling-3.0-flash-fin"}),
        upstream_ids=frozenset({"inclusionAI/Ling-3.0-flash-Fin"}),
        effective_at=DEEPINFRA_LING_30_FLASH_FIN_RETIREMENT_AT,
        replacement_model_ids=("inclusionai/ling-3.0-flash-vl",),
    ),
    # DeepInfra's October 9 notices deprecate Qwen3 Max and Qwen3 Max Thinking
    # on 2026-10-10 and redirect later requests to the different Qwen3.8 Max
    # weights. Retire DeepInfra's routes at 00:00 UTC (date only) rather than
    # accept the substitution; other providers' routes are unaffected.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"qwen/qwen3-max", "qwen/qwen3-max-thinking"}),
        upstream_ids=frozenset({"Qwen/Qwen3-Max", "Qwen/Qwen3-Max-Thinking"}),
        effective_at=DEEPINFRA_QWEN3_MAX_THINKING_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-max",),
    ),
    # DeepInfra's October 11 notices deprecate Granite 4.2 3B and 30B on
    # 2026-10-18 and redirect later requests to the different Granite 4.2 8B
    # weights. Retire DeepInfra's routes at 00:00 UTC (date only) instead of
    # accepting the substitution; other providers' routes are unaffected.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"ibm-granite/granite-4.2-3b", "ibm-granite/granite-4.2-30b"}),
        upstream_ids=frozenset({"ibm-granite/granite-4.2-3b", "ibm-granite/granite-4.2-30b"}),
        effective_at=DEEPINFRA_GRANITE_42_RETIREMENT_AT,
        replacement_model_ids=("ibm-granite/granite-4.2-8b",),
    ),
    # DeepInfra's October 15 notice deprecates Inkling on 2026-10-22 and
    # redirects later requests to the different Inkling-Small weights. Retire
    # DeepInfra's route at 00:00 UTC (date only) instead of accepting the
    # substitution; other providers' Inkling routes are unaffected.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"thinkingmachines/inkling"}),
        upstream_ids=frozenset({"thinkingmachines/Inkling"}),
        effective_at=DEEPINFRA_INKLING_RETIREMENT_AT,
        replacement_model_ids=("thinkingmachines/inkling-small",),
    ),
    # DeepInfra's October 18 notice deprecates gpt-oss-120b-Turbo on
    # 2026-10-20 and redirects later requests to the standard gpt-oss-120b
    # serving tier. Retire DeepInfra's Turbo route at 00:00 UTC (date only)
    # instead of silently changing its speed and price.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"openai/gpt-oss-120b-turbo"}),
        upstream_ids=frozenset({"openai/gpt-oss-120b-Turbo"}),
        effective_at=DEEPINFRA_GPT_OSS_120B_TURBO_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-oss-120b",),
    ),
    # Decision Models' October 29 notice (re-sent from info@decisionmodels.io)
    # retires the pinned s1-pro-2 and s1-pro-3 ids: available through
    # 30 November, HTTP 410 model_retired from 1 December. s1-pro-3 was
    # extended later, see its date above. The unpinned
    # s1-pro alias moves to mammoth-1 on 5 November and keeps routing, as
    # Joseph decided for unversioned aliases (2026-10-29).
    _Retirement(
        provider="decisionmodelsio",
        model_ids=frozenset({"decisionmodelsio/s1-pro-2"}),
        upstream_ids=frozenset({"s1-pro-2"}),
        effective_at=DECISIONMODELS_PINNED_S1_PRO_RETIREMENT_AT,
        replacement_model_ids=("decisionmodelsio/s1-pro",),
    ),
    _Retirement(
        provider="decisionmodelsio",
        model_ids=frozenset({"decisionmodelsio/s1-pro-3"}),
        upstream_ids=frozenset({"s1-pro-3"}),
        effective_at=DECISIONMODELS_S1_PRO_3_RETIREMENT_AT,
        replacement_model_ids=("decisionmodelsio/s1-pro",),
    ),
    _Retirement(
        provider="decisionmodelsio-eu",
        model_ids=frozenset({"decisionmodelsio-eu/s1-pro-2"}),
        upstream_ids=frozenset({"s1-pro-2"}),
        effective_at=DECISIONMODELS_PINNED_S1_PRO_RETIREMENT_AT,
        replacement_model_ids=("decisionmodelsio-eu/s1-pro",),
    ),
    _Retirement(
        provider="decisionmodelsio-eu",
        model_ids=frozenset({"decisionmodelsio-eu/s1-pro-3"}),
        upstream_ids=frozenset({"s1-pro-3"}),
        effective_at=DECISIONMODELS_S1_PRO_3_RETIREMENT_AT,
        replacement_model_ids=("decisionmodelsio-eu/s1-pro",),
    ),
    # Nebius's October 30 notice retires these Token Factory Serverless models
    # on 9 November 2026 (date-only, so 00:00 UTC). Dedicated endpoints are
    # unaffected; the same weights stay routable through other providers.
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"zai-org/GLM-5.1"}),
        upstream_ids=frozenset({"zai-org/GLM-5.1"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"nvidia/nemotron-3-super-120b-a12b"}),
        upstream_ids=frozenset({"nvidia/nemotron-3-super-120b-a12b"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("nvidia/nemotron-3.5-super-vl",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"deepseek-ai/DeepSeek-V4-Pro"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4-Pro"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4-pro-0813",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"deepseek/deepseek-v4-flash-0731"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4-Flash-0731"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4.1-Flash"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"Qwen/Qwen3.5-397B-A17B"}),
        upstream_ids=frozenset({"Qwen/Qwen3.5-397B-A17B"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"Qwen/Qwen3-235B-A22B-Instruct-2507"}),
        upstream_ids=frozenset({"Qwen/Qwen3-235B-A22B-Instruct-2507"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"moonshotai/Kimi-K2.6"}),
        upstream_ids=frozenset({"moonshotai/Kimi-K2.6"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"moonshotai/Kimi-K2.7-Code"}),
        upstream_ids=frozenset({"moonshotai/Kimi-K2.7-Code"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3",),
    ),
    _Retirement(
        provider="nebius",
        model_ids=frozenset({"openbmb/MiniCPM-V-4_5"}),
        upstream_ids=frozenset({"openbmb/MiniCPM-V-4_5"}),
        effective_at=NEBIUS_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("nvidia/nemotron-3.5-super-vl",),
    ),
    # Anthropic's October 30 reminder: Claude Sonnet 4.5 retires on the native
    # Claude API. Provider-scoped; Azure and other hosts keep serving it.
    _Retirement(
        provider="anthropic",
        model_ids=frozenset({"anthropic/claude-sonnet-4.5"}),
        upstream_ids=frozenset({"claude-sonnet-4-5-20250929", "claude-sonnet-4-5"}),
        effective_at=ANTHROPIC_SONNET_45_RETIREMENT_AT,
        replacement_model_ids=("anthropic/claude-sonnet-5.5",),
    ),
    # Anthropic's December 22 reminder: Claude Opus 4.5 retires on the Claude
    # API, Claude Platform on AWS and Claude Models on Google Cloud (Anthropic
    # managed); recommended replacement Claude Opus 5.6, or Opus 5.5 where the
    # 5.6 data-retention requirement can't be met. Provider-scoped to the
    # native route; Google's Vertex AI route and resellers are not covered.
    _Retirement(
        provider="anthropic",
        model_ids=frozenset({"anthropic/claude-opus-4.5"}),
        upstream_ids=frozenset({"claude-opus-4-5-20251101", "claude-opus-4-5"}),
        effective_at=ANTHROPIC_OPUS_45_RETIREMENT_AT,
        replacement_model_ids=("anthropic/claude-opus-5.6", "anthropic/claude-opus-5.5"),
    ),
    # Mistral's October 30 notice retires Mistral Medium 3.5 from the
    # serverless API on 30 April 2027 (date-only, so 00:00 UTC); recommended
    # replacement Mistral Large 4.
    _Retirement(
        provider="mistral",
        model_ids=frozenset({"mistralai/mistral-medium-3-5"}),
        upstream_ids=frozenset({"mistral-medium-3.5", "mistral-medium-3-5"}),
        effective_at=MISTRAL_MEDIUM_35_RETIREMENT_AT,
        replacement_model_ids=("mistralai/mistral-large-4",),
    ),
    # Mistral's deprecated-models table (https://docs.mistral.ai/models, checked
    # 2026-11-07) retires voxtral-mini-tts-2603 on 4/30/2027 and names Voxtral
    # TTS 3 (voxtral-mini-tts-3-0) as its successor. TrustedRouter does not list
    # that model, so no replacement is quoted; Tinfoil's open-weight Voxtral
    # 4B TTS route is a different model and is unaffected.
    _Retirement(
        provider="mistral",
        model_ids=frozenset({"mistralai/voxtral-mini-tts-2603"}),
        upstream_ids=frozenset({"voxtral-mini-tts-2603"}),
        effective_at=MISTRAL_VOXTRAL_TTS_2603_RETIREMENT_AT,
    ),
    # Mistral's deprecated-models table (https://docs.mistral.ai/models, listed
    # since at least 2026-11-07, re-checked 2026-11-28) retires Mistral Large 3
    # (mistral-large-2512) on Apr 30, 2027 and names Mistral Large 4 as the
    # alternative. Only Mistral's own routes (prepaid and BYOK) retire; Amazon
    # Bedrock's mistralai/mistral-large-2512 route is unaffected.
    _Retirement(
        provider="mistral",
        model_ids=frozenset({"mistralai/mistral-large-2512"}),
        upstream_ids=frozenset({"mistral-large-2512"}),
        effective_at=MISTRAL_LARGE_2512_RETIREMENT_AT,
        replacement_model_ids=("mistralai/mistral-large-4",),
    ),
    # The same table retires Voxtral Mini Transcribe 2 (voxtral-mini-2602, alias
    # voxtral-mini-latest) on Apr 30, 2027 and names Voxtral Mini Transcribe 3
    # as its successor. TrustedRouter does not list that model, so no
    # replacement is quoted. Mistral is this model's only host. The pricing
    # guard in scripts/pricing/transcription.py checks the same date.
    _Retirement(
        provider="mistral",
        model_ids=frozenset({"mistralai/voxtral-mini-2602"}),
        upstream_ids=frozenset({"voxtral-mini-2602"}),
        effective_at=MISTRAL_VOXTRAL_MINI_2602_RETIREMENT_AT,
    ),
    # AI Studio's November 2 notice redirects gemini-2.5-flash to
    # gemini-3.5-flash-lite on 1 December 2026. Retire the old identity rather
    # than silently substitute weights; Vertex is a separate notice.
    _Retirement(
        provider="google-ai-studio",
        model_ids=frozenset({"google/gemini-2.5-flash"}),
        upstream_ids=frozenset({"gemini-2.5-flash"}),
        effective_at=GOOGLE_AI_STUDIO_GEMINI_25_FLASH_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-3.5-flash-lite",),
    ),
    # AI Studio's December 1 notice deprecates gemini-4-argon on 15 December
    # 2026 (date only, so 00:00 UTC). After that it is no longer a standalone
    # model in the Gemini API or AI Studio: requests to the old id redirect to
    # gemini-4-carbon and bill at Carbon rates, so a TR route claiming Argon
    # would serve Carbon. Retire the old identity and quote the redirect
    # target. Vertex's model versions page still lists gemini-4-argon with
    # retirement "October 13, 2027 or later", so Vertex keeps serving, as do
    # Atlas Cloud, GMI and ZRO.
    _Retirement(
        provider="google-ai-studio",
        model_ids=frozenset({"google/gemini-4-argon"}),
        upstream_ids=frozenset({"gemini-4-argon"}),
        effective_at=GOOGLE_AI_STUDIO_GEMINI_4_ARGON_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-4-carbon",),
    ),
    # Lyceum's November 3 notice answers moonshotai/kimi-k2.7-code with
    # moonshotai/kimi-k3 (at K3 prices) from 4 November 2026. Retire the old
    # identity rather than silently substitute weights and pricing.
    _Retirement(
        provider="lyceum",
        model_ids=frozenset({"moonshotai/kimi-k2.7-code"}),
        upstream_ids=frozenset({"moonshotai/kimi-k2.7-code"}),
        effective_at=LYCEUM_KIMI_K27_CODE_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3",),
    ),
    # Friendli's November 5 notice removes zai-org/GLM-5.1 from its Model
    # APIs at 00:00 UTC on 20 November 2026; GLM-5.3 is the recommended
    # replacement. Dedicated endpoints are unaffected.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"z-ai/glm-5.1"}),
        upstream_ids=frozenset({"zai-org/GLM-5.1"}),
        effective_at=FRIENDLI_GLM_51_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    # Friendli's December 6 notice ends GLM-5.2 on its Model APIs at 00:00 UTC
    # on 28 December 2026. Dedicated endpoints are unaffected. Other hosts'
    # z-ai/glm-5.2 routes stay.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"z-ai/glm-5.2"}),
        upstream_ids=frozenset({"zai-org/GLM-5.2"}),
        effective_at=FRIENDLI_GLM_52_RETIREMENT_AT,
    ),
    # Tinfoil's November 5 notice replaces kimi-k3 with kimi-k3-1-pro and
    # deprecates kimi-k3 on 12 November 2026 (date only, so 00:00 UTC).
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"moonshotai/kimi-k3"}),
        upstream_ids=frozenset({"kimi-k3"}),
        effective_at=TINFOIL_KIMI_K3_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3.1-pro",),
    ),
    # Cloudflare's November 6 notice deprecates these Workers AI LLMs on
    # 20 November 2026 (date only, so 00:00 UTC). Replacements follow its
    # guidance: GLM-5.3 / DeepSeek V4.1 Flash for frontier use, Qwen3.8-27B
    # and Gemma 4 26B for smaller models.
    _Retirement(
        provider="cloudflare-workers-ai",
        model_ids=frozenset({"nvidia/nemotron-3-120b-a12b", "moonshotai/kimi-k2.6", "moonshotai/kimi-k2.7-code", "z-ai/glm-5.2", "z-ai/glm-5.3-flash"}),
        upstream_ids=frozenset({"@cf/nvidia/nemotron-3-120b-a12b", "@cf/moonshotai/kimi-k2.6", "@cf/moonshotai/kimi-k2.7-code", "@cf/zai-org/glm-5.2", "@cf/zai-org/glm-5.3-flash"}),
        effective_at=CLOUDFLARE_WORKERS_AI_NOV_20_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    _Retirement(
        provider="cloudflare-workers-ai",
        model_ids=frozenset({"deepseek/deepseek-v4-pro-0813", "deepseek/deepseek-v4-flash-0731"}),
        upstream_ids=frozenset({"@cf/deepseek-ai/deepseek-v4-pro-0813", "@cf/deepseek-ai/deepseek-v4-flash-0731"}),
        effective_at=CLOUDFLARE_WORKERS_AI_NOV_20_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    _Retirement(
        provider="cloudflare-workers-ai",
        model_ids=frozenset({"deepseek/deepseek-r1-distill-qwen-32b", "qwen/qwq-32b", "qwen/qwen3-30b-a3b-fp8"}),
        upstream_ids=frozenset({"@cf/deepseek-ai/deepseek-r1-distill-qwen-32b", "@cf/qwen/qwq-32b", "@cf/qwen/qwen3-30b-a3b-fp8"}),
        effective_at=CLOUDFLARE_WORKERS_AI_NOV_20_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    _Retirement(
        provider="cloudflare-workers-ai",
        model_ids=frozenset({"meta-llama/llama-2-7b-chat-hf-lora", "google/gemma-2b-it-lora", "google/gemma-7b-it-lora", "meta-llama/llama-3.1-8b-instruct-fp8", "meta-llama/llama-3.2-1b-instruct", "meta-llama/llama-3.2-3b-instruct"}),
        upstream_ids=frozenset({"@cf/meta-llama/llama-2-7b-chat-hf-lora", "@cf/google/gemma-2b-it-lora", "@cf/google/gemma-7b-it-lora", "@cf/meta/llama-3.1-8b-instruct-fp8", "@cf/meta/llama-3.2-1b-instruct", "@cf/meta/llama-3.2-3b-instruct"}),
        effective_at=CLOUDFLARE_WORKERS_AI_NOV_20_RETIREMENT_AT,
        replacement_model_ids=("google/gemma-4-26b-a4b-it",),
    ),
    # Delisted without a notice: https://api.novita.ai/openai/v1/models,
    # https://inference.tinfoil.sh/v1/models and https://llm.chutes.ai/v1/models
    # no longer list these IDs (checked 2026-11-06 19:00 UTC; the manifests
    # have marked them missing since 2026-10-10 and 2026-11-01). Retire only
    # these providers' routes; replacements are quoted, never substituted.
    _Retirement(
        provider="novita",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4-flash-0731",),
    ),
    _Retirement(
        provider="novita",
        model_ids=frozenset({"qwen/qwen3-235b-a22b-instruct-2507"}),
        upstream_ids=frozenset({"qwen/qwen3-235b-a22b-instruct-2507"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.5-397b-a17b",),
    ),
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"z-ai/glm-5.3-flash"}),
        upstream_ids=frozenset({"glm-5-3-flash"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    _Retirement(
        provider="chutes",
        model_ids=frozenset({"mistralai/mistral-nemo"}),
        upstream_ids=frozenset({"unsloth/Mistral-Nemo-Instruct-2407-TEE"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("google/gemma-4-31b-turbo",),
    ),
    _Retirement(
        provider="chutes",
        model_ids=frozenset({"qwen/qwen3-235b-a22b-thinking-2507"}),
        upstream_ids=frozenset({"Qwen/Qwen3-235B-A22B-Thinking-2507-TEE"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.5-397b-a17b",),
    ),
    _Retirement(
        provider="chutes",
        model_ids=frozenset({"qwen/qwen3-32b"}),
        upstream_ids=frozenset({"Qwen/Qwen3-32B-TEE"}),
        effective_at=NOVEMBER_6_DELISTED_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    # Delisted without a notice: https://api.sambanova.ai/v1/models stopped
    # listing Meta-Llama-3.3-70B-Instruct on 2026-11-17 and
    # https://api.fireworks.ai/inference/v1/models stopped listing
    # gpt-oss-120b on 2026-11-21. Every refresh since, through 2026-11-26
    # 05:28 UTC, has kept the manifest rows dark (delisted-upstream), and the
    # catalog dropped the routes on 2026-11-18 and 2026-11-21 (model_changes),
    # so the cutoff records a loss rather than causing one. Retire
    # only these two providers' routes: both models stay on their other
    # hosts. Neither provider named a successor, so no replacement is quoted.
    # SambaNova headed lev-1.0's chain and Fireworks is third on trev-1.0's;
    # the names kept serving on the hosts that remained. lev-1.0's chain moved
    # to W&B, Parasail and IO Intelligence on 2026-11-28 (catalog_data).
    _Retirement(
        provider="sambanova",
        model_ids=frozenset({"meta-llama/llama-3.3-70b-instruct"}),
        upstream_ids=frozenset({"Meta-Llama-3.3-70B-Instruct"}),
        effective_at=NOVEMBER_26_DELISTED_RETIREMENT_AT,
    ),
    _Retirement(
        provider="fireworks",
        model_ids=frozenset({"openai/gpt-oss-120b"}),
        upstream_ids=frozenset({"accounts/fireworks/models/gpt-oss-120b"}),
        effective_at=NOVEMBER_26_DELISTED_RETIREMENT_AT,
    ),
    # DeepInfra's November 8 notice deprecates inclusionAI/Ling-3.1-flash on
    # 15 November 2026 (date only, so 00:00 UTC) and redirects requests to
    # DeepSeek-V4.1-Flash-1017. Retire the identity rather than substitute.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"inclusionai/ling-3.1-flash"}),
        upstream_ids=frozenset({"inclusionAI/Ling-3.1-flash"}),
        effective_at=DEEPINFRA_LING_31_FLASH_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    # Tencent Cloud's November 9 TokenHub notice decommissions hy4-preview
    # "Starting at 00:00:00 (Beijing Time) on December 7, 2026" (UTC+8, so
    # 2026-12-06 16:00 UTC) and recommends hy4. Retire only Tencent's route;
    # other providers' hy4-preview routes stay.
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"tencent/hy4-preview"}),
        upstream_ids=frozenset({"hy4-preview"}),
        effective_at=TENCENT_HY4_PREVIEW_RETIREMENT_AT,
        replacement_model_ids=("tencent/hy4",),
    ),
    # Atlas Cloud's December 3 notice (news@mail.atlascloud.ai): Hunyuan 4
    # Preview (tencent/hy4-preview) "will be retired on Atlas Cloud on December
    # 6 at 16:00 UTC", after which the id no longer accepts requests; switch to
    # tencent/hy4. Same instant as Tencent's own TokenHub cutover. Retire only
    # Atlas's route; SiliconFlow, GMI and io.net's hy4-preview routes stay.
    _Retirement(
        provider="atlas-cloud",
        model_ids=frozenset({"tencent/hy4-preview"}),
        upstream_ids=frozenset({"tencent/hy4-preview"}),
        effective_at=ATLAS_HY4_PREVIEW_RETIREMENT_AT,
        replacement_model_ids=("tencent/hy4",),
    ),
    # Tencent Cloud's November 30 TokenHub notice decommissions Hy3 (model
    # parameter hy3) from 00:00:00 Beijing Time on December 30, 2026 (UTC+8, so
    # 2026-12-29 16:00 UTC) and recommends Hy4 flash (hy4-flash). Postpaid
    # users with pay-as-you-go enabled for hy4-flash are switched to it
    # silently at hy4-flash's price; retire the identity rather than rely on
    # that substitution. Only Tencent's routes (prepaid and BYOK) retire; other
    # providers' tencent/hy3 routes stay.
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"tencent/hy3"}),
        upstream_ids=frozenset({"hy3"}),
        effective_at=TENCENT_HY3_RETIREMENT_AT,
        replacement_model_ids=("tencent/hy4-flash",),
    ),
    # Tencent Cloud's December 6 TokenHub notices decommission Step 5 Preview
    # (model parameter step-5-preview) from 00:00:00 Beijing Time on January 3,
    # 2027, and kimi-k2.6, kimi-k2.7-code and kimi-k2.7-code-highspeed from
    # 00:00:00 Beijing Time on January 7. Accounts may be switched to the named
    # successors automatically; retire the identities rather than rely on that
    # substitution. Only Tencent's routes retire; other hosts' stay.
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"stepfun/step-5-preview"}),
        upstream_ids=frozenset({"step-5-preview"}),
        effective_at=TENCENT_STEP_5_PREVIEW_RETIREMENT_AT,
        replacement_model_ids=("stepfun/step-5",),
    ),
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"moonshotai/kimi-k2.6", "moonshotai/kimi-k2.7-code"}),
        upstream_ids=frozenset({"kimi-k2.6", "kimi-k2.7-code"}),
        effective_at=TENCENT_KIMI_K2_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k2.8-preview",),
    ),
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"moonshotai/kimi-k2.7-code-highspeed"}),
        upstream_ids=frozenset({"kimi-k2.7-code-highspeed"}),
        effective_at=TENCENT_KIMI_K2_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3.1-pro-highspeed",),
    ),
    # Tencent Cloud's December 21 TokenHub notice decommissions
    # DeepSeek-V4.1-Flash-1017 (deepseek-v4.1-flash-1017) and
    # DeepSeek-V4.1-Flash (deepseek-v4.1-flash) from 00:00:00 Beijing Time on
    # January 22, 2027 (UTC+8, so 2027-01-21 16:00 UTC), and names
    # DeepSeek-V4.1-Flash-1214 (deepseek-v4.1-flash-1214) as the latest
    # DeepSeek model. TrustedRouter does not route deepseek-v4.1-flash-1017
    # through Tencent (not in tencent.json; excluded in the Tencent pricing
    # adapter), so only deepseek/deepseek-v4.1-flash needs an entry. Retire
    # only Tencent's routes; other providers' routes stay.
    _Retirement(
        provider="tencent",
        model_ids=frozenset({"deepseek/deepseek-v4.1-flash"}),
        upstream_ids=frozenset({"deepseek-v4.1-flash"}),
        effective_at=TENCENT_DEEPSEEK_V41_FLASH_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1214",),
    ),
    # DeepInfra's November 22 notice: "Model tencent/Hy4-preview is being
    # deprecated on 2026-11-27" (date only, so 00:00 UTC) and requests are then
    # redirected to tencent/Hy4, a different model. Retire the identity rather
    # than substitute; only DeepInfra's route, other hosts' hy4-preview stays.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"tencent/hy4-preview"}),
        upstream_ids=frozenset({"tencent/Hy4-preview"}),
        effective_at=DEEPINFRA_HY4_PREVIEW_RETIREMENT_AT,
        replacement_model_ids=("tencent/hy4",),
    ),
    # DeepInfra's November 23 notice: "Model nvidia/Nemotron-Content-Safety-3.5
    # is being deprecated on 2026-11-30" (date only, so 00:00 UTC, ahead of the
    # 02:35 UTC deprecation time in DeepInfra's public model metadata). No
    # replacement is named. Only DeepInfra's route; NVIDIA NIM's
    # nvidia/nemotron-3.5-content-safety is a separate route and stays.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"nvidia/nemotron-content-safety-3.5"}),
        upstream_ids=frozenset({"nvidia/Nemotron-Content-Safety-3.5"}),
        effective_at=DEEPINFRA_NEMOTRON_CONTENT_SAFETY_35_RETIREMENT_AT,
    ),
    # DeepInfra's November 26 notice: "Model ibm-granite/granite-4.2-8b is being
    # deprecated on 2026-12-03" (date only, so 00:00 UTC). Inference keeps
    # answering after that but is redirected to Qwen/Qwen3.5-9B, a different
    # model, so serving the old id would mislabel it. Retire DeepInfra's route
    # instead of accepting the substitution and quote Qwen3.5 9B, as with the
    # other DeepInfra redirects. W&B's granite-4.2-8b route is unaffected.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"ibm-granite/granite-4.2-8b"}),
        upstream_ids=frozenset({"ibm-granite/granite-4.2-8b"}),
        effective_at=DEEPINFRA_GRANITE_42_8B_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.5-9b",),
    ),
    # DeepInfra's November 30 notices: "Model Sao10K/L3.1-70B-Euryale-v2.2 is
    # being deprecated on 2026-12-01" and the same for
    # Sao10K/L3-8B-Lunaris-v1-Turbo (date only, so 00:00 UTC). Inference keeps
    # answering under the old ids but is redirected to
    # meta-llama/Llama-3.3-70B-Instruct-Turbo and
    # meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo, so a TR route claiming
    # Euryale or Lunaris would serve and bill a Llama model. Retire DeepInfra's
    # routes at the cutover instead of accepting the substitution and quote
    # the redirect targets' DeepInfra routes as replacements. No other
    # provider serves these TR model ids (Novita's sao10k/l31-70b-euryale-v2.2
    # and sao10k/l3-8b-lunaris are separate ids and are untouched).
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"sao10k/l3.1-70b-euryale-v2.2"}),
        upstream_ids=frozenset({"Sao10K/L3.1-70B-Euryale-v2.2"}),
        effective_at=DEEPINFRA_SAO10K_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/llama-3.3-70b-instruct-turbo",),
    ),
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"sao10k/l3-8b-lunaris-v1-turbo"}),
        upstream_ids=frozenset({"Sao10K/L3-8B-Lunaris-v1-Turbo"}),
        effective_at=DEEPINFRA_SAO10K_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/meta-llama-3.1-8b-instruct-turbo",),
    ),
    # DeepInfra's December 1 notice: "Model microsoft/phi-4 is being
    # deprecated on 2026-12-31" (date only, so 00:00 UTC). Inference keeps
    # answering under the old id but is redirected to
    # google/gemma-4-26B-A4B-it, so a TR route claiming Phi-4 would serve and
    # bill Gemma 4. Retire DeepInfra's routes at the cutover instead of
    # accepting the substitution and quote the redirect target's DeepInfra
    # route as the replacement. No other provider serves microsoft/phi-4.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"microsoft/phi-4"}),
        upstream_ids=frozenset({"microsoft/phi-4"}),
        effective_at=DEEPINFRA_PHI_4_RETIREMENT_AT,
        replacement_model_ids=("google/gemma-4-26b-a4b-it",),
    ),
    # DeepInfra's December 8 notices: inclusionAI/Ling-3.0-flash and
    # inclusionAI/Ling-3.0-flash-VL are each "being deprecated on 2026-12-15"
    # (date only, so 00:00 UTC). Inference then keeps answering under the old
    # ids but is redirected to Ling-3.2-flash, a larger model at five times
    # the price, so retire DeepInfra's routes instead of accepting the
    # substitution. Ling-3.2-flash accepts images but has no TR route yet, so
    # no replacement is quoted. Novita's ling-3.0-flash route stays; no other
    # provider routes the VL model.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"inclusionai/ling-3.0-flash", "inclusionai/ling-3.0-flash-vl"}),
        upstream_ids=frozenset({"inclusionAI/Ling-3.0-flash", "inclusionAI/Ling-3.0-flash-VL"}),
        effective_at=DEEPINFRA_LING_30_FLASH_RETIREMENT_AT,
    ),
    # DeepInfra's December 11 notice: inclusionAI/LingSante-3.1-air-VL "will
    # be deprecated on 2027-01-10 at 21:31 UTC. After that date, requests to
    # this model will no longer work." It names no replacement. DeepInfra is
    # the only provider TR routes this model through.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"inclusionai/lingsante-3.1-air-vl"}),
        upstream_ids=frozenset({"inclusionAI/LingSante-3.1-air-VL"}),
        effective_at=DEEPINFRA_LINGSANTE_31_AIR_VL_RETIREMENT_AT,
    ),
    # DeepInfra's notice deprecates nace-ai/drex-max and nace-ai/drex-max-finance;
    # requests after the cutover are redirected to nace-ai/drex-max-v2, a
    # different model. An earlier email said 2027-01-11; DeepInfra's public
    # https://api.deepinfra.com/models/list now marks both deprecated at
    # 2026-12-19 06:27:12Z / 06:27:17Z, so the earlier minute is used. TR must
    # not serve v2 under the old names, so no replacement is quoted. DeepInfra
    # is the only provider routing these decision models.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"nace-ai/drex-max", "nace-ai/drex-max-finance"}),
        upstream_ids=frozenset({"nace-ai/drex-max", "nace-ai/drex-max-finance"}),
        effective_at=DEEPINFRA_DREX_MAX_RETIREMENT_AT,
    ),
    # DeepInfra's December 17 notice: thinkingmachines/Inkling-Small "will be
    # deprecated on 2026-12-24 at 14:22 UTC." Later requests are redirected to
    # Inkling-2-Small, different weights at a different price, so retire
    # DeepInfra's route instead of accepting the substitution and quote the
    # successor. Thinking Machines' own Inkling Small route stays live.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"thinkingmachines/inkling-small"}),
        upstream_ids=frozenset({"thinkingmachines/Inkling-Small"}),
        effective_at=DEEPINFRA_INKLING_SMALL_RETIREMENT_AT,
        replacement_model_ids=("thinkingmachines/inkling-2-small",),
    ),
    # DeepInfra's December 28 notice: inclusionAI/Ling-3.2-flash "will be
    # deprecated on 2027-01-04 at 09:32 UTC." Later requests are redirected to
    # Ling-3.3-flash at the same price. Those are different weights, so retire
    # DeepInfra's route instead of accepting the substitution and quote the
    # successor. No other provider's route changes.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"inclusionai/ling-3.2-flash"}),
        upstream_ids=frozenset({"inclusionAI/Ling-3.2-flash"}),
        effective_at=DEEPINFRA_LING_32_FLASH_RETIREMENT_AT,
        replacement_model_ids=("inclusionai/ling-3.3-flash",),
    ),
    # DeepInfra's December 29 notice: tencent/Hy4-flash "will be deprecated on
    # 2027-01-05 at 02:20 UTC." Later requests are redirected to Hy4.1-flash at
    # a lower price. Those are different weights, so retire DeepInfra's route
    # instead of accepting the substitution and quote the successor. No other
    # provider's Hy4 Flash route changes.
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"tencent/hy4-flash"}),
        upstream_ids=frozenset({"tencent/Hy4-flash"}),
        effective_at=DEEPINFRA_HY4_FLASH_RETIREMENT_AT,
        replacement_model_ids=("tencent/hy4.1-flash",),
    ),
    # Decart's December 2026 changelog (https://docs.platform.decart.ai/changelog)
    # retires Lucy Image 2 (lucy-image-2 and aliases lucy-image-latest,
    # lucy-pro-i2i, lucy_pro_i2i): requests return HTTP 410 Gone, Decart no
    # longer offers an image-editing model, and no replacement is named. Only
    # Decart's image route retires; its video routes (lucy-2.5, lucy-vton-3.5,
    # lucy-restyle-2) stay live.
    _Retirement(
        provider="decart",
        model_ids=frozenset({"decart/lucy-image-2"}),
        upstream_ids=frozenset({"lucy-image-2"}),
        effective_at=DECART_LUCY_IMAGE_2_RETIREMENT_AT,
    ),
    # Tinfoil's December 8 notice deprecates nomic-embed-text on 15 December
    # 2026 (date only, so 00:00 UTC) and points to its qwen-embed-text (Qwen3
    # Embedding 0.6B), which TR routes as qwen/qwen3-embedding-0.6b-tinfoil. No
    # replacement is quoted: vectors from different embedding models are not
    # interchangeable, so moving means re-embedding stored data. No other provider routes
    # nomic-ai/nomic-embed-text; Maple's unroutable nomic row is not affected.
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"nomic-ai/nomic-embed-text"}),
        upstream_ids=frozenset({"nomic-embed-text"}),
        effective_at=TINFOIL_NOMIC_EMBED_TEXT_RETIREMENT_AT,
    ),
    # Boundless's November 24 notices: these 18 models stop serving on
    # Thursday 26 November 2026 at 23:59 UTC. The first notice named eight;
    # the follow-up (21:10 UTC) lists all 18 (13 open, 5 frontier) by
    # Boundless name, mapped here through the Boundless adapter's aliases and
    # each manifest row's title to its upstream_id. Only Boundless's routes;
    # every one of these models stays on other providers.
    # Replacements are Boundless's suggestions where they are a like-for-like
    # or newer model; replacements are quoted, never substituted.
    _Retirement(
        provider="boundless",
        model_ids=frozenset({"moonshotai/kimi-k3"}),
        # After the cutover the API can retain only the short ID from the notice.
        upstream_ids=frozenset({"moonshotai/kimi-k3", "kimi-k3"}),
        effective_at=BOUNDLESS_NOV_26_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3.1-pro",),
    ),
    _Retirement(
        provider="boundless",
        model_ids=frozenset({
            "deepseek/deepseek-v4-flash-0731",
            "deepseek/deepseek-v4.1-flash",
            "qwen/qwen3.6-35b-a3b",
        }),
        upstream_ids=frozenset({
            "deepseek/deepseek-v4-flash-0731",
            "deepseek/deepseek-v4.1-flash",
            "qwen/qwen3.6-35b-a3b",
            "dsv4",
            "deepseek-v4.1-flash",
            "qwen3.6",
        }),
        effective_at=BOUNDLESS_NOV_26_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    # Boundless suggests a Flash model for these full-size models (MiMo-V2.6
    # Flash for MiMo-V2.6 Pro, GLM-5.3 Flash for GLM-5.2 and GLM-5.3, DeepSeek
    # V4.1 Flash 1017 for MiniMax M3). A smaller Flash tier is not a
    # like-for-like swap (the Azure precedent above), so none is quoted; the
    # same model IDs remain routable on other providers.
    _Retirement(
        provider="boundless",
        model_ids=frozenset({
            "xiaomi/mimo-v2.6-pro",
            "z-ai/glm-5.2",
            "z-ai/glm-5.3",
            "minimax/minimax-m3",
        }),
        upstream_ids=frozenset({
            "xiaomi/mimo-v2.6-pro",
            "z-ai/glm-5.2",
            "z-ai/glm-5.3",
            "minimax/minimax-m3",
            "mimo-v2.6-pro",
            "glm-5.2",
            "glm-5.3",
            "minimax-m3",
        }),
        effective_at=BOUNDLESS_NOV_26_RETIREMENT_AT,
    ),
    # The follow-up notice's remaining open models. Boundless's lineup after
    # the cutoff has no NVIDIA, Gemma, MiniMax or gpt-oss model, and its only
    # DeepSeek survivor is a Flash model, which is not a like-for-like swap
    # for V4 Pro, so no replacement is quoted. nemotron3-super is the legacy
    # upstream id of the 120B card; it also retires the delisted
    # nvidia/nemotron-3-super manifest row by upstream id alone (naming that
    # legacy model id here would add it to the public catalog). gemma4-31b is
    # the short id of google/gemma-4-31b-it.
    # openai/gpt-oss-120b also stays under its operator hold in the Boundless
    # pricing adapter until the cutoff (the provider already rejects it).
    _Retirement(
        provider="boundless",
        model_ids=frozenset({
            "deepseek/deepseek-v4-pro-0813",
            "google/gemma-4-31b-it",
            "minimax/minimax-m3.1-flash",
            "nvidia/nemotron-3-super-120b-a12b",
            "openai/gpt-oss-120b",
        }),
        upstream_ids=frozenset({
            "deepseek/deepseek-v4-pro-0813",
            "gemma4-31b",
            "google/gemma-4-31b-it",
            "minimax/minimax-m3.1-flash",
            "nemotron3-super",
            "nvidia/nemotron-3-super-120b-a12b",
            "openai/gpt-oss-120b",
            "deepseek-v4-pro-0813",
        }),
        effective_at=BOUNDLESS_NOV_26_RETIREMENT_AT,
    ),
    # The follow-up notice's frontier models. TrustedRouter does not route
    # them through Boundless (closed weights are maker-only), but Boundless
    # still lists them, so the cutoff keeps a later refresh or rule change
    # from admitting them. No replacement is quoted for an unserved route.
    _Retirement(
        provider="boundless",
        model_ids=frozenset({
            "anthropic/claude-fable-5.1",
            "anthropic/claude-opus-5",
            "openai/gpt-5.6-luna",
            "openai/gpt-5.6-sol",
            "openai/gpt-6-sol",
        }),
        upstream_ids=frozenset({
            "anthropic/claude-fable-5.1",
            "anthropic/claude-opus-5",
            "openai/gpt-5.6-luna",
            "openai/gpt-5.6-sol",
            "openai/gpt-6-sol",
            "claude-fable-5.1",
            "claude-opus-5",
            "gpt-5.6-luna",
            "gpt-5.6-sol",
            "gpt-6-sol",
        }),
        effective_at=BOUNDLESS_NOV_26_RETIREMENT_AT,
    ),
    # Databricks' November 10 Foundation Model retirement notice: "The GLM 5.2
    # model will be retired on February 4th, 2027" (Foundation Model APIs and
    # Batch Inference; date only, so 00:00 UTC) and "GLM 5.3 is the recommended
    # replacement model". Retire only Databricks' route; other providers'
    # glm-5.2 routes stay.
    _Retirement(
        provider="databricks",
        model_ids=frozenset({"z-ai/glm-5.2"}),
        upstream_ids=frozenset({"databricks-glm-5-2"}),
        effective_at=DATABRICKS_GLM_52_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    # Databricks' December 29 Foundation Model retirement notice: "Llama-3-8b will
    # be retired from Databricks Foundation Model APIs Pay-per-token / PT (FMAPI)
    # and Batch Inference (ai_query) on January 31st, 2027", to workspaces that
    # used it in the last 30 days. The only Llama 8B we call there is Llama 3.1
    # 8B, and Databricks already retired Llama 3 8B on February 27, 2026.
    # "Migrate to gpt-oss-20b" is a different model, so it is only quoted. Other
    # providers' Llama 3.1 8B routes stay.
    _Retirement(
        provider="databricks",
        model_ids=frozenset({"meta-llama/llama-3.1-8b-instruct"}),
        upstream_ids=frozenset({"databricks-meta-llama-3-1-8b-instruct"}),
        effective_at=DATABRICKS_LLAMA_31_8B_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-oss-20b",),
    ),
    # OpenAI's November 11 reminder (Gmail thread 1a1c82abbb803be6, subject
    # "Reminder: GPT-5, GPT-5 mini, GPT-5 nano, GPT-5 pro, o3, and o3-pro will
    # shut down on Dec 11"). The email body listed GPT 5.5/5.4 mini/5.4 nano/
    # 5.5 pro instead, a typo: the deprecations page section "2026-06-11: GPT-5
    # and o3 model deprecations" confirms the subject, with "removal from the
    # API on December 11, 2026" (date only, so 00:00 UTC) and these
    # replacements. Retire only OpenAI's direct routes; Azure and other
    # providers' routes stay.
    # https://developers.openai.com/api/docs/deprecations
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/gpt-5", "openai/gpt-5-pro", "openai/o3", "openai/o3-pro"}),
        upstream_ids=frozenset({
            "gpt-5", "gpt-5-pro", "o3", "o3-pro",
            "gpt-5-2025-08-07", "gpt-5-pro-2025-10-06", "o3-2025-04-16", "o3-pro-2025-06-10",
        }),
        effective_at=OPENAI_GPT5_O3_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-5.6-sol",),
    ),
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/gpt-5-mini"}),
        upstream_ids=frozenset({"gpt-5-mini", "gpt-5-mini-2025-08-07"}),
        effective_at=OPENAI_GPT5_O3_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-5.6-terra",),
    ),
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/gpt-5-nano"}),
        upstream_ids=frozenset({"gpt-5-nano", "gpt-5-nano-2025-08-07"}),
        effective_at=OPENAI_GPT5_O3_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-5.6-luna",),
    ),
    # https://developers.openai.com/api/docs/deprecations
    _Retirement(
        provider="openai",
        model_ids=frozenset({
            "openai/gpt-4o-2024-08-06", "openai/gpt-4o-2024-11-20", "openai/gpt-4o-mini-2024-07-18",
            "openai/gpt-4.1-2025-04-14", "openai/gpt-4.1-mini-2025-04-14",
        }),
        upstream_ids=frozenset({
            "gpt-4o-2024-08-06", "gpt-4o-2024-11-20", "gpt-4o-mini-2024-07-18",
            "gpt-4.1-2025-04-14", "gpt-4.1-mini-2025-04-14",
        }),
        effective_at=OPENAI_GPT4O_GPT41_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-6-luna",),
    ),
    # OpenAI's deprecations page section "2026-10-01: GPT-5.3-Codex, GPT-5.1,
    # GPT-5.4-Nano": shutdown "Apr 1, 2027" (date only, so 00:00 UTC) for
    # gpt-5.3-codex -> gpt-6-sol, gpt-5.4-nano and gpt-5.4-nano-2026-03-17 ->
    # gpt-6-luna, and gpt-5.1 and gpt-5.1-2025-11-13 -> gpt-6-sol. No email
    # notice was found; the page is the source. Retire only OpenAI's direct
    # routes; Azure and other providers' routes stay.
    # https://developers.openai.com/api/docs/deprecations
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/gpt-5.3-codex", "openai/gpt-5.1", "openai/gpt-5.1-2025-11-13"}),
        upstream_ids=frozenset({"gpt-5.3-codex", "gpt-5.1", "gpt-5.1-2025-11-13"}),
        effective_at=OPENAI_GPT51_GPT53_CODEX_GPT54_NANO_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-6-sol",),
    ),
    _Retirement(
        provider="openai",
        model_ids=frozenset({"openai/gpt-5.4-nano", "openai/gpt-5.4-nano-2026-03-17"}),
        upstream_ids=frozenset({"gpt-5.4-nano", "gpt-5.4-nano-2026-03-17"}),
        effective_at=OPENAI_GPT51_GPT53_CODEX_GPT54_NANO_RETIREMENT_AT,
        replacement_model_ids=("openai/gpt-6-luna",),
    ),
    # Sail Research's November 12 notice (Gmail thread 1a1d15409596a394)
    # retires openai/gpt-oss-120b on 2026-11-19 (date only; 00:00 UTC
    # conservatively); requests fail after that date. The notice names no
    # replacement and Sail's catalogue (docs.sailresearch.com/models) lists no
    # gpt-oss successor, so none is quoted. Retire only Sail's route; other
    # providers' gpt-oss-120b routes stay.
    _Retirement(
        provider="sail-research",
        model_ids=frozenset({"openai/gpt-oss-120b"}),
        upstream_ids=frozenset({"openai/gpt-oss-120b"}),
        effective_at=SAIL_GPT_OSS_120B_RETIREMENT_AT,
    ),
    # Atlas Cloud's November 13 notice takes
    # minimaxai/minimax-m3 and minimaxai/minimax-m2.7 offline at the end of
    # Friday 2026-11-13 PT (midnight PST = 2026-11-14 08:00 UTC), citing
    # "abnormalities" under investigation, so this may be temporary; drop the
    # entry if Atlas restores them. The notice also names
    # minimaxai/minimax-m3.1-flash, which Atlas's manifest never listed, so
    # there is no route to retire. Its suggested alternatives (DeepSeek, GLM,
    # Kimi) are other model families with no MiniMax successor on Atlas, so
    # none is quoted. Retire only Atlas's routes; other providers' stay.
    _Retirement(
        provider="atlas-cloud",
        model_ids=frozenset({"minimax/minimax-m3", "minimax/minimax-m2.7"}),
        upstream_ids=frozenset({"minimaxai/minimax-m3", "minimaxai/minimax-m2.7"}),
        effective_at=ATLAS_MINIMAX_RETIREMENT_AT,
    ),
    # NVIDIA NIM answers HTTP 410 for meta/llama-guard-4-12b: "has reached its
    # end of life on 2026-11-16T09:00:00Z and is no longer available". The
    # error names no successor, so none is quoted. Retire only NIM's route;
    # the same model stays available from the other providers that serve it.
    _Retirement(
        provider="nvidia-nim",
        model_ids=frozenset({"meta-llama/llama-guard-4-12b"}),
        upstream_ids=frozenset({"meta/llama-guard-4-12b"}),
        effective_at=NVIDIA_NIM_LLAMA_GUARD_4_RETIREMENT_AT,
    ),
    # DigitalOcean's October 29 notices deprecate these Inference models on
    # 2026-11-09 (date only; 00:00 UTC conservatively); requests then 404.
    # Retire only DigitalOcean's routes; other providers' routes stay.
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"meta-llama/llama-4-maverick"}),
        upstream_ids=frozenset({"llama-4-maverick"}),
        effective_at=DIGITALOCEAN_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash",),
    ),
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek-4-flash"}),
        effective_at=DIGITALOCEAN_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"qwen/qwen3.5-397b-a17b"}),
        upstream_ids=frozenset({"qwen3.5-397b-a17b"}),
        effective_at=DIGITALOCEAN_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-max",),
    ),
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"google/gemma-4-31b-it"}),
        upstream_ids=frozenset({"gemma-4-31B-it"}),
        effective_at=DIGITALOCEAN_NOVEMBER_9_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3-flash",),
    ),
    # DigitalOcean's November 18 notices deprecate these Serverless Inference
    # models on 2026-11-23 (date only; 00:00 UTC conservatively); requests then
    # 404 model_not_found. Retire only DigitalOcean's routes; other providers'
    # routes stay. Replacements are DigitalOcean's recommendations.
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"deepseek/deepseek-v4-pro"}),
        upstream_ids=frozenset({"deepseek-v4-pro"}),
        effective_at=DIGITALOCEAN_NOVEMBER_23_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4-pro-0813",),
    ),
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"xiaomi/mimo-v2.5-pro"}),
        upstream_ids=frozenset({"mimo-v2.5-pro"}),
        effective_at=DIGITALOCEAN_NOVEMBER_23_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    _Retirement(
        provider="digitalocean",
        model_ids=frozenset({"deepseek/deepseek-v3.2"}),
        upstream_ids=frozenset({"deepseek-3.2"}),
        effective_at=DIGITALOCEAN_NOVEMBER_23_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    # Together's notice (reminder received October 29) removes Qwen3.8
    # 2.4T-A95B from its serverless API on 2026-11-04 (date only; 00:00 UTC).
    # Retire only Together's route; other providers' routes stay.
    _Retirement(
        provider="together",
        model_ids=frozenset({"qwen/qwen3.8-2.4t-a95b"}),
        upstream_ids=frozenset({"Qwen/Qwen3.8-2.4T-A95B"}),
        effective_at=TOGETHER_QWEN38_24T_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.7-max",),
    ),
    # Together's October 23 notices remove MiniMax M3 and Inkling from its
    # serverless API on 2026-11-06 (date only; 00:00 UTC conservatively).
    # Retire only Together's routes; other providers' routes stay.
    _Retirement(
        provider="together",
        model_ids=frozenset({"minimax/minimax-m3"}),
        upstream_ids=frozenset({"MiniMaxAI/MiniMax-M3"}),
        effective_at=TOGETHER_NOVEMBER_6_RETIREMENT_AT,
        replacement_model_ids=("minimax/minimax-m3.1-flash",),
    ),
    _Retirement(
        provider="together",
        model_ids=frozenset({"thinkingmachines/inkling", "thinkingmachines/inkling-1m"}),
        upstream_ids=frozenset({"thinkingmachines/Inkling"}),
        effective_at=TOGETHER_NOVEMBER_6_RETIREMENT_AT,
        replacement_model_ids=("meta-models/muse-spark-open",),
    ),
    # Together's November 25 notice deprecates openai/gpt-oss-120b on its
    # serverless API "on December 09, 2026" (date only; 00:00 UTC). Retire
    # only Together's route: gpt-oss-120b stays on its many other providers.
    # No replacement is quoted: Together's suggested GLM-5.3-Flash is a
    # different model family, not a like-for-like or newer gpt-oss. Its
    # same-day Inkling notice needs no entry: Together's Inkling route already
    # retired on 2026-11-06 (above) and is no longer in the catalog.
    _Retirement(
        provider="together",
        model_ids=frozenset({"openai/gpt-oss-120b"}),
        upstream_ids=frozenset({"openai/gpt-oss-120b"}),
        effective_at=TOGETHER_DECEMBER_9_RETIREMENT_AT,
    ),
    # DeepInfra's October 28 notice deprecates Step 5 Preview on 2026-11-04
    # and redirects later requests to the different GLM 5.3 Flash model.
    # Retire DeepInfra's route at 00:00 UTC (date only).
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"stepfun-ai/step-5-preview"}),
        upstream_ids=frozenset({"stepfun-ai/Step-5-Preview"}),
        effective_at=DEEPINFRA_STEP_5_PREVIEW_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3-flash",),
    ),
    # DeepInfra's October 27 notice deprecates Llama 3.1 70B Instruct Turbo
    # on 2026-11-03 and redirects later requests to the different Llama 3.3
    # 70B weights. Retire DeepInfra's route at 00:00 UTC (date only).
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"meta-llama/llama-3.1-70b-instruct"}),
        upstream_ids=frozenset({"meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"}),
        effective_at=DEEPINFRA_LLAMA_31_70B_TURBO_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/llama-3.3-70b-instruct",),
    ),
    # Inception's October 26 notice: Mercury 2 and 2.5 stay available until
    # 2026-11-15 (date only; 00:00 UTC conservatively), after which callers
    # are moved to the different Mercury 3 model. Retire instead of accepting
    # the substitution.
    _Retirement(
        provider="inception",
        model_ids=frozenset({"inception/mercury-2"}),
        upstream_ids=frozenset({"mercury-2"}),
        effective_at=INCEPTION_MERCURY_2_RETIREMENT_AT,
        replacement_model_ids=("inception/mercury-3",),
    ),
    _Retirement(
        provider="inception",
        model_ids=frozenset({"inception/mercury-2.5"}),
        upstream_ids=frozenset({"mercury-2.5"}),
        effective_at=INCEPTION_MERCURY_2_RETIREMENT_AT,
        replacement_model_ids=("inception/mercury-3",),
    ),
    # "The Mercury API is winding down": "API requests stop being served" after
    # 28 December 2026. No other host serves Mercury and Inception names no
    # replacement. https://docs.inceptionlabs.ai/support/wind-down.md
    _Retirement(
        provider="inception",
        model_ids=frozenset({"inception/mercury-3"}),
        upstream_ids=frozenset({"mercury-3"}),
        effective_at=INCEPTION_SHUTDOWN_AT,
    ),
    # Telnyx Inference will silently serve K3.1 Pro for K3 requests.
    # Retire the old identity rather than accepting a different checkpoint.
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"moonshotai/kimi-k3"}),
        upstream_ids=frozenset({"moonshotai/Kimi-K3"}),
        effective_at=TELNYX_KIMI_K3_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3.1-pro",),
    ),
    # Telnyx's Inference API notice (reminder received October 26) deprecates
    # these models from 2026-11-02 (date only; 00:00 UTC conservatively);
    # requests then error. Retire only Telnyx's routes. The notice gives two
    # different replacements for Qwen3-235B (GLM 5.3 Flash in its table, Kimi
    # K2.6 in its notes), so that route quotes none.
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"meta-llama/llama-3.1-70b-instruct"}),
        upstream_ids=frozenset({"meta-llama/Meta-Llama-3.1-70B-Instruct"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/llama-3.3-70b-instruct",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"meta-llama/llama-3.1-8b-instruct"}),
        upstream_ids=frozenset({"meta-llama/Meta-Llama-3.1-8B-Instruct"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/llama-3.3-70b-instruct",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"google/gemma-2b-it"}),
        upstream_ids=frozenset({"google/gemma-2b-it"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("meta-llama/llama-3.3-70b-instruct",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"minimax/minimax-m2.7"}),
        upstream_ids=frozenset({"MiniMaxAI/MiniMax-M2.7"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("minimax/minimax-m3",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"moonshotai/kimi-k2.5"}),
        upstream_ids=frozenset({"moonshotai/Kimi-K2.5"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k2.6",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"z-ai/glm-5.1"}),
        upstream_ids=frozenset({"zai-org/GLM-5.1-FP8"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3-flash",),
    ),
    _Retirement(
        provider="telnyx",
        model_ids=frozenset({"qwen/qwen3-235b-a22b"}),
        upstream_ids=frozenset({"Qwen/Qwen3-235B-A22B"}),
        effective_at=TELNYX_NOVEMBER_2_RETIREMENT_AT,
    ),
    # Crusoe's October 23 notice deprecates these serverless models at
    # 2026-10-30 10:00 PT and then routes requests to different replacement
    # models at the replacements' prices. Retire Crusoe's routes instead of
    # accepting the substitution; its "V4 Flash 0731" is the route Crusoe
    # serves as Deepseek-V4-Flash. Other providers' routes stay.
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"deepseek/deepseek-v4-pro"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4-Pro"}),
        effective_at=CRUSOE_OCTOBER_30_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash",),
    ),
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek-ai/Deepseek-V4-Flash"}),
        effective_at=CRUSOE_OCTOBER_30_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash",),
    ),
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"nvidia/nemotron-3-super-120b-a12b"}),
        upstream_ids=frozenset({"nvidia/NVIDIA-Nemotron-3-Super-120B-A12B"}),
        effective_at=CRUSOE_OCTOBER_30_RETIREMENT_AT,
        replacement_model_ids=("nvidia/nemotron-3.5-super-vl",),
    ),
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"nvidia/nemotron-3-nano-omni-reasoning-30b-a3b"}),
        upstream_ids=frozenset({"nvidia/Nemotron-3-Nano-Omni-Reasoning-30B-A3B"}),
        effective_at=CRUSOE_OCTOBER_30_RETIREMENT_AT,
        replacement_model_ids=("nvidia/nemotron-3.5-lightning-30b-a3b",),
    ),
    # DeepInfra's October 22 notice deprecates MythoMax L2 13B on 2026-10-29
    # and redirects later requests to the different L3 8B Lunaris Turbo
    # weights. Retire DeepInfra's route at 00:00 UTC (date only).
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"gryphe/mythomax-l2-13b"}),
        upstream_ids=frozenset({"Gryphe/MythoMax-L2-13b"}),
        effective_at=DEEPINFRA_MYTHOMAX_RETIREMENT_AT,
        replacement_model_ids=("sao10k/l3-8b-lunaris-v1-turbo",),
    ),
    # DeepInfra's October 19 notice deprecates Hermes 3 405B on 2026-11-02
    # and redirects later requests to the different DeepSeek V4.1 Flash
    # weights. Retire DeepInfra's route at 00:00 UTC (date only).
    _Retirement(
        provider="deepinfra",
        model_ids=frozenset({"nousresearch/hermes-3-llama-3.1-405b"}),
        upstream_ids=frozenset({"NousResearch/Hermes-3-Llama-3.1-405B"}),
        effective_at=DEEPINFRA_HERMES_3_405B_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash-1017",),
    ),
    # Arcee's October 22 notice deprecates Trinity Large Thinking on
    # 2026-10-26 (date only; 00:00 UTC conservatively) and lists models that
    # remain available; quote the first one listed, Kimi K3.
    _Retirement(
        provider="arcee",
        model_ids=frozenset({"arcee-ai/trinity-large-thinking"}),
        upstream_ids=frozenset({"trinity-large-thinking"}),
        effective_at=ARCEE_TRINITY_LARGE_THINKING_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3",),
    ),
    # Novita's October 22 notice retires MiMo V2.5 and V2.5 Pro at
    # 2026-10-23 00:00 UTC and recommends the V2.6 Flash and Pro models.
    # Retire only Novita's routes; other providers' V2.5 routes stay.
    _Retirement(
        provider="novita",
        model_ids=frozenset({"xiaomimimo/mimo-v2.5"}),
        upstream_ids=frozenset({"xiaomimimo/mimo-v2.5"}),
        effective_at=NOVITA_MIMO_V25_RETIREMENT_AT,
        replacement_model_ids=("xiaomi/mimo-v2.6-flash",),
    ),
    _Retirement(
        provider="novita",
        model_ids=frozenset({"xiaomimimo/mimo-v2.5-pro"}),
        upstream_ids=frozenset({"xiaomimimo/mimo-v2.5-pro"}),
        effective_at=NOVITA_MIMO_V25_RETIREMENT_AT,
        replacement_model_ids=("xiaomi/mimo-v2.6-pro",),
    ),
    # Novita's November 20 notice retires MiniMax M2.7, M2.7-highspeed and
    # M2.5 at 2026-12-10 00:00 UTC and recommends MiniMax M3.1 Flash; requests
    # to the retired ids then error. Only M2.7 is a routable Novita route
    # (Novita's M2.7-highspeed and M2.5 rows are already delisted upstream).
    # Retire only Novita's route; other providers' M2.7 routes stay.
    _Retirement(
        provider="novita",
        model_ids=frozenset({"minimax/minimax-m2.7"}),
        upstream_ids=frozenset({"minimax/minimax-m2.7"}),
        effective_at=NOVITA_MINIMAX_M27_RETIREMENT_AT,
        replacement_model_ids=("minimax/minimax-m3.1-flash",),
    ),
    # Alibaba Model Studio's October 19 notice decommissions legacy Qwen3.5
    # Plus snapshots and Qwen3.5 397B-A17B at 2027-01-19 10:00 UTC+8 and
    # recommends Qwen3.8 Flash. Retire only Alibaba's routes; other
    # providers' Qwen3.5 routes stay.
    _Retirement(
        provider="alibaba",
        model_ids=frozenset(
            {
                "qwen/qwen3.5-plus",
                "qwen/qwen3.5-plus-2026-02-15",
                "qwen/qwen3.5-plus-2026-04-20",
                "qwen/qwen3.5-397b-a17b",
            }
        ),
        upstream_ids=frozenset(
            {
                "qwen3.5-plus",
                "qwen3.5-plus-2026-02-15",
                "qwen3.5-plus-2026-04-20",
                "qwen3.5-397b-a17b",
            }
        ),
        effective_at=ALIBABA_QWEN35_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-flash",),
    ),
    # Alibaba Model Studio's December 3 notice on the decommissioning of
    # selected legacy models: end of sale 2026-12-30, inference terminated
    # 2027-03-01 (UTC+8), i.e. 2027-02-28 16:00 UTC. One entry per
    # recommended replacement. Retire only Alibaba's routes; other providers'
    # routes for the same models stay. Not encoded: qwen-plus-character and
    # the dated qwen3.6-flash snapshot (not on the notice), and the notice's
    # US-East-only qwen3.6-flash retirement (this provider serves the
    # Frankfurt workspace, and retirements here are not region-scoped).
    _Retirement(
        provider="alibaba",
        model_ids=frozenset(
            {
                "qwen/qwen-flash",
                "qwen/qwen-flash-2025-07-28",
                "qwen/qwen3-coder-flash",
                "qwen/qwen3-coder-flash-2025-07-28",
                "qwen/qwen3.5-122b-a10b",
                "qwen/qwen3.5-35b-a3b",
                "qwen/qwen3.5-flash",
                "qwen/qwen3.5-flash-2026-02-23",
            }
        ),
        upstream_ids=frozenset(
            {
                "qwen-flash",
                "qwen-flash-2025-07-28",
                "qwen3-coder-flash",
                "qwen3-coder-flash-2025-07-28",
                "qwen3.5-122b-a10b",
                "qwen3.5-35b-a3b",
                "qwen3.5-flash",
                "qwen3.5-flash-2026-02-23",
            }
        ),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-flash",),
    ),
    _Retirement(
        provider="alibaba",
        model_ids=frozenset(
            {
                "qwen/qwen-plus",
                "qwen/qwen-plus-2025-12-01",
            }
        ),
        upstream_ids=frozenset(
            {
                "qwen-plus",
                "qwen-plus-2025-12-01",
            }
        ),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.7-plus",),
    ),
    _Retirement(
        provider="alibaba",
        model_ids=frozenset({"qwen/qwen3.5-27b"}),
        upstream_ids=frozenset({"qwen3.5-27b"}),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
        replacement_model_ids=("qwen/qwen3.8-27b",),
    ),
    _Retirement(
        provider="alibaba",
        model_ids=frozenset({"moonshotai/kimi-k2.5"}),
        upstream_ids=frozenset({"kimi-k2.5"}),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
        replacement_model_ids=("moonshotai/kimi-k3.1-pro",),
    ),
    # The notice names no replacement for Qwen3 VL Plus.
    _Retirement(
        provider="alibaba",
        model_ids=frozenset({"qwen/qwen3-vl-plus"}),
        upstream_ids=frozenset({"qwen3-vl-plus"}),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
    ),
    # Wan 2.7 text-to-video falls under the notice's wan2.7-* video family.
    # Its suggested Wan 3.0 video model is not in TrustedRouter's catalog.
    _Retirement(
        provider="alibaba",
        model_ids=frozenset({"alibaba/wan-2.7"}),
        upstream_ids=frozenset({"wan2.7-t2v"}),
        effective_at=ALIBABA_MARCH_2027_RETIREMENT_AT,
    ),
    # Scaleway's October 16 notice: GLM 5.2 reaches end of life on
    # 2026-11-16 and later requests are redirected to the different GLM 5.3
    # weights. Retire Scaleway's route at 00:00 UTC (date only) instead of
    # accepting the substitution; other providers' GLM 5.2 routes stay.
    _Retirement(
        provider="scaleway",
        model_ids=frozenset({"z-ai/glm-5.2"}),
        upstream_ids=frozenset({"glm-5.2"}),
        effective_at=SCALEWAY_GLM_52_RETIREMENT_AT,
        replacement_model_ids=("z-ai/glm-5.3",),
    ),
    # Google Cloud's October 5 notice: Vertex (Gemini Enterprise) requests to
    # Gemini 3.6 Flash fail with 404 from November 19, 2026 and to Gemini 3.7
    # Flash from January 28, 2027. Dates only, so cut over at 00:00 UTC.
    # AI Studio has separate dates; AI Studio, GMI and DeepInfra routes stay.
    _Retirement(
        provider="google-vertex",
        model_ids=frozenset({"google/gemini-3.6-flash"}),
        upstream_ids=frozenset({"gemini-3.6-flash"}),
        effective_at=GOOGLE_VERTEX_GEMINI_36_FLASH_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-3.8-flash", "google/gemini-3.5-flash"),
    ),
    _Retirement(
        provider="google-vertex",
        model_ids=frozenset({"google/gemini-3.7-flash"}),
        upstream_ids=frozenset({"gemini-3.7-flash"}),
        effective_at=GOOGLE_VERTEX_GEMINI_37_FLASH_RETIREMENT_AT,
        replacement_model_ids=("google/gemini-3.8-flash", "google/gemini-3.5-flash"),
    ),
    # Wafer announced that GLM 5.1, GLM 5.2 Fast, and Kimi K3 Fast retire on
    # 2026-08-17. Standard GLM 5.2 replaces both GLM routes, while Kimi K3
    # Standard replaces Kimi K3 Fast.
    # The notice did not specify a time zone, so use 00:00 UTC as the
    # conservative cutover. Other providers serving these models are
    # unaffected.
    _Retirement(
        provider="wafer",
        model_ids=frozenset(
            {
                "z-ai/glm-5.1",
                "z-ai/glm-5.2-fast",
                "moonshotai/kimi-k3-fast",
            }
        ),
        upstream_ids=frozenset(
            {
                "GLM-5.1",
                "GLM-5.2-Fast",
                "glm5.2-fast",
                "kimi-k3-fast",
            }
        ),
        effective_at=WAFER_AUGUST_2026_RETIREMENT_AT,
    ),
    # Wafer's GLM 5.2 retired on 2026-09-05 and is back on Serverless: its model
    # API lists and serves it again (checked 2026-12-29), so it has no entry.
    # Wafer Serverless: September 18 at noon PDT (19:00 UTC). No replacement
    # was announced; preserve K2.6 identity on other providers.
    _Retirement(
        provider="wafer",
        model_ids=frozenset({"moonshotai/kimi-k2.6"}),
        upstream_ids=frozenset({"Kimi-K2.6"}),
        effective_at=WAFER_KIMI_K26_RETIREMENT_AT,
    ),
    # Crusoe announced that Nemotron 3 Ultra retires from its Serverless
    # offering at 2026-07-28 11:00 PT, which is 2026-07-28 18:00 UTC.
    # Other providers serving Nemotron 3 Ultra are unaffected.
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({"nvidia/nemotron-3-ultra-550b"}),
        upstream_ids=frozenset({"nvidia/NVIDIA-Nemotron-3-Ultra-550B"}),
        effective_at=CRUSOE_NEMOTRON_3_ULTRA_RETIREMENT_AT,
    ),
    # Crusoe's Serverless cutoff is September 12 at 21:00 Pacific daylight
    # time (UTC-7), hence September 13 at 04:00 UTC. Match only the announced
    # checkpoints; keep other providers and dedicated deployments untouched.
    # Replacements are migration guidance, never silent routing aliases.
    _Retirement(
        provider="crusoe",
        model_ids=frozenset({
            "z-ai/glm-5.1",
            "z-ai/glm-5.2",
            "deepseek/deepseek-v3-0324",
            "qwen/qwen3-235b-a22b-2507",
            "meta-llama/llama-3.3-70b-instruct",
        }),
        upstream_ids=frozenset({
            "zai/GLM-5.1",
            "zai/GLM-5.2",
            "deepseek-ai/DeepSeek-V3-0324",
            "Qwen/Qwen3-235B-A22B-Instruct-2507",
            "meta-llama/Llama-3.3-70B-Instruct",
        }),
        effective_at=CRUSOE_SEPTEMBER_2026_RETIREMENT_AT,
    ),
    # Baseten announced that these Model API routes become inactive at
    # 2026-07-24 17:00 PT, which is 2026-07-25 00:00 UTC. Dedicated
    # deployments and other providers serving the same checkpoints are
    # unaffected.
    _Retirement(
        provider="baseten",
        model_ids=frozenset(
            {
                "z-ai/glm-5",
                "z-ai/glm-5.1",
                "moonshotai/kimi-k2.5",
                "nvidia/nemotron-120b-a12b",
            }
        ),
        upstream_ids=frozenset(
            {
                "zai-org/GLM-5",
                "zai-org/GLM-5.1",
                "moonshotai/Kimi-K2.5",
                "nvidia/Nemotron-120B-A12B",
            }
        ),
        effective_at=BASETEN_JULY_2026_RETIREMENT_AT,
    ),
    # Tinfoil announced that Kimi K2.6 retires on 2026-08-03 and that Kimi K3
    # is still being prepared. The notice did not specify a time zone, so use
    # 00:00 UTC as the conservative cutover. Other K2.6 providers are
    # unaffected, and Tinfoil K3 must not be advertised until its live model
    # feed publishes the route.
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"moonshotai/kimi-k2.6"}),
        upstream_ids=frozenset({"kimi-k2-6"}),
        effective_at=TINFOIL_KIMI_K26_RETIREMENT_AT,
    ),
    # Tinfoil announced that GLM 5.2 will be replaced by GLM 5.3 on
    # 2026-09-10. The notice did not specify a time zone, so retire the
    # Tinfoil route conservatively at 00:00 UTC. Other GLM 5.2 providers are
    # unaffected. Tinfoil removed GLM 5.2 from its discovery feed early while
    # the route remained callable, so its adapter preserves the committed
    # route until this lifecycle cutoff.
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"z-ai/glm-5.2"}),
        upstream_ids=frozenset({"glm-5-2"}),
        effective_at=TINFOIL_GLM52_RETIREMENT_AT,
    ),
    # The September 15 rejection notice confirms V4 Flash is already retired.
    # V4.1 Flash is a distinct checkpoint: publish it separately, never silently
    # redirect the old model ID or let a stale discovery feed restore this route.
    _Retirement(
        provider="tinfoil",
        model_ids=frozenset({"deepseek/deepseek-v4-flash"}),
        upstream_ids=frozenset({"deepseek-v4-flash"}),
        effective_at=TINFOIL_DEEPSEEK_V4_FLASH_RETIREMENT_AT,
    ),
    # Parasail announced that these three serverless routes retire on
    # 2026-08-04. The notice did not specify a time zone, so use 00:00 UTC as
    # the conservative cutover. Other providers serving the same checkpoints
    # are unaffected.
    _Retirement(
        provider="parasail",
        model_ids=frozenset(
            {
                "z-ai/glm-5",
                "minimax/minimax-m2.5",
                "qwen/qwen3-235b-a22b-2507",
            }
        ),
        upstream_ids=frozenset(
            {
                "zai-org/GLM-5",
                "zai-org/GLM-5-FP8",
                "parasail-glm-5",
                "MiniMaxAI/MiniMax-M2.5",
                "parasail-minimax-m25",
                "Qwen/Qwen3-235B-A22B-Instruct-2507",
                "parasail-qwen3-235b-a22b-instruct-2507",
            }
        ),
        effective_at=PARASAIL_AUGUST_2026_RETIREMENT_AT,
    ),
    # Friendli announced that Qwen3-235B-A22B-Instruct-2507 retires from its
    # serverless Model API at 2026-08-05 00:00 UTC. Dedicated endpoints are
    # unaffected; TrustedRouter uses Friendli's serverless endpoint.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"qwen/qwen3-235b-a22b-2507"}),
        upstream_ids=frozenset({"Qwen/Qwen3-235B-A22B-Instruct-2507"}),
        effective_at=FRIENDLI_QWEN3_235B_RETIREMENT_AT,
    ),
    # Friendli announced that K-EXAONE-236B-A23B retires from its serverless
    # Model API at 2026-08-20 00:00 UTC. Dedicated endpoints are unaffected;
    # TrustedRouter uses Friendli's serverless endpoint.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"lgai-exaone/k-exaone-236b-a23b"}),
        upstream_ids=frozenset({"LGAI-EXAONE/K-EXAONE-236B-A23B"}),
        effective_at=FRIENDLI_K_EXAONE_236B_RETIREMENT_AT,
    ),
    # Friendli announced that MiniMax M2.5 leaves its serverless Model APIs at
    # 2026-10-22 00:00 UTC (17:00 PDT on October 21). Dedicated endpoints are
    # unaffected; TrustedRouter uses the serverless endpoint. No replacement
    # was named, and MiniMax M2.5 routes on other providers stay.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"minimax/minimax-m2.5"}),
        upstream_ids=frozenset({"MiniMaxAI/MiniMax-M2.5"}),
        effective_at=FRIENDLI_MINIMAX_M25_RETIREMENT_AT,
    ),
    # Friendli announced that DeepSeek V3.2 leaves its serverless Model APIs
    # at 2026-10-24 00:00 UTC (17:00 PDT on October 23). Dedicated endpoints
    # are unaffected; TrustedRouter uses the serverless endpoint. No
    # replacement was named, and DeepSeek V3.2 routes on other providers stay.
    _Retirement(
        provider="friendli",
        model_ids=frozenset({"deepseek/deepseek-v3.2"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V3.2"}),
        effective_at=FRIENDLI_DEEPSEEK_V32_RETIREMENT_AT,
    ),
    # Together announced that its serverless MiniMax M2.7 route retires on
    # 2026-07-27 and named MiniMax M3 as the replacement. The announcement did
    # not include a time zone, so use 00:00 UTC as the conservative cutover.
    _Retirement(
        provider="together",
        model_ids=frozenset({"minimax/minimax-m2.7"}),
        upstream_ids=frozenset({"MiniMaxAI/MiniMax-M2.7"}),
        effective_at=TOGETHER_MINIMAX_M27_RETIREMENT_AT,
    ),
    # https://docs.together.ai/docs/deprecations lists September 14, one day
    # earlier than the Gemma email. Use the earlier date at 00:00 UTC, as no
    # time zone is stated. These serverless routes still answered during the
    # transition; a stale STARTED feed must not restore them after retirement.
    # Replacements are recommendations, never cross-model routing aliases.
    _Retirement(
        provider="together",
        model_ids=frozenset({
            "google/gemma-4-31b-it",
            "openai/gpt-oss-20b",
            "thinkingmachines/inkling-small",
            "intfloat/multilingual-e5-large-instruct",
        }),
        upstream_ids=frozenset({
            "google/gemma-4-31B-it",
            "openai/gpt-oss-20b",
            "thinkingmachines/Inkling-Small",
            "intfloat/multilingual-e5-large-instruct",
        }),
        effective_at=TOGETHER_SEPTEMBER_2026_RETIREMENT_AT,
    ),
    # Together's October 8 notices retire these serverless routes on
    # 2026-10-22 (date only, so 00:00 UTC). Other providers keep serving both
    # models; the recommended alternatives are quoted, never substituted.
    _Retirement(
        provider="together",
        model_ids=frozenset({"meta-llama/llama-3.3-70b-instruct"}),
        upstream_ids=frozenset({"meta-llama/Llama-3.3-70B-Instruct-Turbo"}),
        effective_at=TOGETHER_OCTOBER_22_RETIREMENT_AT,
        replacement_model_ids=("meta-models/muse-glimmer-30b",),
    ),
    _Retirement(
        provider="together",
        model_ids=frozenset({"deepseek/deepseek-v4-flash-0731"}),
        upstream_ids=frozenset({"deepseek-ai/DeepSeek-V4-Flash-0731"}),
        effective_at=TOGETHER_OCTOBER_22_RETIREMENT_AT,
        replacement_model_ids=("deepseek/deepseek-v4.1-flash",),
    ),
    _Retirement(
        provider="phala",
        model_ids=frozenset(
            {
                "z-ai/glm-4.7",
                "qwen/qwen3-30b-a3b-instruct-2507",
            }
        ),
        upstream_ids=frozenset(
            {
                "phala/glm-4.7",
                "phala/qwen3-30b-a3b-instruct-2507",
            }
        ),
        effective_at=PHALA_JULY_2026_EFFECTIVE_AT,
    ),
)


def _clock_override_permitted() -> bool:
    return (
        os.environ.get("TR_ENVIRONMENT", "").lower() == "test"
        or "pytest" in sys.modules
        or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    )


def _utc_now() -> datetime:
    override = os.environ.get(LIFECYCLE_CLOCK_OVERRIDE_ENV)
    if override and _clock_override_permitted():
        # A malformed override raises rather than falling back to the wall
        # clock: a run that silently used the real clock would report the
        # very time-bomb coverage it failed to provide.
        return _effective_time(override)
    return datetime.now(UTC)


def latest_scheduled_cutover() -> datetime:
    """The latest effective-dated change this module schedules.

    CI pins the lifecycle clock one day past this so tests that only pass
    before a scheduled cutover fail on the pull request, not at midnight.
    """
    return max(
        DEEPSEEK_V4_PRICING_EFFECTIVE_AT,
        FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT,
        OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT,
        PHALA_JULY_2026_EFFECTIVE_AT,
        SAKANA_NAMAZU_DEC_2026_PRICING_EFFECTIVE_AT,
        *(retirement.effective_at for retirement in _RETIREMENTS),
    )


def provider_catalog_revision() -> tuple[int, str]:
    """Invalidate public projections only at a scheduled change or price period."""
    now = _utc_now()
    cutovers = {
        DEEPSEEK_V4_PRICING_EFFECTIVE_AT,
        DEEPSEEK_WEEKEND_OFF_PEAK_EFFECTIVE_AT,
        FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT,
        OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT,
        PHALA_JULY_2026_EFFECTIVE_AT,
        SAKANA_NAMAZU_DEC_2026_PRICING_EFFECTIVE_AT,
        *(retirement.effective_at for retirement in _RETIREMENTS),
    }
    return sum(now >= cutover for cutover in cutovers), _deepseek_v4_period(now)


def _effective_time(at: datetime | str | None) -> datetime:
    if at is None:
        return _utc_now()
    if isinstance(at, str):
        parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
    else:
        parsed = at
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def provider_model_retired(
    provider_slug: str,
    model_id: str,
    upstream_id: str | None = None,
    *,
    at: datetime | str | None = None,
) -> bool:
    effective_at = _effective_time(at)
    for retirement in _RETIREMENTS:
        if retirement.provider != provider_slug or effective_at < retirement.effective_at:
            continue
        if model_id in retirement.model_ids:
            return True
        if upstream_id is not None and upstream_id in retirement.upstream_ids:
            return True
    return False


def _deepseek_v4_family(provider_slug: str, model_id: str) -> str | None:
    if provider_slug != "deepseek":
        return None
    if model_id in _DEEPSEEK_V4_FLASH_MODEL_IDS:
        return "flash"
    if model_id in {"deepseek/deepseek-v4-pro", "deepseek/deepseek-v4-pro-0813"}:
        return "pro"
    return None


def _deepseek_v4_period(effective_at: datetime) -> str:
    if effective_at < DEEPSEEK_V4_PRICING_EFFECTIVE_AT:
        return "legacy"
    if effective_at >= DEEPSEEK_V41_FLASH_EFFECTIVE_AT and effective_at.weekday() >= 5:
        return "off_peak"
    # DeepSeek's published schedule applies the off-peak rate throughout
    # Saturdays and Sundays in Beijing time from 2026-08-23 onward.
    if (
        DEEPSEEK_WEEKEND_OFF_PEAK_EFFECTIVE_AT <= effective_at < DEEPSEEK_V41_FLASH_EFFECTIVE_AT
        and effective_at.astimezone(_BEIJING_TIME).weekday() >= 5
    ):
        return "off_peak"
    seconds_since_midnight = (
        effective_at.hour * 60 * 60 + effective_at.minute * 60 + effective_at.second
    )
    if any(
        start <= seconds_since_midnight < end
        for start, end in DEEPSEEK_V4_PEAK_WINDOWS_UTC
    ):
        return "peak"
    return "off_peak"


def _deepseek_v41_effective_at(model_id: str) -> datetime:
    return (
        DEEPSEEK_V4_PRO_REDIRECT_AT
        if _deepseek_v4_family("deepseek", model_id) == "pro"
        else DEEPSEEK_V41_FLASH_EFFECTIVE_AT
    )


def _deepseek_prices(model_id: str, effective_at: datetime) -> dict[str, ProviderPrice] | None:
    family = _deepseek_v4_family("deepseek", model_id)
    if family is None:
        return None
    if effective_at >= _deepseek_v41_effective_at(model_id):
        return _DEEPSEEK_V41_FLASH_PRICES
    return _DEEPSEEK_V4_PRICES[family]


def deepseek_off_peak_price(
    model_id: str, *, at: datetime | str | None = None,
) -> ProviderPrice | None:
    """Stable refresh baseline; runtime selects the actual authorization period."""
    effective_at = _effective_time(at)
    prices = _deepseek_prices(model_id, effective_at)
    if prices is None:
        return None
    return prices["legacy" if _deepseek_v4_period(effective_at) == "legacy" else "off_peak"]


def _sakana_namazu_period(effective_at: datetime) -> str:
    return "legacy" if effective_at < SAKANA_NAMAZU_DEC_2026_PRICING_EFFECTIVE_AT else "new"


def _openai_gpt56_sol_period(effective_at: datetime) -> str:
    return (
        "promotion"
        if effective_at < OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT
        else "standard"
    )


def openai_gpt56_sol_pricing_period(at: datetime | str | None = None) -> str:
    """"promotion" or "standard" for GPT-5.6 Sol at ``at`` (default: the
    lifecycle clock). OpenAI's Standard and Fast (Priority) service tiers both
    leave the promotion at OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT."""
    return _openai_gpt56_sol_period(_effective_time(at))


def provider_pricing_schedule(
    provider_slug: str,
    model_id: str,
    *,
    at: datetime | str | None = None,
) -> dict[str, object] | None:
    """Public timing metadata for a provider's variable token pricing."""
    effective_at = _effective_time(at)

    if provider_slug == "alibaba" and model_id == DEEPSEEK_FLASH_1214:
        return {
            "kind": "time_of_day", "timezone": "Asia/Shanghai",
            "current_period": _tencent_period(effective_at),
            "peak_windows": [{"start": "09:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}],
            "weekend_off_peak": {"timezone": "Asia/Shanghai", "days": ["Saturday", "Sunday"]},
            "rate_locked_at": "authorization",
        }

    if provider_slug == "scaledown" and model_id == "scaledown/toolcall":
        return {
            "kind": "limited_time_discount", "timezone": "America/Los_Angeles",
            "starts_at": SCALEDOWN_TOOLCALL_PROMOTION_START_AT.isoformat().replace("+00:00", "Z"),
            "ends_at": SCALEDOWN_TOOLCALL_PROMOTION_END_AT.isoformat().replace("+00:00", "Z"),
            "current_period": "promotion" if _toolcall_promotion(effective_at) else "list",
            "discount_percent": 80, "rate_locked_at": "authorization",
        }

    if provider_slug == "tencent" and model_id == "tencent/hy4":
        return {
            "kind": "limited_time_discount", "timezone": "Asia/Shanghai",
            "starts_at": TENCENT_HY4_PROMOTION_START_AT.isoformat().replace("+00:00", "Z"),
            "ends_at": TENCENT_HY4_PROMOTION_END_AT.isoformat().replace("+00:00", "Z"),
            "current_period": (
                "promotion" if TENCENT_HY4_PROMOTION_START_AT <= effective_at < TENCENT_HY4_PROMOTION_END_AT else "list"
            ),
            "discount_percent": 50, "rate_locked_at": "authorization",
        }

    if provider_slug == "tencent" and model_id in TENCENT_OFF_PEAK_PRICES:
        return {
            "kind": "time_of_day", "timezone": "Asia/Shanghai",
            "current_period": _tencent_period(effective_at), "peak_multiplier": 2,
            "peak_windows": [{"start": "09:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}],
            "weekend_off_peak": {"timezone": "Asia/Shanghai", "days": ["Saturday", "Sunday"]},
            "rate_locked_at": "authorization",
        }

    if (
        provider_slug == "fireworks"
        and model_id == _FIREWORKS_DSV4_FLASH_0731_MODEL_ID
    ):
        return {
            "kind": "fixed_cutover",
            "timezone": "UTC",
            "effective_at": (
                FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT.isoformat().replace(
                    "+00:00", "Z"
                )
            ),
            "current_period": (
                "legacy"
                if effective_at < FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT
                else "new"
            ),
            "rate_locked_at": "authorization",
        }

    if provider_slug == "sakana" and model_id == _SAKANA_NAMAZU_MODEL_ID:
        return {
            "kind": "fixed_cutover",
            "timezone": "Asia/Tokyo",
            "effective_at": SAKANA_NAMAZU_DEC_2026_PRICING_EFFECTIVE_AT.isoformat().replace("+00:00", "Z"),
            "current_period": _sakana_namazu_period(effective_at),
            "rate_locked_at": "authorization",
        }

    if provider_slug == "openai" and model_id == _OPENAI_GPT56_SOL_MODEL_ID:
        return {
            "kind": "fixed_cutover",
            "timezone": "UTC",
            "effective_at": (
                OPENAI_GPT56_SOL_STANDARD_PRICING_EFFECTIVE_AT.isoformat().replace(
                    "+00:00", "Z"
                )
            ),
            "current_period": _openai_gpt56_sol_period(effective_at),
            "rate_locked_at": "authorization",
        }

    if _deepseek_v4_family(provider_slug, model_id) is None:
        return None

    def clock(seconds: int) -> str:
        return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"

    v41_at = _deepseek_v41_effective_at(model_id)
    v41 = effective_at >= v41_at
    utc_weekends = effective_at >= DEEPSEEK_V41_FLASH_EFFECTIVE_AT
    schedule: dict[str, object] = {
        "kind": "time_of_day",
        "timezone": "UTC",
        "effective_at": (
            v41_at if v41 else DEEPSEEK_V4_PRICING_EFFECTIVE_AT
        ).isoformat().replace("+00:00", "Z"),
        "current_period": _deepseek_v4_period(effective_at),
        "peak_multiplier": 2,
        "peak_windows": [
            {"start": clock(start), "end": clock(end)}
            for start, end in DEEPSEEK_V4_PEAK_WINDOWS_UTC
        ],
        "weekend_off_peak": {
            "effective_at": (
                DEEPSEEK_V41_FLASH_EFFECTIVE_AT if utc_weekends else DEEPSEEK_WEEKEND_OFF_PEAK_EFFECTIVE_AT
            ).isoformat().replace("+00:00", "Z"),
            "timezone": "UTC" if utc_weekends else "Asia/Shanghai",
            "days": ["Saturday", "Sunday"],
        },
        # Authorization time, not settlement time, selects the period so a
        # long stream cannot change price midway through the request.
        "rate_locked_at": "authorization",
    }
    if v41 and model_id == "deepseek/deepseek-v4-pro":
        schedule["upstream_redirect"] = {
            "model": "deepseek/deepseek-flash",
            "reason": "DeepSeek replaces Pro with V4.1 Flash until V4.1 Pro launches",
        }
    return schedule


def provider_price_microdollars(
    provider_slug: str,
    model_id: str,
    *,
    at: datetime | str | None = None,
) -> ProviderPrice | None:
    """Return an announced provider cost override, before or after cutover.

    Pinning both sides prevents a provider API from publishing the new price
    early and makes the exact advertised transition deterministic.
    """
    effective_at = _effective_time(at)
    if provider_slug == "alibaba" and model_id == DEEPSEEK_FLASH_1214:
        return ALIBABA_FLASH_1214_PRICES[_tencent_period(effective_at)]
    if provider_slug == "scaledown" and model_id == "scaledown/toolcall":
        return ProviderPrice(0, 0) if _toolcall_promotion(effective_at) else None
    if provider_slug == "tencent" and model_id == "tencent/hy4":
        return (
            TENCENT_HY4_PROMOTION_PRICE
            if TENCENT_HY4_PROMOTION_START_AT <= effective_at < TENCENT_HY4_PROMOTION_END_AT
            else TENCENT_HY4_LIST_PRICE
        )
    if provider_slug == "tencent" and model_id in TENCENT_OFF_PEAK_PRICES:
        price = TENCENT_OFF_PEAK_PRICES[model_id]
        multiplier = 2 if _tencent_period(effective_at) == "peak" else 1
        return ProviderPrice(
            price.prompt_microdollars_per_million_tokens * multiplier,
            price.completion_microdollars_per_million_tokens * multiplier,
            None if price.prompt_cached_microdollars_per_million_tokens is None else price.prompt_cached_microdollars_per_million_tokens * multiplier,
        )
    if provider_slug == "deepseek":
        prices = _deepseek_prices(model_id, effective_at)
        if prices is not None:
            return prices[_deepseek_v4_period(effective_at)]

    if (
        provider_slug == "fireworks"
        and model_id == _FIREWORKS_DSV4_FLASH_0731_MODEL_ID
    ):
        period = (
            "legacy"
            if effective_at < FIREWORKS_DSV4_FLASH_0731_PRICING_EFFECTIVE_AT
            else "new"
        )
        return _FIREWORKS_DSV4_FLASH_0731_PRICES[period]

    if provider_slug == "sakana" and model_id == _SAKANA_NAMAZU_MODEL_ID:
        return _SAKANA_NAMAZU_PRICES[_sakana_namazu_period(effective_at)]

    if provider_slug == "openai" and model_id == _OPENAI_GPT56_SOL_MODEL_ID:
        return _OPENAI_GPT56_SOL_PRICES[_openai_gpt56_sol_period(effective_at)]

    if provider_slug == "phala" and model_id == "qwen/qwen-2.5-7b-instruct":
        if effective_at < PHALA_JULY_2026_EFFECTIVE_AT:
            return ProviderPrice(40_000, 100_000)
        return ProviderPrice(100_000, 200_000)
    return None


def provider_long_context_price(
    provider_slug: str,
    model_id: str,
    *,
    at: datetime | str | None = None,
) -> ProviderLongContextPrice | None:
    """Announced rates above a prompt-size threshold, paired with
    provider_price_microdollars so an override keeps the provider's tiers."""
    effective_at = _effective_time(at)
    if provider_slug == "openai" and model_id == _OPENAI_GPT56_SOL_MODEL_ID:
        return ProviderLongContextPrice(
            above_prompt_tokens=_OPENAI_GPT56_SOL_SHORT_CONTEXT_MAX_PROMPT_TOKENS,
            price=_OPENAI_GPT56_SOL_LONG_CONTEXT_PRICES[
                _openai_gpt56_sol_period(effective_at)
            ],
        )
    return None
