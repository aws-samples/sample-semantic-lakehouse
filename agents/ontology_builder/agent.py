"""
Ontology Builder Agent — self-contained agent deployed to AgentCore Runtime.

Scrapes the AWS Glue Data Catalog and constructs a Customer 360 semantic
ontology graph in Amazon Neptune.

Workflow:
  1. Read all table metadata from the configured Glue database.
  2. Build Table and Column vertices from the metadata.
  3. Infer foreign-key relationships by matching ``_id`` columns across tables.
  4. Push the ontology graph to Neptune (clear existing, write vertices + edges).
  5. Return sync result with timestamp and entity counts.

Deployed to AgentCore Runtime via ``agentcore deploy``.
Handles the ``{"action": "sync"}`` payload from AgentCore Runtime.

Validates: Requirements 5.1, 5.2, 5.4, 9.2, 9.5
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from strands import Agent, tool

logger = logging.getLogger("agents.ontology_builder")

# Quiet the boto credential-chain logs; each call emits a line when resolving
# the IMDS role, which spams the log during sync (one per Gremlin write).
logging.getLogger("botocore.credentials").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

GLUE_DATABASE = os.getenv("GLUE_DATABASE", "customer360")
NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
NEPTUNE_PORT = os.getenv("NEPTUNE_PORT", "8182")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")


# ---------------------------------------------------------------------------
# Cached boto3 session + SigV4 signer — resolved once per process so we
# don't re-walk the credential chain on every Gremlin call.
# ---------------------------------------------------------------------------

_boto_session: boto3.Session | None = None
_sigv4_signer: SigV4Auth | None = None
_signer_diagnosed = False


def _get_boto_session() -> boto3.Session:
    global _boto_session
    if _boto_session is None:
        _boto_session = boto3.Session(region_name=AWS_REGION)
    return _boto_session


def _get_sigv4_signer() -> SigV4Auth:
    """Return a cached SigV4 signer for Neptune.

    Also emits a one-time diagnostic line identifying the signing principal
    so we can verify which IAM role the runtime is using.
    """
    global _sigv4_signer, _signer_diagnosed
    if _sigv4_signer is not None:
        return _sigv4_signer

    session = _get_boto_session()
    creds = session.get_credentials()
    if creds is None:
        raise RuntimeError("No AWS credentials available to sign Neptune request")

    if not _signer_diagnosed:
        try:
            ident = session.client("sts").get_caller_identity()
            logger.info(
                "Neptune signer initialised: arn=%s account=%s region=%s",
                ident.get("Arn"), ident.get("Account"), AWS_REGION,
            )
        except Exception as exc:
            logger.warning("sts:GetCallerIdentity failed: %s", exc)
        _signer_diagnosed = True

    _sigv4_signer = SigV4Auth(
        creds.get_frozen_credentials(), "neptune-db", AWS_REGION
    )
    return _sigv4_signer

# ---------------------------------------------------------------------------
# Known Customer 360 relationship definitions
# ---------------------------------------------------------------------------

# Each entry: (source_table, target_table, edge_label, cardinality, fk_column)
KNOWN_RELATIONSHIPS: list[tuple[str, str, str, str, str]] = [
    ("sales_transactions", "customers", "purchased_by", "many-to-one", "customer_id"),
    ("customer_profiles", "customers", "belongs_to", "one-to-one", "customer_id"),
    ("interactions", "customers", "interacted_with", "many-to-one", "customer_id"),
    ("customers_external", "customers", "belongs_to", "one-to-one", "customer_id"),
    ("sales_transactions", "products", "involves_product", "many-to-one", "product_id"),
]

# Many-to-many relationships that don't have a direct FK column in one table
MANY_TO_MANY_RELATIONSHIPS: list[tuple[str, str, str, str]] = [
    ("customers", "promotions", "participated_in", "many-to-many"),
    ("promotions", "products", "applies_to", "many-to-many"),
]


# ---------------------------------------------------------------------------
# Glue Catalog scraping
# ---------------------------------------------------------------------------

def _get_glue_client():
    """Create a boto3 Glue client using the cached session."""
    return _get_boto_session().client("glue")


def scrape_glue_catalog(
    database_name: str | None = None,
    glue_client: Any | None = None,
) -> list[dict[str, Any]]:
    """Read all table metadata from the configured Glue database.

    Returns a list of dicts, each with keys:
      - tableName: str
      - columns: list[dict] with columnName, dataType
      - partitionKeys: list[dict] with columnName, dataType
    """
    db = database_name or GLUE_DATABASE
    client = glue_client or _get_glue_client()

    tables: list[dict[str, Any]] = []
    paginator = client.get_paginator("get_tables")

    for page in paginator.paginate(DatabaseName=db):
        for tbl in page.get("TableList", []):
            columns = [
                {"columnName": col["Name"], "dataType": col["Type"]}
                for col in tbl.get("StorageDescriptor", {}).get("Columns", [])
            ]
            partition_keys = [
                {"columnName": pk["Name"], "dataType": pk["Type"]}
                for pk in tbl.get("PartitionKeys", [])
            ]
            tables.append({
                "tableName": tbl["Name"],
                "columns": columns,
                "partitionKeys": partition_keys,
            })

    logger.info("Scraped %d tables from Glue database '%s'", len(tables), db)
    return tables


# ---------------------------------------------------------------------------
# Ontology graph construction
# ---------------------------------------------------------------------------

def build_ontology_graph(
    tables: list[dict[str, Any]],
    database_name: str | None = None,
) -> dict[str, Any]:
    """Construct ontology vertices and edges from Glue table metadata.

    Returns ``{"vertices": [...], "edges": [...]}``.
    """
    db = database_name or GLUE_DATABASE
    vertices: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    table_names = {t["tableName"] for t in tables}

    # --- Build Table and Column vertices + has_column edges ---
    for tbl in tables:
        table_name = tbl["tableName"]
        all_cols = tbl["columns"] + tbl.get("partitionKeys", [])
        col_names = [c["columnName"] for c in all_cols]

        # Table vertex
        vertices.append({
            "id": table_name,
            "label": "Table",
            "properties": {
                "tableName": table_name,
                "databaseName": db,
                "columns": col_names,
            },
        })

        # Column vertices + has_column edges
        for col in all_cols:
            col_id = f"{table_name}.{col['columnName']}"
            vertices.append({
                "id": col_id,
                "label": "Column",
                "properties": {
                    "columnName": col["columnName"],
                    "dataType": col["dataType"],
                    "parentTable": table_name,
                },
            })
            edges.append({
                "source": table_name,
                "target": col_id,
                "label": "has_column",
                "properties": {},
            })

    # --- Infer FK relationships ---
    inferred_edges = infer_relationships(tables, table_names)
    edges.extend(inferred_edges)

    logger.info(
        "Built ontology: %d vertices, %d edges", len(vertices), len(edges)
    )
    return {"vertices": vertices, "edges": edges}


def infer_relationships(
    tables: list[dict[str, Any]],
    table_names: set[str],
) -> list[dict[str, Any]]:
    """Infer foreign-key relationship edges by matching ``_id`` columns.

    Uses the known Customer 360 relationship map first, then falls back to
    generic inference for any remaining ``_id`` columns.
    """
    edges: list[dict[str, Any]] = []

    # Build a lookup: table_name -> set of column names
    table_columns: dict[str, set[str]] = {}
    for tbl in tables:
        all_cols = tbl["columns"] + tbl.get("partitionKeys", [])
        table_columns[tbl["tableName"]] = {c["columnName"] for c in all_cols}

    # Track which (source, target, fk_col) combos we've already added
    added: set[tuple[str, str, str]] = set()

    # 1. Apply known relationships
    for src, tgt, label, cardinality, fk_col in KNOWN_RELATIONSHIPS:
        if (
            src in table_columns
            and tgt in table_columns
            and fk_col in table_columns[src]
        ):
            edges.append({
                "source": src,
                "target": tgt,
                "label": label,
                "properties": {"cardinality": cardinality},
            })
            added.add((src, tgt, fk_col))

    # 2. Apply many-to-many relationships
    for src, tgt, label, cardinality in MANY_TO_MANY_RELATIONSHIPS:
        if src in table_columns and tgt in table_columns:
            edges.append({
                "source": src,
                "target": tgt,
                "label": label,
                "properties": {"cardinality": cardinality},
            })

    # 3. Generic inference: any remaining _id columns that match a table
    for tbl in tables:
        src = tbl["tableName"]
        all_cols = tbl["columns"] + tbl.get("partitionKeys", [])
        for col in all_cols:
            col_name = col["columnName"]
            if not col_name.endswith("_id"):
                continue
            # Derive potential target table from column name
            # e.g. customer_id -> customers, product_id -> products
            base = col_name[: -len("_id")]
            candidates = [
                base,
                base + "s",           # plural
                base + "es",          # plural variant
                base.replace("_", ""),  # no underscore
            ]
            for candidate in candidates:
                if candidate in table_names and candidate != src:
                    key = (src, candidate, col_name)
                    if key not in added:
                        edges.append({
                            "source": src,
                            "target": candidate,
                            "label": f"references_{candidate}",
                            "properties": {"cardinality": "many-to-one"},
                        })
                        added.add(key)
                    break

    return edges


# ---------------------------------------------------------------------------
# Neptune push
# ---------------------------------------------------------------------------

def _neptune_url() -> str:
    """Return the Neptune Gremlin HTTP endpoint URL."""
    endpoint = NEPTUNE_ENDPOINT or os.getenv("NEPTUNE_ENDPOINT", "")
    port = NEPTUNE_PORT or os.getenv("NEPTUNE_PORT", "8182")
    return f"https://{endpoint}:{port}/gremlin"


def _execute_gremlin(query: str, neptune_url: str | None = None) -> dict[str, Any]:
    """Execute a Gremlin query against Neptune via HTTP POST (SigV4-signed).

    Neptune IAM auth requires every request to be signed with SigV4 against
    the ``neptune-db`` service. We build an ``AWSRequest``, sign it with the
    ambient boto3 credentials (on AgentCore Runtime this resolves to the
    runtime execution role), then replay the signed headers via ``requests``.

    The ``boto3.Session`` and the SigV4 signer are cached at module level so
    credentials are resolved once per process instead of per call.
    """
    url = neptune_url or _neptune_url()
    body = json.dumps({"gremlin": query})
    aws_req = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={"Content-Type": "application/json"},
    )

    signer = _get_sigv4_signer()
    signer.add_auth(aws_req)
    signed_headers = dict(aws_req.headers)
    resp = requests.post(url, data=body, headers=signed_headers, timeout=30)
    if resp.status_code >= 400:
        # Only log header *names* — Authorization contains the signature
        logger.error(
            "Neptune Gremlin HTTP %s url=%s region=%s body=%r signed_header_names=%s",
            resp.status_code, url, AWS_REGION, resp.text[:500],
            sorted(signed_headers.keys()),
        )
    resp.raise_for_status()
    return resp.json()


def push_ontology_to_neptune(
    graph: dict[str, Any],
    neptune_url: str | None = None,
) -> dict[str, int]:
    """Clear existing ontology and write new vertices and edges to Neptune.

    Returns counts: ``{"vertices": N, "edges": M}``.
    """
    url = neptune_url or _neptune_url()

    # 1. Clear existing graph
    logger.info("Clearing existing Neptune graph …")
    _execute_gremlin("g.V().drop()", url)

    # 2. Write vertices
    vertex_count = 0
    for v in graph["vertices"]:
        query = _build_add_vertex_query(v)
        _execute_gremlin(query, url)
        vertex_count += 1

    # 3. Write edges
    edge_count = 0
    for e in graph["edges"]:
        query = _build_add_edge_query(e)
        _execute_gremlin(query, url)
        edge_count += 1

    logger.info(
        "Pushed ontology to Neptune: %d vertices, %d edges",
        vertex_count,
        edge_count,
    )
    return {"vertices": vertex_count, "edges": edge_count}


def _escape_gremlin_string(value: str) -> str:
    """Escape a string for safe inclusion in a Gremlin query."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _build_add_vertex_query(vertex: dict[str, Any]) -> str:
    """Build a Gremlin addV query for a single vertex."""
    vid = _escape_gremlin_string(vertex["id"])
    label = _escape_gremlin_string(vertex["label"])
    query = f"g.addV('{label}').property(id, '{vid}')"

    for key, value in vertex.get("properties", {}).items():
        if isinstance(value, list):
            # Store lists as comma-separated strings for Gremlin compatibility
            escaped = _escape_gremlin_string(",".join(str(v) for v in value))
            query += f".property('{_escape_gremlin_string(key)}', '{escaped}')"
        else:
            escaped = _escape_gremlin_string(str(value))
            query += f".property('{_escape_gremlin_string(key)}', '{escaped}')"

    return query


