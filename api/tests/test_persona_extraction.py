"""
Unit tests for ``api.app.get_persona_and_token``.

Covers:

- Persona resolution from ``cognito:groups`` (admin only, bi only,
  admin+bi, admin+other+readonly, bi among others).
- ``only other`` groups → HTTP 401 with ``detail="no_persona_group"``.
- Missing ``Authorization`` header → HTTP 401.
- Expired token → HTTP 401 (via ``jwt.ExpiredSignatureError``).
- Invalid signature → HTTP 401 (via ``jwt.InvalidTokenError``).
- ``SKIP_AUTH=true`` short-circuits to ``("admin", "", mock_claims)``.

The helper delegates JWT validation to ``get_current_user``, which calls
``_get_signing_key(token)`` followed by ``jwt.decode(...)``. We monkeypatch
both to simulate valid, expired, and invalid-signature cases without needing
a real RSA key pair (see ``api/tests/test_app.py`` for the key-pair-based
approach).

Validates: Requirements 5.2, 5.3, 5.4
"""

from __future__ import annotations

from typing import Any

import jwt as pyjwt
import pytest
from fastapi import HTTPException, Request

from api import app as app_module
from api.app import get_persona_and_token


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_request(headers: dict[str, str] | None = None) -> Request:
    """Build a minimal Starlette/FastAPI Request for the dependency."""
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_skip_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure dev mode is off for every test unless the test opts in.

    The env var is also unset as a belt-and-suspenders measure, but the
    authoritative gate lives in ``api.dev_mode._force_for_tests``. Tests
    that need dev mode must call ``_force_for_tests(True)`` explicitly —
    setting ``SKIP_AUTH=true`` alone no longer activates it, because the
    real gate requires three independent signals (see api/dev_mode.py).
    """
    from api.dev_mode import _force_for_tests

    monkeypatch.delenv("SKIP_AUTH", raising=False)
    _force_for_tests(None)  # clear any leftover override from prior tests


@pytest.fixture
def mock_valid_jwt(monkeypatch: pytest.MonkeyPatch):
    """Monkeypatch ``_get_signing_key`` + ``jwt.decode`` to accept any token
    and return the claims provided to the returned setter.

    Usage::

        def test_foo(mock_valid_jwt):
            mock_valid_jwt({"sub": "u1", "cognito:groups": ["admin"]})
            ...
    """
    claims_holder: dict[str, Any] = {"claims": None}

    def _set_claims(claims: dict[str, Any]) -> None:
        claims_holder["claims"] = claims

    monkeypatch.setattr(app_module, "_get_signing_key", lambda token: "fake-key")
    monkeypatch.setattr(
        app_module.jwt,
        "decode",
        lambda token, key, **kwargs: claims_holder["claims"],
    )
    return _set_claims


# ---------------------------------------------------------------------------
# SKIP_AUTH path (Req 5.3 — dev fallback)
# ---------------------------------------------------------------------------


def test_skip_auth_returns_admin_persona(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Activate dev mode via the test-only hook; env-var-alone activation
    # is deliberately broken by the three-signal gate (see api/dev_mode.py).
    from api.dev_mode import _force_for_tests

    _force_for_tests(True)
    try:
        request = _make_request()
        persona, token, claims = get_persona_and_token(request)
        assert persona == "admin"
        assert token == ""
        assert "cognito:groups" in claims
        assert "admin" in claims["cognito:groups"]
    finally:
        _force_for_tests(None)


# ---------------------------------------------------------------------------
# Happy path — persona resolution (Req 5.3)
# ---------------------------------------------------------------------------


def test_admin_only_group_resolves_to_admin(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u1", "cognito:groups": ["admin"]})
    request = _make_request({"Authorization": "Bearer faketoken"})
    persona, token, claims = get_persona_and_token(request)
    assert persona == "admin"
    assert token == "faketoken"
    assert claims["sub"] == "u1"


def test_bi_only_group_resolves_to_bi(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u2", "cognito:groups": ["bi"]})
    request = _make_request({"Authorization": "Bearer bitoken"})
    persona, token, _claims = get_persona_and_token(request)
    assert persona == "bi"
    assert token == "bitoken"


def test_admin_plus_bi_resolves_to_admin_first_match(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u3", "cognito:groups": ["admin", "bi"]})
    request = _make_request({"Authorization": "Bearer t"})
    persona, _token, _claims = get_persona_and_token(request)
    assert persona == "admin"


def test_admin_plus_other_groups_resolves_to_admin(mock_valid_jwt) -> None:
    mock_valid_jwt(
        {"sub": "u4", "cognito:groups": ["admin", "readonly", "other"]}
    )
    request = _make_request({"Authorization": "Bearer t"})
    persona, _token, _claims = get_persona_and_token(request)
    assert persona == "admin"


def test_bi_among_others_resolves_to_bi(mock_valid_jwt) -> None:
    mock_valid_jwt(
        {"sub": "u5", "cognito:groups": ["readonly", "bi", "other"]}
    )
    request = _make_request({"Authorization": "Bearer t"})
    persona, _token, _claims = get_persona_and_token(request)
    assert persona == "bi"


def test_scalar_group_string_is_coerced_to_list(mock_valid_jwt) -> None:
    """The spec states groups is always a list, but the implementation
    defensively coerces a scalar to a single-element list. Cover the
    coercion path so we don't regress it."""
    mock_valid_jwt({"sub": "u6", "cognito:groups": "admin"})
    request = _make_request({"Authorization": "Bearer t"})
    persona, _token, _claims = get_persona_and_token(request)
    assert persona == "admin"


# ---------------------------------------------------------------------------
# 401 paths (Req 5.4)
# ---------------------------------------------------------------------------


def test_only_other_groups_returns_401_no_persona(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u7", "cognito:groups": ["readonly", "other"]})
    request = _make_request({"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "no_persona_group"


def test_missing_cognito_groups_claim_returns_401(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u8"})  # no cognito:groups field at all
    request = _make_request({"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "no_persona_group"


def test_empty_cognito_groups_returns_401(mock_valid_jwt) -> None:
    mock_valid_jwt({"sub": "u9", "cognito:groups": []})
    request = _make_request({"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    assert excinfo.value.detail == "no_persona_group"


def test_missing_auth_header_returns_401() -> None:
    request = _make_request()  # no Authorization header
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    assert "Authorization" in excinfo.value.detail


def test_malformed_auth_header_returns_401() -> None:
    request = _make_request({"Authorization": "NotBearer xyz"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401


def test_expired_token_returns_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_get_signing_key", lambda token: "fake-key")

    def _raise_expired(token, key, **kwargs):  # noqa: ANN001, ANN202
        raise pyjwt.ExpiredSignatureError("token expired")

    monkeypatch.setattr(app_module.jwt, "decode", _raise_expired)

    request = _make_request({"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    assert "expired" in excinfo.value.detail.lower()


def test_invalid_signature_returns_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_get_signing_key", lambda token: "fake-key")

    def _raise_invalid(token, key, **kwargs):  # noqa: ANN001, ANN202
        raise pyjwt.InvalidTokenError("bad sig")

    monkeypatch.setattr(app_module.jwt, "decode", _raise_invalid)

    request = _make_request({"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as excinfo:
        get_persona_and_token(request)
    assert excinfo.value.status_code == 401
    # get_current_user formats as "Invalid token: <exc>"
    assert "invalid" in excinfo.value.detail.lower()
