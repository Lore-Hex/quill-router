"""Where in its own code an attested gateway failed a request.

A gateway's log cannot be read from outside its confidential machine, so it sends
the code location of an internal fault with the identity lookup that follows a
failed request. Unlike a contract rejection this is our defect, so it is an error
and opens one Sentry issue per location. It names functions and lines of the
gateway, nothing of the request.
"""

from __future__ import annotations

import logging

from trusted_router.safe_logging import safe_log
from trusted_router.schemas import GatewayFault

logger = logging.getLogger(__name__)


def report_gateway_fault(fault: GatewayFault | None, *, route: str | None) -> None:
    """Never raises: telemetry cannot change the lookup it came with."""
    if fault is None:
        return
    place = fault.frames[0] if fault.frames else "unknown"
    message = f"gateway.fault where={fault.where} at={place} kind={fault.kind}"
    safe_log(
        logger, logging.ERROR, "%s request_id=%s route=%r stack=%s",
        message, fault.request_id, (route or "")[:64], " < ".join(fault.frames),
    )
    try:
        import sentry_sdk

        with sentry_sdk.new_scope() as scope:
            scope.fingerprint = ["gateway-fault", fault.where, place]
            scope.set_tag("gateway_request_id", fault.request_id)
            scope.set_context("gateway_fault", {"stack": fault.frames, "kind": fault.kind})
            sentry_sdk.capture_message(message, level="error")
    except Exception:  # noqa: BLE001 - see above
        safe_log(logger, logging.WARNING, "gateway fault alert failed")
