"""Tests for api/app.py — health check and JWT authentication middleware."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from fastapi import Depends
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# RSA key pair for test JWTs
# ---------------------------------------------------------------------------

_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_public_key = _private_key.public_key()

_TEST_KID = "test-kid-001"
_TEST_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
_TEST_CLIENT_ID = "test-client-id"


def _public_jwk() -> dict[str, Any]:
    """Return a JWK dict for the test public key."""
    from jwt.algorithms import RSAAlgorithm

    jwk = RSAAlgorithm.to_jwk(_public_key, as_dict=True)
    jwk["kid"] = _TEST_KID
    jwk["use"] = "sig"
    return jwk


def _make_token(
    claims: dict[str, Any] | None = None,
    expired: bool = False,
    bad_audience: bool = False,
    bad_issuer: bool = False,
) -> str:
    """Create a signed JWT for testing."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": "user-123",
        "iss": "https://bad-issuer" if bad_issuer else _TEST_ISSUER,
        "aud": "wrong-client" if bad_audience else _TEST_CLIENT_ID,
        "iat": now - 60,
        "exp": now - 10 if expired else now + 3600,
        "token_use": "id",
        "cognito:username": "testuser",
        # Default to admin persona so endpoints protected by
        # get_persona_and_token accept the token. Individual tests can
        # override via the ``claims`` kwarg.
        "cognito:groups": ["admin"],
    }
    if claims:
        payload.update(claims)
    return pyjwt.encode(
        payload, _private_key, algorithm="RS256", headers={"kid": _TEST_KID}
    )


# ---------------------------------------------------------------------------
# Fake JWKS response used to patch network calls
# ---------------------------------------------------------------------------

_FAKE_JWKS = {"keys": [_public_jwk()]}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    """Return a TestClient with JWKS fetching patched out."""
    # Patch env vars and JWKS before importing the app module
    env = {
        "AWS_REGION": "us-east-1",
        "COGNITO_USER_POOL_ID": "us-east-1_TestPool",
        "COGNITO_APP_CLIENT_ID": _TEST_CLIENT_ID,
        "NEPTUNE_ENDPOINT": "localhost",
        "S3_TABLE_BUCKET": "test-bucket",
    }
    with patch.dict("os.environ", env):
        # Reset module-level caches
        import api.app as app_module

        app_module._jwks_cache = _FAKE_JWKS
        app_module._jwks_cache_time = time.time()
        app_module.COGNITO_ISSUER = _TEST_ISSUER
        app_module.COGNITO_APP_CLIENT_ID = _TEST_CLIENT_ID

        # Add a dummy protected route for testing auth
        from api.app import app, get_current_user

        @app.get("/protected")
        async def _protected(user: dict = Depends(get_current_user)):
            return {"user": user.get("cognito:username")}

        yield TestClient(app)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestHealthCheck:
    """GET / should return 200 without authentication."""

    def test_returns_ok(self, client: TestClient):
        resp = client.get("/")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert "service" in body

    def test_no_auth_required(self, client: TestClient):
        # No Authorization header — should still succeed
        resp = client.get("/")
        assert resp.status_code == 200


class TestJWTAuthentication:
    """JWT middleware should accept valid tokens and reject invalid ones."""

    def test_valid_token_accepted(self, client: TestClient):
        token = _make_token()
        resp = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        assert resp.json()["user"] == "testuser"

    def test_missing_auth_header_returns_401(self, client: TestClient):
        resp = client.get("/protected")
        assert resp.status_code == 401

    def test_malformed_auth_header_returns_401(self, client: TestClient):
        resp = client.get("/protected", headers={"Authorization": "NotBearer xyz"})
        assert resp.status_code == 401

    def test_expired_token_returns_401(self, client: TestClient):
        token = _make_token(expired=True)
        resp = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401
        assert "expired" in resp.json()["detail"].lower()

    def test_bad_audience_returns_401(self, client: TestClient):
        token = _make_token(bad_audience=True)
        resp = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401

    def test_bad_issuer_returns_401(self, client: TestClient):
        token = _make_token(bad_issuer=True)
        resp = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401

    def test_garbage_token_returns_401(self, client: TestClient):
        resp = client.get(
            "/protected", headers={"Authorization": "Bearer not.a.jwt"}
        )
        assert resp.status_code == 401

    def test_wrong_kid_returns_401(self, client: TestClient):
        """Token signed with unknown kid should be rejected."""
        now = int(time.time())
        token = pyjwt.encode(
            {
                "sub": "user-456",
                "iss": _TEST_ISSUER,
                "aud": _TEST_CLIENT_ID,
                "iat": now,
                "exp": now + 3600,
            },
            _private_key,
            algorithm="RS256",
            headers={"kid": "unknown-kid"},
        )
        resp = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Tests for Task 6.2 — API endpoints
