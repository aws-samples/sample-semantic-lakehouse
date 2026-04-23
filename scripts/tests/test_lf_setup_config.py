"""
Tests for ``scripts.lf_setup`` config-loading path — the :class:`LFConfig`
dataclass, ``load_config``, and the ``main`` exit-code contract when stack
outputs are missing or the describe-stacks call fails.

``load_config`` is pure over a ``dict[str, str]`` so its tests just call the
function directly; ``main`` integration tests monkeypatch
``scripts.lf_setup.get_stack_outputs`` to avoid standing up moto for what
is still a scaffolded entry point (the LF mutations land in task 3.11).

Validates: Requirement 10.2
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Same repo-root shim as ``test_get_stack_outputs.py`` — pyproject pins
# ``pythonpath = ["."]`` but an explicit insert keeps this file runnable
# via ``python scripts/tests/test_lf_setup_config.py`` too.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lf_setup  # noqa: E402
from scripts.lf_setup import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_OK,
    LFConfig,
    LFSetupError,
    load_config,
    main,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


ADMIN_ARN = "arn:aws:iam::123456789012:role/admin-role"
BI_ARN = "arn:aws:iam::123456789012:role/bi-role"
GLUE_JOB_ARN = "arn:aws:iam::123456789012:role/glue-iceberg-job-role"


def _complete_outputs() -> dict[str, str]:
    """Return a dict with every key in ``STACK_OUTPUT_KEYS`` populated."""
    return {
        "AdminRoleArn": ADMIN_ARN,
        "BiRoleArn": BI_ARN,
        "DataBucketName": "lf-setup-test-bucket",
        "GlueDatabaseName": "customer360",
        "GlueJobRoleArn": GLUE_JOB_ARN,
    }


# ---------------------------------------------------------------------------
# load_config — happy path
# ---------------------------------------------------------------------------


def test_load_config_success() -> None:
    """A complete stack-output dict produces a fully-populated ``LFConfig``.

    Account id is parsed from the admin role ARN — the shape of an IAM ARN
    puts the account at colon-split index 4.
    """
    cfg = load_config(_complete_outputs())

    assert isinstance(cfg, LFConfig)
    assert cfg.admin_role_arn == ADMIN_ARN
    assert cfg.bi_role_arn == BI_ARN
    assert cfg.data_bucket == "lf-setup-test-bucket"
    assert cfg.glue_database == "customer360"
    assert cfg.glue_job_role_arn == GLUE_JOB_ARN
    assert cfg.account_id == "123456789012"


def test_load_config_returns_frozen_dataclass() -> None:
    """``LFConfig`` is frozen so downstream code cannot mutate it.

    Frozen-ness is what lets tests reuse the same config across multiple
    helper invocations without worrying about in-place edits, and it
    matches the immutability expected of a config loaded once at the top
    of the script.
    """
    cfg = load_config(_complete_outputs())
    with pytest.raises(Exception):  # FrozenInstanceError (dataclasses)
        cfg.admin_role_arn = "arn:aws:iam::000000000000:role/other"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# load_config — missing-output error paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("missing_key", "expected_attr"),
    [
        ("AdminRoleArn", "admin_role_arn"),
        ("BiRoleArn", "bi_role_arn"),
        ("DataBucketName", "data_bucket"),
        ("GlueDatabaseName", "glue_database"),
        ("GlueJobRoleArn", "glue_job_role_arn"),
    ],
)
def test_load_config_missing_output_raises(
    missing_key: str, expected_attr: str
) -> None:
    """Each missing stack output surfaces as a ``LFSetupError`` naming both
    the CloudFormation output key and the ``LFConfig`` attribute it feeds.

    Parameterised so a regression on any single key shows up as exactly
    one failed sub-test instead of a cascade — makes the ``pytest -v``
    output self-describing for on-call debugging.
    """
    outputs = _complete_outputs()
    del outputs[missing_key]

    with pytest.raises(LFSetupError) as excinfo:
        load_config(outputs)

    msg = str(excinfo.value)
    assert missing_key in msg
    assert expected_attr in msg


# Explicit per-key tests mirror the task spec's enumerated missing-output
# cases; the parametrised test above covers the same surface but these
# named tests keep the task-to-test mapping one-to-one for reviewers.


def test_load_config_missing_admin_role_arn() -> None:
    outputs = _complete_outputs()
    del outputs["AdminRoleArn"]
    with pytest.raises(LFSetupError, match="AdminRoleArn"):
        load_config(outputs)


def test_load_config_missing_bi_role_arn() -> None:
    outputs = _complete_outputs()
    del outputs["BiRoleArn"]
    with pytest.raises(LFSetupError, match="BiRoleArn"):
        load_config(outputs)


def test_load_config_missing_data_bucket() -> None:
    outputs = _complete_outputs()
    del outputs["DataBucketName"]
    with pytest.raises(LFSetupError, match="DataBucketName"):
        load_config(outputs)


def test_load_config_missing_glue_database() -> None:
    outputs = _complete_outputs()
    del outputs["GlueDatabaseName"]
    with pytest.raises(LFSetupError, match="GlueDatabaseName"):
        load_config(outputs)


def test_load_config_missing_glue_job_role_arn() -> None:
    outputs = _complete_outputs()
    del outputs["GlueJobRoleArn"]
    with pytest.raises(LFSetupError, match="GlueJobRoleArn"):
        load_config(outputs)


def test_load_config_empty_string_output_treated_as_missing() -> None:
    """An empty-string output is as useless as a missing key — treat both
    the same way so operators get the same actionable error.
    """
    outputs = _complete_outputs()
    outputs["DataBucketName"] = ""
    with pytest.raises(LFSetupError, match="DataBucketName"):
        load_config(outputs)


# ---------------------------------------------------------------------------
# load_config — malformed ARN
# ---------------------------------------------------------------------------


def test_load_config_malformed_admin_role_arn() -> None:
    """A ``AdminRoleArn`` that can't be split into an IAM ARN raises with
    an ``account_id``-specific message.

    The parser needs the colon-split value at index 4 to be a non-empty
    account id. The garbage value below has only three colon-separated
    parts, so the len check fires.
    """
    outputs = _complete_outputs()
    outputs["AdminRoleArn"] = "not-an-arn"

    with pytest.raises(LFSetupError, match="account_id"):
        load_config(outputs)


def test_load_config_admin_role_arn_with_empty_account_segment() -> None:
    """Defensive: a syntactically-complete ARN with an empty account
    segment still trips the parse check.
    """
    outputs = _complete_outputs()
    outputs["AdminRoleArn"] = "arn:aws:iam:::role/weird"

    with pytest.raises(LFSetupError, match="account_id"):
        load_config(outputs)


# ---------------------------------------------------------------------------
# main — exit-code contract
# ---------------------------------------------------------------------------


def test_main_returns_exit_config_on_missing_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ``get_stack_outputs`` returns a dict missing required keys,
    ``main`` logs the error and returns :data:`EXIT_CONFIG` (2).

    We monkeypatch ``get_stack_outputs`` directly on the
    ``scripts.lf_setup`` module so no CloudFormation or boto3 call is made.
    """
    monkeypatch.setattr(lf_setup, "get_stack_outputs", lambda s, r: {})

    rc = main(["--stack-name", "s", "--region", "us-east-1"])

    assert rc == EXIT_CONFIG


