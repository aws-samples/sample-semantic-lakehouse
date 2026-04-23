"""
Tests for :func:`scripts.lf_setup.ensure_bi_permissions`.

Covers:

* DESCRIBE on the database (no grant option) so the BI role can see
  ``customer360`` in Glue / Athena listings.
* SELECT on each :data:`ALLOWED_BI_TABLES` entry (no grant option).
* Denied tables are logged (``Skipping <t> for bi_role (denied)``) but
  never appear in a ``grant_permissions`` call — denial is by omission.
* ``customers`` is NEVER granted directly here; its access is gated via
  the BI data-cell filter (task 3.9).
* Dry-run makes zero ``grant_permissions`` calls — Property 7
  (dry-run safety).

Validates: Requirements 4.1, 4.2, 4.5
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Same repo-root shim used elsewhere in ``scripts/tests/``.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import (  # noqa: E402
    ALLOWED_BI_TABLES,
    DENIED_BI_TABLES,
    LFConfig,
    ensure_bi_permissions,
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
# Database DESCRIBE grant (design §15 step 4, Req 4.1)
# ---------------------------------------------------------------------------


def test_grants_describe_on_database() -> None:
    """The first grant must target ``Database: {Name: <db>}`` with
    ``Permissions=["DESCRIBE"]`` and no grant option, so the BI role can
    enumerate the database but cannot re-delegate (Req 4.1).
    """
    lf = MagicMock()

    ensure_bi_permissions(lf, CFG, dry_run=False)

    first = lf.grant_permissions.call_args_list[0]
    assert first.kwargs["Principal"] == {
        "DataLakePrincipalIdentifier": CFG.bi_role_arn
    }
    assert first.kwargs["Resource"] == {
        "Database": {"Name": "customer360"}
    }
    assert first.kwargs["Permissions"] == ["DESCRIBE"]
    assert first.kwargs["PermissionsWithGrantOption"] == []


# ---------------------------------------------------------------------------
# Per-table SELECT grants (design §15 step 4, Req 4.2)
# ---------------------------------------------------------------------------


def test_grants_select_on_each_allowed_table() -> None:
    """Every table in :data:`ALLOWED_BI_TABLES` must receive a
    ``Table`` SELECT grant (no grant option). The set of granted
    table names must equal ``set(ALLOWED_BI_TABLES)`` exactly — no extras,
    no omissions (Req 4.2).
    """
    lf = MagicMock()

    ensure_bi_permissions(lf, CFG, dry_run=False)

    # Index 0 is the DB DESCRIBE grant; remaining calls are per-table.
    table_calls = lf.grant_permissions.call_args_list[1:]
    assert len(table_calls) == len(ALLOWED_BI_TABLES)

    granted_tables: set[str] = set()
    for call in table_calls:
        assert call.kwargs["Principal"] == {
            "DataLakePrincipalIdentifier": CFG.bi_role_arn
        }
        assert call.kwargs["Permissions"] == ["SELECT"]
        assert call.kwargs["PermissionsWithGrantOption"] == []
        resource = call.kwargs["Resource"]
        assert "Table" in resource
        assert resource["Table"]["DatabaseName"] == "customer360"
        granted_tables.add(resource["Table"]["Name"])

    assert granted_tables == set(ALLOWED_BI_TABLES)


# ---------------------------------------------------------------------------
# customers is NOT granted directly (design §15 step 5 seam, Req 4.3)
# ---------------------------------------------------------------------------


def test_customers_table_not_granted_directly() -> None:
    """The ``customers`` table is gated through the BI data-cell filter
    (task 3.9). ``ensure_bi_permissions`` must NOT emit a direct
    ``Table`` SELECT grant on ``customers`` — doing so would
    leak the PII columns the filter is designed to exclude.
    """
    lf = MagicMock()

    ensure_bi_permissions(lf, CFG, dry_run=False)

    for call in lf.grant_permissions.call_args_list:
        resource = call.kwargs["Resource"]
        table = resource.get("Table", {})
        assert table.get("Name") != "customers"


# ---------------------------------------------------------------------------
# Denied tables logged, never granted (design §15 step 6, Req 4.5)
# ---------------------------------------------------------------------------


def test_denied_tables_logged_and_not_granted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each table in :data:`DENIED_BI_TABLES` must be absent from every
    ``grant_permissions`` call and must be logged exactly as
    ``Skipping <table> for bi_role (denied)`` so the denial intent is
    visible to an operator re-reading the deploy output (Req 4.5).
    """
    lf = MagicMock()

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        ensure_bi_permissions(lf, CFG, dry_run=False)

    for denied in DENIED_BI_TABLES:
        # No grant call may reference the denied table.
        for call in lf.grant_permissions.call_args_list:
            resource = call.kwargs["Resource"]
            table = resource.get("Table", {})
            assert table.get("Name") != denied

        # The skip must be logged.
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            f"Skipping {denied} for bi_role (denied)" in msg
            for msg in messages
        ), messages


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

    ensure_bi_permissions(lf, CFG, dry_run=True)

    lf.grant_permissions.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
