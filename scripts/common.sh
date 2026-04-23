#!/usr/bin/env bash
# =============================================================================
# Shared helpers and argument parsing for deploy scripts
# =============================================================================
set -euo pipefail

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
STEP=0
DEPLOY_START=$(date +%s)
log()  { STEP=$((STEP+1)); echo -e "\n\033[1;34m[$STEP] $*\033[0m"; }
ok()   { echo -e "\033[1;32m  ✓ $*\033[0m"; }
warn() { echo -e "\033[1;33m  ⚠ $*\033[0m"; }
fail() { echo -e "\033[1;31m  ✗ $*\033[0m"; exit 1; }
elapsed() { local now=$(date +%s); echo "$(( (now - DEPLOY_START) / 60 ))m$(( (now - DEPLOY_START) % 60 ))s"; }
banner() {
  echo ""
  echo "============================================================"
  echo -e "\033[1;36m  Semantic Lakehouse Demo — $1\033[0m"
  echo "============================================================"
  echo "  Account: $ACCOUNT | Region: $REGION | Stack: $STACK"
  echo "  Started: $(date '+%H:%M:%S')"
  echo ""
}

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
STACK="${STACK_NAME:-semantic-lakehouse-demo}"
REGION="${AWS_REGION:-us-east-1}"
ENV="${ENV_NAME:-demo}"
DEMO_EMAIL=""
NEPTUNE_SIZE="db.t3.medium"
ZIP=""

# ---------------------------------------------------------------------------
# Parse args
# ---------------------------------------------------------------------------
parse_args() {
  local args_arr=()
  for arg in "$@"; do
    if [[ -z "$ZIP" && "$arg" == *.zip ]]; then ZIP="$arg"
    else args_arr+=("$arg"); fi
  done
  set -- "${args_arr[@]+"${args_arr[@]}"}"
  while [[ $# -gt 0 ]]; do
    case $1 in
      --stack-name)   STACK="$2"; shift 2 ;;
      --region)       REGION="$2"; shift 2 ;;
      --email)        DEMO_EMAIL="$2"; shift 2 ;;
      --env-name)     ENV="$2"; shift 2 ;;
      --neptune-size) NEPTUNE_SIZE="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
}

# ---------------------------------------------------------------------------
# AWS helpers
# ---------------------------------------------------------------------------
init_aws() {
  ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
}

