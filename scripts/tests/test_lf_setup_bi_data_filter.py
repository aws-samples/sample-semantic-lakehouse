"""
Tests for :func:`scripts.lf_setup.ensure_bi_data_filter` and
:func:`scripts.lf_setup.filter_matches`.

Covers:

* Fresh-account path: ``create_data_cells_filter`` is called once with the
  ``TableData`` shape design §Data Models prescribes
  (``AllRowsWildcard`` + ``ExcludedColumnNames=PII_EXCLUDED_COLUMNS``).
* ``AlreadyExistsException`` + matching existing filter → no
  delete/recreate, INFO log; single ``CreateDataCellsFilter`` attempt.
* ``AlreadyExistsException`` + differing existing filter →
  ``DeleteDataCellsFilter`` + re-``CreateDataCellsFilter``, WARNING
  logged (design §16 drift signal).
* Grant of ``SELECT`` targets the ``DataCellsFilter`` resource — NOT
  the ``customers`` ``Table`` resource (Req 4.4 — the filter is the only
  access path).
* Dry-run makes zero mutating calls.
* ``filter_matches`` is order-independent on ``ExcludedColumnNames`` and
  rejects genuinely different column sets.
* ``filter_matches`` handles both the flat ``TableData`` shape and the
  ``{"Cell": {...}}`` wrapper shape SDKs return for
  ``get_data_cells_filter``.

Validates: Requirements 4.3, 4.4, 11.3, 11.4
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
    BI_FILTER_NAME,
    BI_FILTERED_TABLE,
    LFConfig,
    PII_EXCLUDED_COLUMNS,
    ensure_bi_data_filter,
    filter_matches,
)


CFG = LFConfig(
    admin_role_arn="arn:aws:iam::123456789012:role/admin-role",
    bi_role_arn="arn:aws:iam::123456789012:role/bi-role",
    data_bucket="test-bucket",
    glue_database="customer360",
    glue_job_role_arn="arn:aws:iam::123456789012:role/glue-iceberg-job-role",
    account_id="123456789012",
)


def _already_exists() -> ClientError:
    """Build the ``AlreadyExistsException`` shape boto3 raises from
    ``create_data_cells_filter`` when the target filter is already
    present — the path design §16 tells us to reconcile."""
    return ClientError(
        error_response={
            "Error": {
                "Code": "AlreadyExistsException",
                "Message": "filter exists",
            }
        },
        operation_name="CreateDataCellsFilter",
    )


def _desired_table_data() -> dict:
    """The exact ``TableData`` dict design §Data Models prescribes for
    the ``bi_customers_no_pii`` filter — all rows, all columns except the
    three PII columns. Centralised here so every test compares against
    the same canonical spec."""
    return {
        "TableCatalogId": CFG.account_id,
        "DatabaseName": CFG.glue_database,
        "TableName": BI_FILTERED_TABLE,
        "Name": BI_FILTER_NAME,
        "RowFilter": {"AllRowsWildcard": {}},
        "ColumnWildcard": {
            "ExcludedColumnNames": list(PII_EXCLUDED_COLUMNS),
        },
    }


# ---------------------------------------------------------------------------
# filter_matches (design §16 — "same included/excluded columns, same row
# filter expression")
# ---------------------------------------------------------------------------


def test_filter_matches_is_excluded_column_order_independent() -> None:
    """Excluded-column order is a list-serialisation artefact, not a
    semantic difference. Reversing the list must not force a replace."""
    a = {"TableData": _desired_table_data()}
    b_table_data = _desired_table_data()
    b_table_data["ColumnWildcard"] = {
        "ExcludedColumnNames": list(reversed(PII_EXCLUDED_COLUMNS))
    }
    b = {"TableData": b_table_data}

    assert filter_matches(a, b)


def test_filter_matches_rejects_different_excluded_columns() -> None:
    """A genuinely different excluded-column set (e.g. only ``email``)
    must NOT match — otherwise ``ensure_bi_data_filter`` would skip
    reconciling a drifted filter and the BI role could see PII."""
    a = {"TableData": _desired_table_data()}
    b_table_data = _desired_table_data()
    b_table_data["ColumnWildcard"] = {"ExcludedColumnNames": ["email"]}
    b = {"TableData": b_table_data}

    assert not filter_matches(a, b)


def test_filter_matches_accepts_flat_and_wrapped_shapes() -> None:
    """``get_data_cells_filter`` returns the filter body either flat or
    wrapped under ``Cell`` depending on SDK version; ``filter_matches``
    must treat both as equivalent to our flat ``TableData`` shape so the
    caller does not have to pre-unwrap."""
    desired = {"TableData": _desired_table_data()}

    flat_existing = _desired_table_data()
    assert filter_matches(flat_existing, desired)

    wrapped_existing = {"TableData": _desired_table_data()}
    assert filter_matches(wrapped_existing, desired)


# ---------------------------------------------------------------------------
# Fresh-create path (design §15 step 5, Req 4.3)
# ---------------------------------------------------------------------------


def test_fresh_create_uses_correct_table_data() -> None:
    """First deploy: ``create_data_cells_filter`` is called exactly once
    with the ``TableData`` dict §Data Models prescribes. No
    ``delete_data_cells_filter`` call on the happy path — we only delete
    when reconciling a drift."""
    lf = MagicMock()

    ensure_bi_data_filter(lf, CFG, dry_run=False)

    lf.create_data_cells_filter.assert_called_once()
    call = lf.create_data_cells_filter.call_args
    assert call.kwargs["TableData"] == _desired_table_data()
    lf.delete_data_cells_filter.assert_not_called()


# ---------------------------------------------------------------------------
# Grant targets the filter, not the table (design §15 step 5, Req 4.4)
# ---------------------------------------------------------------------------


def test_grants_select_on_data_cells_filter_resource() -> None:
    """The BI role must receive ``SELECT`` on the ``DataCellsFilter``
    resource (catalog/db/table/name) with no grant option — that grant
    is the sole path by which the BI role reads ``customers``."""
    lf = MagicMock()

    ensure_bi_data_filter(lf, CFG, dry_run=False)

    assert lf.grant_permissions.called
    # The filter grant is the last (only) grant this function emits.
    filter_grant = lf.grant_permissions.call_args_list[-1]
    assert filter_grant.kwargs["Principal"] == {
        "DataLakePrincipalIdentifier": CFG.bi_role_arn
    }
    assert filter_grant.kwargs["Resource"] == {
        "DataCellsFilter": {
            "TableCatalogId": CFG.account_id,
            "DatabaseName": CFG.glue_database,
            "TableName": BI_FILTERED_TABLE,
            "Name": BI_FILTER_NAME,
        }
    }
    assert filter_grant.kwargs["Permissions"] == ["SELECT"]
    assert filter_grant.kwargs["PermissionsWithGrantOption"] == []


def test_never_grants_select_directly_on_customers_table() -> None:
    """Req 4.4 — ``customers`` access is ONLY via the filter. A direct
    ``Table`` SELECT grant on ``customers`` here would leak PII,
    so assert no such grant appears in any call made by the function."""
    lf = MagicMock()

    ensure_bi_data_filter(lf, CFG, dry_run=False)

    for call in lf.grant_permissions.call_args_list:
        resource = call.kwargs["Resource"]
        table = resource.get("Table", {})
        assert table.get("Name") != BI_FILTERED_TABLE


# ---------------------------------------------------------------------------
# Already-exists reconciliation (design §16, Req 11.3, Req 11.4)
# ---------------------------------------------------------------------------


def test_already_exists_and_matches_is_noop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Re-run safety: ``AlreadyExistsException`` + an equivalent existing
    filter must NOT trigger a delete/recreate and must NOT emit a second
    ``CreateDataCellsFilter`` call. Logged at INFO so operators can see
    the no-op on re-runs (Req 11.3)."""
    lf = MagicMock()
    lf.create_data_cells_filter.side_effect = _already_exists()
    lf.get_data_cells_filter.return_value = {"Cell": _desired_table_data()}

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        ensure_bi_data_filter(lf, CFG, dry_run=False)

    lf.delete_data_cells_filter.assert_not_called()
    # Only the original create attempt; no recreate.
    assert lf.create_data_cells_filter.call_count == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any("already matches desired spec" in m for m in messages), messages


