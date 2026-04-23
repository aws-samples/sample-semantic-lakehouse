r"""
Integration test: SecretsManager GenerateSecretString + Cognito policy.

Asserts that moto's SecretsManager ``GenerateSecretString`` generator,
configured with the same parameters ``infra/template.yaml`` uses
(``PasswordLength=20``, ``RequireEachIncludedType=true``,
``ExcludeCharacters='"/\@`'``, ``ExcludePunctuation=false``), always
produces a string satisfying :func:`validates_cognito_policy` over 100
draws.

This is a belt-and-braces check. The hypothesis property test in
``test_password_generator_properties.py`` already asserts the same policy
against a strategy that models SecretsManager's output space; this test
drives the real moto-backed API so any divergence between the real
generator and our strategy surfaces here.

The test prefers ``get_random_password`` (the same generator
SecretsManager uses under the hood for ``GenerateSecretString``) because
it's a cheap single RPC per draw. If the installed moto version doesn't
support ``get_random_password``, we fall back to creating 100 secrets
with ``GenerateSecretString`` and reading the generated value via
``get_secret_value``.

Validates: Requirements 1.5, 1.6
Design: §Property-Based Testing Plan row 3 — Fixtures
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.password_policy import validates_cognito_policy  # noqa: E402

# Mirror the CFN Secret resources' ``GenerateSecretString`` config:
# length 20, each required type, CFN-stripped chars excluded,
# punctuation included (``ExcludePunctuation`` defaults to False).
_PASSWORD_LENGTH = 20
_EXCLUDE_CHARACTERS = '"/\\@`'
_NUM_DRAWS = 100


def _draw_via_get_random_password(client) -> str:
    """Draw a password via the ``GetRandomPassword`` API."""
    response = client.get_random_password(
        PasswordLength=_PASSWORD_LENGTH,
        RequireEachIncludedType=True,
        ExcludeCharacters=_EXCLUDE_CHARACTERS,
        ExcludePunctuation=False,
    )
    return response["RandomPassword"]


def _draw_via_generate_secret_string(client) -> str:
    """Draw a password by creating a Secret with ``GenerateSecretString``.

    Fallback path for moto versions that don't implement
    ``get_random_password``. Creates a short-lived secret with a unique
    name, reads back the generated string, and deletes the secret
    (``ForceDeleteWithoutRecovery=True``) to keep the in-memory backend
    tidy.
    """
    name = f"pw-test-{uuid.uuid4().hex}"
    client.create_secret(
        Name=name,
        GenerateSecretString={
            "PasswordLength": _PASSWORD_LENGTH,
            "RequireEachIncludedType": True,
            "ExcludeCharacters": _EXCLUDE_CHARACTERS,
            "ExcludePunctuation": False,
        },
    )
    try:
        value = client.get_secret_value(SecretId=name)["SecretString"]
    finally:
        client.delete_secret(SecretId=name, ForceDeleteWithoutRecovery=True)
    return value


@mock_aws
def test_generate_secret_string_always_satisfies_policy() -> None:
    """100 SecretsManager draws with CFN params all pass the Cognito policy."""
    client = boto3.client("secretsmanager", region_name="us-east-1")

    # Detect once whether ``get_random_password`` is supported by the
    # installed moto version. If the first call fails with a
    # ``NotImplemented`` / missing-operation error, fall back to the
    # ``GenerateSecretString`` path for all draws.
    use_random_password = True
    try:
        first = _draw_via_get_random_password(client)
    except (ClientError, NotImplementedError):
        use_random_password = False
        first = _draw_via_generate_secret_string(client)

    assert validates_cognito_policy(first), (
        f"draw 0: password {first!r} failed Cognito policy"
    )

    draw = (
        _draw_via_get_random_password
        if use_random_password
        else _draw_via_generate_secret_string
    )

    for i in range(1, _NUM_DRAWS):
        password = draw(client)
        assert len(password) == _PASSWORD_LENGTH, (
            f"draw {i}: expected length {_PASSWORD_LENGTH}, got "
            f"{len(password)} for {password!r}"
        )
        assert not any(c in _EXCLUDE_CHARACTERS for c in password), (
            f"draw {i}: password {password!r} contains an excluded char"
        )
        assert validates_cognito_policy(password), (
            f"draw {i}: password {password!r} failed Cognito policy"
        )
