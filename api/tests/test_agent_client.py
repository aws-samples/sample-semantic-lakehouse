"""
Unit tests for api/agent_client.py — the AgentCore Runtime client.

Tests cover:
- Timeout handling (AgentTimeoutError propagation)
- Error mapping (AgentInvocationError propagation)
- Correct payload construction for NLP, semantic, and ontology sync calls
- Mock mode returns correct fields for all query types

All tests mock boto3 — no real AWS calls are made.

_Requirements: 3.1, 3.3, 3.4, 3.5, 3.6, 3.7_
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from api.agent_client import (
    AgentInvocationError,
    AgentTimeoutError,
    invoke_nlp_query,
    invoke_neptune_query,
    invoke_ontology_builder,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.get_event_loop().run_until_complete(coro)


# A fake agent ARN used when mock mode is disabled.
_FAKE_UNIFIED_ARN = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/AGENTID/ALIASID"
_FAKE_ONTOLOGY_ARN = "arn:aws:bedrock:us-east-1:123456789012:agent-alias/ONTOID/ALIASID"


# ---------------------------------------------------------------------------
# 1. Timeout handling — AgentTimeoutError propagates
# ---------------------------------------------------------------------------

class TestTimeoutHandling:
    """Validates: Requirement 3.4 — 60s timeout raises AgentTimeoutError."""

    def test_nlp_query_propagates_timeout(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentTimeoutError("timed out after 60s"),
             ):
            with pytest.raises(AgentTimeoutError, match="timed out"):
                _run(invoke_nlp_query("test query"))

    def test_neptune_query_propagates_timeout(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentTimeoutError("timed out after 60s"),
             ):
            with pytest.raises(AgentTimeoutError, match="timed out"):
                _run(invoke_neptune_query("test query"))

    def test_ontology_builder_propagates_timeout(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_ONTOLOGY_AGENT_ARN", _FAKE_ONTOLOGY_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentTimeoutError("timed out after 60s"),
             ):
            with pytest.raises(AgentTimeoutError, match="timed out"):
                _run(invoke_ontology_builder())


# ---------------------------------------------------------------------------
# 2. Error mapping — AgentInvocationError propagates
# ---------------------------------------------------------------------------

class TestErrorMapping:
    """Validates: Requirement 3.6 — Runtime failure maps to AgentInvocationError."""

    def test_nlp_query_propagates_invocation_error(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentInvocationError("Agent invocation failed"),
             ):
            with pytest.raises(AgentInvocationError, match="invocation failed"):
                _run(invoke_nlp_query("test query"))

    def test_neptune_query_propagates_invocation_error(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentInvocationError("Agent invocation failed"),
             ):
            with pytest.raises(AgentInvocationError, match="invocation failed"):
                _run(invoke_neptune_query("test query"))

    def test_ontology_builder_propagates_invocation_error(self):
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_ONTOLOGY_AGENT_ARN", _FAKE_ONTOLOGY_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 side_effect=AgentInvocationError("Agent invocation failed"),
             ):
            with pytest.raises(AgentInvocationError, match="invocation failed"):
                _run(invoke_ontology_builder())



# ---------------------------------------------------------------------------
# 3. Payload construction — NLP calls
# ---------------------------------------------------------------------------

class TestNLPPayloadConstruction:
    """Validates: Requirements 3.1, 3.3 — correct payload sent for NLP queries."""

    def test_invoke_nlp_query_sends_correct_payload(self):
        mock_response = {
            "results": [{"id": 1}],
            "referencedEntities": ["customers"],
            "referencedRelationships": ["belongs_to"],
        }
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 return_value=mock_response,
             ) as mock_invoke:
            _run(invoke_nlp_query("test query"))

        mock_invoke.assert_called_once_with(
            _FAKE_UNIFIED_ARN,
            {"query": "test query", "queryType": "nlp"},
            inbound_token=None,
        )


# ---------------------------------------------------------------------------
# 4. Payload construction — semantic calls
# ---------------------------------------------------------------------------

class TestSemanticPayloadConstruction:
    """Validates: Requirements 3.1, 3.3 — correct payload sent for semantic queries."""

    def test_invoke_neptune_query_sends_correct_payload(self):
        mock_response = {
            "nodes": [{"id": "customers"}],
            "edges": [{"source": "a", "target": "b"}],
            "matchedNodeIds": ["customers"],
        }
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", _FAKE_UNIFIED_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 return_value=mock_response,
             ) as mock_invoke:
            _run(invoke_neptune_query("test query"))

        mock_invoke.assert_called_once_with(
            _FAKE_UNIFIED_ARN,
            {"query": "test query", "queryType": "semantic"},
            inbound_token=None,
        )


# ---------------------------------------------------------------------------
# 5. Payload construction — ontology sync calls
# ---------------------------------------------------------------------------

class TestOntologySyncPayloadConstruction:
    """Validates: Requirement 3.5 — correct payload sent for ontology sync."""

    def test_invoke_ontology_builder_sends_correct_payload(self):
        mock_response = {
            "syncTimestamp": "2025-01-01T00:00:00Z",
            "entityCounts": {"vertices": 5, "edges": 3},
        }
        with patch("api.agent_client._should_mock", return_value=(False, "")), \
             patch("api.agent_client.AGENTCORE_ONTOLOGY_AGENT_ARN", _FAKE_ONTOLOGY_ARN), \
             patch(
                 "api.agent_client._invoke_agent",
                 new_callable=AsyncMock,
                 return_value=mock_response,
             ) as mock_invoke:
            _run(invoke_ontology_builder())

        mock_invoke.assert_called_once_with(
            _FAKE_ONTOLOGY_ARN,
            {"action": "sync"},
            inbound_token=None,
        )


# ---------------------------------------------------------------------------
# 6. Mock mode — NLP query type
# ---------------------------------------------------------------------------

class TestMockModeNLP:
    """Validates: Requirement 3.7 — mock mode returns correct NLP fields."""

    def test_mock_nlp_returns_expected_fields(self):
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            result = _run(invoke_nlp_query("top customers"))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        assert "results" in result
        assert "referencedEntities" in result
        assert "referencedRelationships" in result
        assert isinstance(result["results"], list)
        mock_invoke.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Mock mode — semantic query type
# ---------------------------------------------------------------------------

class TestMockModeSemantic:
    """Validates: Requirement 3.7 — mock mode returns correct semantic fields."""

    def test_mock_semantic_returns_expected_fields(self):
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            result = _run(invoke_neptune_query("find customer entities"))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        assert "nodes" in result
        assert "edges" in result
        assert "matchedNodeIds" in result
        assert isinstance(result["nodes"], list)
        mock_invoke.assert_not_called()


# ---------------------------------------------------------------------------
# 8. Mock mode — ontology sync
# ---------------------------------------------------------------------------

class TestMockModeOntologySync:
    """Validates: Requirement 3.7 — mock mode returns correct ontology sync fields."""

    def test_mock_ontology_sync_returns_expected_fields(self):
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            result = _run(invoke_ontology_builder())

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        assert "syncTimestamp" in result
        assert "entityCounts" in result
        assert isinstance(result["entityCounts"], dict)
        assert "vertices" in result["entityCounts"]
        assert "edges" in result["entityCounts"]
        mock_invoke.assert_not_called()