def test_already_exists_and_differs_replaces_filter(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Drift path: ``AlreadyExistsException`` + a divergent existing
    filter must trigger ``DeleteDataCellsFilter`` then
    ``CreateDataCellsFilter`` with the desired spec, and log at WARNING
    so the drift is visible in the deploy log (design §16, Req 11.4)."""
    lf = MagicMock()
    # First create raises AlreadyExists; the recreate after delete succeeds.
    lf.create_data_cells_filter.side_effect = [_already_exists(), None]
    different = _desired_table_data()
    different["ColumnWildcard"] = {"ExcludedColumnNames": ["email"]}
    lf.get_data_cells_filter.return_value = {"Cell": different}

    with caplog.at_level(logging.WARNING, logger="lf_setup"):
        ensure_bi_data_filter(lf, CFG, dry_run=False)

    lf.delete_data_cells_filter.assert_called_once()
    assert lf.create_data_cells_filter.call_count == 2
    # The second create must carry the desired spec — that's the whole
    # point of reconciling.
    recreate = lf.create_data_cells_filter.call_args_list[-1]
    assert recreate.kwargs["TableData"] == _desired_table_data()
    messages = [record.getMessage() for record in caplog.records]
    assert any("Replacing data-cell filter" in m for m in messages), messages


def test_non_already_exists_client_error_propagates() -> None:
    """Only ``AlreadyExistsException`` is swallowed by the reconcile
    path; any other ``ClientError`` (``AccessDeniedException``, throttle,
    ...) must propagate so ``main`` can surface it under
    :data:`EXIT_LF_API`."""
    lf = MagicMock()
    lf.create_data_cells_filter.side_effect = ClientError(
        error_response={
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "nope",
            }
        },
        operation_name="CreateDataCellsFilter",
    )

    with pytest.raises(ClientError):
        ensure_bi_data_filter(lf, CFG, dry_run=False)

    lf.get_data_cells_filter.assert_not_called()
    lf.delete_data_cells_filter.assert_not_called()


# ---------------------------------------------------------------------------
# Dry-run safety (Property 7)
# ---------------------------------------------------------------------------


def test_dry_run_makes_no_mutating_calls() -> None:
    """``dry_run=True`` must emit zero ``CreateDataCellsFilter``,
    ``DeleteDataCellsFilter``, or ``GrantPermissions`` calls — the
    operator passed ``--dry-run`` to see the plan, not to apply it."""
    lf = MagicMock()

    ensure_bi_data_filter(lf, CFG, dry_run=True)

    lf.create_data_cells_filter.assert_not_called()
    lf.delete_data_cells_filter.assert_not_called()
    lf.grant_permissions.assert_not_called()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
