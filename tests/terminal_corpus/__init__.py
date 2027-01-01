"""Generated request corpora for terminal synthetic-match gates.

Each terminal wire has its own submodule here: `older` covers the older
settle/refund wire (`GatewaySettleRequest`), and `async_v1` covers the
async-v1 settle/refund wire (`async_settle_handler.Input`).
"""

import os

# The suite reads a frozen catalog (tests/frozen_catalog.py), so the scripts here
# that record its answers read it too. One of them, run by hand, used to take the
# live files: an hourly refresh that dropped a model changed what it recorded.
# Python runs this before any module of the package, so before the application.
os.environ.setdefault("TR_TEST_CATALOG", "frozen")
