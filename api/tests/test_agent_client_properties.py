"""
Property-based tests for api/agent_client.py — response parsing.

**Validates: Requirements 1.5, 3.3**

Property 1: Runtime client response parsing preserves structure
    For any valid JSON response from AgentCore Runtime containing either
    NLP fields (results, referencedEntities, referencedRelationships) or
    semantic fields (nodes, edges, matchedNodeIds), the runtime client's
    response parser produces a dict containing exactly those fields with
    their original values.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

# ---------------------------------------------------------------------------
# Strategies for generating realistic agent response payloads
# ---------------------------------------------------------------------------

# Arbitrary JSON-safe dicts for result rows / nodes / edges
_json_primitive = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-10_000, max_value=10_000),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=50),
)

_flat_dict = st.dictionaries(
    keys=st.text(min_size=1, max_size=20),
    values=_json_primitive,
    max_size=8,
)

# NLP response fields
_nlp_results = st.lists(_flat_dict, max_size=10)
_nlp_entities = st.lists(st.text(min_size=1, max_size=30), max_size=10)
_nlp_relationships = st.lists(st.text(min_size=1, max_size=30), max_size=10)

# Semantic response fields
_semantic_nodes = st.lists(_flat_dict, max_size=10)
_semantic_edges = st.lists(_flat_dict, max_size=10)
_semantic_matched_ids = st.lists(st.text(min_size=1, max_size=30), max_size=10)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.get_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------------------
# Property 1 — NLP response parsing preserves structure
# ---------------------------------------------------------------------------


class TestNLPResponseParsingPreservesStructure:
    """
    **Validates: Requirements 1.5, 3.3**

    For any generated NLP response payload, invoke_nlp_query must return
    a dict with exactly {results, referencedEntities, referencedRelationships}
    and the values must equal the originals.
    """

    @given(
        results=_nlp_results,
        entities=_nlp_entities,
        relationships=_nlp_relationships,
    )
    @settings(max_examples=100)
    def test_nlp_parsing_preserves_all_fields(
        self, results, entities, relationships
    ):
        agent_response = {
            "results": results,
            "referencedEntities": entities,
            "referencedRelationships": relationships,
        }

        with patch(
            "api.agent_client._invoke_agent",
            new_callable=AsyncMock,
            return_value=agent_response,
        ), patch(
            "api.agent_client._should_mock",
            return_value=(False, ""),
        ):
            from api.agent_client import invoke_nlp_query

            parsed = _run(invoke_nlp_query("test query"))

        # Exactly the three expected keys
        assert set(parsed.keys()) == {
            "results",
            "referencedEntities",
            "referencedRelationships",
        }

        # Values preserved
        assert parsed["results"] == results
        assert parsed["referencedEntities"] == entities
        assert parsed["referencedRelationships"] == relationships


# ---------------------------------------------------------------------------
# Property 1 — Semantic response parsing preserves structure
# ---------------------------------------------------------------------------


class TestSemanticResponseParsingPreservesStructure:
    """
    **Validates: Requirements 1.5, 3.3**

    For any generated semantic response payload, invoke_neptune_query must
    return a dict with exactly {nodes, edges, matchedNodeIds} and the values
    must equal the originals.
    """

    @given(
        nodes=_semantic_nodes,
        edges=_semantic_edges,
        matched_ids=_semantic_matched_ids,
    )
    @settings(max_examples=100)
    def test_semantic_parsing_preserves_all_fields(
        self, nodes, edges, matched_ids
    ):
        agent_response = {
            "nodes": nodes,
            "edges": edges,
            "matchedNodeIds": matched_ids,
        }

        with patch(
            "api.agent_client._invoke_agent",
            new_callable=AsyncMock,
            return_value=agent_response,
        ), patch(
            "api.agent_client._should_mock",
            return_value=(False, ""),
        ):
            from api.agent_client import invoke_neptune_query

            parsed = _run(invoke_neptune_query("test query"))

        # Exactly the three expected keys
        assert set(parsed.keys()) == {"nodes", "edges", "matchedNodeIds"}

        # Values preserved
        assert parsed["nodes"] == nodes
        assert parsed["edges"] == edges
        assert parsed["matchedNodeIds"] == matched_ids


# ---------------------------------------------------------------------------
# Strategies for Property 2 — Mock mode
# ---------------------------------------------------------------------------

_query_strings = st.text(min_size=0, max_size=200)


# ---------------------------------------------------------------------------
# Property 2 — Mock mode always returns mock indicators
# ---------------------------------------------------------------------------


class TestMockModeSkipAuth:
    """
    **Validates: Requirements 3.7, 6.6**

    Property 2: Mock mode always returns mock indicators.

    When SKIP_AUTH is true, every invocation function must return a dict
    containing ``_mock: True`` and a non-empty ``_mockReason`` string,
    and ``_invoke_agent`` must never be called.
    """

    @given(query=_query_strings)
    @settings(max_examples=100)
    def test_nlp_query_returns_mock_when_skip_auth(self, query):
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_nlp_query

            result = _run(invoke_nlp_query(query))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()

    @given(query=_query_strings)
    @settings(max_examples=100)
    def test_neptune_query_returns_mock_when_skip_auth(self, query):
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_neptune_query

            result = _run(invoke_neptune_query(query))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()

    @given(data=st.data())
    @settings(max_examples=100)
    def test_ontology_builder_returns_mock_when_skip_auth(self, data):
        # data strategy used to satisfy min iterations; ontology builder takes no query
        with patch("api.agent_client.SKIP_AUTH", True), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_ontology_builder

            result = _run(invoke_ontology_builder())

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()


class TestMockModeEmptyArn:
    """
    **Validates: Requirements 3.7, 6.6**

    Property 2: Mock mode always returns mock indicators.

    When agent ARNs are not configured (empty string), every invocation
    function must return a dict containing ``_mock: True`` and a non-empty
    ``_mockReason`` string, and ``_invoke_agent`` must never be called.
    """

    @given(query=_query_strings)
    @settings(max_examples=100)
    def test_nlp_query_returns_mock_when_arn_empty(self, query):
        with patch("api.agent_client.SKIP_AUTH", False), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", ""), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_nlp_query

            result = _run(invoke_nlp_query(query))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()

    @given(query=_query_strings)
    @settings(max_examples=100)
    def test_neptune_query_returns_mock_when_arn_empty(self, query):
        with patch("api.agent_client.SKIP_AUTH", False), \
             patch("api.agent_client.AGENTCORE_RUNTIME_AGENT_ARN", ""), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_neptune_query

            result = _run(invoke_neptune_query(query))

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()

    @given(data=st.data())
    @settings(max_examples=100)
    def test_ontology_builder_returns_mock_when_arn_empty(self, data):
        with patch("api.agent_client.SKIP_AUTH", False), \
             patch("api.agent_client.AGENTCORE_ONTOLOGY_AGENT_ARN", ""), \
             patch("api.agent_client._invoke_agent", new_callable=AsyncMock) as mock_invoke:
            from api.agent_client import invoke_ontology_builder

            result = _run(invoke_ontology_builder())

        assert result["_mock"] is True
        assert isinstance(result["_mockReason"], str)
        assert len(result["_mockReason"]) > 0
        mock_invoke.assert_not_called()
