"""
Tests for :func:`scripts.lf_setup.ensure_admin_permissions`.

Covers:

* Both grants issued (database + TableWildcard) with ``ALL`` + grant option
  so the admin role has full LF access on ``customer360`` and can
  re-delegate.
* Dry-run makes zero ``grant_permissions`` calls — Property 7
  (dry-run safety).

Validates: Requirements 3.2, 3.3, 3.4
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Same repo-root shim used elsewhere in ``scripts/tests/``.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import (  # noqa: E402
    LFConfig,
    ensure_admin_permissions,
)


CFG = LFConfig(
    admin_role_arn="arn:aws:iam::123456789012:role/admin-role",
    bi_role_arn="arn:aws:iam::123456789012:role/bi-role",
    data_bucket="test-bucket",
    glue_database="customer360",
    glue_job_role_arn="arn:aws:iam::123456789012:role/glue-iceberg-job-role",
    account_id="123456789012",
)


# ---------------------------------------------------------------------------
# Database-level grant (design §15 step 3, Req 3.2)
# ---------------------------------------------------------------------------


def test_grants_database_all_with_grant_option() -> None:
    """The first grant must target ``Database: {Name: <db>}`` with
    ``Permissions=["ALL"]`` and ``PermissionsWithGrantOption=["ALL"]`` so
    the admin role owns the database and can delegate database-level
    permissions (Req 3.2, Req 3.4).
    """
    lf = MagicMock()

    ensure_admin_permissions(lf, CFG, dry_run=False)

    # Two calls total: one for the Database resource, one for TableWildcard.
    assert lf.grant_permissions.call_count == 2

    db_call = lf.grant_permissions.call_args_list[0]
    assert db_call.kwargs["Principal"] == {
        "DataLakePrincipalIdentifier": CFG.admin_role_arn
    }
    assert db_call.kwargs["Resource"] == {
        "Database": {"Name": "customer360"}
    }
    assert db_call.kwargs["Permissions"] == ["ALL"]
    assert db_call.kwargs["PermissionsWithGrantOption"] == ["ALL"]


# ---------------------------------------------------------------------------
# Table-wildcard grant (design §15 step 3, Req 3.3)
# ---------------------------------------------------------------------------


def test_grants_table_wildcard_all_with_grant_option() -> None:
    """The second grant must target every table via ``TableWildcard: {}``
    on the ``Table`` resource with ``ALL`` + grant option, so the admin
    can re-delegate table-level permissions without a separate
    database-level delegation per table (Req 3.3, Req 3.4).
    """
    lf = MagicMock()

    ensure_admin_permissions(lf, CFG, dry_run=False)

    tbl_call = lf.grant_permissions.call_args_list[1]
    assert tbl_call.kwargs["Principal"] == {
        "DataLakePrincipalIdentifier": CFG.admin_role_arn
    }
    assert tbl_call.kwargs["Resource"] == {
        "Table": {
            "DatabaseName": "customer360",
            "TableWildcard": {},
        }
    }
    assert tbl_call.kwargs["Permissions"] == ["ALL"]
    assert tbl_call.kwargs["PermissionsWithGrantOption"] == ["ALL"]


# ---------------------------------------------------------------------------
# Dry-run safety
# ---------------------------------------------------------------------------


def test_dry_run_makes_no_grant_calls() -> None:
    """``dry_run=True`` must make zero ``grant_permissions`` calls — the
    seam Property 7 (dry-run safety) depends on. Plan lines are logged
    via :func:`scripts.lf_setup.grant` and covered by that helper's own
    tests.
    """
    lf = MagicMock()

    ensure_admin_permissions(lf, CFG, dry_run=True)

    lf.grant_permissions.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