def test_main_returns_exit_config_on_lfsetup_error_from_describe_stacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``LFSetupError`` raised from inside ``get_stack_outputs`` (empty
    ``Stacks`` list, for example) maps to :data:`EXIT_CONFIG`.
    """

    def boom(stack_name: str, region: str) -> dict[str, str]:
        raise LFSetupError("nope")

    monkeypatch.setattr(lf_setup, "get_stack_outputs", boom)

    rc = main(["--stack-name", "s", "--region", "us-east-1"])

    assert rc == EXIT_CONFIG


def test_main_returns_exit_config_on_client_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raw ``botocore.ClientError`` from ``describe_stacks`` (stack not
    found, access denied, ...) also maps to :data:`EXIT_CONFIG` — the
    operator shouldn't have to distinguish "output missing" from "stack
    missing" at the exit-code level; both mean "config can't be loaded".
    """
    from botocore.exceptions import ClientError

    def boom(stack_name: str, region: str) -> dict[str, str]:
        raise ClientError(
            error_response={
                "Error": {
                    "Code": "ValidationError",
                    "Message": f"Stack with id {stack_name} does not exist",
                }
            },
            operation_name="DescribeStacks",
        )

    monkeypatch.setattr(lf_setup, "get_stack_outputs", boom)

    rc = main(["--stack-name", "missing-stack", "--region", "us-east-1"])

    assert rc == EXIT_CONFIG


def test_main_returns_ok_when_config_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``get_stack_outputs`` returns a complete dict, ``main`` loads
    the config and returns :data:`EXIT_OK`.

    ``lf_setup.run`` is patched to a no-op so this test stays focused on
    the config-load exit-code contract and does not depend on live AWS
    credentials. Task 3.11 (which wired ``main`` to ``run``) added its
    own coverage of the orchestration surface in
    ``test_lf_setup_run.py``.

    The ontology-builder role discovery added in the AgentCore-role fix
    is also patched away — it calls boto3 against
    ``bedrock-agentcore-control`` and ``iam`` internally, which would
    require real AWS credentials during the unit run. Returning
    ``None`` is the production-safe outcome for a fresh account where
    AgentCore hasn't been deployed yet.
    """
    monkeypatch.setattr(
        lf_setup, "get_stack_outputs", lambda s, r: _complete_outputs()
    )
    monkeypatch.setattr(
        lf_setup, "discover_ontology_builder_role_arn", lambda region: None
    )
    monkeypatch.setattr(lf_setup, "run", lambda *a, **kw: None)

    rc = main(
        [
            "--stack-name",
            "s",
            "--region",
            "us-east-1",
            "--dry-run",
        ]
    )

    assert rc == EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-v"]))