def _build_add_edge_query(edge: dict[str, Any]) -> str:
    """Build a Gremlin addE query for a single edge.

    Uses the anonymous traversal ``__.V(...)`` for the target side; Neptune
    rejects ``g.V(...)`` as an inner traversal (InternalFailureException:
    "not spawned anonymously — use the __ class").
    """
    source = _escape_gremlin_string(edge["source"])
    target = _escape_gremlin_string(edge["target"])
    label = _escape_gremlin_string(edge["label"])

    query = (
        f"g.V('{source}').addE('{label}').to(__.V('{target}'))"
    )

    for key, value in edge.get("properties", {}).items():
        escaped = _escape_gremlin_string(str(value))
        query += f".property('{_escape_gremlin_string(key)}', '{escaped}')"

    return query


# ---------------------------------------------------------------------------
# Strands Agent tools
# ---------------------------------------------------------------------------

@tool
def scrape_catalog(database_name: str) -> str:
    """Scrape the AWS Glue Data Catalog for table metadata.

    Args:
        database_name: The Glue database name to scrape.

    Returns:
        JSON string of table metadata list.
    """
    tables = scrape_glue_catalog(database_name=database_name)
    return json.dumps(tables)


@tool
def build_graph(tables_json: str, database_name: str) -> str:
    """Build ontology graph from table metadata.

    Args:
        tables_json: JSON string of table metadata from scrape_catalog.
        database_name: The Glue database name for vertex properties.

    Returns:
        JSON string of the ontology graph with vertices and edges.
    """
    tables = json.loads(tables_json)
    graph = build_ontology_graph(tables, database_name=database_name)
    return json.dumps(graph)


