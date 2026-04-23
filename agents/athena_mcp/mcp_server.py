"""
Athena MCP Server — schema discovery over the Glue catalog.

Exposes a single tool over streamable-HTTP for AgentCore Runtime / Gateway:
  - ``list_tables``: list table names in the configured Glue database.

Historical note: this module used to expose ``query_athena`` as well. That
tool was removed because Athena MCP calls invoke under the MCP runtime's
execution role, not the caller's — which defeats Lake Formation per-caller
enforcement. Data-plane reads now run exclusively through the in-process
``@tool run_athena_query`` in ``agents/unified_agent/agent.py``, which
scopes its boto3 Athena client to STS credentials exchanged from the
inbound JWT. The Athena MCP is therefore schema-discovery only and the
name is kept (rather than renamed to "glue_mcp") purely to avoid churn in
Gateway target IDs, stack outputs, and historical specs.

Environment variables:
  AWS_REGION      AWS region (default: us-east-1)
  GLUE_DATABASE   Default Glue database for schema discovery
"""

from __future__ import annotations

import json
import logging
import os
import time

import boto3
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Logging — INFO-level with module name + timestamps. AgentCore Runtime's
# log handler picks these up into CloudWatch under the MCP's log group.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("agents.athena_mcp")

mcp = FastMCP(host="0.0.0.0", stateless_http=True)

REGION = os.getenv("AWS_REGION", "us-east-1")
DEFAULT_DB = os.getenv("GLUE_DATABASE", "customer360")

logger.info(
    "athena_mcp: configured region=%s db=%s (list_tables only)",
    REGION, DEFAULT_DB,
)


@mcp.tool()
def list_tables(database: str = "") -> str:
    """List tables in the configured (or overridden) Glue database."""
    t0 = time.time()
    db = database or DEFAULT_DB
    logger.info("list_tables: start db=%s", db)
    glue = boto3.client("glue", region_name=REGION)
    try:
        resp = glue.get_tables(DatabaseName=db)
    except Exception as exc:
        logger.error("list_tables: get_tables failed db=%s: %s", db, exc)
        return json.dumps({"error": f"get_tables failed: {exc}"})
    tables = [{"name": t["Name"]} for t in resp.get("TableList", [])]
    logger.info(
        "list_tables: succeeded db=%s count=%d elapsed=%.2fs",
        db, len(tables), time.time() - t0,
    )
    return json.dumps(tables)


if __name__ == "__main__":
    logger.info(
        "Starting Athena MCP over streamable-http "
        "(REGION=%s DB=%s, list_tables only)",
        REGION, DEFAULT_DB,
    )
    mcp.run(transport="streamable-http")
