"""The gateway and control plane are BUSL-1.1, so our copy must not call them open source."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/trusted_router"
TEMPLATES = PACKAGE / "templates"
OPEN_SOURCE = re.compile(r"open[- ]source", re.IGNORECASE)

# Files where the phrase describes something else: competitors, partner
# projects, our Apache-2.0 tools, or the licenses named in the terms.
OTHER_PROJECTS = {
    "agentrun_docs.html",
    "evals.html",
    "gomodel_docs.html",
    "llm_gateway_pricing.html",
    "mcp.html",
    "provider_conformance.html",
    "provider_marketplace.html",
    "seo_best_llm_router.html",
    "seo_openrouter_alternative.html",
    "terms.html",
}
# Landing pages in a running ad experiment. Change their copy with the experiment.
EXPERIMENTS = {
    "experiment_openrouter_quickstart.html",
    "experiment_private_llm_quickstart.html",
}
OTHER_PROJECT_LINES = (
    "Is MiniMax M3 open source?",
    "LiteLLM's open-source proxy",
    "LiteLLM is a strong open-source control layer",
    "<span>Source code</span><span>Open source</span><span>Source-available (BUSL-1.1)</span>",
)


def test_our_copy_does_not_call_the_busl_router_open_source() -> None:
    paths = [
        ROOT / "README.md",
        PACKAGE / "dashboard.py",
        PACKAGE / "page_headers.py",
        TEMPLATES / "homepage/content.json",
        *(TEMPLATES / "homepage").glob("*.html"),
        *(
            path
            for path in (TEMPLATES / "public").glob("*.html")
            if path.name not in OTHER_PROJECTS | EXPERIMENTS
        ),
    ]
    found = []
    for path in paths:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            for allowed in OTHER_PROJECT_LINES:
                line = line.replace(allowed, "")
            if OPEN_SOURCE.search(line):
                found.append(f"{path.relative_to(ROOT)}:{number}")
    assert not found, f"BUSL-1.1 is source-available, not open source: {found}"
