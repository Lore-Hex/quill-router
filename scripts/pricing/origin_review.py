"""Keep newly discovered model families within the catalog's origin policy.

The catalog is built at import time. Run capture, hold and verify in separate
processes so each sees the real catalog at that point in the refresh. Never
derive the maker's country from the serving provider or edit MODEL_ORIGINS.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

from trusted_router import refreshed_data
from trusted_router.catalog import MODELS
from trusted_router.catalog_data import MODEL_ORIGIN_REQUIRED_MODEL_COUNT, MODEL_ORIGINS
from trusted_router.catalog_ingest import _INGEST_PATH, _PROVIDER_MODELS_DIR
from trusted_router.provider_contracts import EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL


def catalog_ids() -> set[str]:
    # Match test_model_origins_cover_every_vendor_prefix_with_enough_models:
    # a registered ID counts even before its first priced route appears.
    return set(MODELS) | {model for _, model in EXPLICIT_GATEWAY_REGIONS_BY_PROVIDER_MODEL}


def _safe(value: str) -> str:
    # Discovery IDs are untrusted input to both Actions commands and Markdown.
    return re.sub(r"[^a-zA-Z0-9_./-]", "_", value)[:128]


def review_holds(before: set[str], current: set[str]) -> dict[str, list[str]]:
    families: dict[str, set[str]] = defaultdict(set)
    for model in current:
        prefix, sep, _ = model.partition("/")
        if sep and prefix not in MODEL_ORIGINS:
            families[prefix].add(model)

    holds = {}
    for prefix, ids in sorted(families.items()):
        if len(ids) < MODEL_ORIGIN_REQUIRED_MODEL_COUNT:
            continue
        # Incumbents first, then stable ID order (not provider finish order).
        # Even a brand-new family can publish below the review threshold.
        slots = MODEL_ORIGIN_REQUIRED_MODEL_COUNT - 1 - len(ids & before)
        if slots < 0:
            raise ValueError(f"Origin review required for existing or registered models: {_safe(prefix)}")
        holds[prefix] = sorted(ids - before)[slots:]
    return holds


def hold_additions(path: Path, baseline: Path, held: set[str]) -> None:
    """Omit new rows so rediscovery still runs every new-model check.

    Don't turn this into a sticky routability flag, revive a dark row, or
    roll back a whole provider's fresh prices. Untouched files stay byte exact.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("models", [])
    if not any(row.get("id") in held for row in rows):
        return
    previous = json.loads(baseline.read_text(encoding="utf-8")) if baseline.exists() else {}
    old = {row["id"]: row for row in previous.get("models", []) if row.get("id") in held}
    kept = []
    for row in rows:
        model = row.get("id")
        if model not in held or row.get("routable") is False:
            kept.append(row)
        elif model in old:
            # A renewed canary or an expired hold may have made an old ID
            # public for the first time. Only restore a *disabled* row.
            kept.append(old[model] if old[model].get("routable") is False else row)
    if kept != rows:
        data["models"] = kept
        if "model_count" in data:
            data["model_count"] = len(kept)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def report(holds: dict[str, list[str]]) -> str:
    return "".join(
        f"::warning title=Model origin review::Held {len(ids)} new ID(s) for "
        f"`{_safe(prefix)}` ({', '.join(_safe(model) for model in ids[:5])}). "
        "Review the maker and add a sourced MODEL_ORIGINS row in catalog_data.py; "
        "the next refresh will reconsider these IDs.\n"
        for prefix, ids in holds.items()
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("capture").add_argument("ids", type=Path)
    hold = commands.add_parser("hold")
    hold.add_argument("ids", type=Path)
    hold.add_argument("snapshot", type=Path)
    hold.add_argument("manifests", type=Path)
    hold.add_argument("report", type=Path)
    commands.add_parser("verify")
    args = parser.parse_args()
    current = catalog_ids()
    if args.command == "hold":
        if not args.snapshot.is_file() or not args.manifests.is_dir():
            raise ValueError("Missing pre-refresh pricing files")
        before = json.loads(args.ids.read_text(encoding="utf-8"))
        if not isinstance(before, list) or not before or not all(isinstance(m, str) for m in before):
            raise ValueError("Invalid pre-refresh model IDs")
        holds = review_holds(set(before), current)
        args.report.write_text(report(holds), encoding="utf-8")
        if holds:
            held = {model for models in holds.values() for model in models}
            hold_additions(_INGEST_PATH, args.snapshot, held)
            for path in sorted(_PROVIDER_MODELS_DIR.glob("*.json")):
                hold_additions(path, args.manifests / path.name, held)
    else:
        # Static drift or an ID synthesized outside the JSON inputs cannot
        # be repaired by dropping rows. Fail before publication in either case.
        review_holds(current, current)
        if args.command == "capture":
            args.ids.write_text(json.dumps(sorted(current)), encoding="utf-8")


if __name__ == "__main__":
    refreshed_data.require_checkout_of(__file__)
    main()
