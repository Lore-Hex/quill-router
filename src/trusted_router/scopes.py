"""API-key scope vocabulary and validation.

An empty scope list is the legacy credential shape and deliberately retains
the full pre-scope behavior. Non-empty lists describe delegated keys and are
enforced fail-closed at the API's scope-aware chokepoints.
"""

from __future__ import annotations

from collections.abc import Iterable

# A private restriction, deliberately absent from KNOWN_SCOPES. Only a
# fresh, owner-provisioned identity may ever carry it.
BATCH_SCOPE = "batch:run"
BATCH_RESTRICTION = "restricted"

SCOPE_INFERENCE = "inference"
SCOPE_PROFILE = "profile"
SCOPE_BALANCE_READ = "balance:read"
SCOPE_ACTIVITY_READ = "activity:read"

KNOWN_SCOPES = frozenset(
    {
        SCOPE_INFERENCE,
        SCOPE_PROFILE,
        SCOPE_BALANCE_READ,
        SCOPE_ACTIVITY_READ,
    }
)

DEFAULT_DELEGATED_SCOPES = [
    SCOPE_INFERENCE,
    SCOPE_PROFILE,
    SCOPE_BALANCE_READ,
]


def validate_api_key_scopes(
    scopes: Iterable[str] | None,
    *,
    management: bool,
) -> list[str]:
    """Return a stored scope list or reject an invalid key shape."""
    normalized = list(scopes or [])
    unknown = sorted(set(normalized) - KNOWN_SCOPES)
    if unknown:
        noun = "scope" if len(unknown) == 1 else "scopes"
        raise ValueError(f"Unknown API key {noun}: {', '.join(unknown)}")
    if management and normalized:
        raise ValueError("Management API keys cannot have scopes")
    return normalized


def batch_marked(record: object) -> bool:
    """Any stored marker, including an unknown value, bars ordinary use."""
    return getattr(record, "batch_restriction", None) is not None


def batch_only(key: object) -> bool:
    """Either independent restriction suffices even when the other is absent."""
    return batch_marked(key) or BATCH_SCOPE in (getattr(key, "scopes", None) or ())