# ---------------------------------------------------------------------------


def _auth_header() -> dict[str, str]:
    """Return a valid Authorization header for testing."""
    return {"Authorization": f"Bearer {_make_token()}"}


class TestGetOntology:
    """GET /ontology — retrieve ontology graph from Neptune."""

    def test_requires_auth(self, client: TestClient):
        resp = client.get("/ontology")
        assert resp.status_code == 401

    def test_returns_ontology_graph(self, client: TestClient):
        fake_graph = {
            "vertices": [
                {"id": "customers", "type": "table", "properties": {"tableName": "customers"}}
            ],
            "edges": [
                {"source": "customers", "target": "sales", "label": "purchased_by", "properties": {}}
            ],
        }
        with patch("api.neptune_client.get_ontology_graph", return_value=fake_graph):
            resp = client.get("/ontology", headers=_auth_header())
        assert resp.status_code == 200
        body = resp.json()
        assert "vertices" in body
        assert "edges" in body
        assert len(body["vertices"]) == 1
        assert len(body["edges"]) == 1

    def test_neptune_error_returns_502(self, client: TestClient):
        with patch(
            "api.neptune_client.get_ontology_graph",
            side_effect=RuntimeError("Neptune unreachable"),
        ):
            resp = client.get("/ontology", headers=_auth_header())
        assert resp.status_code == 502


class TestPostOntologySync:
    """POST /ontology/sync — invoke Ontology Builder Agent."""

    def test_requires_auth(self, client: TestClient):
        resp = client.post("/ontology/sync")
        assert resp.status_code == 401

    def test_agent_invocation_error_returns_502(self, client: TestClient):
        """Agent invocation failure (e.g. Glue access error) → 502."""
        from unittest.mock import AsyncMock
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Glue access denied"),
        ):
            resp = client.post("/ontology/sync", headers=_auth_header())
        assert resp.status_code == 502

    def test_success_response_format(self, client: TestClient):
        import asyncio
        from unittest.mock import AsyncMock

        mock_result = {
            "syncTimestamp": "2024-01-15T10:30:00Z",
            "entityCounts": {"vertices": 42, "edges": 56},
        }
        with patch("api.agent_client.invoke_ontology_builder", new_callable=AsyncMock, return_value=mock_result):
            resp = client.post("/ontology/sync", headers=_auth_header())
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success"
        assert body["syncTimestamp"] == "2024-01-15T10:30:00Z"
        assert body["entityCounts"]["vertices"] == 42
        assert body["entityCounts"]["edges"] == 56

    def test_timeout_returns_504(self, client: TestClient):
        from api.agent_client import AgentTimeoutError
        from unittest.mock import AsyncMock

        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            side_effect=AgentTimeoutError("timed out"),
        ):
            resp = client.post("/ontology/sync", headers=_auth_header())
        assert resp.status_code == 504
        assert "timed out" in resp.json()["detail"].lower()


class TestPostQueryNLP:
    """POST /query/nlp — invoke NLP Query Agent."""

    def test_requires_auth(self, client: TestClient):
        resp = client.post("/query/nlp", json={"query": "test"})
        assert resp.status_code == 401

    def test_agent_invocation_error_returns_502(self, client: TestClient):
        from unittest.mock import AsyncMock
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Agent failed"),
        ):
            resp = client.post("/query/nlp", json={"query": "top customers"}, headers=_auth_header())
        assert resp.status_code == 502

    def test_success_response_format(self, client: TestClient):
        from unittest.mock import AsyncMock

        mock_result = {
            "results": [{"customer_id": "C001", "name": "Alice", "lifetime_value": 15000}],
            "referencedEntities": ["customers", "customer_profiles"],
            "referencedRelationships": ["customer-to-profile"],
        }
        with patch("api.agent_client.invoke_nlp_query", new_callable=AsyncMock, return_value=mock_result):
            resp = client.post(
                "/query/nlp",
                json={"query": "top 10 customers by lifetime value"},
                headers=_auth_header(),
            )
        assert resp.status_code == 200
        body = resp.json()
        assert "results" in body
        assert "referencedEntities" in body
        assert "referencedRelationships" in body
        assert len(body["results"]) == 1

    def test_timeout_returns_504(self, client: TestClient):
        from api.agent_client import AgentTimeoutError
        from unittest.mock import AsyncMock

        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            side_effect=AgentTimeoutError("timed out"),
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "test"},
                headers=_auth_header(),
            )
        assert resp.status_code == 504

    def test_empty_query_rejected(self, client: TestClient):
        resp = client.post("/query/nlp", json={"query": ""}, headers=_auth_header())
        assert resp.status_code == 422  # Pydantic validation error


