"""Public, keyless access to the published NYTE Token Index: JSON for services, MCP for agents.

Both read token_index_feed, which holds only what /index already shows. Nothing here touches
accounts, storage or inference. The paths sit outside /v1 so the public surface serves them.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trusted_router import token_index_feed as feed

MAX_BODY_BYTES = 16_384
# Newest first. The server uses nothing version-specific, so a client gets the one it asked for.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
CORS = {"Access-Control-Allow-Origin": "*"}
# A day's refresh reaches readers within the hour; the unversioned chart file caches for days.
FEED_HEADERS = {
    **CORS,
    "Cache-Control": "public, max-age=300, s-maxage=3600",
}


class LatestArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HistoryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    series: feed.Series = Field(
        default="ALL",
        description="ALL is the headline index. AAA Frontier, A Advanced, B Professional, C Efficient.",
    )
    start: date | None = Field(default=None, description="First UTC day, YYYY-MM-DD.")
    end: date | None = Field(default=None, description="Last UTC day, YYYY-MM-DD.")


TOOLS: dict[str, tuple[type[BaseModel], str]] = {
    "get_token_index": (
        LatestArguments,
        "Latest NYTE Token Index: what AI inference costs in US dollars per billion tokens, with the "
        "7-day change, for the headline index and four model grades. Cite the attribution URL. "
        "Provisional, not for trading.",
    ),
    "get_token_index_history": (
        HistoryArguments,
        "Daily closes of one NYTE Token Index series since October 2025, in US dollars per billion "
        "tokens. Cite the attribution URL. Provisional, not for trading.",
    ),
}


def _tool_list() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": schema.model_json_schema(),
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
            "securitySchemes": [{"type": "noauth"}],
        }
        for name, (schema, description) in TOOLS.items()
    ]


def _call_tool(name: str, raw: Any) -> dict[str, Any]:
    if name not in TOOLS:
        raise ValueError("Unknown token index tool")
    args = TOOLS[name][0].model_validate(raw)
    if isinstance(args, HistoryArguments):
        return feed.history(args.series, args.start, args.end)
    return feed.latest()


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _handle(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return _error(None, -32600, "One JSON-RPC request is required")
    request_id = payload.get("id")
    method = payload.get("method")
    if (
        payload.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or isinstance(request_id, bool)
        or (request_id is not None and not isinstance(request_id, (str, int)))
        or (isinstance(request_id, str) and len(request_id) > 128)
    ):
        return _error(None, -32600, "Invalid Request")
    if "id" not in payload:
        return None
    result: dict[str, Any]
    if method == "initialize":
        params = payload.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        result = {
            "protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "nyte-token-index", "title": "NYTE Token Index", "version": "1.0.0"},
            "instructions": f"Read-only AI token price data. Cite {feed.INDEX_URL}. {feed.NOTICE}",
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        params = payload.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(request_id, -32602, "Invalid tool parameters")
        try:
            arguments = params.get("arguments")
            data = _call_tool(params["name"], {} if arguments is None else arguments)
            result = {
                "content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data,
                "isError": False,
            }
        except ValueError as exc:
            # ValidationError embeds the submitted values; never echo them.
            message = (
                "Invalid tool arguments; follow the tool schema"
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            result = {"content": [{"type": "text", "text": message}], "isError": True}
    else:
        return _error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _mcp_response(content: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(content, status_code=status_code, headers={**CORS, "Cache-Control": "no-store"})


def register_token_index_feed_routes(app: FastAPI) -> None:
    @app.api_route("/index/latest.json", methods=["GET", "HEAD"], include_in_schema=False)
    def token_index_latest() -> JSONResponse:
        return JSONResponse(feed.latest(), headers=FEED_HEADERS)

    @app.api_route("/index/history.json", methods=["GET", "HEAD"], include_in_schema=False)
    def token_index_history(request: Request) -> JSONResponse:
        # Validated here, not by FastAPI, so a browser caller can read the error too.
        try:
            args = HistoryArguments.model_validate(dict(request.query_params))
            return JSONResponse(feed.history(args.series, args.start, args.end), headers=FEED_HEADERS)
        except ValueError as exc:
            detail = (
                "Use only series (ALL, AAA, A, B or C), start and end (YYYY-MM-DD)"
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            return JSONResponse(
                {"detail": detail}, status_code=400, headers={**CORS, "Cache-Control": "no-store"}
            )

    @app.options("/mcp/index", include_in_schema=False)
    def token_index_mcp_preflight() -> Response:
        return Response(
            status_code=204,
            headers={
                **CORS,
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "content-type, accept, mcp-protocol-version, mcp-session-id",
                "Access-Control-Max-Age": "600",
            },
        )

    @app.post("/mcp/index", include_in_schema=False)
    async def token_index_mcp(request: Request) -> Response:
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY_BYTES:
                return _mcp_response(_error(None, -32600, "Request too large"), 413)
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return _mcp_response(_error(None, -32700, "Parse error"), 400)
        response = _handle(payload)
        if response is None:
            return Response(status_code=202, headers=CORS)
        return _mcp_response(response)
