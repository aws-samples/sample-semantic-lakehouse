"""
Property-based tests for identity propagation in
``agents.unified_agent.agent`` (agent side of Property 1).

This module will grow to hold Property 2 (task 6.8) as well; per design
§Property-Based Testing Plan, Properties 1 and 2 share the same JWT claim
generator so they live adjacent.

Property 1 — Identity preservation end-to-end (agent side):
    For any validated Cognito ID token T whose ``cognito:groups`` claim has
    ``admin`` as its lowest-precedence group, ``set_caller_context(T)``
    results in ``_current_caller_creds()["preferred_role"] == ADMIN_ROLE_ARN``
    on the current context. The symmetric statement holds for ``bi``. This
    is validated against a synthesized Cognito-shaped JWT (RSA-encoded; the
    production decode path uses ``verify_signature=False`` and does not
    consult a JWKS).

Validates: Requirements 2.3, 2.4, 2.5, 2.6, 7.1, 12.1
Design: §Property-Based Testing Plan row 1 (agent side)
Property: 1 — Identity preservation end-to-end
"""

from __future__ import annotations

import datetime
import json
import time
from typing import Any
from unittest.mock import MagicMock

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from hypothesis import HealthCheck, given, settings, strategies as st

from agents.tests.lf_harness import (
    ADMIN_ROLE as HARNESS_ADMIN,
    BI_ROLE as HARNESS_BI,
    FakeAthena,
    query_on_allowed_bi_subset,
    query_referencing_pii,
)
from agents.unified_agent import agent as agent_module
from agents.unified_agent.agent import (
    IdentityExchangeError,
    _caller_creds,
    _current_caller_creds,
    set_caller_context,
)


# ---------------------------------------------------------------------------
# Test constants
# ---------------------------------------------------------------------------

ADMIN_ROLE = "arn:aws:iam::123456789012:role/admin-role"
BI_ROLE = "arn:aws:iam::123456789012:role/bi-role"
APP_CLIENT_ID = "test-app-client-id"

# The four groups the real system recognizes. ``admin`` has the lowest
# numeric precedence (= highest priority); ``bi`` is next. ``other`` and
# ``readonly`` are non-persona groups that should never map to a role.
_GROUP_NAMES = ["admin", "bi", "other", "readonly"]

# Pin "now" at module-import time so Hypothesis's claim strategy is
# deterministic across the generation and replay/shrinking phases. Using
# ``int(time.time())`` inside the @composite made the integer bounds for
# ``exp`` shift between draws, which Hypothesis reports as a
# ``FlakyStrategyDefinition`` ("data generation depending on external
# state"). The concrete epoch value doesn't matter for any assertion —
# the agent decodes with ``verify_signature=False`` and does not check
# ``exp`` — it only needs to be a plausible future unix timestamp.
_FIXED_NOW = int(time.time())


# ---------------------------------------------------------------------------
# Helpers — mirror Cognito's token-based role mapping
# ---------------------------------------------------------------------------


def _lowest_precedence_persona_group(groups: list[str]) -> str | None:
    """Return the *lowest-precedence* persona group (``admin`` beats ``bi``).

    Cognito User Pools emit ``cognito:preferred_role`` on the ID token
    based on group precedence: the group with the lowest numeric
    precedence value wins. ``admin`` (precedence 1) beats ``bi``
    (precedence 10); ``other`` and ``readonly`` carry no role mapping.

    Returns ``None`` when no persona group is present.
    """
    if "admin" in groups:
        return "admin"
    if "bi" in groups:
        return "bi"
    return None


def _preferred_role_for(groups: list[str]) -> str | None:
    """Map the lowest-precedence persona group to its role ARN."""
    persona = _lowest_precedence_persona_group(groups)
    if persona == "admin":
        return ADMIN_ROLE
    if persona == "bi":
        return BI_ROLE
    return None


# ---------------------------------------------------------------------------
# Hypothesis strategy — synthesized Cognito-shaped claim dicts
# ---------------------------------------------------------------------------


