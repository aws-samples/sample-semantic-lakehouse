"""
Tests for :func:`scripts.lf_setup.run` orchestration + :func:`main` integration.

Covers:

* ``run`` calls each ``ensure_*`` helper in the design §15 order.
* ``ClientError`` from any ``ensure_*`` helper maps to :data:`EXIT_LF_API`
  in ``main`` (design §17).
* ``revoke=True`` short-circuits to a WARNING no-op in this release
  (task 3.14 will replace it with the real inverse).
* The summary log block is emitted at the end of a successful ``run``.

Validates: Requirements 10.4, 10.7
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

# Same repo-root shim as the sibling test modules — pyproject pins
# ``pythonpath = ["."]`` but an explicit insert keeps this file runnable
# via ``python scripts/tests/test_lf_setup_run.py`` too.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lf_setup  # noqa: E402
from scripts.lf_setup import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_LF_API,
    EXIT_OK,
    LFConfig,
    main,
    run,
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


def _complete_outputs() -> dict[str, str]:
    """Minimum stack-output shape ``load_config`` requires."""
    return {
        "AdminRoleArn": CFG.admin_role_arn,
        "BiRoleArn": CFG.bi_role_arn,
        "DataBucketName": CFG.data_bucket,
        "GlueDatabaseName": CFG.glue_database,
        "GlueJobRoleArn": CFG.glue_job_role_arn,
    }


# ---------------------------------------------------------------------------
# run — orchestration order
# ---------------------------------------------------------------------------


def test_run_calls_ensure_helpers_in_design_15_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each ``ensure_*`` helper is invoked exactly once in the design §15
    order: datalake admin → register resource → admin permissions →
    BI permissions → BI data-cell filter → IAMAllowedPrincipals cleanup.

    The order matters: ``ensure_datalake_admin`` must land before any
    grant call (LF rejects grants issued by a non-admin), and
    ``maybe_disable_iam_allowed_principals`` intentionally lands last so
    the BI role's new grants are already in place before the default
    IAMAllowedPrincipals grant is revoked.
    """
    fake_lf = MagicMock()
    monkeypatch.setattr(lf_setup.boto3, "client", lambda *a, **kw: fake_lf)

    calls: list[str] = []

    def _record(name: str):
        def _fake(*args: Any, **kwargs: Any) -> None:
            calls.append(name)
        return _fake

    monkeypatch.setattr(
        lf_setup, "ensure_datalake_admin", _record("datalake_admin")
    )
    monkeypatch.setattr(
        lf_setup, "ensure_registered_resource", _record("registered_resource")
    )
    monkeypatch.setattr(
        lf_setup, "ensure_admin_permissions", _record("admin_permissions")
    )
    monkeypatch.setattr(
        lf_setup,
        "ensure_glue_job_role_permissions",
        _record("glue_job_role_permissions"),
    )
    monkeypatch.setattr(
        lf_setup,
        "ensure_ontology_builder_permissions",
        _record("ontology_builder_permissions"),
    )
    monkeypatch.setattr(
        lf_setup, "ensure_bi_permissions", _record("bi_permissions")
    )
    monkeypatch.setattr(
        lf_setup, "ensure_bi_data_filter", _record("bi_data_filter")
    )
    monkeypatch.setattr(
        lf_setup,
        "maybe_disable_iam_allowed_principals",
        _record("disable_iam"),
    )

    run(
        CFG,
        dry_run=False,
        disable_iam_allowed=False,
        revoke=False,
        region="us-east-1",
    )

    assert calls == [
        "datalake_admin",
        "registered_resource",
        "admin_permissions",
        "glue_job_role_permissions",
        "ontology_builder_permissions",
        "bi_permissions",
        "bi_data_filter",
        "disable_iam",
    ]


