"""
AgentCore Runtime entrypoint for the Unified Agent.

Bridges AgentCore's async entrypoint into :func:`agents.unified_agent.agent.handle_query`
and streams the resulting JSON back to the caller.
"""

from __future__ import annotations

import json
import logging
import traceback

from bedrock_agentcore.runtime import BedrockAgentCoreApp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
main_log = logging.getLogger("main")

# ``agent`` is co-located under /app on the runtime container, so import by
# bare module name rather than a package-qualified path.
from agent import handle_query, set_caller_context, IdentityExchangeError

app = BedrockAgentCoreApp()
log = app.logger


@app.entrypoint
async def invoke(payload, context):
    ctx_req = getattr(context, "request_id", None) or getattr(context, "requestId", "?")
    ctx_sess = getattr(context, "session_id", None) or getattr(context, "sessionId", "?")
    log.info(
        "invoke: START request=%s session=%s payload_keys=%s",
        ctx_req, ctx_sess, list((payload or {}).keys()),
    )
    main_log.info("invoke: payload=%r", json.dumps(payload)[:500])

    # Fallback chain for extracting the inbound JWT — AgentCore Runtime's
    # Python SDK surfaces the validated token as the raw ``Authorization``
    # header on ``context.request_headers`` when the runtime is configured
    # with ``requestHeaderConfiguration.requestHeaderAllowlist: ["Authorization"]``.
    # Earlier SDK snapshots exposed typed attributes (``inbound_jwt`` /
    # ``caller_identity_token``); keep those as a graceful fallback.
    inbound_jwt = (
        getattr(context, "inbound_jwt", None)
        or getattr(context, "caller_identity_token", None)
    )
    if not inbound_jwt:
        # Primary path on current SDK: ``context.request_headers`` dict.
        # Some SDK versions also expose ``context.headers`` as an alias.
        headers = (
            getattr(context, "request_headers", None)
            or getattr(context, "headers", None)
            or {}
        )
        if isinstance(headers, dict):
            # Header names are case-insensitive on the wire; scan both
            # common casings.
            auth = (
                headers.get("Authorization")
                or headers.get("authorization")
                or ""
            )
            if isinstance(auth, str) and auth.startswith("Bearer "):
                inbound_jwt = auth[len("Bearer "):].strip()

    if not inbound_jwt:
        # Diagnostic: log what the context did expose so an operator can
        # see whether the runtime is missing the ``requestHeaderAllowlist``
        # config (which would strip Authorization before we see it).
        ctx_attrs = [a for a in dir(context) if not a.startswith("_")]
        log.warning(
            "invoke: no inbound JWT found on context; context attrs=%s "
            "(if 'request_headers' is present but Authorization is absent, "
            "the runtime's requestHeaderAllowlist is not configured to "
            "include Authorization)",
            ctx_attrs,
        )
        yield json.dumps({"error": "inbound_token_missing"})
        return

    # Establish per-request AWS credentials from the inbound JWT.
    try:
        set_caller_context(inbound_jwt)
    except IdentityExchangeError as exc:
        log.error("invoke: identity exchange failed: %s", exc)
        yield json.dumps({
            "error": "identity_exchange_failed",
            "reason": str(exc),
        })
        return

    try:
        result = handle_query(payload)
        log.info(
            "invoke: DONE request=%s result_keys=%s",
            ctx_req, list(result.keys()),
        )
    except Exception as exc:
        log.error(
            "invoke: FAILED request=%s exc=%s\n%s",
            ctx_req, exc, traceback.format_exc(),
        )
        result = {"error": f"Invocation failed: {exc}"}
    finally:
        # Always clear the ContextVar so subsequent invocations on the
        # same async task can't see stale credentials.
        try:
            set_caller_context(None)
        except Exception as exc:
            log.warning("invoke: set_caller_context(None) failed: %s", exc)

    yield json.dumps(result)


if __name__ == "__main__":
    app.run()
