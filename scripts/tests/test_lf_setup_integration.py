"""
Moto-backed integration test for ``scripts.lf_setup.main``.

Exercises the full end-to-end flow: CloudFormation ``describe_stacks`` →
``load_config`` → ``run()`` → every ``ensure_*`` helper → the final
``grant_permissions`` on the BI data-cell filter. Uses moto 5's
``mock_aws`` to stand up in-memory ``cloudformation``, ``lakeformation``,
``iam``, and ``glue`` backends per design §Testing Strategy — Integration.

Why the tests observe via a call-recording spy rather than via
``lf.list_permissions()`` / ``lf.list_data_cells_filter()``:

* moto 5's Lake Formation backend does not record ``grant_permissions`` /
  ``revoke_permissions`` calls — ``list_permissions`` returns an empty
  list regardless of which grants the code under test issues.
* moto 5's ``CreateDataCellsFilter`` / ``GetDataCellsFilter`` /
  ``DeleteDataCellsFilter`` / ``ListDataCellsFilter`` APIs surface as
  HTTP 404 "Not yet implemented" responses.

So moto can stand up the surrounding AWS services well enough for
``main`` to parse outputs, load config, and walk every helper, but it
can't answer "did the expected grants land?" from its own state.

The test therefore wraps the LF client with
:class:`MotoTolerantLakeFormationClient` (shared with the property
tests) for moto-gap tolerance, then wraps *that* with
:class:`RecordingLFClient`, which records every ``(method, kwargs)``
pair. The assertions interrogate the recorded call log to verify the
expected boto3 surface was invoked with the expected arguments — which
is what "the expected grants exist" / "the filter has the right excluded
columns" means at the LF-API layer.

Validates: Requirements 3.2, 3.3, 4.1, 4.2, 4.3, 4.4, 4.5
Design: §Testing Strategy — Integration
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import boto3
import pytest

# Make the repo root importable so ``from scripts import lf_setup`` works
# whether the test is driven via pytest (which honours pyproject's
# ``pythonpath = ["."]``) or invoked directly from the file.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lf_setup  # noqa: E402
from scripts.lf_setup import (  # noqa: E402
    ALLOWED_BI_TABLES,
    BI_FILTER_NAME,
    BI_FILTERED_TABLE,
    DENIED_BI_TABLES,
    EXIT_OK,
    PII_EXCLUDED_COLUMNS,
    main,
)
from scripts.tests.test_lf_setup_properties import (  # noqa: E402
    MotoTolerantLakeFormationClient,
)


# moto 5 emits a UserWarning from ``moto.cloudformation.parsing`` when
# the test template references a resource type it doesn't model
# (``AWS::CloudFormation::WaitConditionHandle``). We include that
# resource only to satisfy CFN's "template must have at least one
# resource" rule — the outputs are what this integration test exercises
# — so the warning carries no useful signal for this suite. Ignoring by
# the originating module keeps the filter narrow (other UserWarnings
# still surface). The warning message itself contains ``::`` which
# pytest's filterwarnings string parser treats as field separators, so
# we match on ``module`` instead of ``message``.
pytestmark = pytest.mark.filterwarnings(
    "ignore::UserWarning:moto.cloudformation.parsing",
)


# Capture the unpatched ``boto3.client`` at module-load so fixture
# monkeypatches of ``lf_setup.boto3.client`` cannot recurse through
# earlier patches (same rationale as ``test_lf_setup_properties.py``).
_ORIGINAL_BOTO3_CLIENT = boto3.client


# ---------------------------------------------------------------------------
# Test constants — stable values we can assert against in every test
# ---------------------------------------------------------------------------


ADMIN_ARN = "arn:aws:iam::123456789012:role/admin"
BI_ARN = "arn:aws:iam::123456789012:role/bi"
GLUE_JOB_ARN = "arn:aws:iam::123456789012:role/glue-iceberg-job-role"
BUCKET = "test-bucket"
DATABASE = "customer360"
STACK_NAME = "test-stack"
REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Recording spy
# ---------------------------------------------------------------------------


class RecordingLFClient:
    """Wraps a Lake Formation client; records every attribute call.

    Inner layer is a :class:`MotoTolerantLakeFormationClient` so moto's
    unimplemented APIs (``CreateDataCellsFilter``, ``GetDataCellsFilter``,
    ``DeleteDataCellsFilter``, ``list_data_cells_filter(s)``) surface as
    success-shaped no-ops / synthesised ``EntityNotFoundException``
    instead of aborting ``run()`` before it finishes walking every
    ``ensure_*`` helper. Any call to a non-tolerated method still passes
    straight through to moto's LF backend.

    Every call is recorded as ``(method_name, kwargs)`` in :attr:`calls`
    so tests can assert on the exact boto3 surface ``run()`` exercised.
    The wrapper preserves positional-arg → kwarg-dict normalisation at
    the call site: ``run()`` uses keyword-only arguments everywhere,
    so capturing only ``**kwargs`` is sufficient for these assertions.
    """

    # Client-side boto3 operations are the only names we want to record.
    # moto's internals introspect attributes like ``_service_model`` and
    # ``meta`` while dispatching requests; wrapping those in a recording
    # callable would break moto's URL/method lookup with
    # ``'function' object has no attribute 'operation_names'``. The
    # explicit allow-list is the surface ``lf_setup`` actually calls and
    # matches design §15's step list 1-to-1.
    _RECORDED_METHODS: frozenset[str] = frozenset(
        {
            "get_data_lake_settings",
            "put_data_lake_settings",
            "register_resource",
            "deregister_resource",
            "grant_permissions",
            "revoke_permissions",
            "create_data_cells_filter",
            "get_data_cells_filter",
            "delete_data_cells_filter",
            "list_data_cells_filter",
            "list_data_cells_filters",
            "list_permissions",
        }
    )

    def __init__(self, inner: Any) -> None:
        self._inner = MotoTolerantLakeFormationClient(inner)
        self.calls: list[tuple[str, dict]] = []

    def __getattr__(self, name: str) -> Any:
        inner_attr = getattr(self._inner, name)
        if name not in self._RECORDED_METHODS:
            # Non-method attributes (``_service_model``, ``meta``, ...)
            # and any method we explicitly don't care about pass straight
            # through so moto can introspect the client normally.
            return inner_attr

        def _record(**kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            return inner_attr(**kwargs)

        return _record

    # Convenience helpers for the tests. Keeping them on the spy itself
    # rather than free functions keeps each test body focused on the
    # assertion semantics, not on filtering logic.

    def calls_to(self, method: str) -> list[dict]:
        """Return the kwargs dicts for every recorded call to ``method``."""
        return [kwargs for op, kwargs in self.calls if op == method]


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_env(monkeypatch: pytest.MonkeyPatch):
    """Stand up an in-memory AWS environment that ``main`` can run against.

    Does four things before yielding:

    1. Enters ``moto.mock_aws()`` so CloudFormation, Lake Formation,
       Glue, and IAM are all in-memory for the duration of the test.
    2. Creates a fake CFN stack named ``test-stack`` with exactly the
       four outputs ``lf_setup.STACK_OUTPUT_KEYS`` demands
       (``AdminRoleArn``, ``BiRoleArn``, ``DataBucketName``,
       ``GlueDatabaseName``). The stack's resources are just a dummy
       placeholder — only the outputs matter, and moto's CFN backend
       ignores unsupported resource types with a warning.
    3. Creates the ``customer360`` Glue database and every table
       ``run()`` references (``customers`` + all allowed + all denied
       tables). This matches a real post-CloudFormation deploy state
       and means LF grants have valid catalog targets to land on.
    4. Swaps in a :class:`RecordingLFClient` wrapping the real moto-backed
       LF client, then monkeypatches ``lf_setup.boto3.client`` so every
       ``boto3.client("lakeformation")`` ``main`` makes returns the spy.
       IAM / Glue / CloudFormation calls still flow through to the real
       moto-backed clients.

    Yields the spy so each test can inspect the recorded call log.
    """
    from moto import mock_aws

    with mock_aws():
        # --- 1. Fake CFN stack with the expected outputs --------------------
        cfn = _ORIGINAL_BOTO3_CLIENT("cloudformation", region_name=REGION)
        template = {
            "AWSTemplateFormatVersion": "2010-09-09",
            # moto's CFN backend requires at least one resource block
            # in the template; WaitConditionHandle is a no-op resource
            # type that parses cleanly (moto warns but does not fail).
            "Resources": {
                "DummyResource": {
                    "Type": "AWS::CloudFormation::WaitConditionHandle",
                    "Properties": {},
                }
            },
            "Outputs": {
                "AdminRoleArn": {"Value": ADMIN_ARN},
                "BiRoleArn": {"Value": BI_ARN},
                "DataBucketName": {"Value": BUCKET},
                "GlueDatabaseName": {"Value": DATABASE},
                "GlueJobRoleArn": {"Value": GLUE_JOB_ARN},
            },
        }
        cfn.create_stack(
            StackName=STACK_NAME,
            TemplateBody=json.dumps(template),
            Capabilities=[],
        )

        # --- 2. Glue database + tables --------------------------------------
        glue = _ORIGINAL_BOTO3_CLIENT("glue", region_name=REGION)
        glue.create_database(DatabaseInput={"Name": DATABASE})
        for table in [
            BI_FILTERED_TABLE,
            *DENIED_BI_TABLES,
            *ALLOWED_BI_TABLES,
        ]:
            glue.create_table(
                DatabaseName=DATABASE,
                TableInput={"Name": table},
            )

        # --- 3. LF spy wired into lf_setup's boto3.client -------------------
        recorder = RecordingLFClient(
            _ORIGINAL_BOTO3_CLIENT("lakeformation", region_name=REGION)
        )

        def _fake_client(service: str, **kwargs: Any) -> Any:
            # Only LF is intercepted; every other service (cloudformation
            # for get_stack_outputs, glue/iam transitively) goes to the
            # unpatched moto-backed client.
            if service == "lakeformation":
                return recorder
            return _ORIGINAL_BOTO3_CLIENT(service, **kwargs)

        monkeypatch.setattr(lf_setup.boto3, "client", _fake_client)

        yield recorder


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_main_returns_exit_ok(mock_env: RecordingLFClient) -> None:
    """``main`` traverses the full flow end-to-end and returns ``EXIT_OK``.

    This is the baseline integration assertion — if any ``ensure_*``
    helper raised a ``ClientError`` that escaped, ``main`` would map it
    to ``EXIT_LF_API`` (design §17) and this would fail. Runs without
    ``--dry-run`` or ``--disable-iam-allowed-principals`` so every
    helper issues real (moto-backed) mutations.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK


