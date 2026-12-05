#!/usr/bin/env python3
"""Validate a synthetic monitor key read from stdin against production state.

The raw key is never accepted on the command line and is never printed.
"""

from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("TR_STORAGE_BACKEND", "spanner-clickhouse")
os.environ.setdefault("TR_GCP_PROJECT_ID", "quill-cloud-proxy")
os.environ.setdefault("TR_SPANNER_INSTANCE_ID", "trusted-router-nam6")
os.environ.setdefault("TR_SPANNER_DATABASE_ID", "trusted-router")

from scripts.provision_synthetic_monitor import validate_synthetic_monitor_key
from trusted_router.config import Settings
from trusted_router.job_exit import run_job
from trusted_router.storage import create_store


def main() -> int:
    raw_key = sys.stdin.read()
    try:
        result = validate_synthetic_monitor_key(create_store(Settings()), raw_key)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    # The store's grpc channel can hang Python's own exit after the work is
    # done (trusted_router.job_exit); run_job bounds it.
    run_job(main)
