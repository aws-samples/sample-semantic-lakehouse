"""Test-only stub of the AWS-provided ``cfnresponse`` module.

At Lambda runtime, CloudFormation injects an AWS-maintained ``cfnresponse``
module into the function's Python path; it POSTs back to the
pre-signed ``ResponseURL`` provided on every custom-resource event. That real
module is *not* what tests import — tests import this stub instead (wired up
by ``infra/tests/conftest.py`` adding ``infra/lambdas`` to ``sys.path``).

All ``send`` invocations are appended to ``CALLS`` so tests can assert on
status, data, and ordering without patching the module-level attribute.
``reset()`` clears the log between tests (call it from a pytest fixture).

This stub is **NOT** packaged into any Lambda deployment artifact; the real
module is resolved from the Lambda runtime's built-in layer.
"""

from __future__ import annotations

from typing import Any

SUCCESS = "SUCCESS"
FAILED = "FAILED"

# Record of every `send` invocation. Each entry is a dict with the kwargs
# shape documented in AWS's cfnresponse module.
CALLS: list[dict[str, Any]] = []


def reset() -> None:
    """Clear the recorded ``send`` calls."""
    CALLS.clear()


def send(
    event: Any,
    context: Any,
    responseStatus: str,  # noqa: N803 — matches AWS's param casing
    responseData: dict | None = None,  # noqa: N803
    physicalResourceId: str | None = None,  # noqa: N803
    noEcho: bool = False,  # noqa: N803
    reason: str | None = None,
) -> None:
    """No-op replacement that records its arguments for assertions."""
    CALLS.append(
        {
            "event": event,
            "context": context,
            "status": responseStatus,
            "data": responseData or {},
            "physical_resource_id": physicalResourceId,
            "no_echo": noEcho,
            "reason": reason,
        }
    )