def test_put_data_lake_settings_registers_admin(
    mock_env: RecordingLFClient,
) -> None:
    """``ensure_datalake_admin`` merge-writes the admin role into DataLakeAdmins.

    ``run()`` performs up to two ``PutDataLakeSettings`` calls in
    sequence: one for the configured admin role, and one for the
    *caller's own identity* (see :func:`ensure_caller_is_datalake_admin`
    — LF requires the caller itself to be a data-lake admin before it
    can issue ``GrantPermissions``). Both calls land on an empty settings
    doc under moto, so we expect 1 or 2 calls and assert the admin role
    is present in the final merged admins list. Design §15 step 1.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    put_calls = mock_env.calls_to("put_data_lake_settings")
    assert 1 <= len(put_calls) <= 2, (
        f"Expected 1 or 2 PutDataLakeSettings calls "
        f"(admin role + caller self-registration), got {len(put_calls)}"
    )
    # The admin role must land in DataLakeAdmins by the final call.
    final_admins = {
        a.get("DataLakePrincipalIdentifier")
        for a in put_calls[-1]["DataLakeSettings"].get("DataLakeAdmins", [])
    }
    assert ADMIN_ARN in final_admins, (
        f"Admin ARN {ADMIN_ARN} missing from merged DataLakeAdmins: "
        f"{final_admins}"
    )


def test_register_resource_called_on_data_bucket(
    mock_env: RecordingLFClient,
) -> None:
    """``ensure_registered_resource`` registers ``arn:aws:s3:::<bucket>``.

    One call, ``UseServiceLinkedRole=True``, ARN derived from the CFN
    ``DataBucketName`` output. Design §15 step 2.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    register_calls = mock_env.calls_to("register_resource")
    assert len(register_calls) == 1
    assert register_calls[0]["ResourceArn"] == f"arn:aws:s3:::{BUCKET}"
    assert register_calls[0].get("UseServiceLinkedRole") is True


