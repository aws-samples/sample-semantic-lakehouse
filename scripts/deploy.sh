#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Unified deploy script
#
# Usage:
#   deploy.sh infra      <project.zip> [--email EMAIL] [--region R] [--stack-name S]
#   deploy.sh update     <project.zip> [--region R] [--stack-name S]
#   deploy.sh agentcore [TARGET]       [--region R] [--stack-name S]
#   deploy.sh bind                    [--region R] [--stack-name S]
#   deploy.sh lf-setup                [--dry-run] [--revoke]
#                                     [--disable-iam-allowed-principals]
#                                     [--region R] [--stack-name S]
#   deploy.sh teardown                [--region R] [--stack-name S]
#
# Subcommands:
#   infra      Full infrastructure deploy (CF stack + build + data + frontend)
#   update     Rebuild API image + frontend and redeploy (no CF changes)
#   agentcore  Set up AgentCore Gateway + MCP servers + agents (TARGET: all|athenamcp|neptunemcp|unified|ontology|gateway)
#   bind       Register gateway targets + wire Fargate env vars
#   lf-setup   Apply Lake Formation grants for the admin/BI personas via boto3
#              (idempotent; auto-invoked from `infra` after CFN settles)
#   teardown   Delete the stack and clean up
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUBCOMMAND="${1:-help}"
shift || true

# ---------------------------------------------------------------------------
# Fail fast if the caller didn't pass a real zip file to subcommands that
# need one. Doing this in deploy.sh (before exec) avoids spinning up a
# virtualenv, installing pip packages, or making AWS calls just to then
# bail out inside extract_zip.
# ---------------------------------------------------------------------------
require_zip() {
  local subcmd="$1"; shift
  local zip=""
  for arg in "$@"; do
    if [[ "$arg" == *.zip ]]; then zip="$arg"; break; fi
  done
  if [[ -z "$zip" ]]; then
    echo -e "\033[1;31m✗ deploy.sh $subcmd: missing <project.zip>\033[0m" >&2
    echo "  Usage: deploy.sh $subcmd <project.zip> [flags...]" >&2
    exit 1
  fi
  if [[ ! -f "$zip" ]]; then
    echo -e "\033[1;31m✗ deploy.sh $subcmd: zip file not found: $zip\033[0m" >&2
    echo "  Create it from the project root, for example:" >&2
    echo "    zip -r project.zip . -x '.venv/*' 'node_modules/*' '.git/*' '__pycache__/*' \\" >&2
    echo "      '*.pyc' 'frontend/dist/*' 'frontend/node_modules/*' 'scripts/output/*' \\" >&2
    echo "      'agentcore/*' 'agentcore-deploy-logs/*'" >&2
    exit 1
  fi
  # Also check it's a *real* zip, not an empty/truncated file.
  if ! unzip -tq "$zip" > /dev/null 2>&1; then
    echo -e "\033[1;31m✗ deploy.sh $subcmd: $zip is not a valid zip archive\033[0m" >&2
    exit 1
  fi
}

case "$SUBCOMMAND" in
  infra)      require_zip infra "$@";    exec bash "$SCRIPT_DIR/infra.sh" "$@" ;;
  update)     require_zip update "$@";   exec bash "$SCRIPT_DIR/update.sh" "$@" ;;
  agentcore)  exec bash "$SCRIPT_DIR/agentcore.sh" "$@" ;;
  bind)       exec bash "$SCRIPT_DIR/bind.sh" "$@" ;;
  lf-setup)   exec bash "$SCRIPT_DIR/lf-setup.sh" "$@" ;;
  teardown)
    source "$SCRIPT_DIR/common.sh"
    parse_args "$@"
    init_aws
    echo -e "\033[1;31mThis will delete stack '$STACK' in $REGION.\033[0m"
    read -p "Are you sure? (y/N) " -n 1 -r; echo
    [[ $REPLY =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }
    BUCKET="${ENV}-frontend-${ACCOUNT}-${REGION}"
    aws s3 rm "s3://${BUCKET}" --recursive --region "$REGION" 2>/dev/null || true
    ECR_REPO="${ENV}-semantic-lakehouse-api"
    aws ecr batch-delete-image --repository-name "$ECR_REPO" --image-ids imageTag=latest --region "$REGION" 2>/dev/null || true
    aws cloudformation delete-stack --stack-name "$STACK" --region "$REGION"
    echo "Waiting for deletion..."
    aws cloudformation wait stack-delete-complete --stack-name "$STACK" --region "$REGION"
    echo -e "\033[1;32mStack deleted.\033[0m"
    ;;
  *)
    echo "Semantic Lakehouse Demo — Deploy Script"
    echo ""
    echo "Usage:"
    echo "  deploy.sh infra      <project.zip> [--email EMAIL] [--region R] [--stack-name S]"
    echo "  deploy.sh update     <project.zip> [--region R] [--stack-name S]"
    echo "  deploy.sh agentcore [TARGET]       [--region R] [--stack-name S]"
    echo "  deploy.sh bind                    [--region R] [--stack-name S]"
    echo "  deploy.sh lf-setup                [--dry-run] [--revoke]"
    echo "                                     [--disable-iam-allowed-principals]"
    echo "                                     [--region R] [--stack-name S]"
    echo "  deploy.sh teardown                [--region R] [--stack-name S]"
    echo ""
    echo "Subcommands:"
    echo "  infra      Full deploy: CF stack + Docker + data + frontend"
    echo "  update     Rebuild API + frontend, push, invalidate cache"
    echo "  agentcore  Deploy AgentCore Gateway + MCP servers + agents (TARGET: all|athenamcp|neptunemcp|unified|ontology|gateway)"
    echo "  bind       Register targets on gateway + wire Fargate env vars"
    echo "  lf-setup   Apply Lake Formation grants for admin/BI personas (boto3, idempotent)"
    echo "  teardown   Delete the stack and clean up"
    ;;
esac