def test_run_constructs_lf_client_with_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run`` passes its ``region`` argument through to the LF client.

    The client is created once at the top of ``run`` and handed to every
    helper; getting the region wrong here would silently direct every LF
    call at a default region instead of the stack's region.
    """
    captured_kwargs: dict[str, Any] = {}

    def _fake_client(service: str, **kwargs: Any) -> MagicMock:
        captured_kwargs[service] = kwargs
        return MagicMock()

    monkeypatch.setattr(lf_setup.boto3, "client", _fake_client)
    for name in (
        "ensure_datalake_admin",
        "ensure_registered_resource",
        "ensure_admin_permissions",
        "ensure_glue_job_role_permissions",
        "ensure_ontology_builder_permissions",
        "ensure_bi_permissions",
        "ensure_bi_data_filter",
        "maybe_disable_iam_allowed_principals",
    ):
        monkeypatch.setattr(lf_setup, name, lambda *a, **kw: None)

    run(
        CFG,
        dry_run=True,
        disable_iam_allowed=False,
        revoke=False,
        region="eu-west-1",
    )

    assert captured_kwargs["lakeformation"] == {"region_name": "eu-west-1"}


# ---------------------------------------------------------------------------
# run — summary log
# ---------------------------------------------------------------------------


def test_run_emits_summary_log_at_end(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A successful ``run`` emits a summary block mentioning both roles,
    the database, and the BI filter.

    This is the operator-facing "what was ensured" line design §17 calls
    for on EXIT_OK — it's the only place a deploy log summarises the
    run outcome without having to re-read every DEBUG grant line.
    """
    fake_lf = MagicMock()
    monkeypatch.setattr(lf_setup.boto3, "client", lambda *a, **kw: fake_lf)
    for name in (
        "ensure_datalake_admin",
        "ensure_registered_resource",
        "ensure_admin_permissions",
        "ensure_glue_job_role_permissions",
        "ensure_ontology_builder_permissions",
        "ensure_bi_permissions",
        "ensure_bi_data_filter",
        "maybe_disable_iam_allowed_principals",
    ):
        monkeypatch.setattr(lf_setup, name, lambda *a, **kw: None)

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        run(
            CFG,
            dry_run=False,
            disable_iam_allowed=False,
            revoke=False,
            region="us-east-1",
        )

    messages = [r.getMessage() for r in caplog.records]
    assert any("lf_setup summary" in m for m in messages)
    assert any(CFG.admin_role_arn in m for m in messages)
    assert any(CFG.bi_role_arn in m for m in messages)
    assert any(CFG.glue_database in m for m in messages)
    # Filter identity lands in the summary too so operators know which
    # filter is authoritative after the run.
    assert any(lf_setup.BI_FILTER_NAME in m for m in messages)


# ---------------------------------------------------------------------------
# run — revoke short-circuit
# ---------------------------------------------------------------------------


def test_run_revoke_invokes_run_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``revoke=True`` now invokes :func:`run_revoke` (task 3.14 replaced
    the earlier WARNING no-op with real best-effort teardown).

    The ``ensure_*`` helpers must NOT be called — teardown is the inverse
    of the forward pipeline, not a superset of it. The test also pins
    that ``run_revoke`` receives the same ``cfg`` + ``dry_run`` ``run``
    was called with, since the deploy wrapper relies on ``--dry-run``
    passing through to the teardown path for rehearsal runs.
    """
    fake_lf = MagicMock()
    monkeypatch.setattr(lf_setup.boto3, "client", lambda *a, **kw: fake_lf)

    revoke_calls: list[tuple[LFConfig, bool]] = []

    def _fake_revoke(lf: Any, cfg: LFConfig, dry_run: bool) -> None:
        revoke_calls.append((cfg, dry_run))

    monkeypatch.setattr(lf_setup, "run_revoke", _fake_revoke)

    # Any ensure_* call during teardown is a bug — guard each one with
    # a raising stub so we see the regression immediately.
    for name in (
        "ensure_datalake_admin",
        "ensure_registered_resource",
        "ensure_admin_permissions",
        "ensure_glue_job_role_permissions",
        "ensure_ontology_builder_permissions",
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
        dry_run=False,
        disable_iam_allowed=False,
        revoke=True,
        region="us-east-1",
    )

    assert len(revoke_calls) == 1
    assert revoke_calls[0][0] == CFG
    assert revoke_calls[0][1] is False


# ---------------------------------------------------------------------------
# main — ClientError → EXIT_LF_API
# ---------------------------------------------------------------------------


def test_main_returns_exit_lf_api_on_client_error_from_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A ``ClientError`` raised from inside ``run`` maps to
    :data:`EXIT_LF_API` and the operation name is logged.

    Design §17 pins the exit-code contract: LF API failures must be
    distinguishable from config-load failures at the process-exit level.
    The test raises a synthetic ``GrantPermissions`` failure — whichever
    ``ensure_*`` the error bubbles out of, ``main`` catches it and
    reports the operation name so on-call can go straight to the right
    CloudTrail query.
    """
    monkeypatch.setattr(
        lf_setup, "get_stack_outputs", lambda s, r: _complete_outputs()
    )
    # load_config calls discover_ontology_builder_role_arn which does
    # real boto3 calls; patch it to skip that path during unit runs.
    monkeypatch.setattr(
        lf_setup, "discover_ontology_builder_role_arn", lambda region: None
    )

    def _fake_run(*a: Any, **kw: Any) -> None:
        raise ClientError(
            error_response={
                "Error": {
                    "Code": "AccessDeniedException",
                    "Message": "denied",
                }
            },
            operation_name="GrantPermissions",
        )

    monkeypatch.setattr(lf_setup, "run", _fake_run)

    with caplog.at_level(logging.ERROR, logger="lf_setup"):
        rc = main(["--stack-name", "s", "--region", "us-east-1"])

    assert rc == EXIT_LF_API
    messages = [r.getMessage() for r in caplog.records]
    # Operation name appears in the error log so deploys can grep for it.
    assert any("GrantPermissions" in m for m in messages)


