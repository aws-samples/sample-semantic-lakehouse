"""
Neptune MCP Server — minimal custom implementation.

Exposes three tools over streamable-HTTP for AgentCore Runtime / Gateway:

* ``get_neptune_status`` — ping the cluster to confirm it is reachable.
* ``get_neptune_schema`` — return labels + property keys for vertices and
  edges in two Gremlin round-trips, with a short TTL cache.
* ``run_gremlin_query`` — execute an arbitrary Gremlin traversal and
  return the JSON response.

The server talks to Neptune via HTTP POST to ``/gremlin`` with SigV4
signing against the ``neptune-db`` service (IAM auth is enabled on the
cluster). Credentials are resolved from the AgentCore Runtime execution
role via the standard boto3 credential chain.

Mirrors the shape of ``agents/athena_mcp/mcp_server.py`` so the two
MCPs share a deploy pattern in ``scripts/agentcore.sh``:

* FastMCP streamable-HTTP binding on ``0.0.0.0``.
* Stateless HTTP mode (AgentCore Runtime injects a session id).
* Tool functions return JSON strings.

Environment variables:
  AWS_REGION        AWS region (default: ``us-east-1``).
  NEPTUNE_ENDPOINT  Neptune cluster endpoint hostname (no scheme, no port).
                    Example: ``demo-neptune.cluster-xxx.us-east-1.neptune.amazonaws.com``.
  NEPTUNE_PORT      Neptune port (default: ``8182``).
  NEPTUNE_SCHEMA_TTL_SECONDS
                    TTL for the in-process schema cache (default: ``300``).
                    The schema only changes when the Ontology Builder agent
                    runs, so a multi-minute TTL is safe and shaves ~15+
                    Gremlin round-trips off every semantic query.
  NEPTUNE_STATUS_TTL_SECONDS
                    TTL for the in-process status cache (default: ``30``).

The container runs in VPC mode (private subnets + ``AgentCoreSecurityGroup``)
because Neptune lives in the VPC's private subnets.  See
``scripts/agentcore.sh::deploy_neptunemcp`` for the network wiring.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Logging — INFO-level with module name + timestamps. AgentCore Runtime's
# log handler picks these up into CloudWatch under the MCP's log group.
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("agents.neptune_mcp")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REGION = os.getenv("AWS_REGION", "us-east-1")
NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
NEPTUNE_PORT = os.getenv("NEPTUNE_PORT", "8182")
# Neptune Gremlin queries can take a while on large graphs; bound to 30s
# which is comfortably below the AgentCore Gateway's 20s tool-fetch
# timeout for schema calls and leaves room for slow traversals.
_REQUEST_TIMEOUT_SECONDS = 30

# In-process TTL caches. The ontology is owned by the Ontology Builder
# agent; between its runs the schema is immutable, so caching across
# handler invocations is a straight latency win. Each MCP replica holds
# its own cache — AgentCore Runtime replicas don't share memory, which is
# fine because Gremlin queries are cheap on cache miss.
_SCHEMA_TTL_SECONDS = int(os.getenv("NEPTUNE_SCHEMA_TTL_SECONDS", "300"))
_STATUS_TTL_SECONDS = int(os.getenv("NEPTUNE_STATUS_TTL_SECONDS", "30"))

logger.info(
    "neptune_mcp: configured region=%s endpoint=%s port=%s schema_ttl=%ds status_ttl=%ds",
    REGION, NEPTUNE_ENDPOINT or "<unset>", NEPTUNE_PORT,
    _SCHEMA_TTL_SECONDS, _STATUS_TTL_SECONDS,
)


# ---------------------------------------------------------------------------
# FastMCP app — match S3 Tables MCP binding so the same deploy pattern works
# ---------------------------------------------------------------------------

mcp = FastMCP(host="0.0.0.0", stateless_http=True)


# ---------------------------------------------------------------------------
# Cached SigV4 signer
# ---------------------------------------------------------------------------

_boto_session: boto3.Session | None = None
_sigv4_signer: SigV4Auth | None = None


def _get_session() -> boto3.Session:
    global _boto_session
    if _boto_session is None:
        _boto_session = boto3.Session(region_name=REGION)
    return _boto_session


def _get_signer() -> SigV4Auth:
    """Return a cached SigV4 signer for the ``neptune-db`` service.

    Credentials come from the boto3 default chain — on AgentCore Runtime
    that resolves to the container's execution role, which has the
    ``neptune-db:*`` IAM actions attached by
    ``scripts/agentcore.sh::attach_agent_role_policies``.
    """
    global _sigv4_signer
    if _sigv4_signer is not None:
        return _sigv4_signer
    session = _get_session()
    creds = session.get_credentials()
    if creds is None:
        raise RuntimeError("No AWS credentials available to sign Neptune request")
    _sigv4_signer = SigV4Auth(
        creds.get_frozen_credentials(), "neptune-db", REGION
    )
    return _sigv4_signer


def _neptune_url(path: str = "/gremlin") -> str:
    """Return the full URL for a Neptune data-plane path."""
    endpoint = NEPTUNE_ENDPOINT or os.getenv("NEPTUNE_ENDPOINT", "")
    port = NEPTUNE_PORT or os.getenv("NEPTUNE_PORT", "8182")
    return f"https://{endpoint}:{port}{path}"


def _execute_gremlin(query: str) -> dict[str, Any]:
    """POST a Gremlin query to Neptune, SigV4-signed.

    Raises on HTTP 4xx/5xx so callers can surface the failure to the
    agent as a clear ``{"error": ...}`` payload.
    """
    if not NEPTUNE_ENDPOINT:
        raise RuntimeError("NEPTUNE_ENDPOINT env var is not set")

    url = _neptune_url("/gremlin")
    body = json.dumps({"gremlin": query})
    query_preview = " ".join(query.split())[:300]
    t0 = time.time()
    aws_req = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={"Content-Type": "application/json"},
    )
    _get_signer().add_auth(aws_req)
    resp = requests.post(
        url,
        data=body,
        headers=dict(aws_req.headers),
        timeout=_REQUEST_TIMEOUT_SECONDS,
    )
    elapsed = time.time() - t0
    if resp.status_code >= 400:
        # Log the status + body but strip the Authorization header from
        # any error we bubble up — it contains the SigV4 signature.
        logger.error(
            "neptune_gremlin: HTTP %s elapsed=%.2fs query=%r body=%r",
            resp.status_code, elapsed, query_preview, resp.text[:500],
        )
        resp.raise_for_status()
    logger.info(
        "neptune_gremlin: HTTP %s elapsed=%.2fs bytes=%d query=%r",
        resp.status_code, elapsed, len(resp.content), query_preview,
    )
    return resp.json()


# ---------------------------------------------------------------------------
# Tiny TTL cache helpers (module-local, thread-safe)
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, str]] = {}


def _cache_get(key: str, ttl_seconds: int) -> str | None:
    """Return a cached JSON string if it hasn't expired, else ``None``."""
    if ttl_seconds <= 0:
        return None
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if time.time() >= expires_at:
            _cache.pop(key, None)
            return None
        return payload


