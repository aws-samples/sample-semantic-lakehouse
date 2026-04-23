#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Rebuild API + frontend (no CF changes)
#
# Usage:
#   update.sh <project.zip> [--region R] [--stack-name S]
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

parse_args "$@"
init_aws

extract_zip "update"
echo "  Account: $ACCOUNT | Region: $REGION | Stack: $STACK"
build_api
restart_ecs
build_frontend
invalidate_cf

# Refresh the bootstrap zip so the Admin EC2 can pick up agent/script changes
log "Refreshing bootstrap zip on S3"
DATA_BUCKET=$(get DataBucketName)
aws s3 cp "$ZIP" "s3://${DATA_BUCKET}/bootstrap/project.zip" --region "$REGION" --quiet
ok "Updated s3://${DATA_BUCKET}/bootstrap/project.zip"

echo -e "\n\033[1;32m  Update complete! → $(get CloudFrontURL)\033[0m\n"
