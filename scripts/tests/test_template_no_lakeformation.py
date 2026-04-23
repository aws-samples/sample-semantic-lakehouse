"""
Static guard: `infra/template.yaml` must not own any Lake Formation resources.

The feature design (see `.kiro/specs/lakeformation-identity-propagation/design.md`
§Architecture — Component ownership and §Research Notes — CFN vs boto3) is
explicit that Lake Formation state lives in the post-deploy boto3 script
`scripts/lf_setup.py`, and CloudFormation never calls any LF API. This test
enforces that boundary: the template must not declare any `AWS::LakeFormation::*`
resource, and no inline-code Lambda custom resource may embed the string
`lakeformation:` (which would indicate a CFN-driven LF grant/setting).

Validates: Requirement 9.5
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml


# ---------------------------------------------------------------------------
# Loose CFN YAML loader
# ---------------------------------------------------------------------------
#
# CloudFormation templates use `!Sub`, `!Ref`, `!GetAtt`, `!Join`, `!If`, etc.
# These are YAML tags that `yaml.SafeLoader` does not know about and would
# reject with `ConstructorError: could not determine a constructor for the tag`.
#
# The standard AWS sample pattern is to register a `multi_constructor` that
# matches every `!`-prefixed tag and turns it into an ordinary Python object
# (a dict keyed by the CFN function name, or a scalar for simple forms). That
# loses fidelity for round-tripping but is more than enough for structural
# assertions about resource `Type` values and inline Lambda code.


class _CfnLoader(yaml.SafeLoader):
    """A `SafeLoader` subclass that tolerates CloudFormation's `!`-tags."""


def _cfn_tag_constructor(loader: yaml.Loader, tag_suffix: str, node: yaml.Node) -> Any:
    """Turn any `!Foo` tag into `{"Fn::Foo": <value>}` or `{"Ref": <value>}`.

    This mirrors how `cfn-flip` represents short-form intrinsic functions in
    its long-form JSON output, and is specifically enough for the assertions
    in this module (we never evaluate the functions, we only traverse the
    tree and read scalar leaves).
    """
    # `tag_suffix` is the bit after the `!` — e.g. "Sub", "Ref", "GetAtt".
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    elif isinstance(node, yaml.MappingNode):
        value = loader.construct_mapping(node, deep=True)
    else:  # pragma: no cover - defensive, pyyaml only emits the three above
        raise yaml.YAMLError(f"unexpected node type for tag !{tag_suffix}")

    key = "Ref" if tag_suffix == "Ref" else f"Fn::{tag_suffix}"
    return {key: value}


# Register the constructor for every `!`-prefixed tag.
_CfnLoader.add_multi_constructor("!", _cfn_tag_constructor)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "infra" / "template.yaml"


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    """Load `infra/template.yaml` as a plain Python dict."""
    assert TEMPLATE_PATH.is_file(), f"template not found at {TEMPLATE_PATH}"
    with TEMPLATE_PATH.open("r", encoding="utf-8") as fh:
        loaded = yaml.load(fh, Loader=_CfnLoader)
    assert isinstance(loaded, dict), "template root must be a mapping"
    return loaded


@pytest.fixture(scope="module")
def resources(template: dict[str, Any]) -> dict[str, Any]:
    res = template.get("Resources")
    assert isinstance(res, dict) and res, "template has no Resources section"
    return res


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_lakeformation_resource_types(resources: dict[str, Any]) -> None:
    """No resource `Type` may start with `AWS::LakeFormation::`.

    Lake Formation state is owned by `scripts/lf_setup.py`, not CFN.
    """
    offenders: list[tuple[str, str]] = []
    for logical_id, body in resources.items():
        if not isinstance(body, dict):
            continue
        resource_type = body.get("Type")
        if isinstance(resource_type, str) and resource_type.startswith(
            "AWS::LakeFormation::"
        ):
            offenders.append((logical_id, resource_type))

    assert not offenders, (
        "infra/template.yaml must not declare any AWS::LakeFormation::* "
        f"resources; found: {offenders}"
    )


def _extract_zip_file(code: Any) -> str | None:
    """Return the inline-code string for an `AWS::Lambda::Function.Properties.Code`.

    Returns None when the Lambda is not inline (e.g. `S3Bucket`/`S3Key`) or
    when `ZipFile` is wrapped in a CFN intrinsic function (we treat unknown
    shapes as non-inline; those are handled elsewhere).
    """
    if not isinstance(code, dict):
        return None
    zip_file = code.get("ZipFile")
    if isinstance(zip_file, str):
        return zip_file
    # `!Sub` ZipFile shows up after loose-load as `{"Fn::Sub": "..."}` or
    # `{"Fn::Sub": ["...", {...}]}`. Extract the template string in both cases.
    if isinstance(zip_file, dict):
        sub = zip_file.get("Fn::Sub")
        if isinstance(sub, str):
            return sub
        if isinstance(sub, list) and sub and isinstance(sub[0], str):
            return sub[0]
        join = zip_file.get("Fn::Join")
        if isinstance(join, list) and len(join) == 2 and isinstance(join[1], list):
            parts = [p for p in join[1] if isinstance(p, str)]
            return (join[0] if isinstance(join[0], str) else "").join(parts)
    return None


def test_no_lakeformation_in_lambda_inline_code(resources: dict[str, Any]) -> None:
    """No inline-code Lambda may embed the string `lakeformation:`.

    Custom-resource-backed Lambdas that call Lake Formation APIs would defeat
    the CFN/boto3 ownership split even if their `Type` stays `AWS::Lambda::Function`.
    """
    offenders: list[str] = []
    for logical_id, body in resources.items():
        if not isinstance(body, dict):
            continue
        if body.get("Type") != "AWS::Lambda::Function":
            continue
        props = body.get("Properties")
        if not isinstance(props, dict):
            continue
        inline_code = _extract_zip_file(props.get("Code"))
        if inline_code is None:
            # Not an inline Lambda — nothing to check for this resource.
            continue
        if "lakeformation:" in inline_code:
            offenders.append(logical_id)

    assert not offenders, (
        "inline-code Lambdas must not reference `lakeformation:` "
        f"(LF grants live in scripts/lf_setup.py); found: {offenders}"
    )