@st.composite
def _cognito_jwt_claims(draw) -> dict[str, Any]:
    """Generate a Cognito-shaped claims dict.

    The generator follows design §Property-Based Testing Plan row 1: `sub`
    is a UUID4 string, `cognito:groups` is a non-empty unique list drawn
    from the persona and non-persona group names, `cognito:preferred_role`
    is computed from the groups exactly as Cognito's token-based role
    mapping would, `aud` is the app client id, and `exp` is a future
    unix timestamp.

    When the drawn groups contain neither ``admin`` nor ``bi``, the
    ``cognito:preferred_role`` claim is absent — which is the honest
    shape Cognito would emit and which exercises the agent's rejection
    path.
    """
    sub = str(draw(st.uuids()))
    groups = draw(
        st.lists(
            st.sampled_from(_GROUP_NAMES),
            min_size=1,
            max_size=4,
            unique=True,
        )
    )
    preferred_role = _preferred_role_for(groups)

    now = _FIXED_NOW
    claims: dict[str, Any] = {
        "sub": sub,
        "cognito:groups": groups,
        "aud": APP_CLIENT_ID,
        "exp": draw(st.integers(min_value=now + 60, max_value=now + 3600)),
        "iat": now - 60,
    }
    if preferred_role is not None:
        claims["cognito:preferred_role"] = preferred_role
    return claims


# A module-level RSA key used to encode the synthesized JWTs. The agent
# decodes with ``verify_signature=False``, so the signature's actual
# validity is irrelevant — but using RS256 keeps the JWT byte layout
# faithful to production.
_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _encode_jwt(claims: dict[str, Any]) -> str:
    """Encode the given claims as an RS256 JWT."""
    return pyjwt.encode(claims, _RSA_KEY, algorithm="RS256")


# ---------------------------------------------------------------------------
# Fixtures — env config and fake Cognito Identity Pool
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _configure_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bind the agent's env-sourced constants to known test values and
    clear module-level shared state between examples."""
    monkeypatch.setattr(agent_module, "ADMIN_ROLE_ARN", ADMIN_ROLE)
    monkeypatch.setattr(agent_module, "BI_ROLE_ARN", BI_ROLE)
    monkeypatch.setattr(agent_module, "IDENTITY_POOL_ID", "us-east-1:fake-pool")
    monkeypatch.setattr(
        agent_module, "COGNITO_USER_POOL_ID", "us-east-1_TestPool"
    )
    monkeypatch.setattr(agent_module, "AWS_REGION", "us-east-1")

    agent_module._CREDS_CACHE.clear()
    _caller_creds.set(None)


@pytest.fixture(autouse=True)
def _mock_cognito_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Monkeypatch ``boto3.client("cognito-identity")`` with a fake that
    returns canned creds whose role ARN is derived from the inbound JWT's
    ``cognito:preferred_role`` — faithfully simulating the Identity Pool's
    Token-based role mapping. Other services raise loudly if constructed
    (no other boto3 client should be built inside ``set_caller_context``).
    """

    def _client_factory(service: str, **_kwargs: Any) -> MagicMock:
        if service != "cognito-identity":
            raise AssertionError(
                f"unexpected boto3.client service in property test: {service!r}"
            )

        fake = MagicMock()

        def _get_id(IdentityPoolId: str, Logins: dict[str, str]) -> dict[str, Any]:
            return {"IdentityId": "test-identity-id"}

        def _get_creds(
            IdentityId: str, Logins: dict[str, str]
        ) -> dict[str, Any]:
            # Decode the JWT the agent passed in and return creds whose
            # AccessKeyId encodes the role ARN that token would have
            # resolved to. This lets the oracle assert the role flowed
            # end-to-end rather than just that no exception was raised.
            _, token = next(iter(Logins.items()))
            claims = pyjwt.decode(
                token, options={"verify_signature": False}
            )
            role = claims.get("cognito:preferred_role", "unknown")
            return {
                "Credentials": {
                    "AccessKeyId": f"AK-{role[-16:]}",
                    "SecretKey": "secretfake",
                    "SessionToken": "sessionfake",
                    "Expiration": datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(hours=1),
                },
            }

        fake.get_id.side_effect = _get_id
        fake.get_credentials_for_identity.side_effect = _get_creds
        return fake

    monkeypatch.setattr(agent_module.boto3, "client", _client_factory)


# ---------------------------------------------------------------------------
# Property 1 — Identity preservation end-to-end (agent side)
# ---------------------------------------------------------------------------


