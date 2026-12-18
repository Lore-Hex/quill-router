"""Refresh reviewed scores with: uv run python -m scripts.refresh_epoch_eci.

For new matches, review Epoch's Model, date and benchmarked_models.csv version
against the precise catalog ID. Add model, release and ids to the snapshot,
then rerun. Never match by display name, price tier or family at request time.
"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx

SOURCE = "https://epoch.ai/data/eci_scores.csv"
SNAPSHOT = Path(__file__).resolve().parents[1] / "src/trusted_router/data/epoch_eci.json"


def refresh(data: dict[str, Any], csv_text: str, retrieved: date) -> dict[str, Any]:
    """Require the entire reviewed set before replacing the dated snapshot."""
    reviewed = {item["model"]: item for item in data["scores"]}
    if not reviewed or len(reviewed) != len(data["scores"]):
        raise ValueError("Expected unique reviewed Epoch models")
    seen: set[str] = set()
    scores = []
    for row in csv.DictReader(io.StringIO(csv_text)):
        name = row["Model"]
        if name not in reviewed:
            continue
        match = reviewed[name]
        ids = match["ids"]
        if (row["date"] != match["release"] or not ids or len(set(ids)) != len(ids)
                or seen.intersection(ids)):
            raise ValueError(f"Review Epoch checkpoint and model IDs for {name}")
        seen.update(ids)
        score, low, high = (float(row[k]) for k in ("eci", "eci_ci_low", "eci_ci_high"))
        if not all(map(math.isfinite, (score, low, high))) or not low <= score <= high:
            raise ValueError(f"Invalid Epoch score for {name}")
        scores.append(dict(model=name, release=match["release"], score=score, low=low,
                           high=high, ids=sorted(ids)))
    missing = reviewed.keys() - {item["model"] for item in scores}
    if missing:
        raise ValueError(f"Missing Epoch models: {sorted(missing)}")
    return {**data, "retrieved": retrieved.isoformat(),
            "scores": sorted(scores, key=lambda item: item["model"])}


def serialize(data: dict[str, Any]) -> str:
    # One record per line keeps score and checkpoint changes together in diffs.
    fields = [f"  {json.dumps(key)}: {json.dumps(val)}" for key, val in data.items() if key != "scores"]
    rows = ",\n".join("    " + json.dumps(row) for row in data["scores"])
    return "{\n" + ",\n".join(fields) + ',\n  "scores": [\n' + rows + "\n  ]\n}\n"


if __name__ == "__main__":
    current = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    response = httpx.get(SOURCE, timeout=30)
    response.raise_for_status()
    updated = refresh(current, response.content.decode("utf-8-sig"), datetime.now(UTC).date())
    SNAPSHOT.write_text(serialize(updated), encoding="utf-8")