class TestPostQuerySemantic:
    """POST /query/semantic — invoke Neptune Query Agent."""

    def test_requires_auth(self, client: TestClient):
        resp = client.post("/query/semantic", json={"query": "test"})
        assert resp.status_code == 401

    def test_agent_invocation_error_returns_502(self, client: TestClient):
        from unittest.mock import AsyncMock
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Agent failed"),
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "find entities related to C001"},
                headers=_auth_header(),
            )
        assert resp.status_code == 502

    def test_success_response_format(self, client: TestClient):
        from unittest.mock import AsyncMock

        mock_result = {
            "nodes": [{"id": "customers", "label": "table"}],
            "edges": [{"source": "customers", "target": "sales", "label": "purchased_by"}],
            "matchedNodeIds": ["customers", "sales_transactions"],
        }
        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "find entities related to C001"},
                headers=_auth_header(),
            )
        assert resp.status_code == 200
        body = resp.json()
        assert "nodes" in body
        assert "edges" in body
        assert "matchedNodeIds" in body

    def test_timeout_returns_504(self, client: TestClient):
        from api.agent_client import AgentTimeoutError
        from unittest.mock import AsyncMock

        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            side_effect=AgentTimeoutError("timed out"),
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "test"},
                headers=_auth_header(),
            )
        assert resp.status_code == 504

    def test_empty_query_rejected(self, client: TestClient):
        resp = client.post(
            "/query/semantic", json={"query": ""}, headers=_auth_header()
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Tests for Task 3.2 — Mock mode returns _mock and _mockReason fields
# ---------------------------------------------------------------------------


class TestMockModeOntologySync:
    """POST /ontology/sync — mock mode should return _mock and _mockReason."""

    def test_mock_fields_in_response(self, client: TestClient):
        from unittest.mock import AsyncMock

        mock_result = {
            "syncTimestamp": "2024-01-15T10:30:00Z",
            "entityCounts": {"vertices": 7, "edges": 7},
            "_mock": True,
            "_mockReason": "Running in dev mode (SKIP_AUTH=true).",
        }
        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post("/ontology/sync", headers=_auth_header())
        assert resp.status_code == 200
        body = resp.json()
        assert body["_mock"] is True
        assert body["_mockReason"] == "Running in dev mode (SKIP_AUTH=true)."
        # Core fields should still be present
        assert body["status"] == "success"
        assert body["syncTimestamp"] == "2024-01-15T10:30:00Z"
        assert body["entityCounts"]["vertices"] == 7


class TestMockModeNLPQuery:
    """POST /query/nlp — mock mode should return _mock and _mockReason."""

    def test_mock_fields_in_response(self, client: TestClient):
        from unittest.mock import AsyncMock

        mock_result = {
            "results": [{"customer_id": "C00042", "first_name": "Alice"}],
            "referencedEntities": ["customers"],
            "referencedRelationships": [],
            "_mock": True,
            "_mockReason": "Agent ARN not configured. Set the corresponding environment variable.",
        }
        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "top customers"},
                headers=_auth_header(),
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["_mock"] is True
        assert body["_mockReason"] == "Agent ARN not configured. Set the corresponding environment variable."
        assert "results" in body
        assert "referencedEntities" in body
        assert "referencedRelationships" in body


class TestMockModeSemanticQuery:
    """POST /query/semantic — mock mode should return _mock and _mockReason."""

    def test_mock_fields_in_response(self, client: TestClient):
        from unittest.mock import AsyncMock

        mock_result = {
            "nodes": [{"id": "customers", "label": "Table"}],
            "edges": [{"source": "sales", "target": "customers", "label": "purchased_by"}],
            "matchedNodeIds": ["customers"],
            "_mock": True,
            "_mockReason": "Running in dev mode (SKIP_AUTH=true).",
        }
        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "find customer entities"},
                headers=_auth_header(),
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["_mock"] is True
        assert body["_mockReason"] == "Running in dev mode (SKIP_AUTH=true)."
        assert "nodes" in body
        assert "edges" in body
        assert "matchedNodeIds" in body
