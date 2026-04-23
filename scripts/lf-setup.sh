#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Lake Formation permission setup
#
# Usage:
#   lf-setup.sh [--dry-run] [--revoke] [--disable-iam-allowed-principals]
#               [--verbose] [--region R] [--stack-name S]
#
# Delegates to `scripts/lf_setup.py`, which reads the CFN stack outputs
# (AdminRoleArn / BiRoleArn / DataBucketName / GlueDatabaseName) and applies
# the LF grants defined in design.md §Components and Interfaces items 14-15.
#
# Flags:
#   --dry-run                         Print the planned grants/revokes; make no
#                                     mutating LF / IAM / Glue API calls.
#   --revoke                          Best-effort teardown: revoke every grant
#                                     this script would create. Useful before
#                                     `deploy.sh teardown`.
#   --disable-iam-allowed-principals  After granting, also revoke the default
#                                     LF `IAMAllowedPrincipals → Super` grant
#                                     on the managed tables so LF is the ONLY
#                                     authoriser. Off by default.
#   --verbose                         DEBUG-level logging.
#
# `set -euo pipefail` is inherited from `common.sh`, so any non-zero exit from
# the Python driver kills this wrapper AND the parent caller (e.g. infra.sh).
# That is intentional: the `infra` flow must not print a success banner if LF
# setup fails. See design.md §Components and Interfaces item 13.
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
source "$SCRIPT_DIR/common.sh"

# Peel off our own flags before parse_args (which only understands
# --stack-name / --region / --email / --env-name / --neptune-size).
LF_FLAGS=()
_PASSTHROUGH=()
for arg in "$@"; do
  case "$arg" in
    --dry-run|--revoke|--disable-iam-allowed-principals|--verbose)
      LF_FLAGS+=("$arg")
      ;;
    *)
      _PASSTHROUGH+=("$arg")
      ;;
  esac
done

parse_args "${_PASSTHROUGH[@]+"${_PASSTHROUGH[@]}"}"
init_aws

log "Applying Lake Formation permissions (stack=$STACK region=$REGION)"
echo "  Account: $ACCOUNT"
[[ ${#LF_FLAGS[@]} -gt 0 ]] && echo "  Flags:   ${LF_FLAGS[*]}"

# Ensure `uv` is available. CloudShell and fresh Admin EC2 sessions may not
# have it on PATH yet; install it on demand (same pattern as agentcore.sh).
if ! command -v uv &>/dev/null; then
  [[ -x "$HOME/.local/bin/uv" ]] && export PATH="$HOME/.local/bin:$PATH"
fi
if ! command -v uv &>/dev/null; then
  log "uv not found — installing to \$HOME/.local/bin"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

if command -v uv &>/dev/null; then
  # `uv run` resolves the project-local venv declared in pyproject.toml.
  # `--with boto3` is a belt-and-braces fallback for environments where
  # the project hasn't been `uv sync`ed yet (e.g. CloudShell on a fresh
  # `deploy.sh infra`).
  exec uv run --with boto3 python "$PROJECT_DIR/scripts/lf_setup.py" \
    --stack-name "$STACK" \
    --region "$REGION" \
    ${LF_FLAGS[@]+"${LF_FLAGS[@]}"}
else
  # Last-resort fallback: system python3 + pip-installed boto3. Happens
  # only if the uv installer above failed (no network, etc.).
  log "uv install failed — falling back to python3 + pip-installed boto3"
  python3 -m pip install --quiet --user boto3 >/dev/null 2>&1 || true
  exec python3 "$PROJECT_DIR/scripts/lf_setup.py" \
    --stack-name "$STACK" \
    --region "$REGION" \
    ${LF_FLAGS[@]+"${LF_FLAGS[@]}"}
fi