def test_admin_gets_all_with_grant_option_on_database_and_table_wildcard(
    mock_env: RecordingLFClient,
) -> None:
    """Admin role receives ALL + grant option on Database and Table wildcard.

    Validates Requirements 3.2 (admin has DB-level ALL with grant option)
    and 3.3 (admin has table-wildcard ALL with grant option). Design §15
    step 3.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    admin_principal = {"DataLakePrincipalIdentifier": ADMIN_ARN}

    db_all_with_grant = [
        c
        for c in grant_calls
        if c.get("Principal") == admin_principal
        and c.get("Resource") == {"Database": {"Name": DATABASE}}
        and c.get("Permissions") == ["ALL"]
        and c.get("PermissionsWithGrantOption") == ["ALL"]
    ]
    assert len(db_all_with_grant) == 1, (
        "Expected exactly one admin DB-ALL-with-grant-option call; "
        f"found {len(db_all_with_grant)}"
    )

    tbl_wildcard_all_with_grant = [
        c
        for c in grant_calls
        if c.get("Principal") == admin_principal
        and c.get("Resource")
        == {"Table": {"DatabaseName": DATABASE, "TableWildcard": {}}}
        and c.get("Permissions") == ["ALL"]
        and c.get("PermissionsWithGrantOption") == ["ALL"]
    ]
    assert len(tbl_wildcard_all_with_grant) == 1, (
        "Expected exactly one admin Table-wildcard-ALL-with-grant-option "
        f"call; found {len(tbl_wildcard_all_with_grant)}"
    )


def test_glue_job_role_gets_db_and_table_wildcard_all_with_grant_option(
    mock_env: RecordingLFClient,
) -> None:
    """The Iceberg ETL Glue role receives the same database + table-wildcard
    ``ALL`` with-grant-option grants as the admin role.

    Once the data bucket is registered with Lake Formation, the Glue job
    can no longer commit Iceberg tables purely via its IAM ``glue:*`` and
    ``s3:*`` permissions — LF authorization gates the catalog operations.
    This test pins that ``ensure_glue_job_role_permissions`` lands exactly
    the two grants the ETL workload needs: database-level (``CreateTable``,
    ``DropTable``, ...) and table-wildcard (``UpdateTable`` and Iceberg's
    metadata-commit on every existing table).
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    glue_job_principal = {"DataLakePrincipalIdentifier": GLUE_JOB_ARN}

    db_all_with_grant = [
        c
        for c in grant_calls
        if c.get("Principal") == glue_job_principal
        and c.get("Resource") == {"Database": {"Name": DATABASE}}
        and c.get("Permissions") == ["ALL"]
        and c.get("PermissionsWithGrantOption") == ["ALL"]
    ]
    assert len(db_all_with_grant) == 1, (
        "Expected exactly one Glue-ETL DB-ALL-with-grant-option call; "
        f"found {len(db_all_with_grant)}"
    )

    tbl_wildcard_all_with_grant = [
        c
        for c in grant_calls
        if c.get("Principal") == glue_job_principal
        and c.get("Resource")
        == {"Table": {"DatabaseName": DATABASE, "TableWildcard": {}}}
        and c.get("Permissions") == ["ALL"]
        and c.get("PermissionsWithGrantOption") == ["ALL"]
    ]
    assert len(tbl_wildcard_all_with_grant) == 1, (
        "Expected exactly one Glue-ETL Table-wildcard-ALL-with-grant-option "
        f"call; found {len(tbl_wildcard_all_with_grant)}"
    )


