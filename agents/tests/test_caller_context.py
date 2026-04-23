"""
Unit tests for ``agents.unified_agent.agent`` caller-context helpers.

Covers:
- ``_current_caller_creds()`` raises ``IdentityExchangeError`` when unset.
- ``set_caller_context(None)`` clears the ``ContextVar``.
- Admin JWT → creds stored under ``ADMIN_ROLE_ARN`` with ``sub`` preserved.
- BI JWT → creds stored under ``BI_ROLE_ARN`` with ``sub`` preserved.
- Unknown ``cognito:preferred_role`` → ``IdentityExchangeError``.
- Missing ``cognito:preferred_role`` claim → ``IdentityExchangeError``.
- Missing ``sub`` claim (with a valid role) → ``IdentityExchangeError``.
- Missing ``IDENTITY_POOL_ID`` / ``COGNITO_USER_POOL_ID`` → ``IdentityExchangeError``.
- Cached second call does NOT re-invoke ``GetId``/``GetCredentialsForIdentity``.
- Distinct ``sub`` values use distinct cache entries.
- Expiring cached creds are evicted and re-fetched.

Validates: Requirements 7.1, 7.2, 7.3, 7.5
"""

from __future__ import annotations

import datetime
from typing import Any
from unittest.mock import MagicMock

import jwt as pyjwt
import pytest

from agents.unified_agent import agent as agent_module
from agents.unified_agent.agent import (
    IdentityExchangeError,
    _caller_creds,
    _current_caller_creds,
    set_caller_context,
)


ADMIN_ROLE = "arn:aws:iam::123456789012:role/admin-role"
BI_ROLE = "arn:aws:iam::123456789012:role/bi-role"


def _make_jwt(
    preferred_role: str | None,
    sub: str | None = "test-sub",
) -> str:
    """Build an HS256-signed JWT (decoded in production with
    ``verify_signature=False``) carrying the given claims."""
    claims: dict[str, Any] = {}
    if sub is not None:
        claims["sub"] = sub
    if preferred_role is not None:
        claims["cognito:preferred_role"] = preferred_role
    return pyjwt.encode(claims, "dummy-secret", algorithm="HS256")


@pytest.fixture(autouse=True)
def _configure_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the agent module's env-bound constants and clear shared state
    before every test so cases do not leak into one another."""
    monkeypatch.setattr(agent_module, "ADMIN_ROLE_ARN", ADMIN_ROLE)
    monkeypatch.setattr(agent_module, "BI_ROLE_ARN", BI_ROLE)
    monkeypatch.setattr(agent_module, "IDENTITY_POOL_ID", "us-east-1:fake-pool")
    monkeypatch.setattr(
        agent_module, "COGNITO_USER_POOL_ID", "us-east-1_TestPool"
    )
    monkeypatch.setattr(agent_module, "AWS_REGION", "us-east-1")

    agent_module._CREDS_CACHE.clear()
    _caller_creds.set(None)


@pytest.fixture
def mock_cognito_identity(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Monkeypatch ``boto3.client("cognito-identity")`` with a fake that
    returns canned creds and records call counts so cache behaviour can be
    asserted."""
    call_counts: dict[str, int] = {
        "get_id": 0,
        "get_credentials_for_identity": 0,
    }
    fake_client = MagicMock()

    def _get_id(IdentityPoolId: str, Logins: dict[str, str]) -> dict[str, Any]:
        call_counts["get_id"] += 1
        assert IdentityPoolId == "us-east-1:fake-pool"
        logins_key = (
            "cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
        )
        assert logins_key in Logins
        return {"IdentityId": "test-identity-id"}

    def _get_creds(
        IdentityId: str, Logins: dict[str, str]
    ) -> dict[str, Any]:
        call_counts["get_credentials_for_identity"] += 1
        assert IdentityId == "test-identity-id"
        return {
            "Credentials": {
                "AccessKeyId": "AKFAKE",
                "SecretKey": "secretfake",
                "SessionToken": "sessionfake",
                "Expiration": datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(hours=1),
            },
        }

    fake_client.get_id.side_effect = _get_id
    fake_client.get_credentials_for_identity.side_effect = _get_creds

    def _client_factory(service: str, **_kwargs: Any) -> MagicMock:
        if service != "cognito-identity":
            raise AssertionError(
                f"unexpected boto3.client service in test: {service!r}"
            )
        return fake_client

    monkeypatch.setattr(agent_module.boto3, "client", _client_factory)
    return call_counts


# ---------------------------------------------------------------------------
# _current_caller_creds + set_caller_context(None)
# ---------------------------------------------------------------------------


def test_current_caller_creds_raises_when_unset() -> None:
    with pytest.raises(IdentityExchangeError, match="no caller credentials"):
        _current_caller_creds()


def test_set_caller_context_none_clears_contextvar() -> None:
    _caller_creds.set({"AccessKeyId": "leftover"})
    # Sanity check: context has something before we clear it.
    assert _current_caller_creds()["AccessKeyId"] == "leftover"

    set_caller_context(None)
    with pytest.raises(IdentityExchangeError, match="no caller credentials"):
        _current_caller_creds()


# ---------------------------------------------------------------------------
# Happy paths — admin + BI JWTs
# ---------------------------------------------------------------------------


