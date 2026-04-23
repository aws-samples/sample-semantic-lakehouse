"""
Integration test: end-to-end identity forwarding from FastAPI to
AgentCore Runtime via the raw HTTPS OAuth path.

Covers:
- Admin JWT with cognito:groups=["admin"] → 200, Bearer header forwarded.
- BI JWT with cognito:groups=["bi"] → 200, Bearer header forwarded.
- Token with only non-persona groups → 401, no downstream call.
- Expired token → 401, no downstream call.
- Missing Authorization → 401.
- Admin token on /query/semantic also forwards.

Uses a real RSA keypair for signing test tokens and a fake JWKS seeded
into ``_jwks_cache`` so ``get_current_user``'s signature verification
succeeds. The outgoing ``requests.post`` is stubbed so no real network
call is made.

Validates: Requirements 5.1, 5.2, 5.3, 5.4, 6.2
Design: §Testing Strategy — Integration
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

# RSA keypair for test JWTs
_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_public_key = _private_key.public_key()

_TEST_KID = "test-kid-integ-inbound"
_TEST_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
_TEST_CLIENT_ID = "test-client-id"
_AUTH_HEADER = "Authorization"


def _public_jwk() -> dict:
    from jwt.algorithms import RSAAlgorithm
    jwk = RSAAlgorithm.to_jwk(_public_key, as_dict=True)
    jwk["kid"] = _TEST_KID
    jwk["use"] = "sig"
    return jwk


def _make_token(
    groups: list[str] | None = None,
    expired: bool = False,
) -> str:
    now = int(time.time())
    payload = {
        "sub": "user-test",
        "iss": _TEST_ISSUER,
        "aud": _TEST_CLIENT_ID,
        "iat": now - 60,
        "exp": now - 10 if expired else now + 3600,
        "token_use": "id",
        "cognito:username": "testuser",
    }
    if groups is not None:
        payload["cognito:groups"] = groups
    return pyjwt.encode(
        payload, _private_key, algorithm="RS256", headers={"kid": _TEST_KID}
    )


def _build_capturing_post() -> tuple[Any, dict[str, Any]]:
    """Return ``(fake_post, captured)`` recording url, headers, data."""
    captured: dict[str, Any] = {"calls": []}

    def _fake_post(url, headers=None, data=None, timeout=None, **_kw):
        captured["calls"].append(
            {
                "url": url,
                "headers": dict(headers or {}),
                "data": data,
                "timeout": timeout,
            }
        )
        resp = MagicMock()
        resp.status_code = 200
        resp.text = (
            '{"results": [], "referencedEntities": [],'
            ' "referencedRelationships": [],'
            ' "nodes": [], "edges": [], "matchedNodeIds": []}'
        )
        return resp

    return _fake_post, captured


@pytest.fixture
def app_and_captured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_TestPool")
    monkeypatch.setenv("COGNITO_APP_CLIENT_ID", _TEST_CLIENT_ID)

    from api import agent_client
    from api import app as app_module

    monkeypatch.delenv("SKIP_AUTH", raising=False)

    app_module._jwks_cache = {"keys": [_public_jwk()]}
    app_module._jwks_cache_time = time.time()
    app_module.COGNITO_ISSUER = _TEST_ISSUER
    app_module.COGNITO_APP_CLIENT_ID = _TEST_CLIENT_ID

    fake_post, captured = _build_capturing_post()
    monkeypatch.setattr(agent_client.requests, "post", fake_post)
    monkeypatch.setattr(agent_client, "SKIP_AUTH", False)
    monkeypatch.setattr(
        agent_client,
        "AGENTCORE_RUNTIME_AGENT_ARN",
        "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/UnifiedAgent-xyz",
    )

    client = TestClient(app_module.app)
    return client, captured


def test_admin_jwt_forwards_token(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=["admin"])
    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert len(captured["calls"]) == 1
    assert captured["calls"][0]["headers"][_AUTH_HEADER] == f"Bearer {token}"


def test_bi_jwt_forwards_token(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=["bi"])
    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert len(captured["calls"]) == 1
    assert captured["calls"][0]["headers"][_AUTH_HEADER] == f"Bearer {token}"


def test_no_persona_group_returns_401(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=["readonly", "other"])
    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 401
    assert len(captured["calls"]) == 0


def test_missing_groups_claim_returns_401(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=None)
    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 401
    assert len(captured["calls"]) == 0


def test_expired_token_returns_401(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=["admin"], expired=True)
    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 401
    assert len(captured["calls"]) == 0


def test_missing_auth_header_returns_401(app_and_captured):
    client, captured = app_and_captured
    resp = client.post("/query/nlp", json={"query": "test"})
    # FastAPI's HTTPBearer returns 403 when the header is missing and
    # ``auto_error`` is on. Either 401 or 403 is acceptable — what
    # matters is that no downstream call happens.
    assert resp.status_code in (401, 403)
    assert len(captured["calls"]) == 0


def test_admin_semantic_endpoint_also_forwards(app_and_captured):
    client, captured = app_and_captured
    token = _make_token(groups=["admin"])
    resp = client.post(
        "/query/semantic",
        json={"query": "find customers"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert len(captured["calls"]) == 1
    assert captured["calls"][0]["headers"][_AUTH_HEADER] == f"Bearer {token}"
