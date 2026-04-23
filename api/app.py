"""
Semantic Lakehouse Demo — FastAPI application.

Provides REST endpoints for ontology sync, NLP queries, semantic graph queries,
and ontology retrieval. All endpoints (except health check) require a valid
Cognito-issued JWT.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import jwt
import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()  # load .env for local development

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID", "")
NEPTUNE_ENDPOINT = os.getenv("NEPTUNE_ENDPOINT", "")
S3_TABLE_BUCKET = os.getenv("S3_TABLE_BUCKET", "")
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "*")

# Dev mode: bypass JWT validation + return mock data when all three of
# SKIP_AUTH=true + ALLOW_UNSAFE_DEV_MODE=1 + /app/.dev-mode-allowed marker
# coincide. Single source of truth in api/dev_mode.py; never flip this from
# inside production.
from .dev_mode import is_dev_mode as _is_skip_auth  # noqa: E402

COGNITO_ISSUER = (
    f"https://cognito-idp.{AWS_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
)
COGNITO_JWKS_URL = f"{COGNITO_ISSUER}/.well-known/jwks.json"

# ---------------------------------------------------------------------------
# Structured JSON logging
# ---------------------------------------------------------------------------


class _JSONFormatter(logging.Formatter):
    """Emit log records as single-line JSON objects (CloudWatch-friendly)."""

    def format(self, record: logging.LogRecord) -> str:
        log_obj: dict[str, Any] = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            log_obj["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_obj, default=str)


_handler = logging.StreamHandler()
_handler.setFormatter(_JSONFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_handler])

logger = logging.getLogger("api")

# ---------------------------------------------------------------------------
# Import compatibility: ensure parent dir is on sys.path for Docker
# ---------------------------------------------------------------------------
import sys as _sys
import pathlib as _pathlib
_workspace = str(_pathlib.Path(__file__).resolve().parent.parent)
if _workspace not in _sys.path:
    _sys.path.insert(0, _workspace)

# ---------------------------------------------------------------------------
# JWKS cache
# ---------------------------------------------------------------------------

_jwks_cache: dict[str, Any] | None = None
_jwks_cache_time: float = 0.0
_JWKS_CACHE_TTL = 3600  # 1 hour


def _get_jwks() -> dict[str, Any]:
    """Fetch and cache the Cognito JWKS key set."""
    global _jwks_cache, _jwks_cache_time  # noqa: PLW0603

    now = time.time()
    if _jwks_cache is not None and (now - _jwks_cache_time) < _JWKS_CACHE_TTL:
        return _jwks_cache

    logger.info("Fetching JWKS from %s", COGNITO_JWKS_URL)
    resp = requests.get(COGNITO_JWKS_URL, timeout=10)
    resp.raise_for_status()
    _jwks_cache = resp.json()
    _jwks_cache_time = now
    return _jwks_cache


def _get_signing_key(token: str) -> jwt.algorithms.RSAAlgorithm:
    """Return the RSA public key that matches the token's ``kid`` header."""
    headers = jwt.get_unverified_header(token)
    kid = headers.get("kid")
    jwks = _get_jwks()

    for key_data in jwks.get("keys", []):
        if key_data["kid"] == kid:
            return jwt.algorithms.RSAAlgorithm.from_jwk(key_data)

    raise HTTPException(status_code=401, detail="Unable to find matching signing key")


# ---------------------------------------------------------------------------
# JWT validation dependency
# ---------------------------------------------------------------------------


def get_current_user(request: Request) -> dict[str, Any]:
    """FastAPI dependency that validates the Cognito JWT from the Authorization header.

    Returns the decoded token claims on success.
    Raises HTTP 401 for missing, invalid, or expired tokens.

    When SKIP_AUTH=true is set on the server, returns a fake dev user
    without validating any token. This is for local development only.
    """
    if _is_skip_auth():
        logger.debug("Auth skipped (SKIP_AUTH=true)")
        return {"sub": "dev-user", "cognito:username": "dev", "email": "dev@localhost"}

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")

    token = auth_header.split(" ", 1)[1]

    try:
        signing_key = _get_signing_key(token)
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            audience=COGNITO_APP_CLIENT_ID,
            issuer=COGNITO_ISSUER,
        )
        return claims
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}")


