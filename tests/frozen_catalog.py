"""The catalog the test suite reads: a copy that no price refresh touches.

The hourly refresh publishes a snapshot only after CI passes on it. While tests
read the live files, a provider that changed a price or dropped a model failed
tests that were about something else, and held back every provider's prices. So
the suite reads tests/fixtures/catalog (trusted_router/refreshed_data.py), and
what must hold for today's prices is marked `live_catalog`; CI runs those tests
once more on the live files, for every commit.

A change that needs newer rows here, such as a new model with tests of its own,
copies them from the live files, for all providers or for the ones named:

    uv run python -m tests.frozen_catalog --freeze [provider-slug ...]

The snapshot files that all providers share are copied only without a name.
Go parity vectors come from this copy too: when their tests fail after a
freeze, run the generator (scripts/fastpath/*_vectors.py) the failure names.

In CI the live files are churned before the suite runs: every price rises by
half and every other model goes, as if providers had done it. A test that reads
them anyway fails in the pull request that adds it, not in some later refresh.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "src" / "trusted_router" / "data"
FROZEN = ROOT / "tests" / "fixtures" / "catalog"
VARIABLE = "TR_TEST_CATALOG"


def shared_files() -> tuple[str, ...]:
    from trusted_router.refreshed_data import FILES

    return FILES


def freeze(slugs: list[str]) -> None:
    manifests = FROZEN / "provider_models"
    manifests.mkdir(parents=True, exist_ok=True)
    for slug in slugs:
        shutil.copyfile(LIVE / "provider_models" / f"{slug}.json", manifests / f"{slug}.json")
    if slugs:
        return
    for stale in manifests.glob("*.json"):
        stale.unlink()
    for live in (LIVE / "provider_models").glob("*.json"):
        shutil.copyfile(live, manifests / live.name)
    for name in shared_files():
        shutil.copyfile(LIVE / name, FROZEN / name)


def _dearer(value: Any, *, priced: bool = False) -> Any:
    """VALUE with every price in it half as high again."""
    if isinstance(value, dict):
        return {key: _dearer(item, priced=priced or re.search("pric", key) is not None and "scale" not in key)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_dearer(item, priced=priced) for item in value]
    if priced and isinstance(value, int | float) and not isinstance(value, bool):
        return type(value)(value * 1.5)
    if priced and isinstance(value, str) and re.fullmatch(r"\d*\.?\d+", value):
        return f"{float(value) * 1.5:.12f}"
    return value


def churn_live(live: Path = LIVE) -> None:
    """What providers might do between two refreshes, all at once."""
    snapshots = [live / "openrouter_snapshot.json", *(live / "provider_models").glob("*.json")]
    for path in [*snapshots, live / "speech_pricing.json", live / "transcription_pricing.json"]:
        document = _dearer(json.loads(path.read_text()))
        if path in snapshots:
            document["models"] = document["models"][::2]
            document["model_count"] = len(document["models"])
        path.write_text(json.dumps(document, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--freeze", nargs="*", metavar="provider-slug")
    action.add_argument("--churn-live", action="store_true")
    args = parser.parse_args()
    if args.churn_live:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise SystemExit("--churn-live rewrites tracked files: it is for CI's own checkout")
        churn_live()
    else:
        freeze(args.freeze)


if __name__ == "__main__":
    main()
