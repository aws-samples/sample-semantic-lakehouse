"""Pytests for the ``UserPasswordSetter`` Lambda custom-resource handler.

The handler lives in ``infra/lambdas/password_setter.py`` (imported below)
and is a byte-for-byte copy of the ``ZipFile`` inline code in
``infra/template.yaml`` — see the module docstring of ``password_setter.py``
for the rationale. The ``test_extracted_module_matches_template`` drift guard
catches future divergence.

Validates: Requirement 1.5 (permanent password set), 1.6 (secret-sourced
password), 1.10 (idempotent / Delete is a no-op).
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

# `conftest.py` puts `infra/lambdas` on `sys.path` so these imports pick up
# the extracted handler module + the local `cfnresponse` stub.
import cfnresponse  # noqa: E402 — path-mangled import, intentional
import password_setter  # noqa: E402

# Import the _CfnLoader we already use elsewhere — no point re-implementing.
_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "scripts" / "tests"))
from test_template_no_lakeformation import _CfnLoader  # noqa: E402

import yaml  # noqa: E402

TEMPLATE_PATH = _REPO_ROOT / "infra" / "template.yaml"
REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    """Pin AWS region + fake creds so the handler's unregioned boto3 clients
    land in the same moto backend as the test-fixture clients, and so moto's
    credential check doesn't trip on a missing environment."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")


@pytest.fixture(autouse=True)
def _reset_cfnresponse_calls():
    """Each test starts with an empty `cfnresponse.CALLS` log."""
    cfnresponse.reset()
    yield
    cfnresponse.reset()


@pytest.fixture
def ctx():
    """Minimal CFN Lambda context — only ``log_stream_name`` is read."""
    return SimpleNamespace(log_stream_name="test-log-stream")


def _cfn_event(request_type: str, **resource_props) -> dict:
    """Build a CloudFormation custom-resource event."""
    return {
        "RequestType": request_type,
        "StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/test/abc",
        "RequestId": "req-123",
        "ResourceType": "Custom::UserPasswordSetter",
        "LogicalResourceId": "UserPasswordSetter",
        "ResponseURL": "https://example.invalid/cfn-response",
        "ResourceProperties": resource_props,
    }


def _make_pool_and_users(cognito, admin_email: str, bi_email: str) -> tuple[str, str]:
    """Create a user pool + two suppressed users. Returns (pool_id, client_id)."""
    resp = cognito.create_user_pool(
        PoolName="test-pool",
        Policies={
            "PasswordPolicy": {
                "MinimumLength": 8,
                "RequireLowercase": True,
                "RequireUppercase": True,
                "RequireNumbers": True,
                "RequireSymbols": True,
            }
        },
    )
    pool_id = resp["UserPool"]["Id"]
    client = cognito.create_user_pool_client(
        UserPoolId=pool_id,
        ClientName="test-client",
        ExplicitAuthFlows=["ADMIN_USER_PASSWORD_AUTH"],
    )
    client_id = client["UserPoolClient"]["ClientId"]
    for email in (admin_email, bi_email):
        cognito.admin_create_user(
            UserPoolId=pool_id,
            Username=email,
            MessageAction="SUPPRESS",
            UserAttributes=[
                {"Name": "email", "Value": email},
                {"Name": "email_verified", "Value": "true"},
            ],
        )
    return pool_id, client_id


