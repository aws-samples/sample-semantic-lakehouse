"""
Tests for :func:`scripts.lf_setup.ensure_datalake_admin`.

Covers:

* Admin already present → no mutation, no dry-run log.
* Admin missing, normal mode → ``PutDataLakeSettings`` called with the
  merged admins list.
* Admin missing, dry-run mode → ``PutDataLakeSettings`` NOT called, a
  ``DRY-RUN: `` line is emitted.
* ``EntityNotFoundException`` on ``GetDataLakeSettings`` → treated as
  empty settings; admin is added on first deploy.
* Any other ``ClientError`` → re-raised unchanged.
* Non-admin ``DataLakeSettings`` fields are preserved across the
  merge-write.

Validates: Requirements 3.1, 11.1, 11.2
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

from scripts.lf_setup import ensure_datalake_admin  # noqa: E402


ADMIN_ARN = "arn:aws:iam::123456789012:role/admin-role"
EXISTING_ADMIN = "arn:aws:iam::123456789012:role/existing-admin"


def _entity_not_found() -> ClientError:
    return ClientError(
        error_response={
            "Error": {
                "Code": "EntityNotFoundException",
                "Message": "not found",
            }
        },
        operation_name="GetDataLakeSettings",
    )


def _other_client_error() -> ClientError:
    return ClientError(
        error_response={
            "Error": {
                "Code": "AccessDeniedException",
                "Message": "denied",
            }
        },
        operation_name="GetDataLakeSettings",
    )


# ---------------------------------------------------------------------------
# Already-present no-op
# ---------------------------------------------------------------------------


def test_admin_already_present_noop() -> None:
    """If ``admin_role_arn`` is already in ``DataLakeAdmins`` we must
    neither re-write the settings nor emit a DRY-RUN plan line.

    This is the idempotency base case: re-running the script after a
    successful deploy must be a pure no-op on ``PutDataLakeSettings``.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.return_value = {
        "DataLakeSettings": {
            "DataLakeAdmins": [{"DataLakePrincipalIdentifier": ADMIN_ARN}]
        }
    }

    ensure_datalake_admin(lf, ADMIN_ARN, dry_run=False)

    lf.put_data_lake_settings.assert_not_called()


# ---------------------------------------------------------------------------
# Merge-write (append, not replace)
# ---------------------------------------------------------------------------


def test_admin_missing_merges_and_writes() -> None:
    """With an existing non-matching admin, the new admin is appended —
    the pre-existing admin must still appear in the written list.

    This is the "append, not replace" contract from design §15 step 1.
    Dropping pre-existing admins here would lock operators out of the
    account on a subsequent deploy.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.return_value = {
        "DataLakeSettings": {
            "DataLakeAdmins": [
                {"DataLakePrincipalIdentifier": EXISTING_ADMIN}
            ]
        }
    }

    ensure_datalake_admin(lf, ADMIN_ARN, dry_run=False)

    lf.put_data_lake_settings.assert_called_once()
    settings = lf.put_data_lake_settings.call_args.kwargs["DataLakeSettings"]
    admin_arns = {
        a["DataLakePrincipalIdentifier"] for a in settings["DataLakeAdmins"]
    }
    assert EXISTING_ADMIN in admin_arns
    assert ADMIN_ARN in admin_arns


# ---------------------------------------------------------------------------
# Dry-run
# ---------------------------------------------------------------------------


def test_admin_missing_dry_run_does_not_write(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``dry_run=True`` must emit a ``DRY-RUN: `` line naming the admin
    being added and make **zero** mutating API calls.

    Anchors Property 7 (dry-run safety) at the ``ensure_datalake_admin``
    seam.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.return_value = {
        "DataLakeSettings": {"DataLakeAdmins": []}
    }

    with caplog.at_level(logging.INFO, logger="lf_setup"):
        ensure_datalake_admin(lf, ADMIN_ARN, dry_run=True)

    lf.put_data_lake_settings.assert_not_called()
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "DRY-RUN" in m and ADMIN_ARN in m for m in messages
    ), messages


# ---------------------------------------------------------------------------
# EntityNotFoundException tolerance (first deploy)
# ---------------------------------------------------------------------------


def test_entity_not_found_treated_as_empty_settings() -> None:
    """On a fresh account, ``GetDataLakeSettings`` raises
    ``EntityNotFoundException``. We must treat that as "no settings
    yet" and proceed to register the admin with a single-entry list.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.side_effect = _entity_not_found()

    ensure_datalake_admin(lf, ADMIN_ARN, dry_run=False)

    lf.put_data_lake_settings.assert_called_once()
    settings = lf.put_data_lake_settings.call_args.kwargs["DataLakeSettings"]
    admins = settings["DataLakeAdmins"]
    assert len(admins) == 1
    assert admins[0]["DataLakePrincipalIdentifier"] == ADMIN_ARN


# ---------------------------------------------------------------------------
# Other ClientError surfacing
# ---------------------------------------------------------------------------


def test_other_client_error_reraised() -> None:
    """Any non-``EntityNotFoundException`` ``ClientError`` (access denied,
    throttling, etc.) must propagate — the caller (``main``) maps it to
    ``EXIT_LF_API`` and logs the offending operation name.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.side_effect = _other_client_error()

    with pytest.raises(ClientError):
        ensure_datalake_admin(lf, ADMIN_ARN, dry_run=False)


# ---------------------------------------------------------------------------
# Non-admin settings preservation
# ---------------------------------------------------------------------------


def test_preserves_other_datalake_settings() -> None:
    """Merge-write must preserve non-admin fields in ``DataLakeSettings``.

    Stomping on ``AllowExternalDataFiltering`` or ``TrustedResourceOwners``
    on a re-deploy would silently regress unrelated account-wide LF
    posture — the merge has to copy the entire existing settings dict,
    not just the admins list.
    """
    lf = MagicMock()
    lf.get_data_lake_settings.return_value = {
        "DataLakeSettings": {
            "DataLakeAdmins": [],
            "AllowExternalDataFiltering": True,
            "TrustedResourceOwners": ["555555555555"],
        }
    }

    ensure_datalake_admin(lf, ADMIN_ARN, dry_run=False)

    lf.put_data_lake_settings.assert_called_once()
    settings = lf.put_data_lake_settings.call_args.kwargs["DataLakeSettings"]
    assert settings.get("AllowExternalDataFiltering") is True
    assert settings.get("TrustedResourceOwners") == ["555555555555"]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
