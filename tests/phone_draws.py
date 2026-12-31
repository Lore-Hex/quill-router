"""The random numbers under a phone's verification codes, fixed for a test.

By chance a random code can be the wrong one that a test sends, equal the code
before it, or stand in its own salt. Only the draw is fixed: ``new_code`` still
makes the code of it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from trusted_router import phone_verification


def fix_draws(monkeypatch: pytest.MonkeyPatch, *numbers: int) -> None:
    left = iter(numbers)

    def randbelow(below: int) -> int:
        assert below == 1_000_000, "a code is drawn from all of six digits"
        return next(left)

    monkeypatch.setattr(phone_verification, "secrets", SimpleNamespace(randbelow=randbelow))
