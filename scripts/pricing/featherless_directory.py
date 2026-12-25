"""Weekly names-only export. Never call inference or alter prices or probe pools."""
from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.pricing.providers import featherless
from trusted_router import refreshed_data
from trusted_router.featherless_listing import listing_rates, valid_native


def collect(api_key: str, registered: set[str]) -> set[str]:
    if not api_key.strip():
        raise ValueError("Missing Featherless inventory credential")
    seen: dict[str, bool] = {}
    expected = 0
    for total, rows in featherless.active_plan_pages(api_key):
        expected = max(total, expected)
        before = len(seen)
        for row in rows:
            name = row.get("id") if isinstance(row, dict) else None
            if not isinstance(name, str) or not name:
                raise ValueError("Missing model ID")
            if type(row.get("available_on_current_plan")) is not bool:
                raise ValueError("Plan eligibility missing from authenticated inventory")
            eligible = (
                row["available_on_current_plan"] and row.get("status", "active") == "active"
                and valid_native(name) and name not in registered
                and listing_rates(row) is not None
            )
            if name in seen and seen[name] != eligible:
                raise ValueError("Conflicting eligibility on overlapping pages")
            seen[name] = eligible
        if len(seen) == before:
            raise ValueError("Repeated inventory page")
    # Pagination can shift slightly during a walk, but a missing page must
    # never turn into a mass removal. Check unique IDs, not returned rows.
    if not expected or abs(len(seen) - expected) * 100 > expected:
        raise ValueError("Incomplete Featherless inventory")
    return {name for name, eligible in seen.items() if eligible}


def refresh(path: Path, manifest: Path, api_key: str, *, write: bool) -> None:
    old = set(json.loads(path.read_text(encoding="utf-8"))["names"])
    registered = {m["upstream_id"] for m in json.loads(manifest.read_text(encoding="utf-8"))["models"]
                  if m.get("upstream_id")}
    if not old or not registered:
        raise ValueError("Missing prior directory or registered routes")
    names = collect(api_key, registered)
    added, removed = len(names - old), len(old - names)
    if (added + removed) * 10 > len(old):
        raise ValueError("More than 10% directory churn; review before publishing")
    print(f"Featherless directory: {len(names)} names, {added} added, {removed} removed")
    if not write:
        return
    snapshot = {
        "as_of": datetime.now(UTC).date().isoformat(),
        "names": sorted(names, key=lambda name: (name.casefold(), name)),
    }
    # A failed write cannot truncate the last good directory.
    with TemporaryDirectory(dir=path.parent) as staging:
        temporary = Path(staging) / path.name
        temporary.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    manifest = featherless.MANIFEST_PATH
    refresh(manifest.parent.parent / "featherless_directory.json", manifest,
            os.environ.get("FEATHERLESS_API_KEY", ""), write=args.write)


if __name__ == "__main__":
    refreshed_data.require_checkout_of(__file__)
    main()