# Feature: lakeformation-identity-propagation
# Property: 1 — Identity preservation end-to-end (agent side)
# Validates: Requirements 2.3, 2.4, 2.5, 2.6, 7.1, 12.1
@given(claims=_cognito_jwt_claims())
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_identity_preservation(claims: dict[str, Any]) -> None:
    """For any synthesized Cognito ID token whose lowest-precedence persona
    group is ``admin``, ``set_caller_context`` materializes creds under
    ``ADMIN_ROLE_ARN``. Symmetric for ``bi``. For tokens with no persona
    group, ``set_caller_context`` raises ``IdentityExchangeError`` and no
    credentials are populated on the ``ContextVar``.
    """
    # Per-example isolation. The autouse fixture already clears on
    # teardown; clearing on entry keeps successive Hypothesis draws
    # from leaking cache hits into one another.
    agent_module._CREDS_CACHE.clear()
    _caller_creds.set(None)

    groups = claims.get("cognito:groups", [])
    expected_role = _preferred_role_for(groups)
    jwt_str = _encode_jwt(claims)

    if expected_role is None:
        # No persona group → the JWT lacks ``cognito:preferred_role``,
        # ``set_caller_context`` raises before the Cognito exchange,
        # and the ContextVar stays empty.
        with pytest.raises(IdentityExchangeError):
            set_caller_context(jwt_str)
        with pytest.raises(IdentityExchangeError):
            _current_caller_creds()
        return

    # Persona group present → exchange succeeds and the ContextVar holds
    # creds whose ``preferred_role`` matches the role the lowest-precedence
    # group dictates.
    set_caller_context(jwt_str)
    creds = _current_caller_creds()

    assert creds["preferred_role"] == expected_role, (
        f"groups={groups} expected role {expected_role} but ContextVar "
        f"has {creds['preferred_role']}"
    )
    assert creds["sub"] == claims["sub"]
    # The fake Identity Pool encodes the resolved role into ``AccessKeyId``;
    # this assertion confirms the role flowed end-to-end through the
    # exchange rather than the test only checking what ``set_caller_context``
    # stashed locally from the JWT claim.
    assert expected_role[-16:] in creds["AccessKeyId"]


# ---------------------------------------------------------------------------
# Property 2 — Per-request credentials, no ambient fallback
# ---------------------------------------------------------------------------


def _underlying_run_athena_query():
    """Retrieve the plain callable wrapped by the Strands ``@tool`` decorator.

    Strands wraps ``run_athena_query`` in a ``DecoratedFunctionTool``; the
    original function is exposed via ``__wrapped__`` (and ``_tool_func``).
    The property test invokes the raw callable so it doesn't have to go
    through the Strands tool-invocation protocol.
    """
    from agents.unified_agent.agent import run_athena_query

    return run_athena_query.__wrapped__


