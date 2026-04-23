"""
Tests for :func:`scripts.lf_setup.run_revoke` — the ``--revoke`` teardown path.

Covers:

* Revokes target the expected (principal, resource, permissions) triples —
  every grant :func:`ensure_admin_permissions`, :func:`ensure_bi_permissions`,
  and :func:`ensure_bi_data_filter` issues has a matching revoke here.
* ``EntityNotFoundException`` on ``revoke_permissions`` is tolerated (the
  grant is already gone — best-effort teardown keeps going).
* ``EntityNotFoundException`` on ``delete_data_cells_filter`` is tolerated
  (the filter is already gone).
* Non-tolerated ``ClientError``\\ s propagate so operators see the failure.
* ``dry_run=True`` emits no mutating calls.
* ``run(..., revoke=True)`` invokes :func:`run_revoke` and skips the
  ``ensure_*`` forward pipeline.

Validates: design §Teardown (documentation-only — best-effort revoke;
no requirement number. Property test explicitly out of scope per design).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

# Match the sibling test modules' repo-root shim so this file is runnable
# both via pytest discovery and via ``python scripts/tests/...``.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lf_setup  # noqa: E402
from scripts.lf_setup import (  # noqa: E402
    ALLOWED_BI_TABLES,
    BI_FILTER_NAME,
    BI_FILTERED_TABLE,
    LFConfig,
    run,
    run_revoke,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


CFG = LFConfig(
    admin_role_arn="arn:aws:iam::123456789012:role/admin-role",
    bi_role_arn="arn:aws:iam::123456789012:role/bi-role",
    data_bucket="lf-setup-test-bucket",
    glue_database="customer360",
    glue_job_role_arn="arn:aws:iam::123456789012:role/glue-iceberg-job-role",
    account_id="123456789012",
)


def _entity_not_found(op: str) -> ClientError:
    """Build a synthetic ``EntityNotFoundException`` for ``op``.

    Shaped the same way botocore surfaces it at runtime so the
    ``exc.response["Error"]["Code"]`` lookup in :func:`_revoke_with_tolerance`
    hits the tolerance branch.
    """
    return ClientError(
        error_response={
            "Error": {
                "Code": "EntityNotFoundException",
                "Message": "not found",
            }
        },
        operation_name=op,
    )


def _admin_principal() -> dict:
    return {"DataLakePrincipalIdentifier": CFG.admin_role_arn}


def _bi_principal() -> dict:
    return {"DataLakePrincipalIdentifier": CFG.bi_role_arn}


def _glue_job_principal() -> dict:
    return {"DataLakePrincipalIdentifier": CFG.glue_job_role_arn}


# ---------------------------------------------------------------------------
# run_revoke — admin grants inverse
# ---------------------------------------------------------------------------


def test_revokes_admin_db_and_table_wildcard_grants() -> None:
    """``run_revoke`` inverts the two admin grants ``ensure_admin_permissions``
    issues — DB-ALL and Table-wildcard-ALL, both with grant option.

    ``PermissionsWithGrantOption=["ALL"]`` mirrors the original grant so
    LF revokes both the grant and the ability to re-delegate it; without
    this, the admin would retain the grant option and teardown would be
    incomplete.
    """
    lf = MagicMock()
    run_revoke(lf, CFG, dry_run=False)

    revoke_kwargs = [c.kwargs for c in lf.revoke_permissions.call_args_list]

    # DB-level ALL
    admin_db = [
        c for c in revoke_kwargs
        if c.get("Principal") == _admin_principal()
        and c.get("Resource") == {"Database": {"Name": CFG.glue_database}}
    ]
    assert len(admin_db) == 1
    assert admin_db[0]["Permissions"] == ["ALL"]
    assert admin_db[0]["PermissionsWithGrantOption"] == ["ALL"]

    # Table-wildcard ALL
    admin_tbl = [
        c for c in revoke_kwargs
        if c.get("Principal") == _admin_principal()
        and c.get("Resource")
        == {
            "Table": {
                "DatabaseName": CFG.glue_database,
                "TableWildcard": {},
            }
        }
    ]
    assert len(admin_tbl) == 1
    assert admin_tbl[0]["Permissions"] == ["ALL"]
    assert admin_tbl[0]["PermissionsWithGrantOption"] == ["ALL"]


# ---------------------------------------------------------------------------
# run_revoke — Glue ETL role grants inverse
# ---------------------------------------------------------------------------


def test_revokes_glue_job_role_db_and_table_wildcard_grants() -> None:
    """``run_revoke`` inverts the two Glue ETL grants
    ``ensure_glue_job_role_permissions`` issues — DB-ALL and
    Table-wildcard-ALL, both with grant option.

    Symmetric to the admin inverse: the Iceberg writer can re-delegate
    (``Iceberg ALTER TABLE SET TBLPROPERTIES`` rewrites the catalog
    entry), so teardown must pull both the grant and the ability to
    re-delegate, matching the original ``ensure`` call shape.
    """
    lf = MagicMock()
    run_revoke(lf, CFG, dry_run=False)

    revoke_kwargs = [c.kwargs for c in lf.revoke_permissions.call_args_list]

    glue_db = [
        c for c in revoke_kwargs
        if c.get("Principal") == _glue_job_principal()
        and c.get("Resource") == {"Database": {"Name": CFG.glue_database}}
    ]
    assert len(glue_db) == 1
    assert glue_db[0]["Permissions"] == ["ALL"]
    assert glue_db[0]["PermissionsWithGrantOption"] == ["ALL"]

    glue_tbl = [
        c for c in revoke_kwargs
        if c.get("Principal") == _glue_job_principal()
        and c.get("Resource")
        == {
            "Table": {
                "DatabaseName": CFG.glue_database,
                "TableWildcard": {},
            }
        }
    ]
    assert len(glue_tbl) == 1
    assert glue_tbl[0]["Permissions"] == ["ALL"]
    assert glue_tbl[0]["PermissionsWithGrantOption"] == ["ALL"]


# ---------------------------------------------------------------------------
# run_revoke — BI grants inverse
# ---------------------------------------------------------------------------


def test_revokes_bi_describe_and_per_table_selects() -> None:
    """``run_revoke`` inverts BI DESCRIBE on the DB and SELECT on every
    table in :data:`ALLOWED_BI_TABLES`.

    Pinning the per-table set to ``set(ALLOWED_BI_TABLES)`` catches
    both over-revoke (revoking on a denied table) and under-revoke
    (skipping an allowed one) if the config list drifts from the
    teardown list in a future edit.
    """
    lf = MagicMock()
    run_revoke(lf, CFG, dry_run=False)

    revoke_kwargs = [c.kwargs for c in lf.revoke_permissions.call_args_list]

    bi_describe = [
        c for c in revoke_kwargs
        if c.get("Principal") == _bi_principal()
        and c.get("Resource") == {"Database": {"Name": CFG.glue_database}}
        and c.get("Permissions") == ["DESCRIBE"]
    ]
    assert len(bi_describe) == 1
    # No grant option was issued on this grant — revoke echoes that.
    assert bi_describe[0]["PermissionsWithGrantOption"] == []

    bi_table_revokes = [
        c for c in revoke_kwargs
        if c.get("Principal") == _bi_principal()
        and "Table" in c.get("Resource", {})
        and "Name" in c["Resource"]["Table"]
        and c.get("Permissions") == ["SELECT"]
    ]
    revoked_tables = {c["Resource"]["Table"]["Name"] for c in bi_table_revokes}
    assert revoked_tables == set(ALLOWED_BI_TABLES)


# ---------------------------------------------------------------------------
# run_revoke — data-cell filter inverse
# ---------------------------------------------------------------------------


def test_revokes_filter_grant_then_deletes_filter() -> None:
    """The BI-on-filter grant is revoked *before* the filter itself is
    deleted, and the filter-delete targets the canonical
    ``bi_customers_no_pii`` filter identity.

    Order matters: LF rejects a filter delete while there are
    outstanding grants on it, so the grant must come off first.
    """
    lf = MagicMock()
    run_revoke(lf, CFG, dry_run=False)

    revoke_kwargs = [c.kwargs for c in lf.revoke_permissions.call_args_list]
    filter_revokes = [
        c for c in revoke_kwargs
        if "DataCellsFilter" in c.get("Resource", {})
    ]
    assert len(filter_revokes) == 1
    assert filter_revokes[0]["Principal"] == _bi_principal()
    assert filter_revokes[0]["Permissions"] == ["SELECT"]
    # Filter identity must match what ensure_bi_data_filter writes.
    dcf = filter_revokes[0]["Resource"]["DataCellsFilter"]
    assert dcf["Name"] == BI_FILTER_NAME
    assert dcf["TableName"] == BI_FILTERED_TABLE
    assert dcf["DatabaseName"] == CFG.glue_database
    assert dcf["TableCatalogId"] == CFG.account_id

    lf.delete_data_cells_filter.assert_called_once()
    delete_kwargs = lf.delete_data_cells_filter.call_args.kwargs
    assert delete_kwargs["Name"] == BI_FILTER_NAME
    assert delete_kwargs["TableName"] == BI_FILTERED_TABLE
    assert delete_kwargs["DatabaseName"] == CFG.glue_database
    assert delete_kwargs["TableCatalogId"] == CFG.account_id


# ---------------------------------------------------------------------------
# run_revoke — tolerance
# ---------------------------------------------------------------------------


def test_entity_not_found_on_revoke_is_tolerated() -> None:
    """Every ``revoke_permissions`` raises ``EntityNotFoundException`` →
    teardown still completes. Design §Teardown explicitly allows a
    missing grant to be a no-op: re-runs and partial teardowns must
    not crash.
    """
    lf = MagicMock()
    lf.revoke_permissions.side_effect = _entity_not_found("RevokePermissions")

    # Must not raise.
    run_revoke(lf, CFG, dry_run=False)

    # And the filter delete still runs (not short-circuited by the
    # tolerated revoke failures above).
    lf.delete_data_cells_filter.assert_called_once()


def test_entity_not_found_on_delete_filter_is_tolerated() -> None:
    """``delete_data_cells_filter`` raising ``EntityNotFoundException``
    is tolerated — the filter is already gone, teardown is done."""
    lf = MagicMock()
    lf.delete_data_cells_filter.side_effect = _entity_not_found(
        "DeleteDataCellsFilter"
    )

    # Must not raise.
    run_revoke(lf, CFG, dry_run=False)


def test_non_tolerated_client_error_on_revoke_propagates() -> None:
    """AccessDenied (or any non-ENF error) on ``revoke_permissions`` must
    propagate.

    The tolerance branch is *only* for "the grant was already gone". An
    IAM or LF misconfig that blocks revokes is an operator-visible
    failure and should not be silently swallowed.
    """
    lf = MagicMock()
    lf.revoke_permissions.side_effect = ClientError(
        error_response={
            "Error": {"Code": "AccessDeniedException", "Message": "denied"}
        },
        operation_name="RevokePermissions",
    )
    with pytest.raises(ClientError):
        run_revoke(lf, CFG, dry_run=False)


def test_non_tolerated_client_error_on_delete_filter_propagates() -> None:
    """Non-ENF ``ClientError`` from ``delete_data_cells_filter`` must
    propagate for the same reason as the revoke case above."""
    lf = MagicMock()
    lf.delete_data_cells_filter.side_effect = ClientError(
        error_response={
            "Error": {"Code": "AccessDeniedException", "Message": "denied"}
        },
        operation_name="DeleteDataCellsFilter",
    )
    with pytest.raises(ClientError):
        run_revoke(lf, CFG, dry_run=False)


# ---------------------------------------------------------------------------
# run_revoke — dry-run safety
# ---------------------------------------------------------------------------


def test_dry_run_makes_no_mutating_calls() -> None:
    """``dry_run=True`` emits zero mutating LF calls.

    Mirrors Property 7 (dry-run safety) for the teardown path —
    although the property test itself is out of scope per design, the
    behaviour it would have pinned is still tested here with an
    example.
    """
    lf = MagicMock()
    run_revoke(lf, CFG, dry_run=True)
    lf.revoke_permissions.assert_not_called()
    lf.delete_data_cells_filter.assert_not_called()


# ---------------------------------------------------------------------------
# run integration — --revoke wiring
# ---------------------------------------------------------------------------


def test_run_with_revoke_true_invokes_run_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run(..., revoke=True)`` hands off to :func:`run_revoke` with the
    same ``cfg`` and ``dry_run`` and never touches the forward
    ``ensure_*`` pipeline.

    This is the wiring test between ``run`` and ``run_revoke``; the
    per-helper behaviour of ``run_revoke`` itself is pinned by the tests
    above.
    """
    fake_lf = MagicMock()
    monkeypatch.setattr(lf_setup.boto3, "client", lambda *a, **kw: fake_lf)

    captured: list[tuple[Any, LFConfig, bool]] = []

    def _fake_run_revoke(lf: Any, cfg: LFConfig, dry_run: bool) -> None:
        captured.append((lf, cfg, dry_run))

    monkeypatch.setattr(lf_setup, "run_revoke", _fake_run_revoke)

    for name in (
        "ensure_datalake_admin",
        "ensure_registered_resource",
        "ensure_admin_permissions",
        "ensure_bi_permissions",
        "ensure_bi_data_filter",
        "maybe_disable_iam_allowed_principals",
    ):
        def _make(captured_name: str):
            def _fake(*a: Any, **kw: Any) -> None:
                raise AssertionError(
                    f"{captured_name} should not run in teardown"
                )
            return _fake
        monkeypatch.setattr(lf_setup, name, _make(name))

    run(
        CFG,
        dry_run=True,
        disable_iam_allowed=False,
        revoke=True,
        region="us-east-1",
    )

    assert len(captured) == 1
    _, cfg_passed, dry_run_passed = captured[0]
    assert cfg_passed == CFG
    assert dry_run_passed is True


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
