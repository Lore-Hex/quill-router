"""Check the optional signed routes behind the service's real middleware."""

from __future__ import annotations

import httpx
import pytest
from starlette.types import Message, Receive, Scope, Send

from tests.route_inventory import effective_routes
from tests.test_batch_mount import (
    SYNTHETIC_BODY,
    SYNTHETIC_BOOT_HEADER,
    SYNTHETIC_SERVICE,
    _make_bindings,
)
from trusted_router.config import Settings
from trusted_router.main import create_app, create_internal_batch_app
from trusted_router.services.batch_classification import Query
from trusted_router.services.batch_transport import (
    CLASSIFICATION_PATH,
    CLASSIFICATION_PROOF_HEADER,
    DISPATCH_PATH,
    DISPATCH_PROOF_HEADER,
)


def _internal() -> Settings:
    return Settings(
        environment="test",
        service_surface="internal",
        internal_gateway_token=SYNTHETIC_SERVICE,
    )


def test_internal_factory_leaves_batch_off_by_default() -> None:
    app = create_app(_internal(), configure_store_arg=False, init_observability=False)
    paths = {path for path, _ in effective_routes(app)}
    for path in (CLASSIFICATION_PATH, DISPATCH_PATH):
        assert path not in paths
        assert "/v1" + path not in paths


def test_factory_rejects_wrong_service_or_surface() -> None:
    with pytest.raises(ValueError, match="invalid batch bindings"):
        create_internal_batch_app(
            _internal(),
            batch_bindings=_make_bindings(expected_service="other"),
            configure_store_arg=False,
            init_observability=False,
        )

    for surface in ("control", "observer", "actions", "public", "combined", "settle-drain"):
        settings = _internal().model_copy(update={"service_surface": surface})
        with pytest.raises(ValueError, match="invalid batch surface"):
            create_internal_batch_app(
                settings,
                batch_bindings=_make_bindings(),
                configure_store_arg=False,
                init_observability=False,
            )


def test_internal_batch_factory_rejects_startup_before_calling_create_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _unexpected_create_app(*_args: object, **_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("create_app must not be called on rejected startup")

    monkeypatch.setattr("trusted_router.main.create_app", _unexpected_create_app)

    with pytest.raises(ValueError, match="invalid batch bindings"):
        create_internal_batch_app(
            _internal(),
            batch_bindings=_make_bindings(expected_service="other"),
            configure_store_arg=False,
            init_observability=False,
        )

    public_settings = _internal().model_copy(update={"service_surface": "public"})
    with pytest.raises(ValueError, match="invalid batch surface"):
        create_internal_batch_app(
            public_settings,
            batch_bindings=_make_bindings(),
            configure_store_arg=False,
            init_observability=False,
        )

    assert not called


@pytest.mark.asyncio
async def test_internal_factory_only_dispatches_authenticated_exact_paths() -> None:
    calls: list[str] = []
    app = create_internal_batch_app(
        _internal(),
        batch_bindings=_make_bindings(calls),
        configure_store_arg=False,
        init_observability=False,
    )
    headers = {
        "X-TrustedRouter-Internal-Token": SYNTHETIC_SERVICE,
        "X-TR-Boot-Auth": SYNTHETIC_BOOT_HEADER,
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
    }
    events: list[str] = []

    async def observe(scope: Scope, receive: Receive, send: Send) -> None:
        async def read() -> Message:
            events.append("read")
            return await receive()

        async def write(message: Message) -> None:
            if message["type"] == "http.response.start":
                events.append(f"start-{message['status']}")
            await send(message)

        await app(scope, read, write)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe),
        base_url="https://testserver",
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for path in (CLASSIFICATION_PATH, DISPATCH_PATH):
            events.clear()
            denied = await client.post(
                path,
                content=SYNTHETIC_BODY,
                headers={
                    **headers,
                    "X-TrustedRouter-Internal-Token": "wrong",
                    "Content-Length": str(len(SYNTHETIC_BODY)),
                },
            )
            # After writing the refusal, HTTP/1 cleanup may discard unread bytes.
            assert denied.status_code == 401
            assert events[0] == "start-401"
            assert denied.headers["connection"] == "close"
            assert calls == []
            alias = await client.post("/v1" + path, headers=headers, content=SYNTHETIC_BODY)
            assert alias.status_code == 404
            trailing = await client.post(path + "/", headers=headers, content=SYNTHETIC_BODY)
            assert trailing.status_code == 307
        assert calls == []

        query = Query(
            api_key_lookup_hash="a" * 64,
            boot_id="b" * 32,
            expires_at=1_700_000_030,
            nonce="c" * 32,
            operation="create",
            v=1,
        )
        for path, body, proof in (
            (CLASSIFICATION_PATH, query.encode(), CLASSIFICATION_PROOF_HEADER),
            (DISPATCH_PATH, SYNTHETIC_BODY, DISPATCH_PROOF_HEADER),
        ):
            reply = await client.post(path, headers=headers, content=body)
            assert reply.status_code == 200
            assert reply.content == b'{"ok":true}'
            assert reply.headers.get_list(proof) == ["synthetic.proof.value"]
    assert calls == ["identity", "dispatch"]
