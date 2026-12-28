"""Logging for code that must finish whatever the log sink does.

``logging`` runs handlers on the calling thread, so a handler that raises
raises into the caller. On a payment path that can abort a transaction or skip
the work that follows a committed credit.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping


def safe_log(
    logger: logging.Logger,
    level: int,
    message: str,
    *args: object,
    exc_info: bool = False,
    extra: Mapping[str, object] | None = None,
) -> None:
    """``logger.log`` that never raises. A failing handler loses the record."""
    try:
        # stacklevel=2 keeps the caller, not this helper, as the record's source.
        logger.log(level, message, *args, exc_info=exc_info, extra=extra, stacklevel=2)
    except Exception:  # noqa: S110 - the caller's work matters more than its log line.
        pass
