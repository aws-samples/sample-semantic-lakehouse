"""
Tests for `scripts.lf_setup.get_stack_outputs`.

The Lake Formation setup driver reshapes CloudFormation's ``describe_stacks``
response into a flat ``{OutputKey: OutputValue}`` dict so the rest of the
script can read required values by key. These tests mock
``boto3.client("cloudformation").describe_stacks`` directly rather than going
through moto — the reshape is a two-line flatten so we don't need a real CFN
state machine, and avoiding `moto[cloudformation]` keeps the test-extra
install small (moto's CFN backend pulls in docker + cfn-lint + openapi-spec-
validator, none of which we exercise here).

Validates: Requirement 10.2
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

# Make `import scripts.lf_setup` work when pytest is invoked from the repo
# root; `pyproject.toml` sets `pythonpath = ["."]`, so `scripts.lf_setup`
# resolves without needing a `scripts/__init__.py`.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.lf_setup import LFSetupError, get_stack_outputs  # noqa: E402


REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fake_cfn_client(describe_stacks_return: dict[str, Any]) -> MagicMock:
    """Return a MagicMock that stands in for ``boto3.client('cloudformation', ...)``.

    Only ``describe_stacks`` is wired up; any other call raises by default.
    """
    client = MagicMock(name="cloudformation_client")
    client.describe_stacks.return_value = describe_stacks_return
    return client


def _fake_cfn_client_raising(error: Exception) -> MagicMock:
    client = MagicMock(name="cloudformation_client")
    client.describe_stacks.side_effect = error
    return client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_returns_flat_dict_of_outputs() -> None:
    """Happy path: the list-of-mappings Outputs become a flat dict.

    Covers the core of Req 10.2 — the driver must be able to read
    ``AdminRoleArn``, ``BiRoleArn``, ``DataBucketName``, and
    ``GlueDatabaseName`` from the stack. All four keys exercised here so
    the reshape logic is pinned against the exact set of stack outputs the
    rest of `lf_setup.py` will read.
    """
    response = {
        "Stacks": [
            {
                "StackName": "lf-setup-stack",
                "Outputs": [
                    {
                        "OutputKey": "AdminRoleArn",
                        "OutputValue": "arn:aws:iam::123456789012:role/admin-role",
                        "Description": "Admin persona",
                    },
                    {
                        "OutputKey": "BiRoleArn",
                        "OutputValue": "arn:aws:iam::123456789012:role/bi-role",
                        "Description": "BI persona",
                    },
                    {
                        "OutputKey": "DataBucketName",
                        "OutputValue": "lf-setup-test-bucket",
                    },
                    {
                        "OutputKey": "GlueDatabaseName",
                        "OutputValue": "customer360",
                    },
                    {
                        "OutputKey": "GlueJobRoleArn",
                        "OutputValue": "arn:aws:iam::123456789012:role/glue-iceberg-job-role",
                        "Description": "Glue ETL writer",
                    },
                ],
            }
        ]
    }
    fake = _fake_cfn_client(response)

    with patch("scripts.lf_setup.boto3.client", return_value=fake) as m:
        outputs = get_stack_outputs("lf-setup-stack", REGION)

    m.assert_called_once_with("cloudformation", region_name=REGION)
    fake.describe_stacks.assert_called_once_with(StackName="lf-setup-stack")
    assert outputs == {
        "AdminRoleArn": "arn:aws:iam::123456789012:role/admin-role",
        "BiRoleArn": "arn:aws:iam::123456789012:role/bi-role",
        "DataBucketName": "lf-setup-test-bucket",
        "GlueDatabaseName": "customer360",
        "GlueJobRoleArn": "arn:aws:iam::123456789012:role/glue-iceberg-job-role",
    }


def test_stack_with_no_outputs_returns_empty_dict() -> None:
    """A stack whose response has no ``Outputs`` key yields ``{}``.

    Real-world boto3 omits the key entirely when a stack declares no
    outputs; the reshape tolerates that by treating missing and empty
    as equivalent. Having ``{}`` rather than raising keeps ``load_config``
    (task 3.2) able to produce its own clear error listing the missing
    keys.
    """
    response = {
        "Stacks": [
            {"StackName": "empty-outputs-stack"}  # no Outputs key at all
        ]
    }
    fake = _fake_cfn_client(response)

    with patch("scripts.lf_setup.boto3.client", return_value=fake):
        outputs = get_stack_outputs("empty-outputs-stack", REGION)

    assert outputs == {}


def test_stack_with_explicit_empty_outputs_list_returns_empty_dict() -> None:
    """``Outputs: []`` is the same as missing — both flatten to ``{}``."""
    response = {
        "Stacks": [{"StackName": "explicit-empty", "Outputs": []}]
    }
    fake = _fake_cfn_client(response)

    with patch("scripts.lf_setup.boto3.client", return_value=fake):
        outputs = get_stack_outputs("explicit-empty", REGION)

    assert outputs == {}


def test_stack_not_found_bubbles_as_client_error() -> None:
    """A missing stack surfaces as ``ClientError`` from boto3.

    CloudFormation returns ``ValidationError`` for unknown stack names. The
    helper does not wrap that — the future ``main`` orchestrator (task 3.11)
    will translate it into a user-facing exit code at a higher level; this
    test pins the raw boto3 surface so a silent change to wrap it would
    show up as a test diff.
    """
    error = ClientError(
        error_response={
            "Error": {
                "Code": "ValidationError",
                "Message": "Stack with id nonexistent-stack does not exist",
            }
        },
        operation_name="DescribeStacks",
    )
    fake = _fake_cfn_client_raising(error)

    with patch("scripts.lf_setup.boto3.client", return_value=fake):
        with pytest.raises(ClientError) as excinfo:
            get_stack_outputs("nonexistent-stack", REGION)

    err = excinfo.value.response["Error"]
    assert err["Code"] == "ValidationError"
    assert "nonexistent-stack" in err["Message"]


def test_empty_stacks_list_raises_lfsetup_error() -> None:
    """Defensive: ``Stacks: []`` → ``LFSetupError``.

    boto3's live API either returns at least one stack or raises
    ``ValidationError``, so this is a defence-in-depth path. Covering it
    makes the failure mode loud and testable instead of an ``IndexError``
    deep inside the reshape.
    """
    fake = _fake_cfn_client({"Stacks": []})

    with patch("scripts.lf_setup.boto3.client", return_value=fake):
        with pytest.raises(LFSetupError) as excinfo:
            get_stack_outputs("some-stack", REGION)

    msg = str(excinfo.value)
    assert "some-stack" in msg
    assert REGION in msg


def test_missing_stacks_key_raises_lfsetup_error() -> None:
    """Defensive: ``Stacks`` missing entirely → ``LFSetupError``."""
    fake = _fake_cfn_client({})  # no Stacks key at all

    with patch("scripts.lf_setup.boto3.client", return_value=fake):
        with pytest.raises(LFSetupError):
            get_stack_outputs("some-stack", REGION)


def test_passes_region_through_to_boto3_client() -> None:
    """The ``region`` argument is forwarded to ``boto3.client(..., region_name=...)``.

    This is a contract test for callers that will invoke the helper in
    non-default regions (the deploy flow passes ``$REGION`` from the
    wrapper script, see design.md §Components and Interfaces item 13).
    """
    fake = _fake_cfn_client({"Stacks": [{"StackName": "s", "Outputs": []}]})

    with patch("scripts.lf_setup.boto3.client", return_value=fake) as m:
        get_stack_outputs("s", "eu-west-1")

    m.assert_called_once_with("cloudformation", region_name="eu-west-1")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