def test_bi_gets_describe_on_database(mock_env: RecordingLFClient) -> None:
    """BI role receives DESCRIBE on the database (no grant option).

    Validates Requirement 4.1. Design §15 step 4.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    bi_principal = {"DataLakePrincipalIdentifier": BI_ARN}

    db_describe = [
        c
        for c in grant_calls
        if c.get("Principal") == bi_principal
        and c.get("Resource") == {"Database": {"Name": DATABASE}}
        and c.get("Permissions") == ["DESCRIBE"]
        and c.get("PermissionsWithGrantOption") == []
    ]
    assert len(db_describe) == 1


def test_bi_gets_select_on_each_allowed_table(
    mock_env: RecordingLFClient,
) -> None:
    """BI role gets SELECT on every ``ALLOWED_BI_TABLES`` entry, no others.

    Validates Requirement 4.2 (BI reads allowed business tables). The set
    equality (rather than subset) is important — any extra table-level
    SELECT grant to the BI role would either leak access to a denied
    table or bypass the data-cell filter on ``customers``.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    bi_principal = {"DataLakePrincipalIdentifier": BI_ARN}

    bi_table_selects = [
        c
        for c in grant_calls
        if c.get("Principal") == bi_principal
        and "Table" in c.get("Resource", {})
        and c["Resource"]["Table"].get("Name") is not None
        and c.get("Permissions") == ["SELECT"]
    ]
    granted_tables = {c["Resource"]["Table"]["Name"] for c in bi_table_selects}
    assert granted_tables == set(ALLOWED_BI_TABLES), (
        f"BI table-SELECT grants = {granted_tables}; "
        f"expected exactly {set(ALLOWED_BI_TABLES)}"
    )


