"""Backend-neutral encoding helpers shared by every storage adapter.

``json_body`` used to live in :mod:`trusted_router.storage_gcp_codec` beside
the Spanner key-shape helpers, but it is not GCP-specific in any
way: it is a deterministic JSON dumper that happens to understand dataclass
defaults.  The Postgres adapter already writes its entity bodies with it, and
the Postgres operational-analytics outbox needs it too.  Keeping it in a
``storage_gcp_*`` module would force non-GCP code to import from the GCP
namespace to get a ``json.dumps`` wrapper.

:mod:`trusted_router.storage_gcp_codec` re-exports it, so every existing
import site keeps working unchanged.
"""

from __future__ import annotations

import dataclasses
import json
import math
from collections.abc import Iterable
from dataclasses import asdict
from typing import Any

_SENTINEL = object()


def json_body(value: Any) -> str:
    if hasattr(value, "__dataclass_fields__"):
        data = asdict(value)
        for field in dataclasses.fields(value):
            field_value = data.get(field.name, _SENTINEL)
            if field_value is None and field.default is None:
                data.pop(field.name)
            elif field_value == [] and field.default_factory is list:
                data.pop(field.name)
            elif field_value == {} and field.default_factory is dict:
                data.pop(field.name)
        value = data
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def fits_a_row(value: Any) -> bool:
    """Whether a row can hold every number and text in it: a whole number that is an
    INT64, a float that JSON has, and a text that has a UTF-8 form. The commit that
    writes the rows can fail on any other."""
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, int):
        return -(2**63) <= value < 2**63
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        value = [*value, *value.values()]
    return not isinstance(value, Iterable) or isinstance(value, bytes) or all(map(fits_a_row, value))
