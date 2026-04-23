"""UserPasswordSetter Lambda handler — extracted copy of the inline ZipFile.

This module is the *test-access* copy of the handler embedded in
``infra/template.yaml`` under ``UserPasswordSetterFn.Properties.Code.ZipFile``.
The canonical deployment source is the inline template; this file duplicates
the code so pytest can import ``handler`` without shelling ``exec`` over a
string. ``infra/tests/test_password_setter.py`` includes a drift-guard test
that asserts the critical substrings appear in both places.

TODO(follow-up): replace the inline ``ZipFile`` with an ``AWS::Serverless::Function``
or an S3-packaged zip so the template references this file at synth time,
eliminating the duplication. Out of scope for task 1.6 to keep the CFN diff
small.
"""

from __future__ import annotations

import json  # noqa: F401 — kept for parity with the inline code
import logging

import boto3
import cfnresponse

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _read_secret(secrets_client, secret_arn):
    """Return the plaintext password stored in SecretsManager."""
    resp = secrets_client.get_secret_value(SecretId=secret_arn)
    # GenerateSecretString stores the password directly in
    # SecretString (no JSON wrapping when SecretStringTemplate is
    # absent).
    return resp["SecretString"]


def handler(event, context):
    request_type = event.get("RequestType", "")
    logger.info("UserPasswordSetter invoked: RequestType=%s", request_type)

    # Delete is a no-op — the users and secrets are torn down by
    # their own CFN resources; we only ever set passwords on
    # Create/Update.
    if request_type == "Delete":
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {})
        return

    try:
        props = event["ResourceProperties"]
        user_pool_id = props["UserPoolId"]
        admin_username = props["AdminUsername"]
        bi_username = props["BiUsername"]
        admin_secret_arn = props["AdminSecretArn"]
        bi_secret_arn = props["BiSecretArn"]

        secrets_client = boto3.client("secretsmanager")
        cognito_idp = boto3.client("cognito-idp")

        admin_password = _read_secret(secrets_client, admin_secret_arn)
        bi_password = _read_secret(secrets_client, bi_secret_arn)

        # Permanent=True so the user doesn't get stuck in the
        # FORCE_CHANGE_PASSWORD state on first login.
        cognito_idp.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=admin_username,
            Password=admin_password,
            Permanent=True,
        )
        logger.info("Set permanent password for %s", admin_username)

        cognito_idp.admin_set_user_password(
            UserPoolId=user_pool_id,
            Username=bi_username,
            Password=bi_password,
            Permanent=True,
        )
        logger.info("Set permanent password for %s", bi_username)

        # Passwords are returned via cfnresponse Data so the stack
        # outputs (AdminUserPassword / BiUserPassword) can reference
        # them with !GetAtt. DO NOT log them.
        cfnresponse.send(
            event,
            context,
            cfnresponse.SUCCESS,
            {
                "AdminPassword": admin_password,
                "BiPassword": bi_password,
            },
        )
    except Exception as exc:  # noqa: BLE001 — custom resource contract
        logger.exception("UserPasswordSetter failed")
        cfnresponse.send(
            event,
            context,
            cfnresponse.FAILED,
            {"Error": str(exc)},
        )