def test_denied_tables_never_granted_to_bi(
    mock_env: RecordingLFClient,
) -> None:
    """BI role is NEVER granted anything on ``DENIED_BI_TABLES``.

    Validates Requirement 4.5 (denied tables stay denied). Walks every
    recorded ``grant_permissions`` call whose principal is the BI role
    and asserts no denied table name appears as the ``Table.Name``.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    bi_principal = {"DataLakePrincipalIdentifier": BI_ARN}

    for call in grant_calls:
        if call.get("Principal") != bi_principal:
            continue
        table = call.get("Resource", {}).get("Table", {})
        for denied in DENIED_BI_TABLES:
            assert table.get("Name") != denied, (
                f"BI role was granted on denied table {denied!r}: {call}"
            )


def test_data_cell_filter_created_with_expected_excluded_columns(
    mock_env: RecordingLFClient,
) -> None:
    """The BI data-cell filter is created with the expected PII exclusions.

    Validates Requirement 4.3 (PII columns hidden from BI persona) by
    checking the ``CreateDataCellsFilter`` call's ``TableData`` shape:

    * targets the ``customers`` table in ``customer360``;
    * is named ``bi_customers_no_pii``;
    * uses ``AllRowsWildcard`` for the row filter;
    * excludes exactly the ``PII_EXCLUDED_COLUMNS`` set.

    moto doesn't persist the filter, but the call shape is what the real
    LF service sees — which is the contract this task needs to verify.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    create_calls = mock_env.calls_to("create_data_cells_filter")
    assert len(create_calls) >= 1, (
        "Expected at least one CreateDataCellsFilter call"
    )
    table_data = create_calls[0]["TableData"]
    assert table_data["DatabaseName"] == DATABASE
    assert table_data["TableName"] == BI_FILTERED_TABLE
    assert table_data["Name"] == BI_FILTER_NAME
    assert table_data["RowFilter"] == {"AllRowsWildcard": {}}
    excluded = set(table_data["ColumnWildcard"]["ExcludedColumnNames"])
    assert excluded == set(PII_EXCLUDED_COLUMNS), (
        f"ExcludedColumnNames = {excluded}; "
        f"expected {set(PII_EXCLUDED_COLUMNS)}"
    )


def test_bi_granted_select_on_filter_not_on_customers_table(
    mock_env: RecordingLFClient,
) -> None:
    """BI role's ``customers`` access is via the filter, never the table.

    Validates Requirement 4.4 — BI must reach ``customers`` through the
    data-cell filter only, so the PII exclusion is actually enforced.

    Two-part assertion:
      1. A ``grant_permissions`` call exists with the BI principal, a
         ``DataCellsFilter`` resource pointing at ``bi_customers_no_pii``,
         and ``Permissions=["SELECT"]``.
      2. No ``grant_permissions`` call to the BI principal ever targets
         ``{"Table": {"DatabaseName": DATABASE, "Name": "customers"}}``
         directly — because that would bypass the filter.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    grant_calls = mock_env.calls_to("grant_permissions")
    bi_principal = {"DataLakePrincipalIdentifier": BI_ARN}

    filter_grants = [
        c
        for c in grant_calls
        if c.get("Principal") == bi_principal
        and "DataCellsFilter" in c.get("Resource", {})
        and c.get("Permissions") == ["SELECT"]
    ]
    assert len(filter_grants) == 1, (
        "Expected exactly one SELECT grant to BI on the DataCellsFilter; "
        f"found {len(filter_grants)}"
    )
    filter_spec = filter_grants[0]["Resource"]["DataCellsFilter"]
    assert filter_spec["DatabaseName"] == DATABASE
    assert filter_spec["TableName"] == BI_FILTERED_TABLE
    assert filter_spec["Name"] == BI_FILTER_NAME

    # No direct table-level SELECT grant to BI on the customers table.
    for call in grant_calls:
        if call.get("Principal") != bi_principal:
            continue
        table = call.get("Resource", {}).get("Table", {})
        assert table.get("Name") != BI_FILTERED_TABLE, (
            "BI role was granted directly on the "
            f"{BI_FILTERED_TABLE!r} table, bypassing the filter: {call}"
        )


def test_no_revokes_without_flag(mock_env: RecordingLFClient) -> None:
    """Without ``--disable-iam-allowed-principals``, nothing is revoked.

    Mirrors the scope-preservation arm of Property 6 at the integration
    layer — the script must never revoke anything unless the operator
    explicitly opts in. Design §15 step 7.
    """
    rc = main(["--stack-name", STACK_NAME, "--region", REGION])
    assert rc == EXIT_OK

    revoke_calls = mock_env.calls_to("revoke_permissions")
    assert revoke_calls == [], (
        f"Expected zero RevokePermissions calls without "
        f"--disable-iam-allowed-principals; got {revoke_calls}"
    )
