"""
Unit tests for the CUSTOM_JWT / OAuth invocation path in
``api.agent_client``.

The previous implementation used a ``before-sign`` botocore event hook
to inject ``X-Amzn-Bedrock-AgentCore-Identity: Bearer <jwt>`` onto a
SigV4-signed ``invoke_agent_runtime`` call. That path is incompatible
with AgentCore Runtimes configured with ``authorizerType: CUSTOM_JWT``
— those reject SigV4 as an "Authorization method mismatch". AWS docs
state: "If you plan on integrating your agent with OAuth, you can't use
the AWS SDK to call InvokeAgentRuntime. Instead, make a HTTPS request
to InvokeAgentRuntime." (API_InvokeAgentRuntime reference.)

So ``api.agent_client._invoke_agent`` now POSTs directly to
``https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{arn}/invocations``
with ``Authorization: Bearer <jwt>`` when ``inbound_token`` is provided.
These tests verify:

- OAuth path: ``requests.post`` called once, URL shape is correct, the
  Authorization + legacy identity headers are both set.
- No-token path: falls through to boto3 SigV4 (legacy).
- Mock mode: no client call at all, token never touched.

Validates: Requirements 6.2, 6.4
"""

from __future__ import annotations

import asyncio
import io
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from api import agent_client


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro):
    """Run an async coroutine synchronously."""
    return asyncio.get_event_loop().run_until_complete(coro)


_FAKE_UNIFIED_ARN = (
    "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/UnifiedAgent-xyz"
)
_IDENTITY_HEADER = "X-Amzn-Bedrock-AgentCore-Identity"
_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
_SUCCESS_BODY = (
    b'{"results": [], "referencedEntities": [], "referencedRelationships": []}'
)


def _build_fake_requests_post():
    """Return ``(fake_post, captured)`` where ``captured`` records each call.

    The stub stands in for ``requests.post``. Each call is recorded with
    url, headers, data, and timeout so tests can assert forwarding
    happened exactly as intended.
    """
    captured: dict[str, Any] = {"calls": []}

    def _fake_post(url, headers=None, data=None, timeout=None, **_kwargs):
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
        resp.text = _SUCCESS_BODY.decode("utf-8")
        return resp

    return _fake_post, captured


# ---------------------------------------------------------------------------
# 1. URL construction
# ---------------------------------------------------------------------------