def get_persona_and_token(
    request: Request,
) -> tuple[str, str, dict[str, Any]]:
    """FastAPI dependency that validates the JWT and resolves the caller persona.

    Returns ``(persona, raw_token, claims)`` where ``persona ∈ {"admin", "bi"}``.
    Persona is picked from ``claims["cognito:groups"]`` — the first group in the
    list that is either ``"admin"`` or ``"bi"``. If neither group is present,
    raises HTTP 401 with ``detail="no_persona_group"``.

    ``SKIP_AUTH=true`` path: short-circuits to ``("admin", "", mock_claims)``
    so local dev mode continues to work with full admin privileges. Never
    enable SKIP_AUTH in production.
    """
    if _is_skip_auth():
        logger.debug("Auth skipped (SKIP_AUTH=true); persona=admin")
        mock_claims = {
            "sub": "dev-user",
            "cognito:username": "dev",
            "email": "dev@localhost",
            "cognito:groups": ["admin"],
        }
        return "admin", "", mock_claims

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=401, detail="Missing or invalid Authorization header"
        )
    raw_token = auth_header.split(" ", 1)[1]

    # Validate the JWT (reuses JWKS cache, issuer/audience checks, expiry).
    claims = get_current_user(request)

    groups = claims.get("cognito:groups") or []
    if not isinstance(groups, list):
        groups = [groups]

    # Pick the first group that is admin or bi.
    for group in groups:
        if group == "admin":
            return "admin", raw_token, claims
        if group == "bi":
            return "bi", raw_token, claims

    logger.warning(
        "JWT does not contain a persona group (admin or bi); groups=%s",
        groups,
    )
    raise HTTPException(status_code=401, detail="no_persona_group")


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Semantic Lakehouse Demo API",
    description="REST API for Customer 360 semantic lakehouse demo",
    version="0.1.0",
)

API_PREFIX = os.getenv("API_PREFIX", "/api")