def test_admin_jwt_populates_context_with_admin_role(
    mock_cognito_identity: dict[str, int],
) -> None:
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="admin-sub")

    set_caller_context(jwt_str)
    creds = _current_caller_creds()

    assert creds["preferred_role"] == ADMIN_ROLE
    assert creds["sub"] == "admin-sub"
    assert creds["AccessKeyId"] == "AKFAKE"
    assert creds["SecretKey"] == "secretfake"
    assert creds["SessionToken"] == "sessionfake"
    assert mock_cognito_identity["get_id"] == 1
    assert mock_cognito_identity["get_credentials_for_identity"] == 1


def test_bi_jwt_populates_context_with_bi_role(
    mock_cognito_identity: dict[str, int],
) -> None:
    jwt_str = _make_jwt(preferred_role=BI_ROLE, sub="bi-sub")

    set_caller_context(jwt_str)
    creds = _current_caller_creds()

    assert creds["preferred_role"] == BI_ROLE
    assert creds["sub"] == "bi-sub"
    assert creds["AccessKeyId"] == "AKFAKE"


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def test_unknown_preferred_role_raises_identity_exchange_error() -> None:
    jwt_str = _make_jwt(
        preferred_role="arn:aws:iam::000000000000:role/unknown-role",
        sub="evil-sub",
    )
    with pytest.raises(
        IdentityExchangeError, match="unexpected preferred_role"
    ):
        set_caller_context(jwt_str)


def test_missing_preferred_role_raises() -> None:
    jwt_str = _make_jwt(preferred_role=None, sub="somebody")
    with pytest.raises(
        IdentityExchangeError, match="unexpected preferred_role"
    ):
        set_caller_context(jwt_str)


def test_missing_sub_raises(
    mock_cognito_identity: dict[str, int],  # noqa: ARG001 — unused, required to patch boto3
) -> None:
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub=None)
    with pytest.raises(IdentityExchangeError, match="missing sub"):
        set_caller_context(jwt_str)


def test_missing_identity_pool_id_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_module, "IDENTITY_POOL_ID", "")
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="s")
    with pytest.raises(
        IdentityExchangeError, match="IDENTITY_POOL_ID not configured"
    ):
        set_caller_context(jwt_str)


def test_missing_user_pool_id_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_module, "COGNITO_USER_POOL_ID", "")
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="s")
    with pytest.raises(
        IdentityExchangeError, match="COGNITO_USER_POOL_ID not configured"
    ):
        set_caller_context(jwt_str)


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


def test_cached_second_call_does_not_re_invoke_boto3(
    mock_cognito_identity: dict[str, int],
) -> None:
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="cache-sub")

    # First call — populates the cache.
    set_caller_context(jwt_str)
    assert mock_cognito_identity["get_id"] == 1
    assert mock_cognito_identity["get_credentials_for_identity"] == 1

    # Clear ContextVar but leave the cache intact.
    set_caller_context(None)

    # Second call with same (sub, role) — must hit the cache.
    set_caller_context(jwt_str)
    assert mock_cognito_identity["get_id"] == 1
    assert mock_cognito_identity["get_credentials_for_identity"] == 1

    # ContextVar is repopulated from the cache.
    creds = _current_caller_creds()
    assert creds["sub"] == "cache-sub"
    assert creds["preferred_role"] == ADMIN_ROLE


def test_cache_key_distinguishes_sub(
    mock_cognito_identity: dict[str, int],
) -> None:
    jwt_a = _make_jwt(preferred_role=ADMIN_ROLE, sub="user-a")
    jwt_b = _make_jwt(preferred_role=ADMIN_ROLE, sub="user-b")

    set_caller_context(jwt_a)
    set_caller_context(None)
    set_caller_context(jwt_b)

    # Two distinct subs → two distinct cache entries → two GetId calls.
    assert mock_cognito_identity["get_id"] == 2
    assert mock_cognito_identity["get_credentials_for_identity"] == 2


def test_expiring_cached_creds_are_refetched(
    mock_cognito_identity: dict[str, int],
) -> None:
    """Creds whose ``Expiration`` is inside the 120 s safety window MUST be
    evicted and re-fetched from Cognito (design §8)."""
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="expiry-sub")

    # Seed the cache with about-to-expire creds.
    agent_module._CREDS_CACHE[("expiry-sub", ADMIN_ROLE)] = {
        "AccessKeyId": "STALE",
        "SecretKey": "stale",
        "SessionToken": "stale",
        "Expiration": datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=30),  # < 120 s buffer
    }

    set_caller_context(jwt_str)

    # Expired → cache miss → boto3 called.
    assert mock_cognito_identity["get_id"] == 1
    creds = _current_caller_creds()
    assert creds["AccessKeyId"] == "AKFAKE"


def test_fresh_cached_creds_are_reused(
    mock_cognito_identity: dict[str, int],
) -> None:
    """Cached creds whose ``Expiration`` is well beyond the 120 s buffer
    MUST be returned without calling Cognito Identity."""
    jwt_str = _make_jwt(preferred_role=ADMIN_ROLE, sub="fresh-sub")

    agent_module._CREDS_CACHE[("fresh-sub", ADMIN_ROLE)] = {
        "AccessKeyId": "CACHED",
        "SecretKey": "cached",
        "SessionToken": "cached",
        "Expiration": datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=1),
    }

    set_caller_context(jwt_str)

    assert mock_cognito_identity["get_id"] == 0
    assert mock_cognito_identity["get_credentials_for_identity"] == 0
    creds = _current_caller_creds()
    assert creds["AccessKeyId"] == "CACHED"
