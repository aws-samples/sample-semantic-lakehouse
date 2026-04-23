"""
Agent client — async functions for invoking agents on AgentCore Runtime.

Invocation transport depends on the runtime's configured Inbound Auth
method:

* **OAuth / CUSTOM_JWT runtimes** (Unified Agent in this project):
  AWS explicitly forbids the SDK for OAuth-configured runtimes
  ("If you plan on integrating your agent with OAuth, you can't use the
  AWS SDK to call InvokeAgentRuntime" — see
  https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html).
  We therefore POST directly to the control-plane REST endpoint with the
  caller's Cognito ID token on the ``Authorization`` header. No SigV4.

* **SigV4 runtimes** (fallback / dev-mode / agents without JWT auth):
  The boto3 ``bedrock-agentcore`` client is used. This path is still
  exercised for the Ontology Builder if it is deployed without JWT
  Inbound Auth, and for any future agent that sticks with pure IAM.

Each function enforces a 60-second timeout and raises
``AgentTimeoutError`` when the deadline is exceeded. In dev mode
(``SKIP_AUTH=true``) or when the required agent ARN environment variable
is not set, returns mock data with ``_mock: True`` and a ``_mockReason``
string.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

import boto3
import requests
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError, ReadTimeoutError

logger = logging.getLogger("api.agent_client")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AGENT_TIMEOUT_SECONDS = int(os.getenv("AGENT_TIMEOUT_SECONDS", "180"))
# Dev-mode decision — delegated to :mod:`api.dev_mode` so production can
# never fall into the mock-data branch by setting ``SKIP_AUTH=true`` alone.
# The module-level attribute is kept (rather than calling is_dev_mode()
# at every site) because existing tests patch ``api.agent_client.SKIP_AUTH``
# directly via ``unittest.mock.patch``; those patches still work against
# this attribute. See ``api/dev_mode.py`` for the three-signal gate.
from .dev_mode import is_dev_mode as _is_dev_mode  # noqa: E402

SKIP_AUTH = _is_dev_mode()
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")

AGENTCORE_RUNTIME_AGENT_ARN = os.getenv("AGENTCORE_RUNTIME_AGENT_ARN", "")
AGENTCORE_ONTOLOGY_AGENT_ARN = os.getenv("AGENTCORE_ONTOLOGY_AGENT_ARN", "")

# ---------------------------------------------------------------------------
# Control-plane REST endpoint for CUSTOM_JWT runtimes
# ---------------------------------------------------------------------------
#
# Template per
# https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html
# — ``POST /runtimes/{url-encoded-arn}/invocations?qualifier=DEFAULT``
# on ``bedrock-agentcore.<region>.amazonaws.com``.
_AGENTCORE_DATAPLANE_HOST_TEMPLATE = "https://bedrock-agentcore.{region}.amazonaws.com"
_AGENTCORE_INVOCATIONS_PATH = "/runtimes/{arn}/invocations"
# Header names used by the AgentCore data plane.
_SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
# Legacy identity header; kept as a defence-in-depth for runtimes that
# also inspect it. The primary auth signal for OAuth runtimes is the
# ``Authorization: Bearer`` header.
_IDENTITY_HEADER = "X-Amzn-Bedrock-AgentCore-Identity"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class AgentTimeoutError(Exception):
    """Raised when an agent invocation exceeds the timeout."""


class AgentInvocationError(Exception):
    """Raised when an agent invocation fails for a non-timeout reason."""


# ---------------------------------------------------------------------------
# boto3 client helpers (SigV4 / no-JWT path)
# ---------------------------------------------------------------------------

_client = None


def _get_runtime_client():
    """Return a cached ``bedrock-agentcore`` boto3 client (SigV4 path)."""
    global _client
    if _client is None:
        _client = boto3.client(
            "bedrock-agentcore",
            region_name=AWS_REGION,
            config=BotoConfig(
                read_timeout=AGENT_TIMEOUT_SECONDS,
                connect_timeout=AGENT_TIMEOUT_SECONDS,
                retries={"max_attempts": 0},
            ),
        )
    return _client


# ---------------------------------------------------------------------------
# CUSTOM_JWT / OAuth invocation path
# ---------------------------------------------------------------------------
#
# The ``before-sign.bedrock-agentcore.InvokeAgentRuntime`` event-hook
# approach we used earlier ran the request through botocore SigV4. That
# fails against a CUSTOM_JWT-configured runtime with "Authorization
# method mismatch" because the runtime expects OAuth, not SigV4. The
# control-plane REST endpoint below is the AWS-documented OAuth path.


def _make_invoke_url(agent_arn: str, qualifier: str = "DEFAULT") -> str:
    """Construct the data-plane URL for ``InvokeAgentRuntime``.

    The ARN is URL-encoded (``:`` and ``/`` become ``%3A`` and ``%2F``)
    because it appears as a single path segment. ``qualifier`` defaults
    to ``DEFAULT`` which routes to the runtime's default endpoint.
    """
    host = _AGENTCORE_DATAPLANE_HOST_TEMPLATE.format(region=AWS_REGION)
    path = _AGENTCORE_INVOCATIONS_PATH.format(
        arn=urllib.parse.quote(agent_arn, safe="")
    )
    return f"{host}{path}?qualifier={urllib.parse.quote(qualifier, safe='')}"


def _invoke_via_oauth(
    agent_arn: str,
    payload: dict,
    inbound_token: str,
    session_id: str,
) -> str:
    """POST the payload to the AgentCore data plane with Bearer auth.

    Returns the raw response body as text. Parsing (SSE / JSON envelope)
    happens in the caller so this function can be exercised by tests
    without pulling in the envelope-unwrap logic.

    Raises ``AgentTimeoutError`` on timeout, ``AgentInvocationError``
    on any other HTTP / transport failure.
    """
    url = _make_invoke_url(agent_arn)
    headers = {
        "Authorization": f"Bearer {inbound_token}",
        # Defence-in-depth: older runtimes may also look at this header.
        _IDENTITY_HEADER: f"Bearer {inbound_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        _SESSION_HEADER: session_id,
    }
    try:
        resp = requests.post(
            url,
            headers=headers,
            data=json.dumps(payload).encode("utf-8"),
            timeout=AGENT_TIMEOUT_SECONDS,
        )
    except requests.Timeout as exc:
        raise AgentTimeoutError(
            f"Agent invocation timed out after {AGENT_TIMEOUT_SECONDS}s"
        ) from exc
    except requests.RequestException as exc:
        raise AgentInvocationError(f"Agent invocation failed: {exc}") from exc

    if resp.status_code >= 400:
        raise AgentInvocationError(
            f"Agent invocation failed: HTTP {resp.status_code} {resp.text[:500]}"
        )

    return resp.text


def _parse_invoke_response(text: str, agent_arn: str) -> dict:
    """Unwrap an AgentCore Runtime response body into a plain dict.

    Handles three shapes observed in the wild:

    1. Plain JSON — ``{"results": [...], ...}``.
    2. SSE stream — ``data: <json>\\n\\n`` events (often multiple; we
       prefer the last one that unwraps to a dict with known keys).
    3. Stringified-JSON envelope — ``{"output": "{...}"}`` or nested
       further; unwrapped iteratively by :func:`_unwrap`.

    Returns ``{"raw": text}`` when nothing parses — the same fallback
    the previous boto3-path implementation used.
    """
    if not text:
        raise AgentInvocationError("Agent returned an empty response")

    logger.info(
        "invoke_agent_runtime: got %d chars from %s",
        len(text), agent_arn.rsplit("/", 1)[-1],
    )
    logger.info("invoke_agent_runtime: response preview=%r", text[:800])

    def _unwrap(parsed):
        known = {
            "status", "entityCounts", "syncTimestamp",
            "results", "nodes", "edges", "matchedNodeIds",
            "referencedEntities", "referencedRelationships",
        }
        seen_ids = set()
        while isinstance(parsed, dict) and id(parsed) not in seen_ids:
            seen_ids.add(id(parsed))
            if known & parsed.keys():
                return parsed
            for wrapper_key in ("output", "result", "payload", "body", "data"):
                if wrapper_key in parsed:
                    inner = parsed[wrapper_key]
                    if isinstance(inner, str):
                        try:
                            inner = json.loads(inner)
                        except json.JSONDecodeError:
                            pass
                    parsed = inner
                    break
            else:
                break
        return parsed

    def _try_parse(s: str):
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            return None
        for _ in range(3):
            if isinstance(obj, str):
                try:
                    obj = json.loads(obj)
                except json.JSONDecodeError:
                    break
            else:
                break
        return obj

    candidates: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("data:"):
            candidates.append(stripped[5:].strip())
    candidates.append(text.strip())
    for line in text.splitlines():
        if line.strip():
            candidates.append(line.strip())

    best = None
    for cand in candidates:
        obj = _try_parse(cand)
        if obj is None:
            continue
        unwrapped = _unwrap(obj) if isinstance(obj, dict) else obj
        if isinstance(unwrapped, dict):
            best = unwrapped
    if best is not None:
        logger.info(
            "invoke_agent_runtime: parsed JSON keys=%s", list(best.keys())
        )
        return best

    logger.error(
        "invoke_agent_runtime: no parseable JSON in response (%d chars); "
        "returning as {'raw': ...}", len(text),
    )
    return {"raw": text}


async def _invoke_agent(
    agent_arn: str,
    payload: dict,
    inbound_token: str | None = None,
) -> dict:
    """Invoke an AgentCore Runtime agent and return the parsed JSON response.

    Chooses the transport based on ``inbound_token``:

    * ``inbound_token`` set → OAuth / CUSTOM_JWT path via
      :func:`_invoke_via_oauth` (raw HTTPS ``POST`` with
      ``Authorization: Bearer``). This is the only path supported by an
      AgentCore Runtime configured with ``authorizerType: CUSTOM_JWT``.
    * ``inbound_token`` missing → legacy SigV4 path via the boto3 SDK.
      Works only when the runtime has no JWT authorizer; a runtime with
      CUSTOM_JWT will reject the SigV4 call with "Authorization method
      mismatch".

    Raises ``AgentTimeoutError`` on timeout and ``AgentInvocationError``
    on any other failure.
    """
    session_id = str(uuid.uuid4())
    loop = asyncio.get_event_loop()

    if inbound_token:
        def _call_oauth() -> dict:
            text = _invoke_via_oauth(
                agent_arn, payload, inbound_token, session_id
            )
            return _parse_invoke_response(text, agent_arn)

        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, _call_oauth),
                timeout=AGENT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise AgentTimeoutError(
                f"Agent invocation timed out after {AGENT_TIMEOUT_SECONDS}s"
            ) from exc

    # SigV4 path (no inbound JWT).
    client = _get_runtime_client()

    def _call_sigv4() -> dict:
        try:
            response = client.invoke_agent_runtime(
                agentRuntimeArn=agent_arn,
                runtimeSessionId=session_id,
                payload=json.dumps(payload).encode("utf-8"),
                qualifier="DEFAULT",
            )
        except ReadTimeoutError as exc:
            raise AgentTimeoutError(
                f"Agent invocation timed out after {AGENT_TIMEOUT_SECONDS}s"
            ) from exc
        except ClientError as exc:
            raise AgentInvocationError(f"Agent invocation failed: {exc}") from exc
        except Exception as exc:
            raise AgentInvocationError(f"Agent invocation failed: {exc}") from exc

        body = response.get("response") or response.get("payload")
        if body is None:
            raise AgentInvocationError("Agent returned no response body")
        try:
            raw = body.read() if hasattr(body, "read") else body
            text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        except Exception as exc:
            raise AgentInvocationError(
                f"Failed to read agent response stream: {exc}"
            ) from exc
        return _parse_invoke_response(text, agent_arn)

    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _call_sigv4),
            timeout=AGENT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise AgentTimeoutError(
            f"Agent invocation timed out after {AGENT_TIMEOUT_SECONDS}s"
        ) from exc


# ---------------------------------------------------------------------------
# Mock-mode helpers
# ---------------------------------------------------------------------------

def _should_mock(agent_arn: str) -> tuple[bool, str]:
    """Return ``(True, reason)`` when mock mode should be used."""
    if SKIP_AUTH:
        return True, "Running in dev mode (SKIP_AUTH=true)."
    if not agent_arn:
        return True, "Agent ARN not configured. Set the corresponding environment variable."
    return False, ""


# ---------------------------------------------------------------------------
# Ontology Builder Agent
# ---------------------------------------------------------------------------


async def invoke_ontology_builder(
    inbound_token: str | None = None,
) -> dict[str, Any]:
    """Invoke the Ontology Builder Agent to sync the ontology from Glue Catalog.

    ``inbound_token`` is the caller's Cognito ID token. When present and mock
    mode is inactive, it is forwarded to AgentCore Runtime as an
    ``X-Amzn-Bedrock-AgentCore-Identity`` header so the Runtime's CUSTOM_JWT
    authorizer validates the end-user identity. When ``SKIP_AUTH=true`` the
    token is ignored entirely (never validated, never forwarded).
    """
    use_mock, reason = _should_mock(AGENTCORE_ONTOLOGY_AGENT_ARN)
    if use_mock:
        logger.info("Mock mode: returning mock ontology sync result (%s)", reason)
        return {
            "syncTimestamp": datetime.now(timezone.utc).isoformat(),
            "entityCounts": {"vertices": 7, "edges": 7},
            "_mock": True,
            "_mockReason": reason,
        }

    payload = {"action": "sync"}
    result = await _invoke_agent(
        AGENTCORE_ONTOLOGY_AGENT_ARN, payload, inbound_token=inbound_token
    )
    logger.info(
        "invoke_ontology_builder: result keys=%s entityCounts=%s syncTimestamp=%s",
        list(result.keys()) if isinstance(result, dict) else type(result).__name__,
        (result.get("entityCounts") if isinstance(result, dict) else None),
        (result.get("syncTimestamp") if isinstance(result, dict) else None),
    )
    return result


# ---------------------------------------------------------------------------
# NLP Query Agent
# ---------------------------------------------------------------------------


async def invoke_nlp_query(
    query: str,
    context: dict[str, Any] | None = None,
    inbound_token: str | None = None,
) -> dict[str, Any]:
    """Invoke the Unified Agent with an NLP query via AgentCore Runtime.

    ``inbound_token`` is the caller's Cognito ID token. When present and mock
    mode is inactive, it is forwarded to AgentCore Runtime's CUSTOM_JWT
    authorizer via a ``before-sign`` botocore event hook. Mock mode
    (``SKIP_AUTH=true`` or missing agent ARN) never forwards the token.
    """
    use_mock, reason = _should_mock(AGENTCORE_RUNTIME_AGENT_ARN)
    if use_mock:
        logger.info("Mock mode: returning mock NLP results (%s)", reason)
        result = _mock_nlp_results(query)
        result["_mock"] = True
        result["_mockReason"] = reason
        return result

    payload: dict[str, Any] = {"query": query, "queryType": "nlp"}
    if context:
        payload["context"] = context

    response = await _invoke_agent(
        AGENTCORE_RUNTIME_AGENT_ARN, payload, inbound_token=inbound_token
    )

    # Ensure expected NLP response fields are present; propagate optional
    # fields so the UI can show agent errors or mock flags.
    result: dict[str, Any] = {
        "results": response.get("results", []),
        "referencedEntities": response.get("referencedEntities", []),
        "referencedRelationships": response.get("referencedRelationships", []),
    }
    for k in ("error", "_mock", "_mockReason"):
        if response.get(k):
            result[k] = response[k]
    return result


# ---------------------------------------------------------------------------
# Neptune / Semantic Query Agent
# ---------------------------------------------------------------------------


async def invoke_neptune_query(
    query: str,
    inbound_token: str | None = None,
) -> dict[str, Any]:
    """Invoke the Unified Agent with a semantic query via AgentCore Runtime.

    ``inbound_token`` is the caller's Cognito ID token. When present and mock
    mode is inactive, it is forwarded to AgentCore Runtime's CUSTOM_JWT
    authorizer via a ``before-sign`` botocore event hook. Mock mode
    (``SKIP_AUTH=true`` or missing agent ARN) never forwards the token.
    """
    use_mock, reason = _should_mock(AGENTCORE_RUNTIME_AGENT_ARN)
    if use_mock:
        logger.info("Mock mode: returning mock semantic results (%s)", reason)
        result = _mock_semantic_results(query)
        result["_mock"] = True
        result["_mockReason"] = reason
        return result

    payload = {"query": query, "queryType": "semantic"}

    response = await _invoke_agent(
        AGENTCORE_RUNTIME_AGENT_ARN, payload, inbound_token=inbound_token
    )

    # Ensure expected semantic response fields are present.
    result: dict[str, Any] = {
        "nodes": response.get("nodes", []),
        "edges": response.get("edges", []),
        "matchedNodeIds": response.get("matchedNodeIds", []),
    }
    for k in ("error", "_mock", "_mockReason"):
        if response.get(k):
            result[k] = response[k]
    return result


# ---------------------------------------------------------------------------
# Mock data for dev mode
# ---------------------------------------------------------------------------


def _mock_nlp_results(query: str) -> dict[str, Any]:
    """Return realistic mock NLP query results based on query keywords."""
    q = query.lower()

    if "customer" in q and ("top" in q or "lifetime" in q or "value" in q):
        return {
            "results": [
                {"customer_id": "C00042", "first_name": "Alice", "last_name": "Johnson", "lifetime_value": 48750.00, "segment": "Premium"},
                {"customer_id": "C00187", "first_name": "Bob", "last_name": "Martinez", "lifetime_value": 42100.50, "segment": "Premium"},
                {"customer_id": "C00531", "first_name": "Carol", "last_name": "Williams", "lifetime_value": 38920.75, "segment": "Premium"},
                {"customer_id": "C00099", "first_name": "David", "last_name": "Chen", "lifetime_value": 35400.00, "segment": "Enterprise"},
                {"customer_id": "C00445", "first_name": "Eva", "last_name": "Brown", "lifetime_value": 31200.25, "segment": "Premium"},
            ],
            "referencedEntities": ["customers", "customer_profiles"],
            "referencedRelationships": ["belongs_to"],
        }

    if "transaction" in q or "sales" in q or "revenue" in q:
        return {
            "results": [
                {"transaction_id": "T000001", "customer_id": "C00042", "product_id": "P00012", "amount": 899.99, "quantity": 1, "transaction_date": "2025-11-15"},
                {"transaction_id": "T000047", "customer_id": "C00187", "product_id": "P00089", "amount": 1249.50, "quantity": 2, "transaction_date": "2025-10-22"},
                {"transaction_id": "T000123", "customer_id": "C00531", "product_id": "P00234", "amount": 549.00, "quantity": 3, "transaction_date": "2025-09-30"},
                {"transaction_id": "T000256", "customer_id": "C00099", "product_id": "P00012", "amount": 899.99, "quantity": 1, "transaction_date": "2025-12-01"},
            ],
            "referencedEntities": ["sales_transactions", "customers", "products"],
            "referencedRelationships": ["purchased_by", "involves_product"],
        }

    if "product" in q or "category" in q:
        return {
            "results": [
                {"product_id": "P00012", "product_name": "Wireless Noise-Cancelling Headphones", "category": "Electronics", "price": 899.99},
                {"product_id": "P00089", "product_name": "Ergonomic Standing Desk", "category": "Office Supplies", "price": 624.75},
                {"product_id": "P00234", "product_name": "Premium Running Shoes", "category": "Sports", "price": 183.00},
                {"product_id": "P00156", "product_name": "Organic Coffee Blend", "category": "Food & Beverage", "price": 24.99},
            ],
            "referencedEntities": ["products"],
            "referencedRelationships": [],
        }

    if "promotion" in q or "campaign" in q or "discount" in q:
        return {
            "results": [
                {"promotion_id": "PROMO0001", "campaign_name": "Summer Blowout", "discount_type": "percentage", "discount_value": 25.0, "start_date": "2025-06-01", "end_date": "2025-08-31"},
                {"promotion_id": "PROMO0005", "campaign_name": "Holiday Special", "discount_type": "fixed", "discount_value": 50.0, "start_date": "2025-12-01", "end_date": "2025-12-31"},
                {"promotion_id": "PROMO0012", "campaign_name": "New Year Kickoff", "discount_type": "percentage", "discount_value": 15.0, "start_date": "2026-01-01", "end_date": "2026-01-15"},
            ],
            "referencedEntities": ["promotions"],
            "referencedRelationships": ["participated_in"],
        }

    if "interaction" in q or "sentiment" in q or "channel" in q:
        return {
            "results": [
                {"interaction_id": "INT000001", "customer_id": "C00042", "channel": "email", "interaction_date": "2025-12-10", "sentiment_score": 0.85},
                {"interaction_id": "INT000023", "customer_id": "C00042", "channel": "chat", "interaction_date": "2025-11-28", "sentiment_score": 0.62},
                {"interaction_id": "INT000089", "customer_id": "C00187", "channel": "phone", "interaction_date": "2025-12-05", "sentiment_score": -0.15},
                {"interaction_id": "INT000145", "customer_id": "C00531", "channel": "web", "interaction_date": "2025-12-12", "sentiment_score": 0.91},
            ],
            "referencedEntities": ["interactions", "customers"],
            "referencedRelationships": ["interacted_with"],
        }

    # Default: return a mix
    return {
        "results": [
            {"customer_id": "C00042", "first_name": "Alice", "last_name": "Johnson", "email": "[email]", "region": "Northeast", "age": 34},
            {"customer_id": "C00187", "first_name": "Bob", "last_name": "Martinez", "email": "[email]", "region": "Southwest", "age": 45},
            {"customer_id": "C00531", "first_name": "Carol", "last_name": "Williams", "email": "[email]", "region": "West", "age": 29},
        ],
        "referencedEntities": ["customers"],
        "referencedRelationships": [],
    }


def _mock_semantic_results(query: str) -> dict[str, Any]:
    """Return realistic mock semantic graph query results."""
    q = query.lower()

    if "customer" in q:
        return {
            "nodes": [
                {"id": "customers", "label": "Table", "properties": {"tableName": "customers", "databaseName": "customer360"}},
                {"id": "customer_profiles", "label": "Table", "properties": {"tableName": "customer_profiles", "databaseName": "customer360"}},
                {"id": "sales_transactions", "label": "Table", "properties": {"tableName": "sales_transactions", "databaseName": "customer360"}},
                {"id": "interactions", "label": "Table", "properties": {"tableName": "interactions", "databaseName": "customer360"}},
                {"id": "customers_external", "label": "Table", "properties": {"tableName": "customers_external", "databaseName": "customer360"}},
            ],
            "edges": [
                {"source": "customer_profiles", "target": "customers", "label": "belongs_to", "properties": {"cardinality": "one-to-one"}},
                {"source": "sales_transactions", "target": "customers", "label": "purchased_by", "properties": {"cardinality": "many-to-one"}},
                {"source": "interactions", "target": "customers", "label": "interacted_with", "properties": {"cardinality": "many-to-one"}},
                {"source": "customers_external", "target": "customers", "label": "belongs_to", "properties": {"cardinality": "one-to-one"}},
            ],
            "matchedNodeIds": ["customers", "customer_profiles", "sales_transactions", "interactions", "customers_external"],
        }

    if "product" in q or "transaction" in q:
        return {
            "nodes": [
                {"id": "products", "label": "Table", "properties": {"tableName": "products", "databaseName": "customer360"}},
                {"id": "sales_transactions", "label": "Table", "properties": {"tableName": "sales_transactions", "databaseName": "customer360"}},
                {"id": "promotions", "label": "Table", "properties": {"tableName": "promotions", "databaseName": "customer360"}},
            ],
            "edges": [
                {"source": "sales_transactions", "target": "products", "label": "involves_product", "properties": {"cardinality": "many-to-one"}},
                {"source": "promotions", "target": "products", "label": "applies_to", "properties": {"cardinality": "many-to-many"}},
            ],
            "matchedNodeIds": ["products", "sales_transactions", "promotions"],
        }

    # Default
    return {
        "nodes": [
            {"id": "customers", "label": "Table", "properties": {"tableName": "customers"}},
            {"id": "products", "label": "Table", "properties": {"tableName": "products"}},
        ],
        "edges": [
            {"source": "sales_transactions", "target": "customers", "label": "purchased_by"},
        ],
        "matchedNodeIds": ["customers", "products"],
    }