@tool
def push_to_neptune(graph_json: str) -> str:
    """Push ontology graph to Neptune, clearing existing data first.

    Args:
        graph_json: JSON string of the ontology graph to push.

    Returns:
        JSON string with vertex and edge counts.
    """
    graph = json.loads(graph_json)
    counts = push_ontology_to_neptune(graph)
    return json.dumps(counts)


# ---------------------------------------------------------------------------
# Strands Agent factory
# ---------------------------------------------------------------------------

def create_ontology_builder_agent() -> Agent:
    """Create a Strands Agent for ontology building.

    The agent can scrape the Glue Catalog, build an ontology graph,
    and push it to Neptune using the provided tools.

    Returns
    -------
    A configured Strands Agent instance.
    """
    system_prompt = (
        "You are an ontology builder agent that constructs a Customer 360 "
        "semantic ontology graph from the AWS Glue Data Catalog.\n\n"
        "When asked to sync or build the ontology:\n"
        "1. Use scrape_catalog to read table metadata from the Glue database.\n"
        "2. Use build_graph to construct the ontology graph from the metadata.\n"
        "3. Use push_to_neptune to write the graph to Neptune.\n"
        "4. Report the sync results including vertex and edge counts.\n\n"
        "Always complete all three steps in order."
    )

    return Agent(
        system_prompt=system_prompt,
        tools=[scrape_catalog, build_graph, push_to_neptune],
    )