get() {
  aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey==\`$1\`].OutputValue" --output text
}

# ---------------------------------------------------------------------------
# Ensure Python 3.11 is available (CloudShell ships with 3.9)
# ---------------------------------------------------------------------------
ensure_python311() {
  if command -v python3.11 &>/dev/null && python3.11 -c "import boto3" 2>/dev/null; then return; fi
  log "Installing Python 3.11 (required by AgentCore CLI)"
  if ! command -v python3.11 &>/dev/null; then
    if command -v dnf &>/dev/null; then
      sudo dnf install -y python3.11 python3.11-pip 2>/dev/null || true
      sudo dnf clean all 2>/dev/null && sudo rm -rf /var/cache/dnf 2>/dev/null || true
    elif command -v yum &>/dev/null; then
      sudo yum install -y python3.11 python3.11-pip 2>/dev/null || true
      sudo yum clean all 2>/dev/null && sudo rm -rf /var/cache/yum 2>/dev/null || true
    elif command -v apt-get &>/dev/null; then
      sudo apt-get update -qq && sudo apt-get install -y python3.11 python3.11-venv 2>/dev/null || true
      sudo apt-get clean 2>/dev/null || true
    fi
    command -v python3.11 &>/dev/null || fail "Could not install Python 3.11. Install it manually."
  fi
  python3.11 -m pip install --quiet boto3
  python3.11 -m pip cache purge 2>/dev/null || true
  ok "Python 3.11 + boto3 installed"
}

# ---------------------------------------------------------------------------
# Extract zip (shared by infra + update)
# ---------------------------------------------------------------------------
extract_zip() {
  local subcmd="${1:-}"
  [[ -n "$ZIP" && -f "$ZIP" ]] || fail "Zip file required. Usage: deploy.sh $subcmd <project.zip>"
  # Resolve to absolute path *before* we cd into the extracted project dir,
  # so later steps (e.g. update.sh uploading the bootstrap zip to S3) can
  # still find the original file.
  ZIP="$(cd "$(dirname "$ZIP")" && pwd)/$(basename "$ZIP")"
  WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
  unzip -q "$ZIP" -d "$WORK"
  if [[ -f "$WORK/infra/template.yaml" ]]; then PROJECT="$WORK"
  else PROJECT=$(find "$WORK" -maxdepth 2 -name "template.yaml" -path "*/infra/*" -exec dirname {} \; | head -1 | sed 's|/infra$||')
  fi
  [[ -n "$PROJECT" ]] || fail "Could not find infra/template.yaml in zip"
  cd "$PROJECT"
}

# ---------------------------------------------------------------------------
# Build + push API image
# ---------------------------------------------------------------------------
build_api() {
  log "Building and pushing API Docker image"
  ECR=$(get ECRRepositoryUri)
  aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ECR%%/*}" 2>/dev/null
  docker build -t api -f api/Dockerfile . --quiet
  docker tag api:latest "${ECR}:latest"
  docker push "${ECR}:latest" --quiet
  ok "Pushed ${ECR}:latest"
}

# ---------------------------------------------------------------------------
# Restart ECS
# ---------------------------------------------------------------------------
restart_ecs() {
  log "Restarting ECS service"
  # Patch the task definition to point at the freshly-pushed ECR image.
  # When the CFN stack was created without SourceRepoUrl or ContainerImageUri,
  # the task def points at a nginx placeholder. Register a new revision with
  # the real image so `update-service` actually runs the API.
  ECR=$(get ECRRepositoryUri)
  CURRENT_TD=$(aws ecs describe-services \
    --cluster "${ENV}-cluster" --services "${ENV}-api-service" \
    --region "$REGION" --query 'services[0].taskDefinition' --output text)
  aws ecs describe-task-definition \
    --task-definition "$CURRENT_TD" --region "$REGION" \
    --query 'taskDefinition' > /tmp/td.json
  # Strip read-only fields and patch image
  NEW_TD=$(python3 -c "
import json, sys
td = json.load(open('/tmp/td.json'))
for c in td.get('containerDefinitions', []):
    if c.get('name') == 'api':
        c['image'] = '${ECR}:latest'
for k in ('taskDefinitionArn','revision','status','requiresAttributes',
         'compatibilities','registeredAt','registeredBy'):
    td.pop(k, None)
print(json.dumps(td))
")
  echo "$NEW_TD" > /tmp/td-new.json
  NEW_TD_ARN=$(aws ecs register-task-definition \
    --cli-input-json "file:///tmp/td-new.json" --region "$REGION" \
    --query 'taskDefinition.taskDefinitionArn' --output text)
  aws ecs update-service --cluster "${ENV}-cluster" --service "${ENV}-api-service" \
    --task-definition "$NEW_TD_ARN" \
    --desired-count 1 --force-new-deployment --region "$REGION" --output text > /dev/null 2>&1 || true
  rm -f /tmp/td.json /tmp/td-new.json
  ok "ECS service updated to $NEW_TD_ARN"
}

# ---------------------------------------------------------------------------
# Build + deploy frontend
# ---------------------------------------------------------------------------
build_frontend() {
  log "Building and deploying frontend"
  cd frontend
  cat > .env.production << EOF
VITE_API_URL=/api
VITE_COGNITO_USER_POOL_ID=$(get CognitoUserPoolId)
VITE_COGNITO_APP_CLIENT_ID=$(get CognitoAppClientId)
VITE_COGNITO_DOMAIN=$(get CognitoDomain)
VITE_COGNITO_REDIRECT_URI=$(get CloudFrontURL)
EOF
  npm ci --silent 2>/dev/null
  npm run build
  BUCKET="${ENV}-frontend-${ACCOUNT}-${REGION}"
  aws s3 sync dist/ "s3://${BUCKET}/" --delete --region "$REGION" --quiet
  ok "Frontend deployed to s3://${BUCKET}"
  cd ..
}

# ---------------------------------------------------------------------------
# Invalidate CloudFront
# ---------------------------------------------------------------------------
invalidate_cf() {
  log "Invalidating CloudFront cache"
  CF_DOMAIN=$(get CloudFrontURL | sed 's|https://||')
  DIST=$(aws cloudfront list-distributions \
    --query "DistributionList.Items[?DomainName==\`${CF_DOMAIN}\`].Id" --output text 2>/dev/null || echo "")
  if [[ -n "$DIST" && "$DIST" != "None" ]]; then
    aws cloudfront create-invalidation --distribution-id "$DIST" --paths "/*" > /dev/null 2>&1
    ok "Cache invalidated"
  else echo "  Skipping (will expire naturally)"; fi
}
