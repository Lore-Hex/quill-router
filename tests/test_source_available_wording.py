"""The gateway and control plane are BUSL-1.1, so our copy must not call them open source."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/trusted_router"
TEMPLATES = PACKAGE / "templates"
OPEN_SOURCE = re.compile(r"open[-\s]+source", re.IGNORECASE)

# How often each file may use the phrase. Everything else must not use it.
ALLOWED = {
    # Other companies' projects, our Apache-2.0 tools, and license terms.
    "src/trusted_router/templates/public/agentrun_docs.html": 1,
    "src/trusted_router/templates/public/evals.html": 1,
    "src/trusted_router/templates/public/gomodel_docs.html": 1,
    "src/trusted_router/templates/public/llm_gateway_pricing.html": 2,
    "src/trusted_router/templates/public/mcp.html": 1,
    "src/trusted_router/templates/public/provider_conformance.html": 1,
    "src/trusted_router/templates/public/provider_marketplace.html": 3,
    "src/trusted_router/templates/public/seo_best_llm_router.html": 1,
    "src/trusted_router/templates/public/seo_litellm_alternative.html": 2,
    "src/trusted_router/templates/public/seo_openrouter_alternative.html": 1,
    "src/trusted_router/templates/public/seo_tinfoil_alternative.html": 1,
    "src/trusted_router/templates/public/terms.html": 2,
    # Paid-ad landing copy, which changes with its experiment. dashboard.py also
    # has a MiniMax M3 question and a LiteLLM comparison.
    "src/trusted_router/dashboard.py": 3,
    "src/trusted_router/templates/public/experiment_openrouter_quickstart.html": 1,
    "src/trusted_router/templates/public/experiment_private_llm_quickstart.html": 1,
}


def test_our_copy_does_not_call_the_busl_router_open_source() -> None:
    paths = [
        ROOT / "README.md",
        PACKAGE / "dashboard.py",
        PACKAGE / "page_headers.py",
        TEMPLATES / "homepage/content.json",
        *(TEMPLATES / "homepage").rglob("*.html"),
        *(TEMPLATES / "public").rglob("*.html"),
    ]
    counts = {
        path.relative_to(ROOT).as_posix(): len(OPEN_SOURCE.findall(path.read_text()))
        for path in paths
    }
    found = {path: count for path, count in counts.items() if count}
    assert found == ALLOWED, "Our gateway and router are source-available (BUSL-1.1)"
