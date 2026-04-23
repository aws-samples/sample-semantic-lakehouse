"""
Neptune client — helper for querying the ontology graph directly from Neptune.

Provides a function to retrieve the full ontology graph (vertices + edges)
from the Neptune SPARQL/Gremlin endpoint.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

logger = logging.getLogger("api.neptune")

NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
# Dev-mode decision — delegated to :mod:`api.dev_mode` so a production
# Fargate task that mistakenly has ``SKIP_AUTH=true`` still refuses to
# fall back to the sample-graph branch below. The attribute is kept at
# module scope (rather than inlining ``is_dev_mode()`` at the fallback
# site) so existing tests that patch ``api.neptune_client.SKIP_AUTH``
# still work. See ``api/dev_mode.py`` for the three-signal gate.
from .dev_mode import is_dev_mode as _is_dev_mode  # noqa: E402

SKIP_AUTH = _is_dev_mode()


def _sigv4_post(url: str, payload: dict[str, Any], timeout: int = 30) -> requests.Response:
    """POST to a Neptune endpoint with SigV4 signing (required when IAM auth is on).

    Uses the ambient boto3 session — on Fargate this resolves to the task role.
    """
    body = json.dumps(payload)
    aws_req = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={"Content-Type": "application/json"},
    )
    credentials = boto3.Session().get_credentials()
    if credentials is None:
        raise RuntimeError("No AWS credentials available to sign Neptune request")
    SigV4Auth(credentials.get_frozen_credentials(), "neptune-db", AWS_REGION).add_auth(aws_req)
    return requests.post(
        url,
        data=body,
        headers=dict(aws_req.headers),
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Sample ontology data for local dev (when Neptune is unavailable)
# ---------------------------------------------------------------------------

_SAMPLE_GRAPH: dict[str, Any] = {
    "vertices": [
        {"id": "customers", "type": "table", "properties": {"tableName": "customers", "databaseName": "customer360", "columns": "customer_id,first_name,last_name,email,phone,age,region"}},
        {"id": "customers_external", "type": "table", "properties": {"tableName": "customers_external", "databaseName": "customer360", "columns": "customer_id,first_name,last_name,credit_score,household_size,income_bracket"}},
        {"id": "sales_transactions", "type": "table", "properties": {"tableName": "sales_transactions", "databaseName": "customer360", "columns": "transaction_id,customer_id,product_id,quantity,amount,transaction_date"}},
        {"id": "customer_profiles", "type": "table", "properties": {"tableName": "customer_profiles", "databaseName": "customer360", "columns": "customer_id,segment,lifetime_value,preferred_channel,churn_risk"}},
        {"id": "products", "type": "table", "properties": {"tableName": "products", "databaseName": "customer360", "columns": "product_id,product_name,category,price"}},
        {"id": "promotions", "type": "table", "properties": {"tableName": "promotions", "databaseName": "customer360", "columns": "promotion_id,campaign_name,discount_type,discount_value,start_date,end_date"}},
        {"id": "interactions", "type": "table", "properties": {"tableName": "interactions", "databaseName": "customer360", "columns": "interaction_id,customer_id,channel,interaction_date,sentiment_score"}},
    ],
    "edges": [
        {"source": "sales_transactions", "target": "customers", "label": "purchased_by", "properties": {"cardinality": "many-to-one"}},
        {"source": "customer_profiles", "target": "customers", "label": "belongs_to", "properties": {"cardinality": "one-to-one"}},
        {"source": "customers_external", "target": "customers", "label": "belongs_to", "properties": {"cardinality": "one-to-one"}},
        {"source": "interactions", "target": "customers", "label": "interacted_with", "properties": {"cardinality": "many-to-one"}},
        {"source": "sales_transactions", "target": "products", "label": "involves_product", "properties": {"cardinality": "many-to-one"}},
        {"source": "customers", "target": "promotions", "label": "participated_in", "properties": {"cardinality": "many-to-many"}},
        {"source": "promotions", "target": "products", "label": "applies_to", "properties": {"cardinality": "many-to-many"}},
    ],
}


def _neptune_url() -> str:
    """Return the Neptune Gremlin HTTP endpoint URL."""
    endpoint = NEPTUNE_ENDPOINT or os.getenv("NEPTUNE_ENDPOINT", "")
    port = os.getenv("NEPTUNE_PORT", "8182")
    return f"https://{endpoint}:{port}/gremlin"


def get_ontology_graph() -> dict[str, Any]:
    """Query Neptune for the full ontology graph and return vertices + edges.

    Returns a dict with ``vertices`` and ``edges`` lists.
    Raises ``RuntimeError`` if Neptune is unreachable or returns an error.
    """
    url = _neptune_url()

    # Fetch all vertices
    vertices_query = {
        "gremlin": "g.V().project('id','label','properties').by(id).by(label).by(valueMap())"
    }
    # Fetch all edges
    edges_query = {
        "gremlin": (
            "g.E().project('source','target','label','properties')"
            ".by(outV().id()).by(inV().id()).by(label).by(valueMap())"
        ),
    }

    try:
        logger.info("Querying Neptune for ontology vertices at %s", url)
        v_resp = _sigv4_post(url, vertices_query)
        if v_resp.status_code >= 400:
            logger.error(
                "Neptune vertices query HTTP %s: body=%r headers=%r",
                v_resp.status_code, v_resp.text[:1000], dict(v_resp.headers),
            )
        v_resp.raise_for_status()
        v_json = v_resp.json()
        logger.info("Neptune vertices raw response keys: %s", list(v_json.keys()) if isinstance(v_json, dict) else type(v_json).__name__)

        # Neptune HTTP API returns: {"requestId":"...","status":{"code":200},"result":{"data":{"@type":"g:List","@value":[...]}}}
        raw_vertices = _extract_gremlin_data(v_json)
        logger.info("Parsed %d raw vertex items, first item type: %s",
                     len(raw_vertices), type(raw_vertices[0]).__name__ if raw_vertices else "empty")

        logger.info("Querying Neptune for ontology edges at %s", url)
        e_resp = _sigv4_post(url, edges_query)
        if e_resp.status_code >= 400:
            logger.error(
                "Neptune edges query HTTP %s: body=%r headers=%r",
                e_resp.status_code, e_resp.text[:1000], dict(e_resp.headers),
            )
        e_resp.raise_for_status()
        e_json = e_resp.json()
        raw_edges = _extract_gremlin_data(e_json)
        logger.info("Parsed %d raw edge items", len(raw_edges))

        vertices = _parse_vertices(raw_vertices)
        edges = _parse_edges(raw_edges)

        logger.info(
            "Ontology graph retrieved: %d vertices, %d edges",
            len(vertices),
            len(edges),
        )
        return {"vertices": vertices, "edges": edges}

    except requests.RequestException as exc:
        logger.error("Failed to query Neptune: %s", exc)
        if SKIP_AUTH:
            logger.info("Returning sample ontology data (dev mode)")
            return _SAMPLE_GRAPH
        raise RuntimeError(f"Neptune query failed: {exc}") from exc
    except Exception as exc:
        logger.error("Failed to parse Neptune response: %s", exc, exc_info=True)
        if SKIP_AUTH:
            return _SAMPLE_GRAPH
        raise RuntimeError(f"Neptune parse error: {exc}") from exc


def _extract_gremlin_data(response: dict[str, Any]) -> list[Any]:
    """Extract the data list from a Neptune Gremlin HTTP response.

    Handles both formats:
      - {"result": {"data": [...]}}  (simple)
      - {"result": {"data": {"@type": "g:List", "@value": [...]}}}  (typed)
    """
    data = response.get("result", {}).get("data", [])
    # Handle GraphSON typed format
    if isinstance(data, dict):
        data = data.get("@value", [])
    # Unwrap GraphSON typed values recursively
    return [_unwrap_graphson(item) for item in data]


def _unwrap_graphson(val: Any) -> Any:
    """Recursively unwrap GraphSON typed values like {"@type":"g:Map","@value":[...]}."""
    if not isinstance(val, dict):
        return val
    if "@type" in val and "@value" in val:
        gtype = val["@type"]
        gval = val["@value"]
        if gtype == "g:Map":
            # g:Map @value is a flat list: [key1, val1, key2, val2, ...]
            result = {}
            for i in range(0, len(gval), 2):
                k = _unwrap_graphson(gval[i])
                v = _unwrap_graphson(gval[i + 1])
                result[k] = v
            return result
        elif gtype == "g:List":
            return [_unwrap_graphson(item) for item in gval]
        elif gtype in ("g:Int32", "g:Int64", "g:Float", "g:Double"):
            return gval
        else:
            return _unwrap_graphson(gval)
    # Regular dict — unwrap values
    return {k: _unwrap_graphson(v) for k, v in val.items()}


def _parse_vertices(raw: list[Any]) -> list[dict[str, Any]]:
    """Normalise raw Gremlin vertex results into a clean list."""
    vertices: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            logger.warning("Skipping non-dict vertex item: %s (type=%s)", str(item)[:100], type(item).__name__)
            continue
        props = item.get("properties", {})
        if not isinstance(props, dict):
            props = {}
        # Gremlin valueMap returns lists; unwrap single-element lists
        clean_props = {
            k: v[0] if isinstance(v, list) and len(v) == 1 else v
            for k, v in props.items()
        }
        vertices.append(
            {
                "id": item.get("id"),
                "type": item.get("label"),
                "properties": clean_props,
            }
        )
    return vertices


def _parse_edges(raw: list[Any]) -> list[dict[str, Any]]:
    """Normalise raw Gremlin edge results into a clean list."""
    edges: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            logger.warning("Skipping non-dict edge item: %s (type=%s)", str(item)[:100], type(item).__name__)
            continue
        props = item.get("properties", {})
        if not isinstance(props, dict):
            props = {}
        clean_props = {
            k: v[0] if isinstance(v, list) and len(v) == 1 else v
            for k, v in props.items()
        }
        edges.append(
            {
                "source": item.get("source"),
                "target": item.get("target"),
                "label": item.get("label"),
                "properties": clean_props,
            }
        )
    return edges
