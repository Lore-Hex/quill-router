from __future__ import annotations

import json
from pathlib import Path

import pytest

from trusted_router.provider_choice import projection


@pytest.mark.parametrize("case", json.loads(
    (Path(__file__).resolve().parents[1] / "fastpath" / "testdata" / "provider_choice.json").read_text()
))
def test_provider_choice_shared_contract(case):
    assert projection(case["raw"], case.get("top")) == case["expected"]


@pytest.mark.parametrize("too_large", [["venice"] * 33, "x" * 2049])
def test_provider_choice_never_truncates_to_an_apparent_pin(too_large):
    assert projection({"only": too_large}, None) == {"only": "unrecorded"}
