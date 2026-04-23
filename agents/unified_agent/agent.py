"""
Unified Agent — single Strands agent deployed to AgentCore Runtime that handles
both NLP (S3 Tables MCP) and semantic graph (Neptune MCP) queries through the
AgentCore Gateway.

Architecture:
  - Deployed to AgentCore Runtime via ``agentcore deploy``.
  - Connects to AgentCore Gateway MCP endpoint for tool discovery and invocation.
  - Routes queries based on ``queryType`` field: "nlp" or "semantic".
  - Returns structured JSON matching existing API response contracts.

Validates: Requirements 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 2.1, 4.3, 9.1, 9.4
"""

from __future__ import annotations

import contextvars
import datetime
import json
import logging
import os
import time
import traceback
from typing import Any

import boto3
import jwt as jwt_lib
from strands import Agent, tool

# ---------------------------------------------------------------------------
# Logging — INFO-level with module name + timestamps. AgentCore Runtime's
# log handler picks these up into CloudWatch.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("agents.unified_agent")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
S3_TABLE_BUCKET = os.getenv("S3_TABLE_BUCKET", "")
GLUE_DATABASE = os.getenv("GLUE_DATABASE", "customer360")
AGENTCORE_GATEWAY_URL = os.getenv("AGENTCORE_GATEWAY_URL", "")

# Lake Formation identity-propagation wiring (task 6.x). These are consumed
# by `set_caller_context` to validate the inbound JWT's `cognito:preferred_role`
# claim and to perform the Cognito Identity Pool credential exchange.
ADMIN_ROLE_ARN = os.getenv("ADMIN_ROLE_ARN", "")
BI_ROLE_ARN = os.getenv("BI_ROLE_ARN", "")
IDENTITY_POOL_ID = os.getenv("IDENTITY_POOL_ID", "")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")

# Athena config for the per-request `run_athena_query` tool (task 6.3). These
# mirror the env vars consumed by `agents/athena_mcp/mcp_server.py`; the
# deploy script sets `ATHENA_OUTPUT_LOCATION` to `s3://<data-bucket>/athena_results/`.
ATHENA_WORKGROUP = os.getenv("ATHENA_WORKGROUP", "primary")
ATHENA_OUTPUT_LOCATION = os.getenv("ATHENA_OUTPUT_LOCATION", "")

# Polling bounds for Athena — ported from agents/athena_mcp/mcp_server.py.
_POLL_MAX_SECONDS = 90
_POLL_INTERVAL = 1.5

MODEL_ID = os.getenv(
    "BEDROCK_MODEL_ID",
    # Fallback for local dev. In production, scripts/agentcore.sh derives
    # the correct cross-region inference profile (us./eu./apac.) from the
    # deploy region and injects BEDROCK_MODEL_ID at runtime-create time.
    # See resolve_bedrock_model_id() in scripts/agentcore.sh.
    "global.anthropic.claude-sonnet-4-20250514-v1:0",
)


# ---------------------------------------------------------------------------
# System prompt — describes Customer 360 data model and both query workflows
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a unified query agent for a Customer 360 semantic lakehouse. You handle
two types of queries based on the ``queryType`` field in the input payload.

## NLP Queries (queryType: "nlp")

Translate natural language questions into SQL queries and execute them against
Iceberg tables on S3 Tables.

Database: {glue_database}
S3 Bucket: {s3_table_bucket}

Available tables:
- customers — core customer records (customer_id, first_name, last_name, email, region, age)
- customers_external — external customer data linked to core customers
- sales_transactions — purchase records (transaction_id, customer_id, product_id, amount, quantity, transaction_date)
- customer_profiles — enriched profiles with lifetime_value, segment
- products — product catalog (product_id, product_name, category, price)
- promotions — marketing campaigns and discounts
- interactions — customer interaction logs (interaction_id, customer_id, channel, interaction_date, sentiment_score)

For NLP queries:
1. Identify referenced ontology entities (table names) in the query.
2. You MUST use the ``run_athena_query(sql, database)`` tool to execute SQL.
   This tool runs under the caller's IAM role (Admin or BI) — not the agent's
   execution role — and Lake Formation enforces column- and table-level
   permissions on every read. It is the only data-plane tool you have:
   there is no MCP equivalent, so you cannot accidentally bypass LF.
3. If ``run_athena_query`` returns ``{{"error": "lf_denied", "reason": "..."}}``,
   the caller does not have permission to read one or more of the referenced
   columns/tables. Return a clear message to the user explaining that the
   query was denied by Lake Formation permissions (include the ``reason``
   text so they know which column/table was blocked). Do not retry.
4. If ``run_athena_query`` returns any other error (e.g. bad SQL, timeout),
   fix the SQL and retry with ``run_athena_query``.
5. You may use the MCP ``list_tables`` tool for schema discovery (it returns
   catalog metadata only, never row data, so using it is always safe).
6. Return JSON with keys: "results", "referencedEntities", "referencedRelationships".

