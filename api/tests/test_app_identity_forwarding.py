"""
Property-based test for Property 1 (API side) — token forwarded verbatim.

For any synthetic JWT-like token string sent as ``Authorization: Bearer
<token>`` to ``POST /query/nlp``, the API forwards the exact same bytes
to AgentCore Runtime on the outgoing ``Authorization`` header of the
raw HTTPS invocation. No stripping, rewriting, or re-signing.

The API now bypasses the AWS SDK for CUSTOM_JWT runtimes (AWS docs state
"If you plan on integrating your agent with OAuth, you can't use the AWS
SDK to call InvokeAgentRuntime"), so we stub ``requests.post`` and
inspect the recorded headers.

Strategy: ``st.text`` constrained to a JWT-like alphabet (base64url chars
plus dots) with length 10..2000. This covers the full compact-serialization
shape of real Cognito ID tokens (header.payload.signature) and a range of
pathological edge-cases (short tokens, very long tokens, only-dots).

Oracle: the bytes on the captured ``Authorization`` header equal the
bytes that entered on the request's ``Authorization: Bearer <token>``
header.

To avoid coupling the property to JWT signature validity (which is
orthogonal to the forwarding logic), ``_get_signing_key`` and
``jwt.decode`` are monkeypatched to accept any token and return
admin-group claims. The actual JWT validation path is covered by
``api/tests/test_app.py`` and ``api/tests/test_persona_extraction.py``.

Validates: Requirements 5.1, 6.2, 12.1
Design: §Property-Based Testing Plan row 1 (API side)
Property: 1 (partial — API side) — Identity preservation: token forwarded verbatim
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st


# ---------------------------------------------------------------------------
# JWT-like alphabet
# ---------------------------------------------------------------------------
# Real JWTs are three base64url segments joined by dots. We use the full
# base64url alphabet plus ``.`` so Hypothesis can explore both well-formed
# three-segment strings and degenerate ones (all dots, no dots, leading/
# trailing dots) — the forwarding logic must treat the token as opaque
# bytes regardless.
_TOKEN_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "-_."
)


# ---------------------------------------------------------------------------
# requests.post stub
# ---------------------------------------------------------------------------


def _build_capturing_post() -> tuple[Any, dict[str, Any]]:
    """Return ``(fake_post, captured)``.

    Each call to ``fake_post`` is recorded into ``captured["calls"]`` as
    a dict with ``url``, ``headers``, ``data``. The stub always returns
    a minimal success response so the API-side flow can parse it.
    """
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
            ' "referencedRelationships": []}'
        )
        return resp

    return _fake_post, captured


# ---------------------------------------------------------------------------
# Fixture: TestClient with JWT + requests.post patched
# ---------------------------------------------------------------------------


@pytest.fixture
def app_client(monkeypatch: pytest.MonkeyPatch):
    """Build a FastAPI ``TestClient`` for ``api.app`` where:

    - ``SKIP_AUTH`` is unset.
    - ``_get_signing_key`` / ``jwt.decode`` accept any token and return
      admin-group claims.
    - ``api.agent_client.requests.post`` is swapped for a capturing stub
      that records the outgoing ``Authorization`` header.
    """
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("COGNITO_USER_POOL_ID", "us-east-1_TestPool")
    monkeypatch.setenv("COGNITO_APP_CLIENT_ID", "test-client-id")

    from api import agent_client
    from api import app as app_module

    monkeypatch.delenv("SKIP_AUTH", raising=False)

    app_module._jwks_cache = {"keys": []}
    app_module._jwks_cache_time = time.time()
    app_module.COGNITO_ISSUER = (
        "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TestPool"
    )
    app_module.COGNITO_APP_CLIENT_ID = "test-client-id"

    # Accept any token.
    monkeypatch.setattr(app_module, "_get_signing_key", lambda token: "fake-key")
    monkeypatch.setattr(
        app_module.jwt,
        "decode",
        lambda token, key, **kwargs: {
            "sub": "test-user",
            "cognito:username": "testuser",
            "cognito:groups": ["admin"],
            "aud": "test-client-id",
            "iss": app_module.COGNITO_ISSUER,
            "exp": int(time.time()) + 3600,
        },
    )

    # Capturing HTTPS stub for the OAuth data-plane path.
    fake_post, captured = _build_capturing_post()
    monkeypatch.setattr(agent_client.requests, "post", fake_post)

    # Ensure mock mode is OFF and ARN is set.
    monkeypatch.setattr(agent_client, "SKIP_AUTH", False)
    monkeypatch.setattr(
        agent_client,
        "AGENTCORE_RUNTIME_AGENT_ARN",
        "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/UnifiedAgent-xyz",
    )

    client = TestClient(app_module.app)
    return client, captured


# ---------------------------------------------------------------------------
# Property 1 (API side) — token forwarded verbatim
# ---------------------------------------------------------------------------


@given(
    token=st.text(
        min_size=10,
        max_size=2000,
        alphabet=_TOKEN_ALPHABET,
    )
)
@settings(
    max_examples=100,
    deadline=None,
    # Reusing a single TestClient across examples is intentional — the
    # per-example work is a single HTTP round-trip against an in-process
    # ASGI app with no I/O.
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
# Feature: lakeformation-identity-propagation
# Property: 1 (API side) — Identity preservation, token forwarded verbatim
# Validates: Requirements 5.1, 6.2, 12.1
def test_token_forwarded_verbatim(app_client, token: str) -> None:
    """For any synthetic token sent on ``Authorization: Bearer <token>``,
    the bytes on the outgoing ``Authorization`` header of the raw HTTPS
    invocation equal the bytes the API received.
    """
    client, captured = app_client

    # Reset snapshot between examples so a prior example's header cannot
    # be mistaken for the current one.
    captured["calls"] = []

    resp = client.post(
        "/query/nlp",
        json={"query": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert resp.status_code == 200, (
        f"/query/nlp returned {resp.status_code} for token {token!r}: "
        f"{resp.text}"
    )
    assert len(captured["calls"]) == 1, (
        f"expected exactly one downstream POST per request, "
        f"got {len(captured['calls'])}"
    )

    headers = captured["calls"][0]["headers"]
    assert "Authorization" in headers, (
        f"Authorization header was not set on the downstream request. "
        f"Captured headers: {headers!r}"
    )

    # The identity preservation claim: byte-for-byte equality.
    expected = f"Bearer {token}"
    assert headers["Authorization"] == expected, (
        f"Token was not forwarded verbatim.\n"
        f"  Input Authorization: Bearer {token!r}\n"
        f"  Forwarded Authorization: {headers['Authorization']!r}"
    )