# CORS — allow the frontend origin (or * for local dev)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[FRONTEND_ORIGIN] if FRONTEND_ORIGIN != "*" else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request / response logging middleware
# ---------------------------------------------------------------------------


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log every request and its response status."""
    start = time.time()
    logger.info(
        "Request: %s %s",
        request.method,
        request.url.path,
    )

    response = await call_next(request)

    duration_ms = (time.time() - start) * 1000
    logger.info(
        "Response: %s %s — %d (%.1fms)",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response


# ---------------------------------------------------------------------------
# Health check (no auth required)
# ---------------------------------------------------------------------------


@app.get("/")
@app.get(f"{API_PREFIX}/")
async def health_check() -> dict[str, str]:
    """Health check endpoint — no authentication required."""
    return {"status": "ok", "service": "semantic-lakehouse-api"}


@app.get(f"{API_PREFIX}/_dev_mode")
async def dev_mode_probe() -> JSONResponse:
    """Probe whether dev-mode auth bypass is active on this process.

    Returns HTTP 200 with ``{"dev_mode": true}`` when dev mode is
    active, HTTP 404 otherwise (makes the endpoint "invisible" in
    prod). Monitoring / CloudWatch alarms can poll this URL and
    alert if a task responds 200 in any non-dev environment.

    Auth is NOT required — the whole point is that this can be reached
    externally as a tamper-evidence probe.
    """
    if _is_skip_auth():
        return JSONResponse(
            status_code=200,
            content={
                "dev_mode": True,
                "warning": (
                    "This instance has JWT validation bypassed and returns "
                    "mock data. MUST NOT be reachable in production."
                ),
            },
        )
    return JSONResponse(status_code=404, content={"detail": "Not Found"})


# ---------------------------------------------------------------------------
# Pydantic request / response models
# ---------------------------------------------------------------------------


class NLPQueryRequest(BaseModel):
    """Request body for POST /query/nlp."""

    query: str = Field(..., min_length=1, description="Natural language query text")


class NLPQueryResponse(BaseModel):
    """Response body for POST /query/nlp."""

    results: list[dict[str, Any]] = Field(default_factory=list)
    referencedEntities: list[str] = Field(default_factory=list)
    referencedRelationships: list[str] = Field(default_factory=list)
    _mock: bool = False
    _mockReason: str = ""

    model_config = {"extra": "allow"}


class SemanticQueryRequest(BaseModel):
    """Request body for POST /query/semantic."""

    query: str = Field(..., min_length=1, description="Semantic query text")


class SemanticQueryResponse(BaseModel):
    """Response body for POST /query/semantic."""

    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    matchedNodeIds: list[str] = Field(default_factory=list)

    model_config = {"extra": "allow"}


class EntityCounts(BaseModel):
    """Vertex/edge counts returned by ontology sync."""

    vertices: int = 0
    edges: int = 0


class OntologySyncResponse(BaseModel):
    """Response body for POST /ontology/sync."""

    status: str
    syncTimestamp: str | None = None
    entityCounts: EntityCounts | None = None
    message: str | None = None

    model_config = {"extra": "allow"}


class OntologyGraphResponse(BaseModel):
    """Response body for GET /ontology."""

    vertices: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Authenticated endpoints
# ---------------------------------------------------------------------------


@app.get("/ontology", response_model=OntologyGraphResponse)
@app.get(f"{API_PREFIX}/ontology", response_model=OntologyGraphResponse)
async def get_ontology(user: dict = Depends(get_current_user)):
    """Retrieve the current ontology graph (vertices + edges) from Neptune."""
    from api.neptune_client import get_ontology_graph
    logger.info("GET /ontology — fetching graph from Neptune")
    try:
        graph = get_ontology_graph()
        v_count = len(graph.get("vertices", []))
        e_count = len(graph.get("edges", []))
        logger.info("GET /ontology — returning %d vertices, %d edges", v_count, e_count)
        return OntologyGraphResponse(**graph)
    except RuntimeError as exc:
        logger.error("GET /ontology failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail=str(exc))


@app.post("/ontology/sync", response_model=OntologySyncResponse)
@app.post(f"{API_PREFIX}/ontology/sync", response_model=OntologySyncResponse)
async def sync_ontology(
    persona_token: tuple = Depends(get_persona_and_token),
):
    """Invoke the Ontology Builder Agent to sync the ontology from Glue Catalog."""
    from api.agent_client import AgentInvocationError, AgentTimeoutError, invoke_ontology_builder
    persona, _raw_token, _claims = persona_token
    logger.info("POST /ontology/sync — persona=%s starting sync", persona)
    try:
        # The Ontology Builder runtime is configured for SigV4 Inbound Auth
        # (no CUSTOM_JWT authorizer) because Neptune has no Lake Formation
        # enforcement — per-caller identity propagation would add moving
        # parts without a functional benefit (design Property 8, "Neptune
        # unaffected"). Passing ``inbound_token=None`` forces the boto3
        # SigV4 path in ``agent_client._invoke_agent``; forwarding the
        # JWT instead would trigger the raw-HTTPS OAuth path and the
        # runtime would reject it with "Authorization method mismatch".
        result = await invoke_ontology_builder(inbound_token=None)
        logger.info("POST /ontology/sync — persona=%s success: %s", persona, result)
        # Build base response fields
        resp_kwargs: dict[str, Any] = {
            "status": "success",
            "syncTimestamp": result.get("syncTimestamp"),
            "entityCounts": EntityCounts(**result.get("entityCounts", {})),
        }
        # Preserve mock indicators when present
        if result.get("_mock"):
            resp_kwargs["_mock"] = result["_mock"]
            resp_kwargs["_mockReason"] = result.get("_mockReason", "")
        return OntologySyncResponse(**resp_kwargs)
    except AgentTimeoutError:
        logger.error("POST /ontology/sync timed out")
        from api.agent_client import AGENT_TIMEOUT_SECONDS
        raise HTTPException(
            status_code=504,
            detail=f"Ontology sync timed out after {AGENT_TIMEOUT_SECONDS}s",
        )
    except AgentInvocationError as exc:
        logger.error("POST /ontology/sync invocation failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        logger.error("POST /ontology/sync failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/query/nlp", response_model=NLPQueryResponse)
@app.post(f"{API_PREFIX}/query/nlp", response_model=NLPQueryResponse)
async def query_nlp(
    body: NLPQueryRequest,
    persona_token: tuple = Depends(get_persona_and_token),
):
    """Submit a natural-language query against the lakehouse via the NLP Query Agent."""
    from api.agent_client import AgentInvocationError, AgentTimeoutError, invoke_nlp_query
    persona, raw_token, _claims = persona_token
    logger.info("POST /query/nlp — persona=%s query=%s", persona, body.query[:100])
    try:
        result = await invoke_nlp_query(
            query=body.query, context=None, inbound_token=raw_token
        )
        logger.info(
            "POST /query/nlp — persona=%s returning %d results, entities=%s",
            persona,
            len(result.get("results", [])),
            result.get("referencedEntities", []),
        )
        return NLPQueryResponse(**result)
    except AgentTimeoutError:
        logger.error("POST /query/nlp timed out")
        from api.agent_client import AGENT_TIMEOUT_SECONDS
        raise HTTPException(
            status_code=504,
            detail=f"NLP query timed out after {AGENT_TIMEOUT_SECONDS}s",
        )
    except AgentInvocationError as exc:
        logger.error("POST /query/nlp invocation failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        logger.error("POST /query/nlp failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/query/semantic", response_model=SemanticQueryResponse)
@app.post(f"{API_PREFIX}/query/semantic", response_model=SemanticQueryResponse)
async def query_semantic(
    body: SemanticQueryRequest,
    persona_token: tuple = Depends(get_persona_and_token),
):
    """Submit a semantic graph query via the Neptune Query Agent."""
    from api.agent_client import AgentInvocationError, AgentTimeoutError, invoke_neptune_query
    persona, raw_token, _claims = persona_token
    logger.info("POST /query/semantic — persona=%s query=%s", persona, body.query[:100])
    try:
        result = await invoke_neptune_query(query=body.query, inbound_token=raw_token)
        logger.info(
            "POST /query/semantic — persona=%s returning %d nodes, %d edges",
            persona,
            len(result.get("nodes", [])),
            len(result.get("edges", [])),
        )
        return SemanticQueryResponse(**result)
    except AgentTimeoutError:
        logger.error("POST /query/semantic timed out")
        from api.agent_client import AGENT_TIMEOUT_SECONDS
        raise HTTPException(
            status_code=504,
            detail=f"Semantic query timed out after {AGENT_TIMEOUT_SECONDS}s",
        )
    except AgentInvocationError as exc:
        logger.error("POST /query/semantic invocation failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        logger.error("POST /query/semantic failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))