def test_main_returns_ok_when_run_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Happy path: config loads, ``run`` returns cleanly, ``main`` exits 0."""
    monkeypatch.setattr(
        lf_setup, "get_stack_outputs", lambda s, r: _complete_outputs()
    )
    monkeypatch.setattr(
        lf_setup, "discover_ontology_builder_role_arn", lambda region: None
    )
    monkeypatch.setattr(lf_setup, "run", lambda *a, **kw: None)

    rc = main(
        ["--stack-name", "s", "--region", "us-east-1", "--dry-run"]
    )
    assert rc == EXIT_OK


def test_main_forwards_flags_into_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``main`` forwards ``--dry-run`` / ``--disable-iam-allowed-principals``
    / ``--revoke`` / ``--region`` through to ``run`` unchanged.

    This is the contract the deploy wrapper depends on: every flag the
    wrapper accepts must surface as the corresponding keyword argument
    here. Any drift here would cause silent behaviour regressions —
    e.g. ``--dry-run`` no longer dry-running.
    """
    captured: dict[str, Any] = {}

    def _spy_run(cfg: LFConfig, **kwargs: Any) -> None:
        captured["cfg"] = cfg
        captured.update(kwargs)

    monkeypatch.setattr(
        lf_setup, "get_stack_outputs", lambda s, r: _complete_outputs()
    )
    monkeypatch.setattr(
        lf_setup, "discover_ontology_builder_role_arn", lambda region: None
    )
    monkeypatch.setattr(lf_setup, "run", _spy_run)

    rc = main(
        [
            "--stack-name",
            "s",
            "--region",
            "ap-south-1",
            "--dry-run",
            "--disable-iam-allowed-principals",
            "--revoke",
        ]
    )

    assert rc == EXIT_OK
    assert captured["dry_run"] is True
    assert captured["disable_iam_allowed"] is True
    assert captured["revoke"] is True
    assert captured["region"] == "ap-south-1"
    assert captured["cfg"].admin_role_arn == CFG.admin_role_arn


def test_main_does_not_call_run_when_config_load_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If config loading fails, ``main`` returns :data:`EXIT_CONFIG` without
    ever invoking ``run``. Reinforces the §17 boundary — an LF API error
    is distinguishable from a config-load error because the latter never
    reaches the LF API.
    """
    monkeypatch.setattr(lf_setup, "get_stack_outputs", lambda s, r: {})

    called: list[bool] = []

    def _should_not_run(*a: Any, **kw: Any) -> None:
        called.append(True)

    monkeypatch.setattr(lf_setup, "run", _should_not_run)

    rc = main(["--stack-name", "s", "--region", "us-east-1"])

    assert rc == EXIT_CONFIG
    assert called == []


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