# ---------------------------------------------------------------------------
# Main entry point — run_sync (direct workflow, no LLM needed)
# ---------------------------------------------------------------------------

def run_sync(
    database_name: str | None = None,
    glue_client: Any | None = None,
    neptune_url: str | None = None,
) -> dict[str, Any]:
    """Execute the full ontology sync workflow.

    1. Scrape Glue Catalog
    2. Build ontology graph
    3. Push to Neptune
    4. Return result with timestamp and entity counts

    Parameters
    ----------
    database_name:
        Override the Glue database name (defaults to GLUE_DATABASE env var).
    glue_client:
        Optional pre-configured boto3 Glue client (useful for testing).
    neptune_url:
        Optional Neptune Gremlin endpoint URL override.
    """
    db = database_name or GLUE_DATABASE
    logger.info("Starting ontology sync for database '%s'", db)

    # Step 1: Scrape Glue Catalog
    tables = scrape_glue_catalog(database_name=db, glue_client=glue_client)
    if not tables:
        logger.warning("No tables found in Glue database '%s'", db)

    # Step 2: Build ontology graph
    graph = build_ontology_graph(tables, database_name=db)

    # Step 3: Push to Neptune
    counts = push_ontology_to_neptune(graph, neptune_url=neptune_url)

    # Step 4: Return result
    result = {
        "status": "success",
        "syncTimestamp": datetime.now(timezone.utc).isoformat(),
        "entityCounts": counts,
    }
    logger.info("Ontology sync complete: %s", result)
    return result


# ---------------------------------------------------------------------------
# AgentCore Runtime entrypoint — handles incoming payloads
# ---------------------------------------------------------------------------

def handle_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle an incoming payload from AgentCore Runtime.

    Expected payload: ``{"action": "sync", "database": str | null}``

    Returns structured result:
    ``{"status": str, "syncTimestamp": str, "entityCounts": {"vertices": int, "edges": int}}``
    """
    action = payload.get("action", "")

    if action != "sync":
        return {"status": "error", "error": f"Unknown action: {action!r}. Expected 'sync'."}

    database = payload.get("database")

    try:
        result = run_sync(database_name=database)
        return result
    except Exception as exc:
        logger.error("Ontology sync failed: %s", exc, exc_info=True)
        return {
            "status": "error",
            "error": str(exc),
            "syncTimestamp": datetime.now(timezone.utc).isoformat(),
            "entityCounts": {"vertices": 0, "edges": 0},
        }


# ---------------------------------------------------------------------------
# Script entrypoint — when run directly by AgentCore Runtime
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # AgentCore Runtime passes the payload as a JSON string via stdin or argv
    if len(sys.argv) > 1:
        raw_payload = sys.argv[1]
    else:
        raw_payload = sys.stdin.read()

    try:
        payload = json.loads(raw_payload) if raw_payload.strip() else {"action": "sync"}
    except json.JSONDecodeError:
        payload = {"action": "sync"}

    result = handle_payload(payload)
    print(json.dumps(result))