def _make_secret(secrets, name: str, password: str) -> str:
    resp = secrets.create_secret(Name=name, SecretString=password)
    return resp["ARN"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@mock_aws
def test_create_event_sets_both_passwords_and_sends_success(ctx):
    """Happy path: Create event reads both secrets, sets Permanent=True on both
    users, and sends SUCCESS with passwords in Data."""
    admin_email = "admin@unicornsells.com"
    bi_email = "biuser@unicornsells.com"
    admin_pw = "AdminStrong#Pass2026"
    bi_pw = "BiStrong#Pass2026"

    cognito = boto3.client("cognito-idp", region_name=REGION)
    secrets = boto3.client("secretsmanager", region_name=REGION)

    pool_id, client_id = _make_pool_and_users(cognito, admin_email, bi_email)
    admin_arn = _make_secret(secrets, "test-admin-password", admin_pw)
    bi_arn = _make_secret(secrets, "test-bi-password", bi_pw)

    event = _cfn_event(
        "Create",
        UserPoolId=pool_id,
        AdminUsername=admin_email,
        BiUsername=bi_email,
        AdminSecretArn=admin_arn,
        BiSecretArn=bi_arn,
    )

    password_setter.handler(event, ctx)

    # cfnresponse.send was called exactly once, with SUCCESS + both passwords.
    assert len(cfnresponse.CALLS) == 1, cfnresponse.CALLS
    call = cfnresponse.CALLS[0]
    assert call["status"] == cfnresponse.SUCCESS
    assert call["data"] == {
        "AdminPassword": admin_pw,
        "BiPassword": bi_pw,
    }
    assert call["event"] is event
    assert call["context"] is ctx

    # End-to-end: the admin user should now be CONFIRMED and able to
    # authenticate with the known password (proves Permanent=True stuck).
    user = cognito.admin_get_user(UserPoolId=pool_id, Username=admin_email)
    assert user["UserStatus"] == "CONFIRMED"

    auth = cognito.admin_initiate_auth(
        UserPoolId=pool_id,
        ClientId=client_id,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": admin_email, "PASSWORD": admin_pw},
    )
    assert "AuthenticationResult" in auth
    assert auth["AuthenticationResult"].get("IdToken")

    # And the BI user the same way.
    bi_auth = cognito.admin_initiate_auth(
        UserPoolId=pool_id,
        ClientId=client_id,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": bi_email, "PASSWORD": bi_pw},
    )
    assert "AuthenticationResult" in bi_auth


@mock_aws
def test_delete_event_is_noop_and_sends_success(ctx):
    """Delete path: no Cognito or Secrets call is made; SUCCESS with empty Data."""
    event = _cfn_event(
        "Delete",
        # ResourceProperties are still sent on Delete but the handler ignores them.
        UserPoolId="us-east-1_nope",
        AdminUsername="admin@example.com",
        BiUsername="bi@example.com",
        AdminSecretArn="arn:aws:secretsmanager:us-east-1:123:secret:admin",
        BiSecretArn="arn:aws:secretsmanager:us-east-1:123:secret:bi",
    )

    # Spy on every boto3.client(...) construction and every client method
    # call; any mutating call would show up here. We use a wrapping proxy so
    # that if password_setter ever did call boto3 on Delete we would catch
    # it, not just the specific mutating APIs.
    client_calls: list[tuple[str, str]] = []
    real_client = boto3.client

    class _SpyClient:
        def __init__(self, inner, service: str):
            self._inner = inner
            self._service = service

        def __getattr__(self, name: str):
            attr = getattr(self._inner, name)
            if callable(attr):
                def _wrapped(*args, **kwargs):
                    client_calls.append((self._service, name))
                    return attr(*args, **kwargs)
                return _wrapped
            return attr

    def _spy_client_factory(service_name, *args, **kwargs):
        inner = real_client(service_name, *args, **kwargs)
        return _SpyClient(inner, service_name)

    with patch("password_setter.boto3.client", side_effect=_spy_client_factory):
        password_setter.handler(event, ctx)

    # cfnresponse reports SUCCESS with empty data.
    assert len(cfnresponse.CALLS) == 1
    call = cfnresponse.CALLS[0]
    assert call["status"] == cfnresponse.SUCCESS
    assert call["data"] == {}

    # No client was constructed at all on Delete — the handler returns before
    # any `boto3.client(...)` call.
    assert client_calls == [], f"Delete path should be boto3-free: {client_calls}"


@mock_aws
def test_get_secret_value_failure_sends_failed_response(ctx):
    """When ``GetSecretValue`` raises, the handler reports FAILED with an Error."""
    admin_email = "admin@unicornsells.com"
    bi_email = "biuser@unicornsells.com"

    cognito = boto3.client("cognito-idp", region_name=REGION)
    secrets = boto3.client("secretsmanager", region_name=REGION)

    pool_id, _client_id = _make_pool_and_users(cognito, admin_email, bi_email)

    # Build a plausible ARN for a secret that never existed. `GetSecretValue`
    # against this ARN under moto raises `ResourceNotFoundException`.
    bogus_admin_arn = (
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:does-not-exist-abcdef"
    )
    bi_arn = _make_secret(secrets, "test-bi-password", "BiStrong#Pass2026")

    event = _cfn_event(
        "Create",
        UserPoolId=pool_id,
        AdminUsername=admin_email,
        BiUsername=bi_email,
        AdminSecretArn=bogus_admin_arn,
        BiSecretArn=bi_arn,
    )

    password_setter.handler(event, ctx)

    assert len(cfnresponse.CALLS) == 1
    call = cfnresponse.CALLS[0]
    assert call["status"] == cfnresponse.FAILED
    assert "Error" in call["data"]
    assert isinstance(call["data"]["Error"], str)
    assert call["data"]["Error"]  # non-empty

    # Cognito passwords were NOT set: the admin user should still be
    # FORCE_CHANGE_PASSWORD (moto's default for admin_create_user).
    user = cognito.admin_get_user(UserPoolId=pool_id, Username=admin_email)
    assert user["UserStatus"] == "FORCE_CHANGE_PASSWORD"


# ---------------------------------------------------------------------------
# Drift guard
# ---------------------------------------------------------------------------


def _extract_user_password_setter_zipfile() -> str:
    """Pull the inline `ZipFile` string out of `UserPasswordSetterFn` in the
    template. Handles plain-string, `!Sub` scalar, and `!Sub [template, vars]`
    shapes that the `_CfnLoader` flattens into dicts."""
    with TEMPLATE_PATH.open("r", encoding="utf-8") as fh:
        tpl = yaml.load(fh, Loader=_CfnLoader)
    fn = tpl["Resources"]["UserPasswordSetterFn"]
    zip_node = fn["Properties"]["Code"]["ZipFile"]
    if isinstance(zip_node, str):
        return zip_node
    if isinstance(zip_node, dict):
        sub = zip_node.get("Fn::Sub")
        if isinstance(sub, str):
            return sub
        if isinstance(sub, list) and sub and isinstance(sub[0], str):
            return sub[0]
    raise AssertionError(f"unexpected ZipFile shape: {zip_node!r}")


def test_extracted_module_matches_template():
    """The extracted handler file and the inline CFN ZipFile must contain the
    same critical substrings. Catches drift when someone edits one but forgets
    the other."""
    inline = _extract_user_password_setter_zipfile()
    extracted = (
        _REPO_ROOT / "infra" / "lambdas" / "password_setter.py"
    ).read_text(encoding="utf-8")

    # These are the handful of substrings that must not drift — they cover
    # the secrets API call, the Cognito API call, the permanent-password
    # flag, and the two Data keys the stack outputs depend on.
    required = [
        "_read_secret",
        "admin_set_user_password",
        "Permanent=True",
        "AdminPassword",
        "BiPassword",
        "cfnresponse",  # import must stay
        "RequestType",
    ]
    for token in required:
        assert token in inline, (
            f"inline ZipFile in template.yaml must contain {token!r}"
        )
        assert token in extracted, (
            f"infra/lambdas/password_setter.py must contain {token!r}"
        )
