"""
Tests for the small helper trio in ``scripts.lf_setup``:

* :func:`scripts.lf_setup.log_dry_run` — the single-point dry-run logger.
* :func:`scripts.lf_setup.as_iam_principal` — LF ``Principal`` dict shape.
* :func:`scripts.lf_setup.grant` — wrapper over ``lf.grant_permissions``
  that handles both the ``grant_option`` expansion and the dry-run
  short-circuit.

These helpers underpin every LF mutation the script will issue in the
tasks that follow (3.5 onward), so their behaviour is locked down here
before the orchestration layer leans on them.

Validates: Requirements 11.6, 12.7
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Same repo-root shim used elsewhere in ``scripts/tests/`` — keeps this
# file runnable via ``python scripts/tests/test_lf_setup_helpers.py`` in
# addition to the ``pythonpath = ["."]`` pyproject config.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import (  # noqa: E402
    as_iam_principal,
    grant,
    log_dry_run,
)


# ---------------------------------------------------------------------------
# log_dry_run
# ---------------------------------------------------------------------------


def test_log_dry_run_logs_with_prefix(caplog: pytest.LogCaptureFixture) -> None:
    """Every ``log_dry_run`` call emits an INFO record on the ``lf_setup``
    logger with the ``DRY-RUN: `` prefix baked in.

    The prefix is how downstream operators filter dry-run lines out of
    (or into) their log aggregation pipeline, so it must be verbatim.
    """
    with caplog.at_level(logging.INFO, logger="lf_setup"):
        log_dry_run("hello")

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("DRY-RUN: hello" in m for m in messages), messages


# ---------------------------------------------------------------------------
# as_iam_principal
# ---------------------------------------------------------------------------


def test_as_iam_principal_returns_correct_shape() -> None:
    """``as_iam_principal`` returns the flat LF ``Principal`` dict shape
    boto3 expects: ``{"DataLakePrincipalIdentifier": arn}``.

    This is the exact shape threaded into every subsequent
    ``grant_permissions(Principal=..., ...)`` call per design.md §15.
    """
    arn = "arn:aws:iam::123456789012:role/admin-role"

    principal = as_iam_principal(arn)

    assert principal == {"DataLakePrincipalIdentifier": arn}


# ---------------------------------------------------------------------------
# grant — normal (non-dry-run) path
# ---------------------------------------------------------------------------


def _principal() -> dict:
    return {"DataLakePrincipalIdentifier": "arn:aws:iam::123456789012:role/bi"}


def _db_resource() -> dict:
    return {"Database": {"Name": "customer360"}}


def test_grant_calls_lf_in_normal_mode() -> None:
    """With ``dry_run=False`` and ``grant_option=False``, ``grant`` calls
    ``lf.grant_permissions`` exactly once with the expected kwargs and an
    empty ``PermissionsWithGrantOption`` list.
    """
    lf = MagicMock()

    grant(
        lf,
        principal=_principal(),
        resource=_db_resource(),
        permissions=["SELECT"],
        grant_option=False,
        dry_run=False,
    )

    lf.grant_permissions.assert_called_once_with(
        Principal=_principal(),
        Resource=_db_resource(),
        Permissions=["SELECT"],
        PermissionsWithGrantOption=[],
    )


def test_grant_with_grant_option_includes_permissions_with_grant_option() -> None:
    """``grant_option=True`` fans the permissions list out to the
    ``PermissionsWithGrantOption`` key as well.

    Lake Formation's API requires the same permission names on both keys
    to express "grant with grant option"; passing only
    ``PermissionsWithGrantOption`` without ``Permissions`` is a service
    error. Mirrors the admin grants in design.md §15 step 3.
    """
    lf = MagicMock()

    grant(
        lf,
        principal=_principal(),
        resource=_db_resource(),
        permissions=["ALL"],
        grant_option=True,
        dry_run=False,
    )

    lf.grant_permissions.assert_called_once_with(
        Principal=_principal(),
        Resource=_db_resource(),
        Permissions=["ALL"],
        PermissionsWithGrantOption=["ALL"],
    )


# ---------------------------------------------------------------------------
# grant — dry-run path
# ---------------------------------------------------------------------------


def test_grant_dry_run_does_not_call_lf(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With ``dry_run=True``, ``grant`` logs a ``DRY-RUN: would
    GrantPermissions`` line and returns without calling
    ``lf.grant_permissions``. This is the choke point Property 7
    (dry-run safety) depends on.
    """
    lf = MagicMock()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        grant(
            lf,
            principal=_principal(),
            resource=_db_resource(),
            permissions=["SELECT"],
            grant_option=False,
            dry_run=True,
        )

    lf.grant_permissions.assert_not_called()
    messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "DRY-RUN: would GrantPermissions" in m for m in messages
    ), messages


def test_grant_dry_run_includes_details_in_log_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The dry-run log line includes the principal, resource, permissions,
    and grant-option values so an operator reviewing the plan can audit
    exactly what would have been granted.
    """
    lf = MagicMock()
    principal = _principal()
    resource = _db_resource()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        grant(
            lf,
            principal=principal,
            resource=resource,
            permissions=["SELECT", "DESCRIBE"],
            grant_option=True,
            dry_run=True,
        )

    # Find the DRY-RUN record — there should be exactly one.
    dry_run_messages = [
        rec.getMessage()
        for rec in caplog.records
        if "DRY-RUN" in rec.getMessage()
    ]
    assert len(dry_run_messages) == 1, dry_run_messages
    msg = dry_run_messages[0]

    assert principal["DataLakePrincipalIdentifier"] in msg
    assert "customer360" in msg  # from the resource dict
    assert "SELECT" in msg
    assert "DESCRIBE" in msg
    assert "grant_option=True" in msg


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
