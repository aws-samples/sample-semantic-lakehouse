"""Structural assertions about ``infra/template.yaml``.

Guards the Lake Formation identity-propagation feature's CFN contract:

1. The new Outputs (``AdminRoleArn``, ``BiRoleArn``, ``IdentityPoolId``,
   ``AdminUserPassword``, ``BiUserPassword``) exist and point at the right
   resources.
2. The Identity Pool's role attachment uses ``AmbiguousRoleResolution: Deny``
   (the only mode that makes `cognito:preferred_role` resolution deterministic
   — see design.md §Components and Interfaces item 3).
3. ``AdminGroup.Precedence < BiGroup.Precedence`` — the numeric precedence is
   what Cognito uses to resolve ``cognito:preferred_role`` when a user is in
   multiple groups; flipping the order would silently swap personas.

Validates: Requirements 1.3, 1.4, 2.5, 2.6, 9.4.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

# Reuse the loose CFN loader we already maintain in scripts/tests so tag
# handling stays consistent across test modules.
_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts" / "tests"))
from test_template_no_lakeformation import _CfnLoader  # noqa: E402

TEMPLATE_PATH = _REPO_ROOT / "infra" / "template.yaml"

REQUIRED_OUTPUTS = (
    "AdminRoleArn",
    "BiRoleArn",
    "IdentityPoolId",
    "AdminUserPassword",
    "BiUserPassword",
)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    with TEMPLATE_PATH.open("r", encoding="utf-8") as fh:
        return yaml.load(fh, Loader=_CfnLoader)


@pytest.fixture(scope="module")
def outputs(template: dict[str, Any]) -> dict[str, Any]:
    out = template.get("Outputs")
    assert isinstance(out, dict), "template has no Outputs section"
    return out


@pytest.fixture(scope="module")
def resources(template: dict[str, Any]) -> dict[str, Any]:
    res = template.get("Resources")
    assert isinstance(res, dict), "template has no Resources section"
    return res


@pytest.mark.parametrize("key", REQUIRED_OUTPUTS)
def test_required_output_present(outputs: dict[str, Any], key: str) -> None:
    """Every output the deploy scripts / lf_setup.py read must exist."""
    assert key in outputs, f"Outputs.{key} missing from infra/template.yaml"
    entry = outputs[key]
    assert isinstance(entry, dict), f"Outputs.{key} is not a mapping"
    assert "Value" in entry, f"Outputs.{key} must have a Value"


def test_admin_role_arn_references_admin_role(outputs: dict[str, Any]) -> None:
    """`AdminRoleArn` must be `!GetAtt AdminRole.Arn` (not BiRole)."""
    value = outputs["AdminRoleArn"]["Value"]
    # Under the loose loader, `!GetAtt X.Y` becomes `{"Fn::GetAtt": "X.Y"}` or
    # `{"Fn::GetAtt": ["X", "Y"]}` depending on the short-form style used.
    getatt = _fn_getatt_target(value)
    assert getatt is not None, f"AdminRoleArn.Value is not !GetAtt: {value!r}"
    logical, attribute = getatt
    assert logical == "AdminRole", f"AdminRoleArn points at {logical}, want AdminRole"
    assert attribute == "Arn"


def test_bi_role_arn_references_bi_role(outputs: dict[str, Any]) -> None:
    """`BiRoleArn` must be `!GetAtt BiRole.Arn` (not AdminRole)."""
    value = outputs["BiRoleArn"]["Value"]
    getatt = _fn_getatt_target(value)
    assert getatt is not None, f"BiRoleArn.Value is not !GetAtt: {value!r}"
    logical, attribute = getatt
    assert logical == "BiRole", f"BiRoleArn points at {logical}, want BiRole"
    assert attribute == "Arn"


def test_identity_pool_id_refs_identity_pool(outputs: dict[str, Any]) -> None:
    """`IdentityPoolId` must be `!Ref IdentityPool`."""
    value = outputs["IdentityPoolId"]["Value"]
    assert value == {"Ref": "IdentityPool"}, (
        f"IdentityPoolId.Value should be !Ref IdentityPool, got {value!r}"
    )


def test_password_outputs_reference_user_password_setter(outputs: dict[str, Any]) -> None:
    """The two password outputs must pull from the custom resource's Data."""
    admin_val = outputs["AdminUserPassword"]["Value"]
    bi_val = outputs["BiUserPassword"]["Value"]

    admin_getatt = _fn_getatt_target(admin_val)
    bi_getatt = _fn_getatt_target(bi_val)

    assert admin_getatt == ("UserPasswordSetter", "AdminPassword"), (
        f"AdminUserPassword should be !GetAtt UserPasswordSetter.AdminPassword, "
        f"got {admin_val!r}"
    )
    assert bi_getatt == ("UserPasswordSetter", "BiPassword"), (
        f"BiUserPassword should be !GetAtt UserPasswordSetter.BiPassword, "
        f"got {bi_val!r}"
    )


def test_role_mappings_ambiguous_role_resolution_is_deny(
    resources: dict[str, Any],
) -> None:
    """Every entry in `IdentityPoolRoleAttachment.RoleMappings` must pin
    `AmbiguousRoleResolution: Deny` so the exchange fails closed if the JWT
    carries no `cognito:preferred_role`."""
    attachment = resources["IdentityPoolRoleAttachment"]
    mappings = attachment["Properties"]["RoleMappings"]
    assert isinstance(mappings, dict) and mappings, "RoleMappings must be a non-empty mapping"
    for name, spec in mappings.items():
        assert isinstance(spec, dict), f"RoleMappings.{name} is not a mapping"
        assert spec.get("Type") == "Token", (
            f"RoleMappings.{name}.Type must be 'Token', got {spec.get('Type')!r}"
        )
        assert spec.get("AmbiguousRoleResolution") == "Deny", (
            f"RoleMappings.{name}.AmbiguousRoleResolution must be 'Deny', "
            f"got {spec.get('AmbiguousRoleResolution')!r}"
        )


def test_admin_group_precedence_is_lower_than_bi_group(
    resources: dict[str, Any],
) -> None:
    """Cognito picks `preferred_role` from the group with the LOWEST numeric
    precedence; if AdminGroup's number ever climbs above BiGroup's the admin
    user silently becomes a BI principal."""
    admin_prec = resources["AdminGroup"]["Properties"]["Precedence"]
    bi_prec = resources["BiGroup"]["Properties"]["Precedence"]
    assert isinstance(admin_prec, int) and isinstance(bi_prec, int), (
        f"Precedence must be integer literals, got admin={admin_prec!r} bi={bi_prec!r}"
    )
    assert admin_prec < bi_prec, (
        f"AdminGroup.Precedence ({admin_prec}) must be < BiGroup.Precedence ({bi_prec})"
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fn_getatt_target(node: Any) -> tuple[str, str] | None:
    """Return `(logical_id, attribute)` for a `!GetAtt` node, or None.

    The loose loader represents ``!GetAtt X.Y`` (scalar short-form) as
    ``{"Fn::GetAtt": "X.Y"}`` and ``!GetAtt [X, Y]`` as
    ``{"Fn::GetAtt": ["X", "Y"]}``. Both shapes are accepted.
    """
    if not isinstance(node, dict):
        return None
    target = node.get("Fn::GetAtt")
    if isinstance(target, str) and "." in target:
        logical, attribute = target.split(".", 1)
        return logical, attribute
    if isinstance(target, list) and len(target) == 2 and all(isinstance(p, str) for p in target):
        return target[0], target[1]
    return None