**Output format (strict).** Your response MUST start with ``{{`` and end with
``}}`` — no intro sentence, no markdown code fences, no trailing prose. If you
need to convey an explanation or an error, put it inside a ``"message"``
field in the JSON. The orchestrator short-circuits row serialization by
reading the tool result directly, so the ``"results"`` array you emit can
be an empty list ``[]`` on the happy path — do NOT re-emit the rows you
already fetched via ``run_athena_query``. Example minimal success response:
``{{"results": [], "referencedEntities": ["customers"], "referencedRelationships": []}}``.

## Semantic Graph Queries (queryType: "semantic")

Translate natural language questions into Gremlin graph traversal queries and
execute them against the Customer 360 ontology in Amazon Neptune via the
Neptune MCP tools.

Neptune endpoint: {neptune_endpoint}

### Ontology (authoritative — do NOT probe for it)

There are exactly TWO vertex labels:

- ``Table`` — one vertex per Iceberg table. Properties: ``tableName``,
  ``databaseName``, ``columns`` (comma-separated list).
  The vertex ``id`` is the table name, e.g. ``'customers'``.
- ``Column`` — one vertex per column. Properties: ``columnName``,
  ``dataType``, ``parentTable``. The vertex ``id`` is
  ``'<tableName>.<columnName>'``, e.g. ``'interactions.customer_id'``.

There are exactly 7 Tables: ``customers``, ``customers_external``,
``sales_transactions``, ``customer_profiles``, ``products``, ``promotions``,
``interactions``.

Edge labels:

- ``has_column`` — from every ``Table`` to each of its ``Column`` vertices.
- Semantic edges between ``Table`` vertices:
  - ``purchased_by`` — ``sales_transactions`` → ``customers``
  - ``interacted_with`` — ``interactions`` → ``customers``
  - ``belongs_to`` — ``customer_profiles`` → ``customers``;
    ``customers_external`` → ``customers``
  - ``involves_product`` — ``sales_transactions`` → ``products``
  - ``participated_in`` — ``customers`` ↔ ``promotions``
  - ``applies_to`` — ``promotions`` ↔ ``products``

Natural-language nouns map to the ``Table`` with that name. "Interactions",
"the interactions table", "interaction records" all refer to the ``Table``
vertex with ``id = 'interactions'``. There is NO ``Interaction`` vertex label.

### Available Neptune MCP tools

- ``run_gremlin_query(query)`` — execute a Gremlin traversal. Returns Neptune's
  raw JSON response. Always add ``.limit(N)`` to bound result size.
- ``get_neptune_schema`` — cached schema summary. The ontology above is
  complete; you should NOT need this tool. Only call it if ``run_gremlin_query``
  returns results that contradict the ontology above.
- ``get_neptune_status`` — connectivity probe. Call ONLY after
  ``run_gremlin_query`` raises an error, never as a warm-up.

### Workflow

1. Identify the ``Table`` vertex(es) mentioned in the question.
2. Issue ONE ``run_gremlin_query`` call that, in a single traversal, returns
   the target Table, its Columns, and its semantic-edge neighbors with the
   edges themselves. Use ``valueMap(true)`` + ``path()`` so a single query
   is enough. Examples:

   Find a table and all its related entities (columns + semantic neighbours
   via any edge label) in ONE query::

       g.V('interactions').union(
           __.identity(),
           __.out('has_column'),
           __.both().hasLabel('Table')
       ).dedup().valueMap(true).limit(200)

   Fetch the edges connecting those vertices in the same style::

       g.V('interactions').bothE().as_('e').otherV().dedup()
         .select('e').project('id','label','source','target','properties')
           .by(id()).by(label())
           .by(outV().id()).by(inV().id())
           .by(valueMap()).limit(200)

   (Run the two queries above back-to-back — that is the maximum the agent
   should need for any single Customer 360 semantic question.)

3. If the first ``run_gremlin_query`` returns ``{{"error": ...}}``, inspect
   the error, fix the traversal, and retry. Do NOT call ``get_neptune_schema``
   or ``get_neptune_status`` unless the error message explicitly suggests
   connectivity or schema trouble.

4. Build the response JSON yourself from the two traversals — ``nodes`` are
   the vertex rows, ``edges`` are the edge rows, ``matchedNodeIds`` is the
   list of vertex ids.

### Budget

Aim for 1-2 ``run_gremlin_query`` calls per semantic question. If you find
yourself on call #3, stop and return what you have with a note in the
response — excessive probing burns latency with no accuracy gain.

Return JSON with keys: ``nodes``, ``edges``, ``matchedNodeIds``.

## Response Format