class TestInvokeUrl:
    """Validates: data-plane URL matches the documented API shape."""

    def test_url_includes_urlencoded_arn(self):
        url = agent_client._make_invoke_url(_FAKE_UNIFIED_ARN)
        # The ARN's ``:`` and ``/`` must be percent-encoded inside the path.
        assert "%3A" in url
        assert "%2F" in url
        # ``runtimes/{arn}/invocations`` path shape.
        assert "/runtimes/" in url
        assert "/invocations" in url

    def test_url_has_qualifier_default(self):
        url = agent_client._make_invoke_url(_FAKE_UNIFIED_ARN)
        assert "qualifier=DEFAULT" in url

    def test_url_uses_configured_region(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(agent_client, "AWS_REGION", "eu-west-2")
        url = agent_client._make_invoke_url(_FAKE_UNIFIED_ARN)
        assert "bedrock-agentcore.eu-west-2.amazonaws.com" in url


# ---------------------------------------------------------------------------
# 2. OAuth path — token provided triggers raw HTTPS POST
# ---------------------------------------------------------------------------


class TestOAuthInvocationPath:
    """Validates: Requirement 6.2 — API forwards caller's JWT on the
    ``Authorization`` header via raw HTTPS (no SigV4)."""

    def test_token_forwarded_as_bearer_on_authorization_header(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        token = "my-test-token-value"
        _run(
            agent_client._invoke_agent(
                _FAKE_UNIFIED_ARN,
                {"query": "test"},
                inbound_token=token,
            )
        )

        assert len(captured["calls"]) == 1
        headers = captured["calls"][0]["headers"]
        assert headers["Authorization"] == f"Bearer {token}"
        # Defence-in-depth: the legacy identity header is set too, so a
        # runtime that inspects either is satisfied.
        assert headers[_IDENTITY_HEADER] == f"Bearer {token}"

    def test_session_id_header_set(self, monkeypatch: pytest.MonkeyPatch):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        _run(
            agent_client._invoke_agent(
                _FAKE_UNIFIED_ARN,
                {"query": "test"},
                inbound_token="tok",
            )
        )

        headers = captured["calls"][0]["headers"]
        assert _SESSION_HEADER in headers
        # UUID4 shape: 36 chars with 4 dashes.
        assert len(headers[_SESSION_HEADER]) == 36

    def test_payload_sent_as_json_bytes(self, monkeypatch: pytest.MonkeyPatch):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        payload = {"query": "hello", "queryType": "nlp"}
        _run(agent_client._invoke_agent(_FAKE_UNIFIED_ARN, payload, inbound_token="t"))

        data = captured["calls"][0]["data"]
        assert isinstance(data, (bytes, bytearray))
        assert json.loads(data.decode("utf-8")) == payload

    def test_http_400_raises_invocation_error(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def _bad_post(url, headers=None, data=None, timeout=None, **_kw):
            resp = MagicMock()
            resp.status_code = 403
            resp.text = "Authorization method mismatch"
            return resp

        monkeypatch.setattr(agent_client.requests, "post", _bad_post)

        with pytest.raises(agent_client.AgentInvocationError, match="HTTP 403"):
            _run(
                agent_client._invoke_agent(
                    _FAKE_UNIFIED_ARN, {"q": "x"}, inbound_token="t"
                )
            )

    def test_network_timeout_raises_timeout_error(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import requests as real_requests

        def _timeout_post(*_a, **_kw):
            raise real_requests.Timeout("boom")

        monkeypatch.setattr(agent_client.requests, "post", _timeout_post)

        with pytest.raises(agent_client.AgentTimeoutError):
            _run(
                agent_client._invoke_agent(
                    _FAKE_UNIFIED_ARN, {"q": "x"}, inbound_token="t"
                )
            )


# ---------------------------------------------------------------------------
# 3. No-token path falls through to SigV4 (boto3)
# ---------------------------------------------------------------------------


class TestSigV4FallbackWhenNoToken:
    """Validates: requests.post is NOT called when no JWT is supplied.

    The legacy SigV4 path stays intact for agents that are not configured
    with CUSTOM_JWT Inbound Auth. The Ontology Builder is the main
    example today.
    """

    def test_no_token_does_not_call_requests_post(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        # Fake boto3 client stand-in for the SigV4 fallback.
        class _FakeBotoClient:
            def __init__(self):
                self.call_count = 0

            def invoke_agent_runtime(self, **_kwargs):
                self.call_count += 1
                body = io.BytesIO(_SUCCESS_BODY)
                return {"response": body}

        fake_boto = _FakeBotoClient()
        monkeypatch.setattr(
            agent_client, "_get_runtime_client", lambda: fake_boto
        )

        _run(
            agent_client._invoke_agent(
                _FAKE_UNIFIED_ARN, {"q": "x"}, inbound_token=None
            )
        )

        assert len(captured["calls"]) == 0
        assert fake_boto.call_count == 1

    def test_empty_string_token_also_falls_back_to_sigv4(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        class _FakeBotoClient:
            def __init__(self):
                self.call_count = 0

            def invoke_agent_runtime(self, **_kwargs):
                self.call_count += 1
                return {"response": io.BytesIO(_SUCCESS_BODY)}

        fake_boto = _FakeBotoClient()
        monkeypatch.setattr(
            agent_client, "_get_runtime_client", lambda: fake_boto
        )

        _run(
            agent_client._invoke_agent(
                _FAKE_UNIFIED_ARN, {"q": "x"}, inbound_token=""
            )
        )

        assert len(captured["calls"]) == 0
        assert fake_boto.call_count == 1


# ---------------------------------------------------------------------------
# 4. Mock mode — never calls either transport
# ---------------------------------------------------------------------------


class TestMockModeNoClientCall:
    """Validates: Requirement 6.4 — mock mode never forwards the token."""

    def test_nlp_mock_mode_does_not_call_requests_or_boto(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        class _FakeBotoClient:
            def __init__(self):
                self.call_count = 0

            def invoke_agent_runtime(self, **_kwargs):
                self.call_count += 1
                return {"response": io.BytesIO(_SUCCESS_BODY)}

        fake_boto = _FakeBotoClient()
        monkeypatch.setattr(
            agent_client, "_get_runtime_client", lambda: fake_boto
        )
        monkeypatch.setattr(agent_client, "SKIP_AUTH", True)

        result = _run(
            agent_client.invoke_nlp_query(
                "top customers", inbound_token="some-token"
            )
        )

        assert result.get("_mock") is True
        assert len(captured["calls"]) == 0
        assert fake_boto.call_count == 0

    def test_semantic_mock_mode_does_not_call_either_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        monkeypatch.setattr(agent_client, "SKIP_AUTH", True)

        result = _run(
            agent_client.invoke_neptune_query(
                "find customer entities", inbound_token="some-token"
            )
        )

        assert result.get("_mock") is True
        assert len(captured["calls"]) == 0

    def test_ontology_mock_mode_does_not_call_either_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        monkeypatch.setattr(agent_client, "SKIP_AUTH", True)

        result = _run(
            agent_client.invoke_ontology_builder(inbound_token="some-token")
        )

        assert result.get("_mock") is True
        assert len(captured["calls"]) == 0

    def test_missing_arn_also_mocks_and_does_not_call_either_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_post, captured = _build_fake_requests_post()
        monkeypatch.setattr(agent_client.requests, "post", fake_post)

        monkeypatch.setattr(agent_client, "SKIP_AUTH", False)
        monkeypatch.setattr(agent_client, "AGENTCORE_RUNTIME_AGENT_ARN", "")

        result = _run(
            agent_client.invoke_nlp_query("anything", inbound_token="some-token")
        )

        assert result.get("_mock") is True
        assert len(captured["calls"]) == 0
