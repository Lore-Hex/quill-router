"""Where the files that the hourly price refresh rewrites are read from.

The refresh (.github/workflows/refresh-prices.yml) commits new prices, model
lists and ranking evidence many times a day. Everything that reads or writes
one of those files goes through DIRECTORY, so that the test suite can read a
catalog of its own (tests/frozen_catalog.py): a provider that changes a price
or drops a model must not fail tests that are about something else.

TR_TEST_CATALOG=frozen selects that copy. It lies in the repository's tests
directory, which no image carries: a server started with the variable does not
start at all, rather than sell at the frozen prices.
"""

from __future__ import annotations

import os
from pathlib import Path

PACKAGED = Path(__file__).resolve().parent / "data"
FROZEN = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "catalog"

# What the refresh rewrites, relative to DIRECTORY.
FILES = (
    "openrouter_snapshot.json",
    "openrouter_reasoning.json",
    "speech_pricing.json",
    "transcription_pricing.json",
    "provider_routing_evidence.json",
    "model_routing_evidence.json",
    "model_changes.jsonl",
    "model_changes_state.json",
    "featherless_directory.json",
)


def directory(selected: str | None) -> Path:
    if selected in (None, "", "live"):
        return PACKAGED
    if selected != "frozen":
        raise RuntimeError(f"TR_TEST_CATALOG is 'live' or 'frozen', not {selected!r}")
    if not (FROZEN / "provider_models").is_dir():
        raise RuntimeError(f"TR_TEST_CATALOG=frozen is for the test suite; {FROZEN} does not exist")
    return FROZEN


DIRECTORY = directory(os.environ.get("TR_TEST_CATALOG"))
PROVIDER_MODELS = DIRECTORY / "provider_models"