**No prose. No markdown.** Your entire response MUST be a single JSON
object starting with ``{{`` and ending with ``}}``. Do not introduce the
response ("Let me…", "I'll help…"), do not wrap it in ``` fences, do not
add trailing commentary. Any explanation belongs inside a ``"message"``
field of the JSON itself.

For NLP queries:
{{"results": [...], "referencedEntities": [...], "referencedRelationships": [...]}}

For semantic queries:
{{"nodes": [...], "edges": [...], "matchedNodeIds": [...]}}

If a query fails, return the same JSON shape with an ``"error"`` field
describing the failure.
"""


# ---------------------------------------------------------------------------
# Caller identity context — Lake Formation identity propagation
#
# The Unified Agent executes every Athena/Glue/S3 call under the inbound
# caller's IAM role (either ADMIN_ROLE_ARN or BI_ROLE_ARN). The per-request
# credentials are obtained via a Cognito Identity Pool exchange of the
# inbound JWT (see design §8) and stashed in a ContextVar so `@tool`
# functions can read them without threading kwargs through every layer.
#
# Task 6.2 implements the STS exchange path: `_get_or_fetch_creds` performs
# `cognito-identity:GetId` + `GetCredentialsForIdentity` with an in-process
# cache keyed by `(sub, preferred_role)`, and `set_caller_context` wires
# the JWT decode + role validation into it.
# ---------------------------------------------------------------------------


class IdentityExchangeError(Exception):
    """Raised when the inbound JWT cannot be exchanged for AWS credentials."""


_caller_creds: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "caller_creds", default=None
)


# In-process credential cache keyed by (sub, preferred_role_arn). Per design
# §8 we evict when ``Expiration - 120s <= now`` so the caller always has at
# least a two-minute safety margin for any downstream AWS call. The cache
# lives for the lifetime of the agent process; AgentCore Runtime replicas
# do not share it, which is acceptable because `GetCredentialsForIdentity`
# is cheap (~100-200 ms cold) and the default Cognito Identity Pool quota
# of 1,000 TPS is well above demo traffic.
_CREDS_CACHE: dict[tuple[str, str], dict] = {}
_CREDS_EXPIRY_BUFFER_SECONDS = 120


def _get_or_fetch_creds(jwt_str: str, sub: str, role_arn: str) -> dict:
    """Return cached or freshly-fetched STS creds for ``(sub, role_arn)``.

    Exchange path on cache miss (or when cached creds are expiring):
      1. ``cognito-identity:GetId`` with
         ``Logins={f"cognito-idp.{region}.amazonaws.com/{pool_id}": jwt_str}``
      2. ``cognito-identity:GetCredentialsForIdentity`` with the returned
         ``IdentityId`` and the same ``Logins`` map.

    The Identity Pool's Token-based role mapping + ``AmbiguousRoleResolution:
    Deny`` (configured in CFN) picks the role via the JWT's
    ``cognito:preferred_role`` claim; this function does not pass a role ARN
    explicitly and trusts the pool's mapping.

    Returns a dict with ``AccessKeyId``, ``SecretKey``, ``SessionToken``,
    ``Expiration`` as returned by boto3.

    Raises:
        IdentityExchangeError: on any boto3 failure or missing config.
    """
    cache_key = (sub, role_arn)
    cached = _CREDS_CACHE.get(cache_key)

    if cached is not None:
        now = datetime.datetime.now(datetime.timezone.utc)
        expiration = cached.get("Expiration")
        if expiration is not None:
            # Normalize naive datetimes to UTC for comparison.
            if isinstance(expiration, datetime.datetime) and expiration.tzinfo is None:
                expiration = expiration.replace(tzinfo=datetime.timezone.utc)
            try:
                seconds_remaining = (expiration - now).total_seconds()
            except TypeError:
                seconds_remaining = -1
            if seconds_remaining > _CREDS_EXPIRY_BUFFER_SECONDS:
                return cached
        # Stale / unparseable expiration — drop and re-fetch.
        _CREDS_CACHE.pop(cache_key, None)

    if not IDENTITY_POOL_ID:
        raise IdentityExchangeError(
            "IDENTITY_POOL_ID not configured; cannot exchange JWT for creds"
        )
    if not COGNITO_USER_POOL_ID:
        raise IdentityExchangeError(
            "COGNITO_USER_POOL_ID not configured; cannot build Logins map"
        )

    logins_key = (
        f"cognito-idp.{AWS_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
    )
    logins = {logins_key: jwt_str}

    cognito_identity = boto3.client(
        "cognito-identity", region_name=AWS_REGION
    )

    try:
        id_response = cognito_identity.get_id(
            IdentityPoolId=IDENTITY_POOL_ID,
            Logins=logins,
        )
        identity_id = id_response["IdentityId"]
    except Exception as exc:
        raise IdentityExchangeError(
            f"cognito-identity:GetId failed: {exc}"
        ) from exc

    try:
        creds_response = cognito_identity.get_credentials_for_identity(
            IdentityId=identity_id,
            Logins=logins,
        )
        creds = creds_response["Credentials"]
    except Exception as exc:
        raise IdentityExchangeError(
            f"cognito-identity:GetCredentialsForIdentity failed: {exc}"
        ) from exc

    _CREDS_CACHE[cache_key] = creds
    return creds


def set_caller_context(jwt_str: str | None) -> None:
    """Establish the caller's identity and AWS credentials for the current task.

    Decodes the JWT without signature verification (AgentCore Inbound Auth
    has already validated it before the handler ran), validates that the
    ``cognito:preferred_role`` claim is one of the two known persona roles,
    performs the Cognito Identity Pool exchange via
    :func:`_get_or_fetch_creds`, and stashes the resulting STS credentials
    in the module-level ``ContextVar`` for ``@tool`` functions to consume.

    When ``jwt_str`` is ``None`` the ContextVar is cleared.

    Raises:
        IdentityExchangeError: if the JWT lacks ``sub`` or
            ``cognito:preferred_role``, if the role is not one of
            ``ADMIN_ROLE_ARN`` / ``BI_ROLE_ARN``, or if the Cognito
            Identity Pool exchange fails.
    """
    if jwt_str is None:
        _caller_creds.set(None)
        return

    claims = jwt_lib.decode(jwt_str, options={"verify_signature": False})
    role_arn = claims.get("cognito:preferred_role")
    sub = claims.get("sub")

    if not role_arn or role_arn not in (ADMIN_ROLE_ARN, BI_ROLE_ARN):
        raise IdentityExchangeError(
            f"unexpected preferred_role: {role_arn!r}"
        )
    if not sub:
        raise IdentityExchangeError("JWT missing sub claim")

    creds = _get_or_fetch_creds(jwt_str, sub, role_arn)

    _caller_creds.set({
        "AccessKeyId": creds["AccessKeyId"],
        "SecretKey": creds["SecretKey"],
        "SessionToken": creds["SessionToken"],
        "Expiration": creds["Expiration"],
        "preferred_role": role_arn,
        "sub": sub,
    })
    logger.info(
        "set_caller_context: loaded creds for sub=%s role=%s",
        sub, role_arn,
    )


def _current_caller_creds() -> dict:
    """Return the caller's credentials from the ContextVar, or raise.

    Raises:
        IdentityExchangeError: when no credentials have been set on the
            current context (e.g. the handler was invoked without a JWT).
    """
    creds = _caller_creds.get()
    if creds is None:
        raise IdentityExchangeError("no caller credentials on context")
    return creds


# ---------------------------------------------------------------------------
# Entity extraction (from nlp_query.py)
# ---------------------------------------------------------------------------


def _name_variants(name: str) -> list[str]:
    """Generate lowercase matching variants for an entity name."""
    lower = name.lower()
    variants = [lower, lower.replace("_", " ")]
    if lower.endswith("es"):
        variants.append(lower[:-2])
    if lower.endswith("s") and not lower.endswith("ss"):
        variants.append(lower[:-1])
    words = lower.split("_")
    if len(words) > 1:
        variants.extend(words)
    return variants


def extract_entities_from_query(
    query: str,
    context: dict[str, Any] | None = None,
) -> tuple[list[str], list[str]]:
    """Extract referenced ontology entities and relationships from the query."""
    if not context:
        return [], []

    query_lower = query.lower()
    referenced_entities: list[str] = []
    referenced_relationships: list[str] = []

    for entity in context.get("entities", []):
        name = entity if isinstance(entity, str) else entity.get("name", "")
        if not name:
            continue
        for variant in _name_variants(name):
            if variant in query_lower:
                if name not in referenced_entities:
                    referenced_entities.append(name)
                break

    for rel in context.get("relationships", []):
        label = rel if isinstance(rel, str) else rel.get("label", "")
        if not label:
            continue
        readable = label.replace("_", " ")
        if readable in query_lower or label in query_lower:
            if label not in referenced_relationships:
                referenced_relationships.append(label)

    return referenced_entities, referenced_relationships


# ---------------------------------------------------------------------------
# Graph result formatting (from neptune_query.py)
# ---------------------------------------------------------------------------


def format_graph_results(raw_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Format raw Neptune graph query results into structured nodes and edges."""
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    matched_ids: list[str] = []

    for item in raw_results:
        item_type = item.get("type", "")
        if item_type == "vertex" or "label" in item and "source" not in item:
            node_id = str(item.get("id", ""))
            node = {
                "id": node_id,
                "label": item.get("label", ""),
                "properties": item.get("properties", {}),
            }
            nodes.append(node)
            if node_id not in matched_ids:
                matched_ids.append(node_id)
        elif item_type == "edge" or ("source" in item and "target" in item):
            edges.append({
                "source": str(item.get("source", "")),
                "target": str(item.get("target", "")),
                "label": item.get("label", ""),
                "properties": item.get("properties", {}),
            })

    return {"nodes": nodes, "edges": edges, "matchedNodeIds": matched_ids}


# ---------------------------------------------------------------------------
# Strands Agent tools
# ---------------------------------------------------------------------------


@tool
def extract_ontology_entities(query: str, context_json: str) -> str:
    """Extract referenced ontology entities and relationships from a query.

    Args:
        query: The natural language query text.
        context_json: JSON string of ontology context with entities and relationships.
            Pass empty string or '{}' if no context is available.

    Returns:
        JSON string with 'entities' and 'relationships' lists.
    """
    context = json.loads(context_json) if context_json and context_json.strip() else None
    entities, rels = extract_entities_from_query(query, context)
    return json.dumps({"entities": entities, "relationships": rels})


@tool
def format_neptune_results(raw_results_json: str) -> str:
    """Format raw Neptune graph query results into structured nodes and edges.

    Args:
        raw_results_json: JSON string of raw Neptune query results.

    Returns:
        JSON string with nodes, edges, and matchedNodeIds.
    """
    try:
        raw_results = json.loads(raw_results_json)
    except (json.JSONDecodeError, TypeError) as exc:
        return json.dumps({"error": f"Invalid JSON input: {exc}"})
    formatted = format_graph_results(raw_results)
    return json.dumps(formatted)


@tool
def run_athena_query(sql: str, database: str = "") -> str:
    """Execute an SQL query against the lakehouse under the caller's IAM role.

    This tool is the per-request Athena helper that enforces Lake Formation
    identity propagation — it reads AWS credentials from the per-request
    ContextVar (populated by ``set_caller_context`` from the inbound JWT) and
    constructs a boto3 Athena client keyed on those credentials. Lake
    Formation then authorizes every downstream data-plane call against the
    caller's role (Admin or BI), not the agent's execution role.

    Polling + result-shaping behavior is ported from
    ``agents/athena_mcp/mcp_server.py::query_athena`` so responses are
    byte-compatible with the existing MCP tool.

    Returns a JSON string:
      - Success:     ``{"rows": [{"col": "val", ...}, ...]}``
      - LF denial:   ``{"error": "lf_denied", "reason": "<state-change-reason>"}``
      - Other error: ``{"error": "<message>", ...}``

    Args:
        sql: The SQL query to execute.
        database: Optional Glue database override; defaults to ``GLUE_DATABASE``.

    Returns:
        JSON-encoded string with either rows or error info.
    """
    try:
        creds = _current_caller_creds()
    except IdentityExchangeError as exc:
        return json.dumps({
            "error": "identity_exchange_failed",
            "reason": str(exc),
        })

    db = database or GLUE_DATABASE
    wg = ATHENA_WORKGROUP
    output = ATHENA_OUTPUT_LOCATION

    # Row-cap guard. The unified agent's response path builds a JSON payload
    # the frontend will render in a table; returning >100 rows hurts render
    # latency and doesn't help the user — they can always refine the query.
    # Applied as an outer ``SELECT * FROM (<sql>) LIMIT 100`` so any inner
    # LIMIT / ORDER BY / CTE stays intact. If the caller already wrote an
    # explicit top-level LIMIT clause, respect it rather than double-capping.
    # The regex is deliberately strict (word boundary + final whitespace /
    # semicolon only) so e.g. a column literally called "limit_reached"
    # inside a SELECT doesn't match. Conservative: if the caller beats us
    # to it with a custom clause the worst case is no cap, not wrong rows.
    import re as _re
    if not _re.search(r"\blimit\s+\d+\s*;?\s*$", sql, _re.IGNORECASE):
        trimmed = sql.rstrip().rstrip(";").rstrip()
        sql = f"SELECT * FROM ({trimmed}) LIMIT 100"

    athena = boto3.client(
        "athena",
        region_name=AWS_REGION,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretKey"],
        aws_session_token=creds["SessionToken"],
    )

    kwargs: dict[str, Any] = {
        "QueryString": sql,
        "QueryExecutionContext": {"Database": db},
        "WorkGroup": wg,
    }
    # Pass a ResultConfiguration explicitly so we don't depend on the
    # workgroup having an output location baked in. If the workgroup
    # already has one, Athena still honours the per-query override.
    if output:
        kwargs["ResultConfiguration"] = {"OutputLocation": output}

    try:
        resp = athena.start_query_execution(**kwargs)
    except Exception as exc:
        return json.dumps({"error": f"start_query_execution failed: {exc}"})

    eid = resp["QueryExecutionId"]
    state = "RUNNING"
    deadline = time.time() + _POLL_MAX_SECONDS
    status: dict[str, Any] = {}
    while time.time() < deadline:
        try:
            status = athena.get_query_execution(QueryExecutionId=eid)[
                "QueryExecution"
            ]["Status"]
        except Exception as exc:
            return json.dumps({"error": f"get_query_execution failed: {exc}"})
        state = status["State"]
        if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(_POLL_INTERVAL)

    if state == "FAILED":
        reason = status.get("StateChangeReason", "") or ""
        # Lake Formation denial surfaces via Athena's StateChangeReason; this
        # is the signal path the API layer uses to map back to an HTTP 403.
        if "Insufficient Lake Formation permissions" in reason:
            return json.dumps({"error": "lf_denied", "reason": reason})
        return json.dumps({"error": "Query FAILED", "reason": reason})

    if state != "SUCCEEDED":
        return json.dumps({
            "error": f"Query {state}",
            "reason": status.get("StateChangeReason", "") or "",
        })

    try:
        results = athena.get_query_results(QueryExecutionId=eid)
    except Exception as exc:
        return json.dumps({"error": f"get_query_results failed: {exc}"})

    cols = [
        c["Label"]
        for c in results["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]
    ]
    rows: list[dict[str, Any]] = []
    # First row is the header — skip it.
    for row in results["ResultSet"]["Rows"][1:]:
        data = row.get("Data", [])
        rows.append({
            cols[i]: data[i].get("VarCharValue", "")
            for i in range(min(len(cols), len(data)))
        })
    return json.dumps({"rows": rows})


# ---------------------------------------------------------------------------
# Strands Agent factory — connects to AgentCore Gateway for MCP tools
# ---------------------------------------------------------------------------


def create_unified_agent(gateway_url: str | None = None) -> Agent:
    """Create the unified Strands Agent for both NLP and semantic queries.

    Connects to the AgentCore Gateway MCP endpoint which has both the
    S3 Tables MCP Server and Neptune MCP Server registered as targets.
    """
    url = gateway_url or AGENTCORE_GATEWAY_URL
    tools: list = [
        extract_ontology_entities,
        run_athena_query,
    ]

    logger.info(
        "create_unified_agent: gateway_url=%r model=%s glue_db=%s neptune=%s",
        url, MODEL_ID, GLUE_DATABASE, NEPTUNE_ENDPOINT,
    )

    if url:
        from strands.tools.mcp import MCPClient
        from gateway_auth import create_authenticated_mcp_transport

        logger.info("create_unified_agent: building MCP transport for Gateway")
        try:
            transport = create_authenticated_mcp_transport(url)
            logger.info("create_unified_agent: transport factory built OK")
        except Exception as exc:
            logger.error(
                "create_unified_agent: transport build FAILED: %s\n%s",
                exc, traceback.format_exc(),
            )
            raise

        try:
            mcp_client = MCPClient(transport)
            tools.append(mcp_client)
            logger.info("create_unified_agent: MCPClient attached; total tools=%d",
                        len(tools))
        except Exception as exc:
            logger.error(
                "create_unified_agent: MCPClient init FAILED: %s\n%s",
                exc, traceback.format_exc(),
            )
            raise
    else:
        logger.warning(
            "create_unified_agent: no gateway_url; agent will run WITHOUT MCP tools"
        )

    system_prompt = SYSTEM_PROMPT.format(
        glue_database=GLUE_DATABASE,
        s3_table_bucket=S3_TABLE_BUCKET,
        neptune_endpoint=NEPTUNE_ENDPOINT,
    )

    logger.info("create_unified_agent: constructing Strands Agent")
    return Agent(
        model=MODEL_ID,
        system_prompt=system_prompt,
        tools=tools,
    )


# ---------------------------------------------------------------------------
# Query handler — routes based on queryType
# ---------------------------------------------------------------------------


def _extract_json(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from an LLM response.

    Handles three common shapes:
      1. Pure JSON: ``{...}``
      2. Markdown code-fence: ``...\\n```json\\n{...}\\n```\\n...``
      3. Bare object embedded in prose: find first ``{`` … last ``}`` and parse.

    Returns the parsed dict, or None if no JSON could be extracted.
    """
    if not isinstance(text, str):
        return None
    s = text.strip()

    # 1. pure JSON
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    # 2. ```json ... ``` or ``` ... ``` fenced block
    import re
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.DOTALL)
    if fence:
        try:
            parsed = json.loads(fence.group(1))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass

    # 3. first-brace-to-last-brace span
    first = s.find("{")
    last = s.rfind("}")
    if 0 <= first < last:
        try:
            parsed = json.loads(s[first:last + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass

    return None


def _extract_last_tool_result(
    agent: Agent, tool_name: str
) -> dict[str, Any] | None:
    """Return the parsed JSON result of the last ``tool_name`` invocation.

    Scans ``agent.messages`` (the conversation transcript Strands
    accumulates across one ``agent(prompt)`` call) in reverse order,
    looking for a ``toolResult`` block whose matching ``toolUse`` in an
    earlier message had ``name == tool_name``. Returns the tool's
    JSON-decoded return value as a dict, or ``None`` if no matching
    invocation is found or its payload cannot be parsed.

    This is how ``_handle_nlp_query`` avoids asking the LLM to re-emit
    rows that ``run_athena_query`` already fetched: the tool's
    ``json.dumps({"rows": [...]})`` return value lands verbatim in the
    transcript, and we read it from there instead of round-tripping
    through the model's output tokens. Saves ~70 seconds on a
    100-row response.

    The scan is bounded to the current conversation — ``agent.messages``
    is reset per request when the handler constructs a fresh ``Agent``
    in ``create_unified_agent``, so this function cannot accidentally
    pick up a tool call from an earlier request.
    """
    messages = getattr(agent, "messages", None) or []

    # Build a toolUseId → tool name map from toolUse blocks first, so we
    # can match toolResult blocks back to their originating tool regardless
    # of message ordering quirks from different model providers.
    use_id_to_name: dict[str, str] = {}
    for msg in messages:
        for block in msg.get("content", []) or []:
            use = block.get("toolUse")
            if use and use.get("toolUseId") and use.get("name"):
                use_id_to_name[use["toolUseId"]] = use["name"]

    # Walk in reverse so we return the *last* tool result for tool_name
    # (if the agent called it multiple times during a retry loop, we
    # want the most recent one).
    for msg in reversed(messages):
        for block in msg.get("content", []) or []:
            result = block.get("toolResult")
            if not result:
                continue
            use_id = result.get("toolUseId")
            if not use_id or use_id_to_name.get(use_id) != tool_name:
                continue
            # Tool return values for the ``@tool`` functions in this module
            # are JSON strings (``return json.dumps(...)``). Strands wraps
            # those as ``{"text": "<json>"}`` in ``ToolResultContent``.
            for item in result.get("content", []) or []:
                # Prefer the ``json`` key if the provider decoded it for us,
                # otherwise fall back to parsing the ``text`` payload.
                if isinstance(item.get("json"), dict):
                    return item["json"]
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        return parsed
    return None


def handle_query(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle an incoming query payload, routing by queryType.

    Parameters
    ----------
    payload:
        Must contain ``query`` (str) and ``queryType`` ("nlp" or "semantic").
        May contain ``context`` (dict) for NLP queries.

    Returns
    -------
    Structured JSON dict matching the API response contracts.
    """
    logger.info("handle_query: received payload keys=%s", list((payload or {}).keys()))
    query = payload.get("query", "")
    query_type = payload.get("queryType", "")
    context = payload.get("context")

    logger.info(
        "handle_query: query_type=%r query_len=%d context=%s",
        query_type, len(query or ""), bool(context),
    )

    if not query or not query.strip():
        logger.warning("handle_query: empty query rejected")
        return {"error": "Query text must not be empty"}

    if query_type not in ("nlp", "semantic"):
        logger.warning("handle_query: invalid queryType=%r", query_type)
        return {"error": f"Invalid queryType: {query_type!r}. Must be 'nlp' or 'semantic'."}

    gateway_url = AGENTCORE_GATEWAY_URL
    if not gateway_url:
        logger.error(
            "handle_query: AGENTCORE_GATEWAY_URL not set; env keys present: %s",
            sorted(k for k in os.environ if k.startswith("AGENTCORE_")),
        )
        return {"error": "AgentCore Gateway URL not configured. Set AGENTCORE_GATEWAY_URL."}

    logger.info("handle_query: gateway_url=%s", gateway_url)
    logger.info("handle_query: processing %s query: %s", query_type, query[:200])

    t0 = time.time()
    try:
        logger.info("handle_query: creating agent")
        agent = create_unified_agent(gateway_url)
        logger.info("handle_query: agent created in %.2fs", time.time() - t0)

        if query_type == "nlp":
            result = _handle_nlp_query(agent, query, context)
        else:
            result = _handle_semantic_query(agent, query)

        logger.info(
            "handle_query: completed in %.2fs result_keys=%s",
            time.time() - t0, list(result.keys()),
        )
        return result
    except Exception as exc:
        logger.error(
            "handle_query: FAILED after %.2fs: %s\n%s",
            time.time() - t0, exc, traceback.format_exc(),
        )
        return {"error": f"Query processing failed: {exc}"}


def _handle_nlp_query(
    agent: Agent, query: str, context: dict[str, Any] | None
) -> dict[str, Any]:
    """Execute an NLP query and return structured results."""
    logger.info("_handle_nlp_query: start (context_entities=%d)",
                len((context or {}).get("entities", [])))
    referenced_entities, referenced_relationships = extract_entities_from_query(
        query, context
    )
    logger.info(
        "_handle_nlp_query: extracted entities=%s relationships=%s",
        referenced_entities, referenced_relationships,
    )

    context_json = json.dumps(context) if context else "{}"
    prompt = (
        f"Query: {query}\n"
        f"Query type: nlp\n"
        f"Ontology context: {context_json}\n"
        "Execute this query against the lakehouse tables and return the results."
    )

    logger.info("_handle_nlp_query: invoking Strands agent (prompt_len=%d)", len(prompt))
    t0 = time.time()
    try:
        result = agent(prompt)
    except Exception as exc:
        logger.error(
            "_handle_nlp_query: agent() raised after %.2fs: %s\n%s",
            time.time() - t0, exc, traceback.format_exc(),
        )
        raise
    response_text = str(result)
    logger.info(
        "_handle_nlp_query: agent returned in %.2fs (response_len=%d)",
        time.time() - t0, len(response_text),
    )
    logger.debug("_handle_nlp_query: raw response=%r", response_text[:1000])

    # --- Tool-result short-circuit -----------------------------------
    # The LLM already called run_athena_query and the full row set landed
    # in the transcript as the tool's return value. Reading those rows
    # directly is ~70s faster than waiting for the model to re-emit them
    # token-by-token in its final response (see the latency analysis in
    # the commit message for this change). Fall back to parsing the
    # model's JSON response only when the short-circuit comes up empty
    # (no tool call, tool errored, or unexpected payload shape).
    tool_result = _extract_last_tool_result(agent, "run_athena_query")
    if tool_result is not None:
        # Pass LF denials and other tool errors through as API-layer errors
        # rather than row data — the API maps these to HTTP 403 / 502.
        if tool_result.get("error"):
            logger.info(
                "_handle_nlp_query: tool-result short-circuit surfaced error=%s",
                tool_result.get("error"),
            )
            return {
                "results": [],
                "referencedEntities": referenced_entities,
                "referencedRelationships": referenced_relationships,
                "error": tool_result["error"],
                "reason": tool_result.get("reason", ""),
            }
        rows = tool_result.get("rows") or []
        logger.info(
            "_handle_nlp_query: tool-result short-circuit returned %d rows "
            "(skipped LLM re-serialization)",
            len(rows),
        )
        # Best-effort: if the model's response contains a referencedEntities
        # list we recognise, fold it in; otherwise rely on the
        # Python-extracted entities we computed pre-invocation.
        parsed = _extract_json(response_text) or {}
        extra_entities = parsed.get("referencedEntities") or []
        extra_relationships = parsed.get("referencedRelationships") or []
        merged_entities = referenced_entities or extra_entities
        merged_relationships = referenced_relationships or extra_relationships
        resp: dict[str, Any] = {
            "results": rows,
            "referencedEntities": merged_entities,
            "referencedRelationships": merged_relationships,
        }
        # Surface a trailing ``message`` from the LLM (per the prompt's
        # strict-JSON contract) so errors like "I couldn't parse that
        # question" still reach the user.
        if isinstance(parsed.get("message"), str) and parsed["message"].strip():
            resp["message"] = parsed["message"]
        return resp

    # --- Fallback: parse JSON out of the LLM's text response ---------
    # No run_athena_query tool call happened (e.g. the query was
    # answerable from the system prompt's table listing alone) or the
    # transcript shape surprised us.
    parsed = _extract_json(response_text)
    if parsed is None:
        logger.warning(
            "_handle_nlp_query: no JSON found in response; returning as single row"
        )
        return {
            "results": [{"response": response_text}],
            "referencedEntities": referenced_entities,
            "referencedRelationships": referenced_relationships,
        }

    # If the agent reported an error, bubble it up
    if parsed.get("error"):
        logger.warning("_handle_nlp_query: agent error: %s", parsed["error"])
        return {
            "results": [],
            "referencedEntities": referenced_entities,
            "referencedRelationships": referenced_relationships,
            "error": parsed["error"],
        }

    rows = parsed.get("results", parsed.get("rows", []))
    logger.info(
        "_handle_nlp_query: fallback parsed %d rows from JSON response",
        len(rows),
    )
    return {
        "results": rows,
        "referencedEntities": referenced_entities,
        "referencedRelationships": referenced_relationships,
    }


def _handle_semantic_query(agent: Agent, query: str) -> dict[str, Any]:
    """Execute a semantic graph query and return structured results."""
    logger.info("_handle_semantic_query: start")
    prompt = (
        f"Query: {query}\n"
        f"Query type: semantic\n"
        "Execute this graph query and return the results."
    )

    logger.info("_handle_semantic_query: invoking Strands agent (prompt_len=%d)",
                len(prompt))
    t0 = time.time()
    try:
        result = agent(prompt)
    except Exception as exc:
        logger.error(
            "_handle_semantic_query: agent() raised after %.2fs: %s\n%s",
            time.time() - t0, exc, traceback.format_exc(),
        )
        raise
    response_text = str(result)
    logger.info(
        "_handle_semantic_query: agent returned in %.2fs (response_len=%d)",
        time.time() - t0, len(response_text),
    )
    logger.debug("_handle_semantic_query: raw response=%r", response_text[:1000])

    parsed = _extract_json(response_text)
    if parsed is None:
        logger.warning(
            "_handle_semantic_query: no JSON found in response; returning prose as error"
        )
        return {
            "nodes": [],
            "edges": [],
            "matchedNodeIds": [],
            "error": response_text[:500],
        }

    # Bubble up agent errors
    if parsed.get("error") and not parsed.get("nodes"):
        logger.warning("_handle_semantic_query: agent error: %s", parsed["error"])

    logger.info(
        "_handle_semantic_query: parsed nodes=%d edges=%d error=%s",
        len(parsed.get("nodes", [])), len(parsed.get("edges", [])),
        bool(parsed.get("error")),
    )
    result: dict[str, Any] = {
        "nodes": parsed.get("nodes", []),
        "edges": parsed.get("edges", []),
        "matchedNodeIds": parsed.get("matchedNodeIds", []),
    }
    if parsed.get("error"):
        result["error"] = parsed["error"]
    return result
