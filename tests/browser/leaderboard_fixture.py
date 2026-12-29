"""Render production templates with deterministic, metadata-only measurements."""

import json
import sys
from unittest.mock import patch

from trusted_router import dashboard, measured
from trusted_router.config import Settings
from trusted_router.dashboard import public_leaderboard_html
from trusted_router.storage_models import ProviderBenchmarkSample
from trusted_router.synthetic.leaderboard import aggregate_leaderboard


def render() -> str:
    samples = []
    for number in range(61):
        provider = ("deepseek", "mistral", "anthropic")[number % 3]
        for attempt in range(10 if number < 60 else 1):
            samples.append(
                ProviderBenchmarkSample(
                    id=f"fixture-{number}-{attempt}",
                    model=f"demo/model-{number:02d}",
                    provider=provider,
                    provider_name=provider,
                    status="success",
                    usage_type="Credits",
                    streamed=True,
                    first_token_milliseconds=100 + number,
                    created_at="2026-09-05T12:00:00Z",
                )
            )
        for probe in range(1 if number == 60 else 3):
            samples.append(ProviderBenchmarkSample(
                id=f"rate-{number}-{probe}", model=f"demo/model-{number:02d}",
                provider=provider, provider_name=provider, status="success",
                usage_type="Credits", streamed=True, source="synthetic_throughput",
                output_tokens=100 + number, elapsed_milliseconds=1000,
                created_at="2026-09-05T12:00:00Z",
            ))
    samples.append(
        ProviderBenchmarkSample(
            id="fixture-config",
            model="demo/needs-configuration",
            provider="mistral",
            provider_name="mistral",
            status="unsupported",
            error_type="probe_config_error",
            usage_type="Credits",
            streamed=True,
            created_at="2026-09-05T12:00:00Z",
        )
    )
    snapshot = aggregate_leaderboard(
        samples, model_rank_min_samples=10, provider_rank_min_samples=30, rank_min_ttft_samples=3
    )
    snapshot["generated_at"] = "2026-09-05T12:00:00Z"
    snapshot["window"] = "30d"
    return public_leaderboard_html(Settings(environment="test"), snapshot)


def comparisons() -> dict[str, str | None]:
    settings = Settings(environment="test")
    model = "deepseek/deepseek-v4.1-flash-1017"

    def row(host: str, speed: float | None, ttft: int, mid: str = model) -> dict[str, object]:
        return {
            "model": mid, "provider": host, "p50_ttft_ms": ttft, "p95_ttft_ms": ttft + 50,
            "p50_tokens_per_second": speed, "throughput_sample_count": 3 if speed else 0,
            "p50_completion_ms": 3000 - ttft if speed else None, "p95_completion_ms": 3200 if speed else None,
            "p50_completion_output_tokens": 100 if speed else None, "uptime": 0.95,
            "sample_count": 20, "ttft_sample_count": 20, "excluded_count": 0,
        }

    rows = [
        row("lyceum", 100.1, 840), row("wafer", 100.4, 210), row("pearl", None, 1500),
        row("lyceum", 80, 130, "google/gemma-4-31b-it"), row("wafer", 70, 160, "google/gemma-4-31b-it"),
        row("lyceum", 900, 1500, "z-ai/glm-5.3"),
    ]
    with patch.object(measured, "measured_snapshot", return_value={"models": rows, "providers": rows[:1]}):
        return {
            "model": dashboard.public_model_section_html(settings, model, "performance"),
            "provider": dashboard.public_provider_performance_html(settings, "lyceum"),
            "detail": dashboard.public_provider_detail_html(settings, "lyceum"),
        }


if __name__ == "__main__":
    print(json.dumps(comparisons()) if "--comparisons" in sys.argv else render())
