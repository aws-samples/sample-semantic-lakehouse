"""Patcher for AgentCore runtime config (``agentcore.json``/YAML).

Writes an ``authorizerConfiguration.customJWTAuthorizer`` block onto a
named runtime so AgentCore Runtime Inbound Auth validates the caller's
Cognito ID token before the handler runs.

This module is invoked from ``scripts/agentcore.sh::deploy_unified`` as a
side-effect step between ``agentcore create`` and ``agentcore deploy -y``.
It is also importable for unit tests.

Contract:

* The config file must already exist (``agentcore create`` produces it).
* Only the named runtime is mutated; other runtimes in the doc are left
  untouched.
* Running the patcher twice with identical arguments is a no-op on disk
  — the second call returns ``False`` and does not rewrite the file.
* Unknown runtime names, missing files, and unparseable config all raise
  :class:`AgentCoreConfigError` with an actionable message.

See ``.kiro/specs/lakeformation-identity-propagation/design.md`` §6 for
the surrounding design rationale, including why the allowed audience is
the end-user web client (not the M2M client).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


class AgentCoreConfigError(Exception):
    """Raised when the agentcore runtime config cannot be patched."""


def _is_yaml(path: Path) -> bool:
    return path.suffix.lower() in (".yaml", ".yml")


def _load(path: Path):
    with open(path) as f:
        if _is_yaml(path):
            import yaml  # lazy import — PyYAML only needed for YAML config

            return yaml.safe_load(f)
        return json.load(f)


def _dump(path: Path, doc: dict) -> None:
    with open(path, "w") as f:
        if _is_yaml(path):
            import yaml

            yaml.safe_dump(doc, f, sort_keys=False)
        else:
            json.dump(doc, f, indent=2)


def patch_authorizer_config(
    config_path: "str | Path",
    runtime_name: str,
    discovery_url: str,
    allowed_audience: list[str],
    request_header_allowlist: list[str] | None = None,
) -> bool:
    """Inject a ``customJwtAuthorizer`` block into ``runtime_name``.

    Args:
        config_path: Path to ``agentcore.json`` (or ``.yaml``).
        runtime_name: Name of the runtime entry to patch (e.g. ``"UnifiedAgent"``).
        discovery_url: OIDC discovery URL, typically
            ``https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}/.well-known/openid-configuration``.
        allowed_audience: List of allowed JWT ``aud`` values. For this
            demo the single end-user web client id.
        request_header_allowlist: Optional list of HTTP headers the
            runtime should forward to agent code via
            ``context.request_headers``. For CUSTOM_JWT runtimes this
            MUST include ``"Authorization"`` so the agent can read the
            caller's JWT and exchange it for per-persona STS creds; the
            SDK strips any header not on this list. Defaults to
            ``["Authorization"]`` when ``None``. Pass ``[]`` to
            explicitly opt out (not recommended with CUSTOM_JWT).

    Returns:
        ``True`` if the config file was rewritten, ``False`` if it was
        already in the desired shape (idempotent no-op).

    Raises:
        AgentCoreConfigError: on missing file, parse failure, or unknown
            runtime name.
    """
    path = Path(config_path)
    if not path.exists():
        raise AgentCoreConfigError(f"config file not found: {path}")

    try:
        doc = _load(path)
    except Exception as exc:  # noqa: BLE001 — wrap every parse flavour
        raise AgentCoreConfigError(f"failed to parse {path}: {exc}") from exc

    if not isinstance(doc, dict):
        raise AgentCoreConfigError(
            f"expected top-level mapping in {path}, got {type(doc).__name__}"
        )

    runtimes = doc.get("runtimes", []) or []
    target: dict | None = None
    for rt in runtimes:
        if isinstance(rt, dict) and rt.get("name") == runtime_name:
            target = rt
            break

    if target is None:
        available = [
            rt.get("name") for rt in runtimes if isinstance(rt, dict)
        ]
        raise AgentCoreConfigError(
            f"runtime {runtime_name!r} not found in {path}; "
            f"available runtimes: {available}"
        )

    desired = {
        # AgentCore CLI schema uses camelCase ``customJwtAuthorizer``
        # (matches the CDK `CustomJwtAuthorizer` class name). This differs
        # from the AWS control-plane API, which uses `customJWTAuthorizer`
        # (uppercase `JWT`); the post-create `UpdateAgentRuntime` fallback
        # in `agentcore.sh` uses the API form directly via boto3.
        "customJwtAuthorizer": {
            "discoveryUrl": discovery_url,
            "allowedAudience": list(allowed_audience),
        },
    }

    # The AgentCore CLI schema gates `authorizerConfiguration` behind an
    # explicit `authorizerType: CUSTOM_JWT`; omitting it produces
    # "authorizerConfiguration is only allowed when authorizerType is
    # CUSTOM_JWT" at `agentcore deploy` time.
    desired_type = "CUSTOM_JWT"

    # Request-header allowlist — required so the SDK forwards the
    # caller's ``Authorization`` header to agent code on
    # ``context.request_headers``. See
    # https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html.
    # ``None`` means "default to [Authorization] for CUSTOM_JWT"; ``[]``
    # means "don't write the block at all" (preserves pre-existing config).
    if request_header_allowlist is None:
        request_header_allowlist = ["Authorization"]
    desired_headers = (
        {"requestHeaderAllowlist": list(request_header_allowlist)}
        if request_header_allowlist
        else None
    )

    # Idempotency: if already matches, don't rewrite the file — preserves
    # mtime and makes a second run provably a no-op.
    if (
        target.get("authorizerConfiguration") == desired
        and target.get("authorizerType") == desired_type
        and target.get("requestHeaderConfiguration") == desired_headers
    ):
        return False

    target["authorizerType"] = desired_type
    target["authorizerConfiguration"] = desired
    if desired_headers is not None:
        target["requestHeaderConfiguration"] = desired_headers
    _dump(path, doc)
    return True


def main(argv: list[str]) -> int:
    """CLI entry: ``<config> <runtime> <discovery_url> <audience...>``."""
    if len(argv) < 4:
        print(
            "usage: agentcore_config_patcher.py <config_path> <runtime_name> "
            "<discovery_url> <allowed_audience> [<allowed_audience> ...]",
            file=sys.stderr,
        )
        return 2

    config_path = argv[0]
    runtime_name = argv[1]
    discovery_url = argv[2]
    allowed_audience = list(argv[3:])

    try:
        changed = patch_authorizer_config(
            config_path, runtime_name, discovery_url, allowed_audience
        )
    except AgentCoreConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if changed:
        print(
            f"  ✓ Patched authorizerConfiguration on runtime "
            f"{runtime_name!r} in {config_path}"
        )
    else:
        print(
            f"  ✓ authorizerConfiguration on runtime {runtime_name!r} "
            f"already matches desired; skipping write"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
