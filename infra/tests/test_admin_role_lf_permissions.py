"""Structural assertion: ``AdminInstanceRole`` carries the LF actions
``scripts/lf_setup.py`` needs.

The Admin EC2 runs the post-deploy LF setup script under its instance role.
If the role's inline policies drift away from the API surface of
``scripts/lf_setup.py`` the deploy silently starts failing with
``AccessDenied`` mid-way through grant application. This test pins the
contract from the template side so the two stay in sync.

Validates: Requirements 10.1, 10.5.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts" / "tests"))
from test_template_no_lakeformation import _CfnLoader  # noqa: E402

TEMPLATE_PATH = _REPO_ROOT / "infra" / "template.yaml"

# Every LF API the script calls, as of design §Components and Interfaces
# item 14/15. Keep this set identical to the Action list in the
# ``LakeFormationSetup`` inline policy on ``AdminInstanceRole``.
REQUIRED_LF_ACTIONS: frozenset[str] = frozenset(
    {
        "lakeformation:GetDataLakeSettings",
        "lakeformation:PutDataLakeSettings",
        "lakeformation:GrantPermissions",
        "lakeformation:RevokePermissions",
        "lakeformation:RegisterResource",
        "lakeformation:DeregisterResource",
        "lakeformation:CreateDataCellsFilter",
        "lakeformation:DeleteDataCellsFilter",
        "lakeformation:GetDataCellsFilter",
        "lakeformation:ListDataCellsFilters",
        "lakeformation:ListPermissions",
        "lakeformation:ListResources",
    }
)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    with TEMPLATE_PATH.open("r", encoding="utf-8") as fh:
        return yaml.load(fh, Loader=_CfnLoader)


@pytest.fixture(scope="module")
def admin_instance_role(template: dict[str, Any]) -> dict[str, Any]:
    resources = template.get("Resources")
    assert isinstance(resources, dict), "template has no Resources section"
    role = resources.get("AdminInstanceRole")
    assert isinstance(role, dict), "AdminInstanceRole is not defined in template"
    assert role.get("Type") == "AWS::IAM::Role", (
        f"AdminInstanceRole.Type should be AWS::IAM::Role, got {role.get('Type')!r}"
    )
    return role


@pytest.fixture(scope="module")
def inline_policies(admin_instance_role: dict[str, Any]) -> list[dict[str, Any]]:
    policies = admin_instance_role.get("Properties", {}).get("Policies")
    assert isinstance(policies, list) and policies, (
        "AdminInstanceRole.Properties.Policies must be a non-empty list"
    )
    return policies


def _iter_statements(policy: dict[str, Any]) -> list[dict[str, Any]]:
    doc = policy.get("PolicyDocument", {})
    statements = doc.get("Statement", [])
    if isinstance(statements, dict):  # single-statement shorthand
        return [statements]
    assert isinstance(statements, list), (
        f"PolicyDocument.Statement must be a list or mapping, got {type(statements)!r}"
    )
    return statements


def _collect_actions(statement: dict[str, Any]) -> set[str]:
    action = statement.get("Action", [])
    if isinstance(action, str):
        return {action}
    if isinstance(action, list):
        return {a for a in action if isinstance(a, str)}
    return set()


def test_lake_formation_setup_policy_exists(
    inline_policies: list[dict[str, Any]],
) -> None:
    """An inline policy named ``LakeFormationSetup`` is the contract carrier."""
    names = [p.get("PolicyName") for p in inline_policies]
    assert "LakeFormationSetup" in names, (
        "AdminInstanceRole is missing the LakeFormationSetup inline policy; "
        f"found policies: {names!r}"
    )


def test_lake_formation_setup_policy_grants_every_required_action(
    inline_policies: list[dict[str, Any]],
) -> None:
    """Every LF action lf_setup.py calls must be grantable by the role."""
    lf_policy = next(
        (p for p in inline_policies if p.get("PolicyName") == "LakeFormationSetup"),
        None,
    )
    assert lf_policy is not None, "LakeFormationSetup policy missing (see previous test)"

    actions: set[str] = set()
    for stmt in _iter_statements(lf_policy):
        actions |= _collect_actions(stmt)

    missing = REQUIRED_LF_ACTIONS - actions
    assert not missing, (
        "LakeFormationSetup policy is missing required actions:\n"
        f"  missing: {sorted(missing)}\n"
        f"  present: {sorted(actions)}"
    )


def test_lake_formation_setup_actions_scoped_to_wildcard_resource(
    inline_policies: list[dict[str, Any]],
) -> None:
    """LF actions must be on Resource: '*' — LF does not support resource
    scoping for catalog grants (see design §Open Questions)."""
    lf_policy = next(
        p for p in inline_policies if p.get("PolicyName") == "LakeFormationSetup"
    )
    lf_statement = next(
        (
            stmt
            for stmt in _iter_statements(lf_policy)
            if _collect_actions(stmt) & REQUIRED_LF_ACTIONS
        ),
        None,
    )
    assert lf_statement is not None, (
        "No statement in LakeFormationSetup grants any lakeformation:* action"
    )
    assert lf_statement.get("Resource") == "*", (
        "LF actions must be granted on Resource: '*' "
        f"(got {lf_statement.get('Resource')!r}); LF rejects resource-level scoping"
    )


def test_pass_role_granted_for_persona_roles(
    inline_policies: list[dict[str, Any]],
) -> None:
    """iam:PassRole must be scoped to AdminRole and BiRole ARNs only — this
    is what PutDataLakeSettings needs to register the personas as LF
    DataLakeAdmins. The statement lives on the LakeFormationSetup policy so
    it stays co-located with the lakeformation:* grants it enables."""
    lf_policy = next(
        (p for p in inline_policies if p.get("PolicyName") == "LakeFormationSetup"),
        None,
    )
    assert lf_policy is not None, (
        "LakeFormationSetup policy missing; iam:PassRole belongs alongside the "
        "lakeformation:* grants it enables"
    )

    pass_role_statement: dict[str, Any] | None = next(
        (
            stmt
            for stmt in _iter_statements(lf_policy)
            if "iam:PassRole" in _collect_actions(stmt)
        ),
        None,
    )
    assert pass_role_statement is not None, (
        "LakeFormationSetup must include an iam:PassRole statement for the "
        "two persona roles (needed by PutDataLakeSettings)"
    )
    resources = pass_role_statement.get("Resource")
    if not isinstance(resources, list):
        resources = [resources]

    # Under the loose loader `!GetAtt AdminRole.Arn` becomes
    # {"Fn::GetAtt": "AdminRole.Arn"} or {"Fn::GetAtt": ["AdminRole", "Arn"]}.
    targets: set[str] = set()
    for r in resources:
        if isinstance(r, dict):
            val = r.get("Fn::GetAtt")
            if isinstance(val, str) and "." in val:
                targets.add(val.split(".", 1)[0])
            elif isinstance(val, list) and len(val) == 2:
                targets.add(val[0])

    assert {"AdminRole", "BiRole"}.issubset(targets), (
        "iam:PassRole must allow passing AdminRole AND BiRole; "
        f"got GetAtt targets: {sorted(targets)!r}"
    )
    assert "*" not in (resources or []), (
        "iam:PassRole must not be granted on Resource: '*' — scope to the "
        "two persona role ARNs so arbitrary role passing is blocked."
    )
