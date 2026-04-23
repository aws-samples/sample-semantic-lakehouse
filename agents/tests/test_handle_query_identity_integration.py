"""
Integration test: ``set_caller_context`` against a moto-backed Cognito
Identity Pool.

Uses ``moto`` 5's ``@mock_aws`` context manager to spin up a real Cognito
User Pool + Identity Pool in-memory and exercises the agent-side identity
exchange path end-to-end:

  1. Creates the user pool, app client, and identity pool (with a placeholder
     role mapping — moto does not enforce Token-based role resolution, so the
     test patches the agent module's role-ARN constants so the JWT's
     ``cognito:preferred_role`` still passes the allow-list check).
  2. Encodes a JWT whose ``cognito:preferred_role`` claim names one of those
     two ARNs.
  3. Calls ``set_caller_context(jwt)`` against the real boto3
     ``cognito-identity`` client (backed by moto).
  4. Verifies the ``ContextVar`` is populated with creds and that
     ``preferred_role`` matches the JWT's claim.

Note on moto coverage: moto's Cognito Identity backend implements
``create_identity_pool``, ``get_id``, and ``get_credentials_for_identity``,
but ``get_credentials_for_identity`` returns canned credentials
(``AccessKeyId='TESTACCESSKEY12345'``) that do NOT reflect the pool's
Token-based role mapping. This test exercises the boto3 wiring + agent
state machine; the *role-resolution invariant* is covered separately by
``test_identity_propagation_properties.py`` with a fake that faithfully
simulates the mapping.

The full ``invoke`` path through ``main.py`` is not exercised because
``handle_query`` requires ``AGENTCORE_GATEWAY_URL`` and tries to construct
a Strands agent (and reach Bedrock); both are outside the scope of this
integration test. Task 6.5 / 6.6 / 6.7 / 6.8 already cover the
``set_caller_context`` → ``handle_query`` handoff at unit + property
granularity.

Validates: Requirements 2.3, 2.4, 7.2, 7.3
"""

from __future__ import annotations

import datetime
from typing import Any, Iterator

import boto3
import jwt as pyjwt
import pytest
from moto import mock_aws

from agents.unified_agent import agent as agent_module
from agents.unified_agent.agent import (
    IdentityExchangeError,
    _caller_creds,
    _current_caller_creds,
    set_caller_context,
)


# ---------------------------------------------------------------------------
# Test constants — the role ARNs the agent will accept. moto doesn't
# enforce the identity pool's Token-based role mapping, so we patch these
# into the agent module; any JWT whose ``cognito:preferred_role`` is one
# of these two values will pass the allow-list check inside
# ``set_caller_context``.
# ---------------------------------------------------------------------------

ADMIN_ROLE = "arn:aws:iam::123456789012:role/admin-role"
BI_ROLE = "arn:aws:iam::123456789012:role/bi-role"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_aws_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[dict[str, str]]:
    """Stand up a User Pool + Identity Pool via moto and wire the agent
    module's env-bound constants so ``set_caller_context`` can run.

    Yields a dict with the created resource identifiers for use inside
    each test.
    """
    with mock_aws():
        # 1. User Pool + app client — the Logins map needs the user pool
        #    id as provider name; the app client id is required for the
        #    identity pool's ``CognitoIdentityProviders`` entry.
        cognito_idp = boto3.client("cognito-idp", region_name="us-east-1")
        pool_resp = cognito_idp.create_user_pool(PoolName="test-pool")
        user_pool_id = pool_resp["UserPool"]["Id"]
        client_resp = cognito_idp.create_user_pool_client(
            UserPoolId=user_pool_id,
            ClientName="test-client",
            GenerateSecret=False,
        )
        client_id = client_resp["UserPoolClient"]["ClientId"]

        # 2. Identity Pool. moto does not enforce ``RoleMappings`` or
        #    ``AmbiguousRoleResolution``; the pool just has to exist so
        #    ``get_id`` + ``get_credentials_for_identity`` succeed.
        cognito_identity = boto3.client(
            "cognito-identity", region_name="us-east-1"
        )
        idp_resp = cognito_identity.create_identity_pool(
            IdentityPoolName="test-identity-pool",
            AllowUnauthenticatedIdentities=False,
            CognitoIdentityProviders=[
                {
                    "ClientId": client_id,
                    "ProviderName": (
                        f"cognito-idp.us-east-1.amazonaws.com/{user_pool_id}"
                    ),
                },
            ],
        )
        identity_pool_id = idp_resp["IdentityPoolId"]

        # 3. Point the agent module at the moto-backed resources.
        monkeypatch.setattr(agent_module, "ADMIN_ROLE_ARN", ADMIN_ROLE)
        monkeypatch.setattr(agent_module, "BI_ROLE_ARN", BI_ROLE)
        monkeypatch.setattr(agent_module, "IDENTITY_POOL_ID", identity_pool_id)
        monkeypatch.setattr(
            agent_module, "COGNITO_USER_POOL_ID", user_pool_id
        )
        monkeypatch.setattr(agent_module, "AWS_REGION", "us-east-1")

        # 4. Clear any leaked state from prior tests.
        agent_module._CREDS_CACHE.clear()
        _caller_creds.set(None)

        yield {
            "user_pool_id": user_pool_id,
            "client_id": client_id,
            "identity_pool_id": identity_pool_id,
        }