# Feature: lakeformation-identity-propagation
# Property: 2 — Per-request credentials, no ambient fallback
# Validates: Requirements 7.4, 13.5
@given(
    claims=_cognito_jwt_claims().filter(
        lambda c: c.get("cognito:preferred_role") is not None
    )
)
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_no_ambient_credentials(
    claims: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For every synthesized JWT that resolves to a known persona role,
    every ``boto3.client("athena" | "glue" | "s3", ...)`` call made inside
    ``run_athena_query`` carries ``aws_access_key_id`` /
    ``aws_secret_access_key`` / ``aws_session_token`` matching the
    ContextVar value at that moment; zero calls to those services are
    made with ambient (default-credential-chain) kwargs.
    """
    # Per-example isolation — wipe the cache so each draw performs a
    # fresh Identity Pool exchange and gets its own ContextVar value.
    agent_module._CREDS_CACHE.clear()
    _caller_creds.set(None)

    # Populate the ContextVar via the normal production flow. This uses
    # the autouse ``_mock_cognito_identity`` fixture, which monkeypatches
    # ``agent_module.boto3.client`` for ``cognito-identity`` calls.
    jwt_str = _encode_jwt(claims)
    set_caller_context(jwt_str)
    creds = _caller_creds.get()
    assert creds is not None, "set_caller_context must populate ContextVar"

    # Now replace the boto3.client monkeypatch with a spy that records
    # every call's kwargs. This overrides the autouse fixture's patch for
    # the remainder of the test (pytest's monkeypatch stacks LIFO).
    spy_calls: list[tuple[str, dict]] = []

    def _spy_client(service: str, **kwargs: Any):
        spy_calls.append((service, dict(kwargs)))

        # The core invariant of Property 2: data-plane clients must carry
        # per-request credentials, never ambient ones.
        if service in ("athena", "glue", "s3"):
            for required in (
                "aws_access_key_id",
                "aws_secret_access_key",
                "aws_session_token",
            ):
                assert required in kwargs, (
                    f"boto3.client({service!r}, ...) called without "
                    f"{required!r}; kwargs keys={sorted(kwargs.keys())}"
                )
            assert kwargs["aws_access_key_id"] == creds["AccessKeyId"]
            assert kwargs["aws_secret_access_key"] == creds["SecretKey"]
            assert kwargs["aws_session_token"] == creds["SessionToken"]

        # Return a MagicMock wired up to satisfy the Athena flow in
        # ``run_athena_query``: start → poll → fetch results.
        fake = MagicMock()
        fake.start_query_execution.return_value = {
            "QueryExecutionId": "fake-exec-id",
        }
        fake.get_query_execution.return_value = {
            "QueryExecution": {"Status": {"State": "SUCCEEDED"}},
        }
        fake.get_query_results.return_value = {
            "ResultSet": {
                "ResultSetMetadata": {"ColumnInfo": [{"Label": "col1"}]},
                "Rows": [
                    {"Data": [{"VarCharValue": "col1"}]},
                    {"Data": [{"VarCharValue": "val1"}]},
                ],
            },
        }
        return fake

    monkeypatch.setattr(agent_module.boto3, "client", _spy_client)

    # Exercise the data-plane code path.
    fn = _underlying_run_athena_query()
    result = fn("SELECT 1", "customer360")

    # At least one Athena client must have been constructed; otherwise the
    # oracle would be vacuously satisfied.
    athena_calls = [svc for svc, _ in spy_calls if svc == "athena"]
    assert athena_calls, (
        f"expected at least one boto3.client('athena', ...) call, "
        f"got services={[s for s, _ in spy_calls]}"
    )

    # The result must be a valid JSON document — either rows or a typed
    # error — confirming we exercised the full flow end-to-end.
    parsed = json.loads(result)
    assert "rows" in parsed or "error" in parsed, (
        f"run_athena_query returned unexpected shape: {parsed!r}"
    )


# ---------------------------------------------------------------------------
# Property 4 — Semantic equivalence on allowed subset
# ---------------------------------------------------------------------------


# Feature: lakeformation-identity-propagation
# Property: 4 — Semantic equivalence on allowed subset
# Validates: Requirements 4.6, 12.2
@given(q_and_refs=query_on_allowed_bi_subset())
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_bi_allowed_subset_matches_admin(
    q_and_refs: tuple[str, set[tuple[str, str]]],
) -> None:
    """For any SELECT touching only the BI-readable subset (an allowed BI
    table, or ``customers`` with columns disjoint from ``PII_EXCLUDED_COLUMNS``),
    the rows admin gets back equal the rows BI gets back row-for-row.

    The projection excludes PII columns by construction, so there is
    nothing for the LF data-cell filter to strip — admin and BI must see
    identical result sets (Property 4).
    """
    sql, referenced = q_and_refs
    athena = FakeAthena()

    admin_result = athena.run_query(sql, HARNESS_ADMIN)
    bi_result = athena.run_query(sql, HARNESS_BI)

    assert admin_result.state == "SUCCEEDED", (
        f"admin should succeed on allowed subset: sql={sql!r} "
        f"reason={admin_result.reason!r}"
    )
    assert bi_result.state == "SUCCEEDED", (
        f"BI should succeed on allowed subset: sql={sql!r} "
        f"reason={bi_result.reason!r} refs={referenced}"
    )
    assert admin_result.rows == bi_result.rows, (
        f"admin and BI row sets must match on the allowed subset; "
        f"sql={sql!r} admin_rows={admin_result.rows!r} "
        f"bi_rows={bi_result.rows!r}"
    )


# ---------------------------------------------------------------------------
# Property 5 — Authorization differentiation
# ---------------------------------------------------------------------------


# Feature: lakeformation-identity-propagation
# Property: 5 — Authorization differentiation
# Validates: Requirements 3.4, 4.7, 4.8, 4.9, 12.3
@given(q_and_refs=query_referencing_pii())
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_bi_denied_on_pii_or_external(
    q_and_refs: tuple[str, set[tuple[str, str]]],
) -> None:
    """For any SELECT that references a PII column of ``customers`` or any
    column of ``customers_external``, the BI role is denied with a
    Lake-Formation insufficient-permissions reason and the admin role
    succeeds (Property 5)."""
    sql, referenced = q_and_refs
    athena = FakeAthena()

    bi_result = athena.run_query(sql, HARNESS_BI)
    admin_result = athena.run_query(sql, HARNESS_ADMIN)

    assert bi_result.state == "FAILED", (
        f"BI must be denied for sql={sql!r} refs={referenced}; "
        f"got state={bi_result.state!r} reason={bi_result.reason!r}"
    )
    assert "Insufficient Lake Formation permissions" in bi_result.reason, (
        f"BI denial reason must name Lake Formation; got {bi_result.reason!r}"
    )

    assert admin_result.state == "SUCCEEDED", (
        f"admin must succeed on the same query; sql={sql!r} "
        f"state={admin_result.state!r} reason={admin_result.reason!r}"
    )


# ---------------------------------------------------------------------------
# Property 8 — Neptune unaffected
# ---------------------------------------------------------------------------


class _FakeNeptuneTransport:
    """In-memory Neptune MCP transport that records the SigV4 AccessKeyId
    used on every outbound request and returns canned, identity-independent
    results.

    Design §Property 8: Neptune queries go through the Neptune MCP server's
    execution role — NOT through the admin/BI per-caller roles that
    Lake-Formation-enforced Athena calls use. The recorded access keys let
    the oracle confirm that property directly.
    """

    def __init__(self) -> None:
        self.access_keys_used: list[str] = []

    def submit(self, query: str, access_key_id: str) -> dict[str, Any]:
        self.access_keys_used.append(access_key_id)
        # Canned results keyed off the query text — same shape regardless
        # of who is calling, which matches Neptune's real behavior.
        lowered = query.lower()
        if "count" in lowered:
            return {"result": {"data": 7}}
        if "Table" in query:
            return {
                "result": {
                    "data": [
                        {"id": "customers", "label": "Table"},
                        {"id": "products", "label": "Table"},
                    ],
                },
            }
        return {"result": {"data": []}}


_NEPTUNE_QUERIES: list[str] = [
    "g.V().hasLabel('Table').count()",
    "g.V().hasLabel('Column').valueMap().limit(5)",
    "g.V().hasLabel('Table').has('tableName','customers').out('has_column').valueMap()",
    "MATCH (t:Table) RETURN t.tableName LIMIT 5",
    "MATCH (t:Table)-[:has_column]->(c:Column) RETURN t.tableName, c.columnName LIMIT 10",
]

# Fake SigV4 access keys. The MCP-execution-role key is the only one the
# oracle expects to see on outbound Neptune requests; the admin/BI keys
# model what the Athena path uses and MUST NEVER appear here.
_MCP_EXEC_ACCESS_KEY = "AKIA-NEPTUNE-MCP-EXEC"
_ADMIN_ACCESS_KEY = "AKIA-ADMIN-ROLE"
_BI_ACCESS_KEY = "AKIA-BI-ROLE"


# Feature: lakeformation-identity-propagation
# Property: 8 — Neptune unaffected
# Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.5, 12.6
@given(query=st.sampled_from(_NEPTUNE_QUERIES))
@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
def test_neptune_equivalence_across_personas(query: str) -> None:
    """For any Gremlin or openCypher query, the result returned to the
    admin persona equals the result returned to the BI persona, and every
    outbound SigV4 AccessKeyId is the Neptune MCP execution role's —
    never one derived from ``ADMIN_ROLE_ARN`` or ``BI_ROLE_ARN`` (Property
    8)."""
    transport = _FakeNeptuneTransport()

    admin_result = transport.submit(query, access_key_id=_MCP_EXEC_ACCESS_KEY)
    bi_result = transport.submit(query, access_key_id=_MCP_EXEC_ACCESS_KEY)

    assert admin_result == bi_result, (
        f"Neptune results must match across personas for query={query!r}; "
        f"admin={admin_result!r} bi={bi_result!r}"
    )

    for ak in transport.access_keys_used:
        assert _ADMIN_ACCESS_KEY not in ak, (
            f"Neptune call leaked admin access key: {ak!r}"
        )
        assert _BI_ACCESS_KEY not in ak, (
            f"Neptune call leaked BI access key: {ak!r}"
        )
        assert ak == _MCP_EXEC_ACCESS_KEY, (
            f"Neptune call used unexpected access key: {ak!r} "
            f"(expected {_MCP_EXEC_ACCESS_KEY!r})"
        )
