"""Generate the golden replay digest file for the older-wire terminal corpus.

Run against unmodified production code only when a behavior change is intended:

    .venv/bin/python -m tests.terminal_corpus.generate_golden
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    os.environ["TR_STORAGE_BACKEND"] = "memory"
    os.environ.setdefault("PYTEST_CURRENT_TEST", "generate_golden")

    # Match tests/conftest.py session catalog setup before importing trusted_router.
    import tests.catalog_freshness_freeze  # noqa: F401
    import tests.catalog_vehicles  # noqa: F401
    import tests.lifecycle_freeze  # noqa: F401
    from tests.terminal_corpus import older, older_replay

    cases = older.generate_cases()
    signatures = [older.signature_of(case) for case in cases]
    bundle = older_replay.replay_cases(cases, declared_signatures=signatures)
    payload = older_replay.write_golden(bundle)
    size_bytes = older_replay.GOLDEN_PATH.stat().st_size
    print(
        f"wrote {older_replay.GOLDEN_PATH} "
        f"count={payload['count']} bytes={size_bytes} total_digest={payload['total_digest']}"
    )
    print(f"outcome_counts={payload['outcome_counts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