def _make_jwt(role: str, sub: str = "test-sub") -> str:
    """Build an HS256-signed JWT carrying Cognito-shaped claims.

    ``set_caller_context`` decodes with ``verify_signature=False``, so the
    HS256 secret is irrelevant — the claim payload is what matters.
    """
    claims: dict[str, Any] = {
        "sub": sub,
        "cognito:preferred_role": role,
        "cognito:groups": ["admin" if role == ADMIN_ROLE else "bi"],
        "aud": "test-client",
        "exp": int(
            datetime.datetime.now(datetime.timezone.utc).timestamp()
        ) + 3600,
    }
    return pyjwt.encode(claims, "dummy-secret", algorithm="HS256")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_admin_jwt_exchange_against_moto_identity_pool(
    mock_aws_environment: dict[str, str],
) -> None:
    """A JWT with admin ``cognito:preferred_role`` exchanged via moto's
    Identity Pool succeeds and populates the ``ContextVar`` with creds
    whose ``preferred_role`` matches the admin role ARN.
    """
    jwt_str = _make_jwt(ADMIN_ROLE, sub="admin-integration-sub")

    set_caller_context(jwt_str)
    creds = _current_caller_creds()

    assert creds["preferred_role"] == ADMIN_ROLE
    assert creds["sub"] == "admin-integration-sub"
    # moto returns canned AccessKeyId; the exact value is implementation
    # detail, but the field MUST be present — confirming the boto3
    # ``GetCredentialsForIdentity`` call flowed.
    assert "AccessKeyId" in creds
    assert creds["AccessKeyId"]


def test_bi_jwt_exchange_against_moto_identity_pool(
    mock_aws_environment: dict[str, str],
) -> None:
    """A JWT with bi ``cognito:preferred_role`` exchanged via moto's
    Identity Pool succeeds and populates the ``ContextVar`` with creds
    whose ``preferred_role`` matches the bi role ARN.
    """
    jwt_str = _make_jwt(BI_ROLE, sub="bi-integration-sub")

    set_caller_context(jwt_str)
    creds = _current_caller_creds()

    assert creds["preferred_role"] == BI_ROLE
    assert creds["sub"] == "bi-integration-sub"
    assert "AccessKeyId" in creds
    assert creds["AccessKeyId"]


def test_unknown_preferred_role_raises_before_cognito_call(
    mock_aws_environment: dict[str, str],
) -> None:
    """A JWT whose ``cognito:preferred_role`` is not one of the two known
    persona ARNs MUST raise ``IdentityExchangeError`` before any boto3
    cognito-identity call is made — the allow-list guard catches it in
    ``set_caller_context``.
    """
    jwt_str = _make_jwt(
        role="arn:aws:iam::000000000000:role/unknown-role",
        sub="attacker-sub",
    )
    with pytest.raises(
        IdentityExchangeError, match="unexpected preferred_role"
    ):
        set_caller_context(jwt_str)


def test_clearing_context_after_exchange(
    mock_aws_environment: dict[str, str],
) -> None:
    """``set_caller_context(None)`` clears state populated by a previous
    successful exchange; a subsequent ``_current_caller_creds()`` raises.
    """
    jwt_str = _make_jwt(ADMIN_ROLE, sub="clearable-sub")

    set_caller_context(jwt_str)
    # Sanity check — state is populated.
    assert _current_caller_creds()["preferred_role"] == ADMIN_ROLE

    set_caller_context(None)

    with pytest.raises(IdentityExchangeError, match="no caller credentials"):
        _current_caller_creds()


def test_successive_exchanges_for_different_personas(
    mock_aws_environment: dict[str, str],
) -> None:
    """Running the identity exchange once for admin, clearing, and then
    running it for bi yields two distinct ``preferred_role`` values on the
    ``ContextVar`` — no leakage between calls.
    """
    admin_jwt = _make_jwt(ADMIN_ROLE, sub="user-a")
    bi_jwt = _make_jwt(BI_ROLE, sub="user-b")

    set_caller_context(admin_jwt)
    assert _current_caller_creds()["preferred_role"] == ADMIN_ROLE
    set_caller_context(None)

    set_caller_context(bi_jwt)
    assert _current_caller_creds()["preferred_role"] == BI_ROLE
    assert _current_caller_creds()["sub"] == "user-b"
