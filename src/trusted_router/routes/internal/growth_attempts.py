"""Write only validated metadata on the authenticated internal control surface."""
from __future__ import annotations

import json
import os

from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from trusted_router.auth import SettingsDep
from trusted_router.gateway_attempt_frame import EVENT, AttemptBatch
from trusted_router.routes.internal._shared import require_internal_gateway


def _write_batch(batch: AttemptBatch) -> None:
    # One bounded write per line prevents interleaving between workers.
    for row in batch.frames:
        os.write(1, (json.dumps({"event": EVENT, **row.model_dump()}, separators=(",", ":")) + "\n").encode())
    if batch.report is not None:
        os.write(1, (json.dumps({"event": "growth.gateway_attempt_delivery_v1", **batch.report.model_dump()})
                     + "\n").encode())


def register(router: APIRouter) -> None:
    @router.post("/internal/gateway/growth-attempts", include_in_schema=False)
    async def growth_attempts(request: Request, settings: SettingsDep) -> Response:
        require_internal_gateway(request, settings)
        if request.headers.get("content-encoding", "identity") != "identity":
            return Response(status_code=415)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 96 * 1024:
                return Response(status_code=413)
            data.extend(chunk)
        try:
            batch = AttemptBatch.model_validate_json(data)
        except ValidationError:
            return Response(status_code=400)
        if not batch.fresh():
            return Response(status_code=400)
        # A blocked Logging pipe must not block the ASGI event loop.
        await run_in_threadpool(_write_batch, batch)
        return Response(status_code=204)
