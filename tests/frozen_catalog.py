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

In CI the live files are removed before the suite runs, so a test that reads
them anyway fails in the pull request that adds it.
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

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


def remove_live() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("--remove-live deletes tracked files: it is for CI's own checkout")
    shutil.rmtree(LIVE / "provider_models")
    for name in shared_files():
        (LIVE / name).unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--freeze", nargs="*", metavar="provider-slug")
    action.add_argument("--remove-live", action="store_true")
    args = parser.parse_args()
    if args.remove_live:
        remove_live()
    else:
        freeze(args.freeze)


if __name__ == "__main__":
    main()
