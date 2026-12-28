"""An operator's block refuses a person's sessions on each store, and can be lifted."""
import pytest


def _set(store, user_id, blocked, *, identity="ops@example.com", reason="confirmed abuse"):
    return store.set_user_blocked(
        user_id, blocked=blocked, operator_identity=identity, reason=reason
    )


def test_block_refuses_sessions_until_it_is_lifted(store, user_id, workspace_id):
    session, _ = store.create_auth_session(
        user_id=user_id, provider="github", label="block", ttl_seconds=3600
    )
    assert store.session_auth_context(session) is not None

    assert _set(store, user_id, True) is True
    assert _set(store, user_id, True) is False
    assert store.get_user(user_id).disabled
    assert store.session_auth_context(session) is None
    assert store.get_auth_session_by_raw(session) is None
    # Access only: nothing else of theirs changes.
    assert store.get_user(user_id).account_closed_at is None
    assert store.get_workspace(workspace_id) is not None

    assert _set(store, user_id, False) is True
    assert _set(store, user_id, False) is False
    assert not store.get_user(user_id).disabled
    assert store.session_auth_context(session) is not None


def test_block_needs_a_known_user_an_operator_and_a_reason(store, user_id, unique):
    with pytest.raises(ValueError, match="user_not_found"):
        _set(store, f"absent-{unique}", True)
    for blank in ({"identity": " "}, {"reason": " "}):
        with pytest.raises(ValueError, match="required"):
            _set(store, user_id, True, **blank)
    assert not store.get_user(user_id).disabled


@pytest.mark.parametrize("blocked", [True, False])
def test_a_closed_account_stays_closed(store, user_id, workspace_id, blocked):
    store.close_user_account(user_id)
    with pytest.raises(ValueError, match="account_closed"):
        _set(store, user_id, blocked)
    assert store.get_user(user_id).disabled
