"""
Tests for :func:`scripts.lf_setup.maybe_disable_iam_allowed_principals`.

Covers:

* ``enabled=False`` → zero ``revoke_permissions`` calls and an INFO log
  noting the no-op (Req 11.5 — the script must NOT revoke
  IAMAllowedPrincipals unless the operator explicitly opted in).
* ``enabled=True`` + ``dry_run=False`` → one ``revoke_permissions`` call
  per table in ``[BI_FILTERED_TABLE, *DENIED_BI_TABLES, *ALLOWED_BI_TABLES]``,
  each with ``Principal=IAM_ALLOWED_PRINCIPALS``, ``Permissions=["ALL"]``,
  and the correct ``Table`` resource shape.
* ``enabled=True`` + every table raises ``EntityNotFoundException`` →
  swallowed on a per-table basis; the loop still touches every table (a
  missing grant on one table must not skip the rest).
* ``enabled=True`` + a non-``EntityNotFoundException`` ``ClientError`` →
  re-raised so ``main`` can surface it under :data:`EXIT_LF_API`.
* ``enabled=True`` + ``dry_run=True`` → zero ``revoke_permissions`` calls
  and one ``DRY-RUN:`` log line per planned table (Property 7 — dry-run
  safety).

Validates: Requirement 11.5
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

# Same repo-root shim the sibling ``test_lf_setup_*`` files use.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import (  # noqa: E402
    ALLOWED_BI_TABLES,
    BI_FILTERED_TABLE,
    DENIED_BI_TABLES,
    LFConfig,
    maybe_disable_iam_allowed_principals,
)


CFG = LFConfig(
    admin_role_arn="arn:aws:iam::123456789012:role/admin-role",
    bi_role_arn="arn:aws:iam::123456789012:role/bi-role",
    data_bucket="test-bucket",
    glue_database="customer360",
    glue_job_role_arn="arn:aws:iam::123456789012:role/glue-iceberg-job-role",
    account_id="123456789012",
)

# Order matches design §15 step 7: the filtered table first, then the
# denied tables, then the allowed ones. The function's behaviour must be
# independent of order, but the test iterates the same list the impl does
# so counts line up.
EXPECTED_TABLES = [BI_FILTERED_TABLE, *DENIED_BI_TABLES, *ALLOWED_BI_TABLES]


def _entity_not_found() -> ClientError:
    """Build the ``EntityNotFoundException`` boto3 raises when an
    IAMAllowedPrincipals grant is not present — design §15 step 7 and
    Req 11.5 both require this to be swallowed on a per-table basis."""
    return ClientError(
        error_response={
            "Error": {
                "Code": "EntityNotFoundException",
                "Message": "grant not found",
            }
        },
        operation_name="RevokePermissions",
    )


def _other_client_error() -> ClientError:
    """A ``ClientError`` that is NOT ``EntityNotFoundException`` (here,
    ``AccessDeniedException``) — must propagate so operators see real
    failures instead of silent no-ops."""
    return ClientError(
        error_response={
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "nope",
            }
        },
        operation_name="RevokePermissions",
    )


# ---------------------------------------------------------------------------
# Flag off — default no-op (Req 11.5)
# ---------------------------------------------------------------------------


def test_disabled_flag_is_noop(caplog: pytest.LogCaptureFixture) -> None:
    """``enabled=False`` is the default CLI behaviour. The function must
    not call ``revoke_permissions`` and must log an INFO line so deploy
    logs make the no-op visible (Property 6 — scope preservation)."""
    lf = MagicMock()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        maybe_disable_iam_allowed_principals(
            lf, CFG, enabled=False, dry_run=False
        )

    lf.revoke_permissions.assert_not_called()
    messages = [record.getMessage() for record in caplog.records]
    assert any("IAMAllowedPrincipals untouched" in m for m in messages), messages


# ---------------------------------------------------------------------------
# Flag on, live — revoke every expected table (design §15 step 7)
# ---------------------------------------------------------------------------


def test_enabled_revokes_each_table_with_correct_principal() -> None:
    """``enabled=True`` must emit one ``revoke_permissions`` call per
    table in ``[BI_FILTERED_TABLE, *DENIED_BI_TABLES, *ALLOWED_BI_TABLES]``,
    each carrying ``Principal=IAM_ALLOWED_PRINCIPALS``,
    ``Permissions=["ALL"]``, and the ``Table`` resource shape design §15
    step 7 prescribes."""
    lf = MagicMock()

    maybe_disable_iam_allowed_principals(lf, CFG, enabled=True, dry_run=False)

    assert lf.revoke_permissions.call_count == len(EXPECTED_TABLES)

    revoked_tables: list[str] = []
    for call in lf.revoke_permissions.call_args_list:
        assert call.kwargs["Principal"] == {
            "DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"
        }
        assert call.kwargs["Permissions"] == ["ALL"]
        assert call.kwargs["PermissionsWithGrantOption"] == []
        resource = call.kwargs["Resource"]
        assert resource["Table"]["DatabaseName"] == CFG.glue_database
        revoked_tables.append(resource["Table"]["Name"])

    # Order-independent: the function iterates a Python list in its own
    # order; the test cares that every expected table was revoked exactly
    # once, not about the order of the calls.
    assert sorted(revoked_tables) == sorted(EXPECTED_TABLES)


# ---------------------------------------------------------------------------
# EntityNotFoundException is tolerated per table (Req 11.5)
# ---------------------------------------------------------------------------


def test_entity_not_found_tolerated_per_table() -> None:
    """Idempotent re-runs land here: a grant that was already revoked on
    a previous run raises ``EntityNotFoundException``. The function must
    swallow it per-table (not bail on the first occurrence) so the
    remaining tables still get processed."""
    lf = MagicMock()
    # Every table raises — exercises the most aggressive path.
    lf.revoke_permissions.side_effect = _entity_not_found()

    # Must not raise.
    maybe_disable_iam_allowed_principals(lf, CFG, enabled=True, dry_run=False)

    # Every table was still attempted — the exception is not a short-circuit.
    assert lf.revoke_permissions.call_count == len(EXPECTED_TABLES)


def test_other_client_error_reraised() -> None:
    """A non-``EntityNotFoundException`` ``ClientError`` (throttle,
    access-denied, ...) must propagate so ``main`` can surface it under
    :data:`EXIT_LF_API`. Silently swallowing here would mask real
    permissions failures."""
    lf = MagicMock()
    lf.revoke_permissions.side_effect = _other_client_error()

    with pytest.raises(ClientError):
        maybe_disable_iam_allowed_principals(
            lf, CFG, enabled=True, dry_run=False
        )


# ---------------------------------------------------------------------------
# Dry-run safety (Property 7)
# ---------------------------------------------------------------------------


def test_dry_run_makes_no_revoke_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``dry_run=True`` must emit zero ``revoke_permissions`` calls and
    one ``DRY-RUN:``-prefixed log line per planned table so the operator
    sees the full plan without touching the account."""
    lf = MagicMock()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        maybe_disable_iam_allowed_principals(
            lf, CFG, enabled=True, dry_run=True
        )

    lf.revoke_permissions.assert_not_called()

    messages = [record.getMessage() for record in caplog.records]
    dry_run_messages = [m for m in messages if "DRY-RUN" in m]
    assert len(dry_run_messages) == len(EXPECTED_TABLES)
    # Every expected table appears in at least one DRY-RUN line so the
    # operator can scan the plan without surprises.
    for table in EXPECTED_TABLES:
        assert any(table in m for m in dry_run_messages), (
            f"missing DRY-RUN line for {table}: {dry_run_messages}"
        )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
