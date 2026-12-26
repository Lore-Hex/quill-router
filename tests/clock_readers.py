"""Load every module that copies the store's clock before any test fakes it.

Tests replace storage_models.utcnow for a while. A module that says
`from trusted_router.storage_models import utcnow` copies whatever is there when
it first loads, so one that first loaded during such a test kept that test's
time for the rest of the process. The wallet challenges did: each new one was
born expired, and a later test failed whenever the two shared a worker.

conftest.py imports this module, so all of these copy the real clock.
tests/test_clock_readers.py names any that are missing here.
"""

from __future__ import annotations

import sys

from trusted_router import (  # noqa: F401 - loaded for the clock they copy, see above
    storage_gcp,
    storage_gcp_key_shard_admin,
    storage_postgres,
)
from trusted_router.services import activation_reminders  # noqa: F401 - likewise

LOADED_BEFORE_ANY_TEST = frozenset(sys.modules)
