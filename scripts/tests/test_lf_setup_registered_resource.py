"""
Tests for :func:`scripts.lf_setup.ensure_registered_resource`.

Covers:

* Normal mode → ``register_resource`` called with the correct ARN and
  ``UseServiceLinkedRole=True``.
* ``AlreadyExistsException`` → swallowed, logged at INFO.
* Any other ``ClientError`` → re-raised.
* ``dry_run=True`` → no API call, a ``DRY-RUN: `` plan line is emitted.

Validates: Requirements 10.3, 11.1
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

# Same repo-root shim used elsewhere in ``scripts/tests/``.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import ensure_registered_resource  # noqa: E402


BUCKET = "my-test-bucket"
EXPECTED_ARN = f"arn:aws:s3:::{BUCKET}"


def _already_exists() -> ClientError:
    return ClientError(
        error_response={
            "Error": {
                "Code": "AlreadyExistsException",
                "Message": "exists",
            }
        },
        operation_name="RegisterResource",
    )


def _access_denied() -> ClientError:
    return ClientError(
        error_response={
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "denied",
            }
        },
        operation_name="RegisterResource",
    )


# ---------------------------------------------------------------------------
# Normal path
# ---------------------------------------------------------------------------


def test_register_resource_called_with_correct_args() -> None:
    """The bucket must be registered via a single ``register_resource``
    call with the ``arn:aws:s3:::<bucket>`` ARN and
    ``UseServiceLinkedRole=True`` — that flag is what lets LF mediate S3
    access on behalf of principals without per-role S3 policies (design
    §15 step 2).
    """
    lf = MagicMock()

    ensure_registered_resource(lf, BUCKET, dry_run=False)

    lf.register_resource.assert_called_once_with(
        ResourceArn=EXPECTED_ARN,
        UseServiceLinkedRole=True,
    )


# ---------------------------------------------------------------------------
# AlreadyExistsException tolerance (idempotency)
# ---------------------------------------------------------------------------


def test_already_exists_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    """Re-running the script after a prior successful register must not
    raise — ``AlreadyExistsException`` is the idempotent signal and is
    logged at INFO (design §16).
    """
    lf = MagicMock()
    lf.register_resource.side_effect = _already_exists()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        ensure_registered_resource(lf, BUCKET, dry_run=False)

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "already registered" in m.lower() and EXPECTED_ARN in m
        for m in messages
    ), messages


# ---------------------------------------------------------------------------
# Other ClientError surfacing
# ---------------------------------------------------------------------------


def test_other_client_error_reraised() -> None:
    """Any non-``AlreadyExistsException`` ``ClientError`` (access denied,
    throttling, ...) must propagate so ``main`` can map it to
    ``EXIT_LF_API`` and log the operation name.
    """
    lf = MagicMock()
    lf.register_resource.side_effect = _access_denied()

    with pytest.raises(ClientError):
        ensure_registered_resource(lf, BUCKET, dry_run=False)


# ---------------------------------------------------------------------------
# Dry-run safety
# ---------------------------------------------------------------------------


def test_dry_run_does_not_call_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``dry_run=True`` must emit a ``DRY-RUN: `` line that names the
    operation and the bucket ARN, and must make zero API calls — the
    seam Property 7 (dry-run safety) depends on.
    """
    lf = MagicMock()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        ensure_registered_resource(lf, BUCKET, dry_run=True)

    lf.register_resource.assert_not_called()
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "DRY-RUN" in m and "RegisterResource" in m and BUCKET in m
        for m in messages
    ), messages


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
