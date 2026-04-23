"""Integration tests for end-to-end API flows.

These tests exercise the full request/response cycle through the FastAPI app,
mocking only the agent backends (ontology builder, NLP query, Neptune query)
and the Neptune direct client. JWT authentication uses the same test helpers
as test_app.py.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, patch

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# RSA key pair for test JWTs (same approach as test_app.py)
# ---------------------------------------------------------------------------

_private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_public_key = _private_key.public_key()

_TEST_KID = "integration-kid-001"
_TEST_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_IntegPool"
_TEST_CLIENT_ID = "integration-client-id"


def _public_jwk() -> dict[str, Any]:
    from jwt.algorithms import RSAAlgorithm

    jwk = RSAAlgorithm.to_jwk(_public_key, as_dict=True)
    jwk["kid"] = _TEST_KID
    jwk["use"] = "sig"
    return jwk


def _make_token(expired: bool = False) -> str:
    now = int(time.time())
    payload = {
        "sub": "integ-user-1",
        "iss": _TEST_ISSUER,
        "aud": _TEST_CLIENT_ID,
        "iat": now - 60,
        "exp": now - 10 if expired else now + 3600,
        "token_use": "id",
        "cognito:username": "integuser",
        # Default to admin persona so endpoints protected by
        # get_persona_and_token accept the token.
        "cognito:groups": ["admin"],
    }
    return pyjwt.encode(
        payload, _private_key, algorithm="RS256", headers={"kid": _TEST_KID}
    )


_FAKE_JWKS = {"keys": [_public_jwk()]}


def _auth_header() -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token()}"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def client():
    """TestClient wired with fake JWKS and patched env vars."""
    env = {
        "AWS_REGION": "us-east-1",
        "COGNITO_USER_POOL_ID": "us-east-1_IntegPool",
        "COGNITO_APP_CLIENT_ID": _TEST_CLIENT_ID,
        "NEPTUNE_ENDPOINT": "localhost",
        "S3_TABLE_BUCKET": "test-bucket",
        "GLUE_DATABASE": "customer360",
    }
    with patch.dict("os.environ", env):
        import api.app as app_module

        app_module._jwks_cache = _FAKE_JWKS
        app_module._jwks_cache_time = time.time()
        app_module.COGNITO_ISSUER = _TEST_ISSUER
        app_module.COGNITO_APP_CLIENT_ID = _TEST_CLIENT_ID

        from api.app import app

        yield TestClient(app)


# ---------------------------------------------------------------------------
# Test: Authentication — requests without JWT return 401
# ---------------------------------------------------------------------------


class TestAuthenticationRequired:
    """All protected endpoints must reject unauthenticated requests."""

    def test_get_ontology_no_auth(self, client: TestClient):
        resp = client.get("/ontology")
        assert resp.status_code == 401

    def test_post_ontology_sync_no_auth(self, client: TestClient):
        resp = client.post("/ontology/sync")
        assert resp.status_code == 401

    def test_post_query_nlp_no_auth(self, client: TestClient):
        resp = client.post("/query/nlp", json={"query": "test"})
        assert resp.status_code == 401

    def test_post_query_semantic_no_auth(self, client: TestClient):
        resp = client.post("/query/semantic", json={"query": "test"})
        assert resp.status_code == 401

    def test_expired_token_rejected(self, client: TestClient):
        headers = {"Authorization": f"Bearer {_make_token(expired=True)}"}
        resp = client.get("/ontology", headers=headers)
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Test: Ontology sync flow — POST /ontology/sync → GET /ontology
# ---------------------------------------------------------------------------


class TestOntologySyncFlow:
    """POST /ontology/sync triggers agent, then GET /ontology returns graph."""

    def test_sync_then_get_returns_updated_graph(self, client: TestClient):
        """Full flow: sync ontology, then retrieve the updated graph."""
        sync_result = {
            "syncTimestamp": "2024-06-01T12:00:00Z",
            "entityCounts": {"vertices": 8, "edges": 12},
        }
        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            return_value=sync_result,
        ):
            sync_resp = client.post("/ontology/sync", headers=_auth_header())

        assert sync_resp.status_code == 200
        sync_body = sync_resp.json()
        assert sync_body["status"] == "success"
        assert sync_body["syncTimestamp"] == "2024-06-01T12:00:00Z"
        assert sync_body["entityCounts"]["vertices"] == 8
        assert sync_body["entityCounts"]["edges"] == 12

        # Now GET /ontology should return the graph from Neptune
        graph_data = {
            "vertices": [
                {
                    "id": "customers",
                    "type": "table",
                    "properties": {
                        "tableName": "customers",
                        "databaseName": "customer360",
                        "columns": ["customer_id", "name", "email"],
                    },
                },
                {
                    "id": "sales_transactions",
                    "type": "table",
                    "properties": {
                        "tableName": "sales_transactions",
                        "databaseName": "customer360",
                        "columns": ["transaction_id", "customer_id", "amount"],
                    },
                },
            ],
            "edges": [
                {
                    "source": "customers",
                    "target": "sales_transactions",
                    "label": "purchased_by",
                    "properties": {"cardinality": "one-to-many"},
                }
            ],
        }
        with patch("api.neptune_client.get_ontology_graph", return_value=graph_data):
            get_resp = client.get("/ontology", headers=_auth_header())

        assert get_resp.status_code == 200
        body = get_resp.json()
        assert len(body["vertices"]) == 2
        assert len(body["edges"]) == 1
        assert body["vertices"][0]["id"] == "customers"
        assert body["edges"][0]["label"] == "purchased_by"

    def test_sync_agent_failure_returns_502(self, client: TestClient):
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Glue access denied"),
        ):
            resp = client.post("/ontology/sync", headers=_auth_header())

        assert resp.status_code == 502
        assert "Glue access denied" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Test: NLP query flow — POST /query/nlp returns results with entities
# ---------------------------------------------------------------------------


class TestNLPQueryFlow:
    """POST /query/nlp returns tabular results with referenced entities."""

    def test_nlp_query_returns_results_with_entities(self, client: TestClient):
        mock_result = {
            "results": [
                {"customer_id": "C001", "name": "Alice Smith", "lifetime_value": 15000},
                {"customer_id": "C002", "name": "Bob Jones", "lifetime_value": 12000},
            ],
            "referencedEntities": ["customers", "customer_profiles"],
            "referencedRelationships": ["customer-to-profile"],
        }
        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "What are the top 10 customers by lifetime value?"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["results"]) == 2
        assert body["results"][0]["customer_id"] == "C001"
        assert "customers" in body["referencedEntities"]
        assert "customer_profiles" in body["referencedEntities"]
        assert "customer-to-profile" in body["referencedRelationships"]

    def test_nlp_query_agent_error_returns_502(self, client: TestClient):
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Unable to translate query to SQL"),
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "something untranslatable"},
                headers=_auth_header(),
            )

        assert resp.status_code == 502
        assert "Unable to translate" in resp.json()["detail"]

    def test_nlp_query_timeout_returns_504(self, client: TestClient):
        from api.agent_client import AgentTimeoutError

        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            side_effect=AgentTimeoutError("timed out"),
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "slow query"},
                headers=_auth_header(),
            )

        assert resp.status_code == 504


# ---------------------------------------------------------------------------
# Test: Semantic query flow — POST /query/semantic returns nodes/edges
# ---------------------------------------------------------------------------


class TestSemanticQueryFlow:
    """POST /query/semantic returns matched nodes and edges."""

    def test_semantic_query_returns_matched_nodes_edges(self, client: TestClient):
        mock_result = {
            "nodes": [
                {"id": "customers", "label": "table", "properties": {"tableName": "customers"}},
                {"id": "sales_transactions", "label": "table", "properties": {"tableName": "sales_transactions"}},
            ],
            "edges": [
                {"source": "customers", "target": "sales_transactions", "label": "purchased_by"},
            ],
            "matchedNodeIds": ["customers", "sales_transactions"],
        }
        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "Find all entities related to customer C001"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["nodes"]) == 2
        assert len(body["edges"]) == 1
        assert "customers" in body["matchedNodeIds"]
        assert "sales_transactions" in body["matchedNodeIds"]

    def test_semantic_query_agent_error_returns_502(self, client: TestClient):
        from api.agent_client import AgentInvocationError

        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            side_effect=AgentInvocationError("Neptune query failed"),
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "bad query"},
                headers=_auth_header(),
            )

        assert resp.status_code == 502
        assert "Neptune query failed" in resp.json()["detail"]

    def test_semantic_query_timeout_returns_504(self, client: TestClient):
        from api.agent_client import AgentTimeoutError

        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            side_effect=AgentTimeoutError("timed out"),
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "slow query"},
                headers=_auth_header(),
            )

        assert resp.status_code == 504


# ---------------------------------------------------------------------------
# Test: End-to-end via _invoke_agent mock (AgentCore Runtime layer)
# ---------------------------------------------------------------------------


class TestEndToEndViaInvokeAgent:
    """Mock _invoke_agent (the boto3 AgentCore Runtime call) to test the full
    API → RuntimeClient → mock AgentCore Runtime → response parsing chain."""

    def test_nlp_flow_through_invoke_agent(self, client: TestClient):
        """POST /query/nlp → invoke_nlp_query → _invoke_agent → response parsing."""
        agent_response = {
            "results": [
                {"id": "R1", "value": 100},
                {"id": "R2", "value": 200},
            ],
            "referencedEntities": ["tableA", "tableB"],
            "referencedRelationships": ["rel_x"],
        }
        arn = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/AGENTID/ALIASID"
        with (
            patch("api.agent_client.SKIP_AUTH", False),
            patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", arn),
            patch(
                "api.agent_client._invoke_agent",
                new_callable=AsyncMock,
                return_value=agent_response,
            ) as mock_invoke,
        ):
            resp = client.post(
                "/query/nlp",
                json={"query": "Show me top customers"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        body = resp.json()
        # Verify correct response structure
        assert "results" in body
        assert "referencedEntities" in body
        assert "referencedRelationships" in body
        assert len(body["results"]) == 2
        assert body["results"][0]["id"] == "R1"
        assert body["referencedEntities"] == ["tableA", "tableB"]
        assert body["referencedRelationships"] == ["rel_x"]
        # Verify _invoke_agent was called with the unified agent ARN
        mock_invoke.assert_called_once()
        call_args = mock_invoke.call_args
        assert "AGENTID" in call_args[0][0]  # agent ARN
        payload = call_args[0][1]
        assert payload["queryType"] == "nlp"
        assert payload["query"] == "Show me top customers"

    def test_semantic_flow_through_invoke_agent(self, client: TestClient):
        """POST /query/semantic → invoke_neptune_query → _invoke_agent → response parsing."""
        agent_response = {
            "nodes": [
                {"id": "n1", "label": "Table", "properties": {"name": "customers"}},
            ],
            "edges": [
                {"source": "n1", "target": "n2", "label": "has_column"},
            ],
            "matchedNodeIds": ["n1"],
        }
        arn = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/AGENTID/ALIASID"
        with (
            patch("api.agent_client.SKIP_AUTH", False),
            patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", arn),
            patch(
                "api.agent_client._invoke_agent",
                new_callable=AsyncMock,
                return_value=agent_response,
            ) as mock_invoke,
        ):
            resp = client.post(
                "/query/semantic",
                json={"query": "Find customer relationships"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        body = resp.json()
        # Verify correct response structure
        assert "nodes" in body
        assert "edges" in body
        assert "matchedNodeIds" in body
        assert len(body["nodes"]) == 1
        assert body["nodes"][0]["id"] == "n1"
        assert len(body["edges"]) == 1
        assert body["matchedNodeIds"] == ["n1"]
        # Verify _invoke_agent was called with semantic queryType
        mock_invoke.assert_called_once()
        payload = mock_invoke.call_args[0][1]
        assert payload["queryType"] == "semantic"

    def test_ontology_sync_flow_through_invoke_agent(self, client: TestClient):
        """POST /ontology/sync → invoke_ontology_builder → _invoke_agent → response parsing."""
        agent_response = {
            "syncTimestamp": "2025-01-15T10:30:00Z",
            "entityCounts": {"vertices": 5, "edges": 3},
        }
        arn = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/ONTOID/ALIASID"
        with (
            patch("api.agent_client.SKIP_AUTH", False),
            patch("api.agent_client.AGENTCORE_ONTOLOGY_AGENT_ARN", arn),
            patch(
                "api.agent_client._invoke_agent",
                new_callable=AsyncMock,
                return_value=agent_response,
            ) as mock_invoke,
        ):
            resp = client.post("/ontology/sync", headers=_auth_header())

        assert resp.status_code == 200
        body = resp.json()
        # Verify correct response structure
        assert body["status"] == "success"
        assert body["syncTimestamp"] == "2025-01-15T10:30:00Z"
        assert body["entityCounts"]["vertices"] == 5
        assert body["entityCounts"]["edges"] == 3
        # Verify _invoke_agent was called with the ontology agent ARN
        mock_invoke.assert_called_once()
        call_args = mock_invoke.call_args
        assert "ONTOID" in call_args[0][0]
        payload = call_args[0][1]
        assert payload["action"] == "sync"


# ---------------------------------------------------------------------------
# Test: Auth chain — agent_client functions are called when auth succeeds
# ---------------------------------------------------------------------------


class TestAuthChainPassthrough:
    """Verify that authenticated requests reach the agent_client layer,
    confirming user context is passed through to AgentCore Runtime invocations."""

    def test_nlp_endpoint_calls_agent_client_with_auth(self, client: TestClient):
        """Authenticated POST /query/nlp invokes invoke_nlp_query."""
        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
            return_value={"results": [], "referencedEntities": [], "referencedRelationships": []},
        ) as mock_fn:
            resp = client.post(
                "/query/nlp",
                json={"query": "test query"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        mock_fn.assert_called_once()
        kwargs = mock_fn.call_args.kwargs
        assert kwargs["query"] == "test query"
        assert kwargs["context"] is None
        # The raw bearer token is forwarded to the agent client for
        # AgentCore Inbound Auth validation.
        assert isinstance(kwargs["inbound_token"], str)
        assert len(kwargs["inbound_token"]) > 0

    def test_semantic_endpoint_calls_agent_client_with_auth(self, client: TestClient):
        """Authenticated POST /query/semantic invokes invoke_neptune_query."""
        with patch(
            "api.agent_client.invoke_neptune_query",
            new_callable=AsyncMock,
            return_value={"nodes": [], "edges": [], "matchedNodeIds": []},
        ) as mock_fn:
            resp = client.post(
                "/query/semantic",
                json={"query": "test semantic"},
                headers=_auth_header(),
            )

        assert resp.status_code == 200
        mock_fn.assert_called_once()
        kwargs = mock_fn.call_args.kwargs
        assert kwargs["query"] == "test semantic"
        assert isinstance(kwargs["inbound_token"], str)
        assert len(kwargs["inbound_token"]) > 0

    def test_sync_endpoint_calls_agent_client_with_auth(self, client: TestClient):
        """Authenticated POST /ontology/sync invokes invoke_ontology_builder.

        Note: unlike ``/query/nlp`` and ``/query/semantic``, ``/ontology/sync``
        intentionally passes ``inbound_token=None`` — the Ontology Builder
        runtime uses SigV4 Inbound Auth (no CUSTOM_JWT authorizer) because
        Neptune has no Lake Formation enforcement and therefore needs no
        per-caller identity propagation (design Property 8). Authentication
        still happens at the API layer; the forwarded token is just not
        needed downstream.
        """
        with patch(
            "api.agent_client.invoke_ontology_builder",
            new_callable=AsyncMock,
            return_value={"syncTimestamp": "2025-01-01T00:00:00Z", "entityCounts": {"vertices": 0, "edges": 0}},
        ) as mock_fn:
            resp = client.post("/ontology/sync", headers=_auth_header())

        assert resp.status_code == 200
        mock_fn.assert_called_once()
        kwargs = mock_fn.call_args.kwargs
        # The API authenticates the caller (_auth_header() provides a
        # valid JWT) but does not forward the token downstream.
        assert kwargs.get("inbound_token") is None

    def test_unauthenticated_request_does_not_call_agent_client(self, client: TestClient):
        """Unauthenticated POST /query/nlp must NOT reach agent_client."""
        with patch(
            "api.agent_client.invoke_nlp_query",
            new_callable=AsyncMock,
        ) as mock_fn:
            resp = client.post("/query/nlp", json={"query": "test"})

        assert resp.status_code == 401
        mock_fn.assert_not_called()