def _cache_put(key: str, payload: str, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    with _cache_lock:
        _cache[key] = (time.time() + ttl_seconds, payload)


def _cache_invalidate(key: str) -> None:
    with _cache_lock:
        _cache.pop(key, None)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_neptune_status() -> str:
    """Check that Neptune is reachable and IAM-auth is accepted.

    Returns ``{"status": "available", "endpoint": ...}`` on success or
    ``{"status": "unavailable", "error": ...}`` on failure. Cached for
    ``NEPTUNE_STATUS_TTL_SECONDS`` so repeated probes don't round-trip
    to the cluster.
    """
    cached = _cache_get("status", _STATUS_TTL_SECONDS)
    if cached is not None:
        logger.info("get_neptune_status: cache hit")
        return cached

    logger.info("get_neptune_status: cache miss; probing cluster")
    try:
        # The cheapest query that still round-trips auth: count a single
        # vertex with a limit. Returns `[0]` on an empty graph.
        result = _execute_gremlin("g.V().limit(1).count()")
        payload = json.dumps({
            "status": "available",
            "endpoint": NEPTUNE_ENDPOINT,
            "result": result.get("result", {}).get("data", []),
        })
        _cache_put("status", payload, _STATUS_TTL_SECONDS)
        logger.info("get_neptune_status: available")
        return payload
    except Exception as exc:
        # Don't cache failures — the cluster may be transiently unavailable
        # and the next call should re-probe.
        logger.warning("get_neptune_status: unavailable: %s", exc)
        return json.dumps({
            "status": "unavailable",
            "endpoint": NEPTUNE_ENDPOINT,
            "error": str(exc),
        })


# Compact schema traversal — two Gremlin round-trips (one for vertex
# labels → property keys, one for edge labels → in/out vertex labels).
# Replaces the previous ``1 + 1 + V + E`` pattern where V and E are the
# number of distinct vertex / edge labels. On the Customer 360 ontology
# that was ~18 sequential signed HTTPS POSTs before the agent could
# even start; this brings it to 2.
#
# Vertex traversal shape (Neptune returns the .by() projections as
# entries of a map keyed by label):
#   g.V().group().by(label)
#        .by(properties().key().dedup().fold())
# Edge traversal shape:
#   g.E().group().by(label)
#        .by(project('out','in')
#              .by(outV().label()).by(inV().label())
#              .dedup().fold())
_VERTEX_SCHEMA_GREMLIN = (
    "g.V().group().by(label)"
    ".by(__.properties().key().dedup().fold())"
)
_EDGE_SCHEMA_GREMLIN = (
    "g.E().group().by(label).by("
    "__.project('out','in')"
    ".by(outV().label()).by(inV().label())"
    ".fold()"
    ")"
)


@mcp.tool()
def get_neptune_schema() -> str:
    """Return a lightweight schema summary of the graph.

    Two Gremlin round-trips — one for vertex labels + their property
    keys, one for edge labels + their in/out vertex-label pairs.
    Response shape is unchanged from the previous implementation::

        {"vertices": [{"label": ..., "properties": [...]}, ...],
         "edges":    [{"label": ..., "connects": {"out": ..., "in": ...}}, ...]}

    Cached in-process for ``NEPTUNE_SCHEMA_TTL_SECONDS`` (default 5 min).
    Callers that have just mutated the graph can skip the cache by
    calling :func:`invalidate_neptune_schema_cache`.
    """
    cached = _cache_get("schema", _SCHEMA_TTL_SECONDS)
    if cached is not None:
        logger.info("get_neptune_schema: cache hit")
        return cached

    logger.info("get_neptune_schema: cache miss; running two-pass traversal")
    t0 = time.time()
    try:
        v_resp = _execute_gremlin(_VERTEX_SCHEMA_GREMLIN)
        e_resp = _execute_gremlin(_EDGE_SCHEMA_GREMLIN)

        raw_vertices = (v_resp.get("result", {}).get("data", []) or [{}])[0] or {}
        raw_edges = (e_resp.get("result", {}).get("data", []) or [{}])[0] or {}

        vertices = [
            {"label": label, "properties": list(props or [])}
            for label, props in raw_vertices.items()
        ]
        edges = []
        for label, pairs in raw_edges.items():
            pair_list = pairs or []
            # All entries under a given edge label share the same (out, in)
            # shape in our ontology, so just keep the first.
            edges.append({
                "label": label,
                "connects": pair_list[0] if pair_list else None,
            })

        payload = json.dumps({"vertices": vertices, "edges": edges})
        _cache_put("schema", payload, _SCHEMA_TTL_SECONDS)
        logger.info(
            "get_neptune_schema: succeeded vertices=%d edges=%d elapsed=%.2fs",
            len(vertices), len(edges), time.time() - t0,
        )
        return payload
    except Exception as exc:
        # Fallback: if the two-query path trips on a Neptune version that
        # reshapes ``group().by(...)`` differently, run the old per-label
        # path so the tool keeps working.
        logger.warning(
            "get_neptune_schema: compact traversal failed (%s); "
            "falling back to per-label discovery", exc,
        )
        try:
            return _schema_fallback()
        except Exception as fallback_exc:
            return json.dumps({
                "error": f"get_neptune_schema failed: {fallback_exc}"
            })


def _schema_fallback() -> str:
    """Per-label schema discovery used only if the compact traversal fails.

    Kept as a safety net for Neptune engine versions that don't accept
    ``limit(local, N)`` inside ``group().by(...)``.
    """
    vlabels = _execute_gremlin("g.V().label().dedup().toList()")
    elabels = _execute_gremlin("g.E().label().dedup().toList()")
    v_labels = vlabels.get("result", {}).get("data", []) or []
    e_labels = elabels.get("result", {}).get("data", []) or []

    vertices: list[dict[str, Any]] = []
    for label in v_labels:
        props_resp = _execute_gremlin(
            f"g.V().hasLabel('{label}').limit(20)"
            f".properties().key().dedup().toList()"
        )
        vertices.append({
            "label": label,
            "properties": props_resp.get("result", {}).get("data", []) or [],
        })

    edges: list[dict[str, Any]] = []
    for label in e_labels:
        shape_resp = _execute_gremlin(
            f"g.E().hasLabel('{label}').limit(1)"
            f".project('out','in')"
            f".by(outV().label()).by(inV().label()).toList()"
        )
        shape = shape_resp.get("result", {}).get("data", []) or []
        edges.append({
            "label": label,
            "connects": shape[0] if shape else None,
        })

    payload = json.dumps({"vertices": vertices, "edges": edges})
    _cache_put("schema", payload, _SCHEMA_TTL_SECONDS)
    return payload


@mcp.tool()
def invalidate_neptune_schema_cache() -> str:
    """Clear the in-process schema cache.

    The Ontology Builder should call this after a successful Neptune
    write so the next :func:`get_neptune_schema` reflects the new
    ontology immediately instead of waiting for the TTL to lapse.
    """
    logger.info("invalidate_neptune_schema_cache: clearing schema cache")
    _cache_invalidate("schema")
    return json.dumps({"status": "cleared"})


@mcp.tool()
def run_gremlin_query(query: str) -> str:
    """Execute an arbitrary Gremlin traversal against Neptune.

    Args:
        query: Gremlin string, e.g. ``"g.V().hasLabel('Table').values('tableName').toList()"``.

    Returns the raw Neptune response JSON (``{"result": {"data": [...]}}``)
    as a string, or ``{"error": "..."}`` on failure. Neptune caps
    response size at 10 MB — the agent should add ``.limit(N)`` to
    bound result size when exploring.
    """
    if not query or not query.strip():
        logger.warning("run_gremlin_query: empty query rejected")
        return json.dumps({"error": "query is required"})
    query_preview = " ".join(query.split())[:300]
    logger.info("run_gremlin_query: start query=%r", query_preview)
    t0 = time.time()
    try:
        result = _execute_gremlin(query)
    except Exception as exc:
        logger.error(
            "run_gremlin_query: failed elapsed=%.2fs query=%r: %s",
            time.time() - t0, query_preview, exc,
        )
        return json.dumps({"error": f"run_gremlin_query failed: {exc}"})
    data_len = len(result.get("result", {}).get("data", []) or [])
    logger.info(
        "run_gremlin_query: succeeded elapsed=%.2fs rows=%d",
        time.time() - t0, data_len,
    )
    return json.dumps(result)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    logger.info(
        "Starting custom Neptune MCP over streamable-http "
        "(NEPTUNE_ENDPOINT=%s port=%s)",
        NEPTUNE_ENDPOINT or "<unset>",
        NEPTUNE_PORT,
    )
    mcp.run(transport="streamable-http")
