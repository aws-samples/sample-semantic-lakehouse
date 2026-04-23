"""Tests for ``scripts.agentcore_config_patcher``.

Covers the contract declared in the module docstring:

* An existing config has ``authorizerConfiguration`` added under the
  named runtime.
* Running the patcher twice with identical args is a no-op — no second
  write, same file contents.
* Re-running with different parameters rewrites the file.
* Non-target runtimes are left untouched.
* An unknown runtime name raises :class:`AgentCoreConfigError`.
* A missing config file raises with a "not found" message.
* A malformed JSON config raises with a "failed to parse" message.

Validates: Requirement 6.1
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Same repo-root shim used elsewhere in ``scripts/tests/`` so the file is
# also runnable standalone.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:  # pragma: no cover - defensive
    sys.path.insert(0, str(REPO_ROOT))

from scripts.agentcore_config_patcher import (  # noqa: E402
    AgentCoreConfigError,
    patch_authorizer_config,
)


def _base_config() -> dict:
    return {
        "runtimes": [
            {"name": "UnifiedAgent", "envVars": []},
            {"name": "OtherAgent", "envVars": [{"name": "FOO", "value": "bar"}]},
        ],
    }


DISCOVERY = (
    "https://cognito-idp.us-east-1.amazonaws.com/"
    "us-east-1_TESTPOOL/.well-known/openid-configuration"
)


def test_adds_authorizer_config_to_named_runtime(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    changed = patch_authorizer_config(
        config,
        runtime_name="UnifiedAgent",
        discovery_url=DISCOVERY,
        allowed_audience=["web-client-id"],
    )

    assert changed is True
    result = json.loads(config.read_text())
    unified = next(
        rt for rt in result["runtimes"] if rt["name"] == "UnifiedAgent"
    )
    # The AgentCore CLI schema gates `authorizerConfiguration` behind an
    # explicit `authorizerType: CUSTOM_JWT` — both fields must land. The
    # key is `customJwtAuthorizer` (CLI/CDK camelCase), NOT
    # `customJWTAuthorizer` (AWS control-plane API casing).
    assert unified["authorizerType"] == "CUSTOM_JWT"
    assert unified["authorizerConfiguration"] == {
        "customJwtAuthorizer": {
            "discoveryUrl": DISCOVERY,
            "allowedAudience": ["web-client-id"],
        },
    }
    # The request-header allowlist must include Authorization so the
    # SDK forwards the caller's JWT to agent code; without this, the
    # agent sees an empty ``context.request_headers`` dict.
    assert unified["requestHeaderConfiguration"] == {
        "requestHeaderAllowlist": ["Authorization"],
    }


def test_custom_request_header_allowlist_honoured(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    patch_authorizer_config(
        config,
        "UnifiedAgent",
        DISCOVERY,
        ["web-client-id"],
        request_header_allowlist=[
            "Authorization",
            "X-Amzn-Bedrock-AgentCore-Runtime-Custom-TraceId",
        ],
    )
    result = json.loads(config.read_text())
    unified = next(
        rt for rt in result["runtimes"] if rt["name"] == "UnifiedAgent"
    )
    assert unified["requestHeaderConfiguration"]["requestHeaderAllowlist"] == [
        "Authorization",
        "X-Amzn-Bedrock-AgentCore-Runtime-Custom-TraceId",
    ]


def test_empty_request_header_allowlist_skips_block(tmp_path: Path) -> None:
    """Passing ``[]`` means "don't write the block" — useful for callers
    that want to manage the allowlist out-of-band."""
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    patch_authorizer_config(
        config,
        "UnifiedAgent",
        DISCOVERY,
        ["web-client-id"],
        request_header_allowlist=[],
    )
    result = json.loads(config.read_text())
    unified = next(
        rt for rt in result["runtimes"] if rt["name"] == "UnifiedAgent"
    )
    assert "requestHeaderConfiguration" not in unified


def test_other_runtimes_are_left_untouched(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    patch_authorizer_config(
        config, "UnifiedAgent", DISCOVERY, ["web-client-id"]
    )
    result = json.loads(config.read_text())

    other = next(rt for rt in result["runtimes"] if rt["name"] == "OtherAgent")
    assert "authorizerConfiguration" not in other
    assert "authorizerType" not in other
    # And the pre-existing envVars survived.
    assert other["envVars"] == [{"name": "FOO", "value": "bar"}]


def test_second_call_is_idempotent_no_write(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    patch_authorizer_config(
        config, "UnifiedAgent", DISCOVERY, ["web-client-id"]
    )
    snapshot = config.read_text()

    changed = patch_authorizer_config(
        config, "UnifiedAgent", DISCOVERY, ["web-client-id"]
    )

    assert changed is False
    assert config.read_text() == snapshot


def test_different_params_trigger_rewrite(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    patch_authorizer_config(
        config, "UnifiedAgent", DISCOVERY, ["client-a"]
    )
    changed = patch_authorizer_config(
        config, "UnifiedAgent", DISCOVERY, ["client-b"]
    )

    assert changed is True
    result = json.loads(config.read_text())
    unified = next(
        rt for rt in result["runtimes"] if rt["name"] == "UnifiedAgent"
    )
    assert unified["authorizerConfiguration"]["customJwtAuthorizer"][
        "allowedAudience"
    ] == ["client-b"]


def test_unknown_runtime_raises(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps(_base_config()))

    with pytest.raises(AgentCoreConfigError, match="NonExistent"):
        patch_authorizer_config(
            config, "NonExistent", DISCOVERY, ["web-client-id"]
        )

    # File must not have been touched.
    result = json.loads(config.read_text())
    for rt in result["runtimes"]:
        assert "authorizerConfiguration" not in rt


def test_missing_config_raises(tmp_path: Path) -> None:
    with pytest.raises(AgentCoreConfigError, match="not found"):
        patch_authorizer_config(
            tmp_path / "nonexistent.json",
            "UnifiedAgent",
            DISCOVERY,
            ["web-client-id"],
        )


def test_malformed_json_raises(tmp_path: Path) -> None:
    config = tmp_path / "broken.json"
    config.write_text("not valid json {")

    with pytest.raises(AgentCoreConfigError, match="failed to parse"):
        patch_authorizer_config(
            config, "UnifiedAgent", DISCOVERY, ["web-client-id"]
        )


def test_empty_runtimes_list_raises(tmp_path: Path) -> None:
    config = tmp_path / "agentcore.json"
    config.write_text(json.dumps({"runtimes": []}))

    with pytest.raises(AgentCoreConfigError, match="UnifiedAgent"):
        patch_authorizer_config(
            config, "UnifiedAgent", DISCOVERY, ["web-client-id"]
        )
