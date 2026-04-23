"""
AgentCore Runtime entrypoint for the Ontology Builder agent.

Bridges AgentCore's async entrypoint into :func:`agents.ontology_builder.agent.handle_payload`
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
from agent import handle_payload

app = BedrockAgentCoreApp()
log = app.logger


@app.entrypoint
async def invoke(payload, context):
    ctx_req = getattr(context, "request_id", None) or getattr(context, "requestId", "?")
    log.info(
        "invoke: START request=%s payload_keys=%s",
        ctx_req, list((payload or {}).keys()),
    )
    main_log.info("invoke: payload=%r", json.dumps(payload)[:500])
    try:
        result = handle_payload(payload)
        log.info(
            "invoke: DONE request=%s status=%s",
            ctx_req, result.get("status"),
        )
    except Exception as exc:
        log.error(
            "invoke: FAILED request=%s exc=%s\n%s",
            ctx_req, exc, traceback.format_exc(),
        )
        result = {"status": "error", "error": f"Invocation failed: {exc}"}
    yield json.dumps(result)


if __name__ == "__main__":
    app.run()
