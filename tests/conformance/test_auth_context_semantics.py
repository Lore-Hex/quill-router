"""Backend-neutral laws for the collapsed authentication reads."""

from __future__ import annotations

from trusted_router.store_protocol import Store


def test_session_auth_context_is_complete_and_keeps_state_for_the_auth_gate(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    raw_token, session = store.create_auth_session(
        user_id=user_id,
        provider="email",
        label=f"auth-context-{unique}",
        ttl_seconds=3600,
        workspace_id=workspace_id,
        # Storage must return this state.  The security boundary that refuses
        # it remains _principal_for_session, because pending-email flows need
        # to retrieve their session without authenticating it.
        state="pending_email",
    )

    context = store.session_auth_context(
        raw_token,
        requested_workspace_id=None,
    )

    assert context is not None
    assert context.session.hash == session.hash
    assert context.session.state == "pending_email"
    assert context.user is not None and context.user.id == user_id
    assert context.workspace is not None and context.workspace.id == workspace_id
    assert workspace_id in {workspace.id for workspace in context.workspaces}
    assert context.is_member is True
    assert context.is_management is True


def test_api_key_auth_context_returns_workspace_and_rejects_unknown_lookup(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    raw_key, api_key = store.create_api_key(
        workspace_id=workspace_id,
        name=f"auth-context-{unique}",
        creator_user_id=user_id,
    )

    context = store.api_key_auth_context(raw_key)

    assert context is not None
    assert context.api_key.hash == api_key.hash
    assert context.workspace is not None
    assert context.workspace.id == workspace_id
    # This is the backend-neutral unknown-lookup law.  The forced-collision
    # tests exercise the distinct, security-critical secret-verification step.
    assert store.api_key_auth_context(f"{raw_key}-tampered") is None


def test_api_key_auth_context_says_whether_the_keys_creator_is_disabled(
    store: Store,
    user_id: str,
    workspace_id: str,
    unique: str,
) -> None:
    theirs, _ = store.create_api_key(
        workspace_id=workspace_id, name=f"theirs-{unique}", creator_user_id=user_id
    )
    other = store.ensure_user(f"teammate-{unique}@example.com")
    teammates, _ = store.create_api_key(
        workspace_id=workspace_id, name=f"teammates-{unique}", creator_user_id=other.id
    )
    ownerless, _ = store.create_api_key(
        workspace_id=workspace_id, name=f"ownerless-{unique}", creator_user_id=None
    )
    missing, _ = store.create_api_key(
        workspace_id=workspace_id, name=f"missing-{unique}", creator_user_id=f"absent-{unique}"
    )

    def disabled() -> list[bool]:
        keys = (theirs, teammates, ownerless, missing)
        contexts = [store.api_key_auth_context(raw) for raw in keys]
        return [context.creator_disabled for context in contexts if context is not None]

    assert disabled() == [False, False, False, False]
    for blocked in (True, False):
        assert store.set_user_blocked(
            user_id, blocked=blocked, operator_identity="ops@example.com", reason="test"
        )
        assert disabled() == [blocked, False, False, False]
