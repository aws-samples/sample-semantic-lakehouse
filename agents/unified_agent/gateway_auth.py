"""AgentCore Gateway auth — OAuth token via Cognito client_credentials grant."""
from __future__ import annotations
import base64, logging, os, time, traceback
from typing import Any
import requests as req_lib

logger = logging.getLogger("agents.gateway_auth")

_cache: dict[str, Any] = {}


def _get_token() -> str:
    """Get OAuth token from Cognito using client_credentials grant."""
    now = time.time()
    if _cache.get("token") and _cache.get("exp", 0) > now + 60:
        logger.info("_get_token: using cached token (expires in %.0fs)",
                    _cache["exp"] - now)
        return _cache["token"]

    endpoint = os.getenv("AGENTCORE_GATEWAY_TOKEN_ENDPOINT", "")
    client_id = os.getenv("AGENTCORE_GATEWAY_CLIENT_ID", "")
    client_secret = os.getenv("AGENTCORE_GATEWAY_CLIENT_SECRET", "")
    scope = os.getenv("AGENTCORE_GATEWAY_SCOPE", "")

    logger.info(
        "_get_token: endpoint=%s client_id_prefix=%s scope=%s secret_len=%d",
        endpoint, (client_id or "")[:8], scope, len(client_secret or ""),
    )

    if not endpoint or not client_id:
        raise RuntimeError(
            "Gateway OAuth not configured. Need AGENTCORE_GATEWAY_TOKEN_ENDPOINT "
            "and AGENTCORE_GATEWAY_CLIENT_ID env vars."
        )

    auth_str = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    data: dict[str, str] = {"grant_type": "client_credentials"}
    if scope:
        data["scope"] = scope

    t0 = time.time()
    resp = req_lib.post(endpoint, headers={
        "Authorization": f"Basic {auth_str}",
        "Content-Type": "application/x-www-form-urlencoded",
    }, data=data, timeout=10)

    logger.info("_get_token: Cognito replied %d in %.2fs",
                resp.status_code, time.time() - t0)
    if resp.status_code != 200:
        logger.error("_get_token: token fetch failed: %s", resp.text[:500])
    resp.raise_for_status()
    body = resp.json()

    _cache["token"] = body["access_token"]
    _cache["exp"] = now + body.get("expires_in", 3600)
    logger.info("_get_token: token obtained (len=%d), expires in %ds",
                len(body["access_token"]), body.get("expires_in", 3600))
    return _cache["token"]


def create_authenticated_mcp_transport(gateway_url: str):
    """Create MCP transport with OAuth Bearer token injected on every request."""
    import httpx

    logger.info("create_authenticated_mcp_transport: gateway_url=%s", gateway_url)

    try:
        token = _get_token()
        logger.info("create_authenticated_mcp_transport: pre-fetched token OK (len=%d)",
                    len(token))
    except Exception as exc:
        logger.error(
            "create_authenticated_mcp_transport: pre-fetch FAILED: %s\n%s",
            exc, traceback.format_exc(),
        )
        raise

    def httpx_client_factory(**kwargs):
        kwargs.pop("auth", None)
        tok = _get_token()
        hdrs = dict(kwargs.pop("headers", None) or {})
        hdrs["Authorization"] = f"Bearer {tok}"
        logger.info(
            "httpx_client_factory: injecting Bearer token (len=%d) into headers",
            len(tok),
        )
        return httpx.AsyncClient(headers=hdrs, **kwargs)

    def transport_factory():
        from mcp.client.streamable_http import streamablehttp_client
        base = gateway_url.rstrip('/')
        # Gateway URL from CFN often already includes the /mcp suffix — don't
        # double-append it, the CloudShell injection set it that way.
        mcp_url = base if base.endswith('/mcp') else f"{base}/mcp"
        logger.info("transport_factory: opening streamablehttp_client to %s", mcp_url)
        return streamablehttp_client(
            mcp_url,
            httpx_client_factory=httpx_client_factory,
        )

    return transport_factory
