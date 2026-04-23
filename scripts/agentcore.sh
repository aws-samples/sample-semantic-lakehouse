#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Deploy AgentCore Gateway, MCP servers & agents
#
# Usage:
#   agentcore.sh [TARGET] [--region R] [--stack-name S]
#
# Targets:
#   all            Deploy gateway + all MCP servers + all agents (default)
#   athenamcp      Deploy only Athena MCP server
#   neptunemcp     Deploy only Neptune MCP server
#   unified        Deploy only Unified Agent
#   ontology       Deploy only Ontology Builder Agent
#   gateway        Create/ensure gateway only
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
source "$SCRIPT_DIR/common.sh"

# ---------------------------------------------------------------------------
# Preserve agentcore deploy logs on exit (even on failure before cleanup).
# The `agentcore` CLI writes to `./agentcore/.cli/logs/deploy/*.log` relative
# to its CWD — which is a short-lived mktemp dir. Copy anything we find into
# $PROJECT_DIR/agentcore-deploy-logs/ so failures are easy to diagnose.
# ---------------------------------------------------------------------------
LOG_ARCHIVE_DIR="$PROJECT_DIR/agentcore-deploy-logs"
mkdir -p "$LOG_ARCHIVE_DIR"
_preserve_agentcore_logs() {
  local rc=$?
  # Look in the common temp dirs the script cd's into
  for d in /tmp/tmp.*/*/agentcore/.cli/logs/deploy /tmp/tmp.*/agentcore/.cli/logs/deploy; do
    [[ -d "$d" ]] || continue
    cp -f "$d"/*.log "$LOG_ARCHIVE_DIR/" 2>/dev/null || true
  done
  if [[ $rc -ne 0 ]]; then
    echo -e "\n\033[1;33m  ⚠ Deploy failed. Preserved agentcore logs in: $LOG_ARCHIVE_DIR\033[0m"
    ls -lt "$LOG_ARCHIVE_DIR" 2>/dev/null | head -5
  fi
  return $rc
}
trap _preserve_agentcore_logs EXIT

# Extract target (first non-flag argument) before parse_args consumes everything
TARGET="all"
_ARGS=()
for arg in "$@"; do
  case "$arg" in
    all|athenamcp|neptunemcp|unified|ontology|gateway)
      TARGET="$arg" ;;
    *) _ARGS+=("$arg") ;;
  esac
done
parse_args "${_ARGS[@]+"${_ARGS[@]}"}"
init_aws

ensure_python311
echo "  Account: $ACCOUNT | Region: $REGION | Stack: $STACK"
echo "  Target:  $TARGET"
GATEWAY_ROLE=$(get AgentCoreGatewayRoleArn)
COGNITO_POOL_ID=$(get CognitoUserPoolId)
# End-user web client (Cognito user pool client used by the React SPA).
# Used as the `allowedAudience` on the Unified Agent runtime's CUSTOM_JWT
# Inbound Auth authorizer — NOT the M2M gateway client below.
COGNITO_APP_CLIENT_ID=$(get CognitoAppClientId)
GW_M2M_CLIENT_ID=$(get CognitoGatewayClientId)
GW_TOKEN_EP=$(get CognitoGatewayTokenEndpoint)
GW_OAUTH_SCOPE=$(get CognitoGatewayScope)
NEPTUNE_ENDPOINT=$(get NeptuneEndpoint)
GLUE_DB=$(get GlueDatabaseName)
PRIVATE_SUBNET_A=$(get PrivateSubnetAId)
PRIVATE_SUBNET_B=$(get PrivateSubnetBId)
AGENTCORE_SG=$(get AgentCoreSecurityGroupId)
AGENT_ROLE=$(get AgentCoreRuntimeAgentRoleArn)

# Lake Formation identity propagation — Unified Agent needs these to exchange
# the inbound JWT for STS creds via the Cognito Identity Pool (design §8).
IDENTITY_POOL_ID=$(get IdentityPoolId)
ADMIN_ROLE_ARN=$(get AdminRoleArn)
BI_ROLE_ARN=$(get BiRoleArn)

# Fetch the M2M client secret from Cognito
GW_CLIENT_SECRET=$(aws cognito-idp describe-user-pool-client \
  --user-pool-id "$COGNITO_POOL_ID" \
  --client-id "$GW_M2M_CLIENT_ID" \
  --region "$REGION" \
  --query 'UserPoolClient.ClientSecret' --output text)

# ---------------------------------------------------------------------------
# Write aws-targets.json so `agentcore deploy -y` knows account + region
# ---------------------------------------------------------------------------
write_aws_targets() {
  local project_dir="$1"
  cat > "$project_dir/agentcore/aws-targets.json" << EOF
[{"name": "default", "account": "$ACCOUNT", "region": "$REGION"}]
EOF
}

# ---------------------------------------------------------------------------
# Inject envVars into a runtime's spec in agentcore/agentcore.json
# so they're baked into the AgentCore Runtime at create time.
#
# Usage: inject_envvars <project_dir> <runtime_name> KEY=VAL KEY=VAL ...
#
# The file is named `agentcore.json` in current CLI versions (0.8.x). The
# runtime entry has an `envVars: [{name, value}]` list per the project schema.
# ---------------------------------------------------------------------------
inject_envvars() {
  local project_dir="$1"; shift
  local runtime_name="$1"; shift
  local config="$project_dir/agentcore/agentcore.json"
  if [[ ! -f "$config" ]]; then
    # Fall back to older YAML filename if a future CLI version changes back.
    local yaml_config="$project_dir/agentcore/agentcore-project.yaml"
    if [[ -f "$yaml_config" ]]; then
      config="$yaml_config"
    else
      warn "No config at $config; skipping envVar injection"
      return
    fi
  fi
  python3.11 - "$config" "$runtime_name" "$@" << 'PYEOF'
import sys, json, os

config_path, runtime_name, *pairs = sys.argv[1:]
is_yaml = config_path.endswith((".yaml", ".yml"))

def load(path):
    with open(path) as f:
        if is_yaml:
            import yaml
            return yaml.safe_load(f)
        return json.load(f)

def dump(path, doc):
    with open(path, "w") as f:
        if is_yaml:
            import yaml
            yaml.safe_dump(doc, f, sort_keys=False)
        else:
            json.dump(doc, f, indent=2)

doc = load(config_path)
runtimes = doc.get("runtimes", []) or []
updated = False
for rt in runtimes:
    if rt.get("name") == runtime_name:
        ev = rt.get("envVars", []) or []
        existing = {e.get("name"): i for i, e in enumerate(ev)}
        for p in pairs:
            if "=" not in p:
                continue
            k, v = p.split("=", 1)
            if not v:
                continue
            if k in existing:
                ev[existing[k]] = {"name": k, "value": v}
            else:
                ev.append({"name": k, "value": v})
                existing[k] = len(ev) - 1
        rt["envVars"] = ev
        updated = True
        break

if not updated:
    names = [rt.get("name") for rt in runtimes]
    print(f"  ⚠ Runtime {runtime_name!r} not found in {config_path}; available: {names}")
    sys.exit(0)

dump(config_path, doc)
print(f"  ✓ Injected env vars into runtime {runtime_name}: {[p.split('=',1)[0] for p in pairs]}")
PYEOF
}

# ---------------------------------------------------------------------------
# Install tools
# ---------------------------------------------------------------------------
install_tools() {
  log "Installing AgentCore tools"
  # Ensure devDependencies install in scaffolded CDK/TypeScript projects.
  # On some EC2/CloudShell hosts NODE_ENV=production or npm's omit=dev causes
  # npm to skip devDeps (typescript, aws-cdk) that the agentcore CLI needs to
  # build its generated CDK app — surfacing as `tsc: command not found`.
  unset NODE_ENV
  unset npm_config_production
  unset npm_config_omit
  export npm_config_include=dev
  npm install --prefix "$PROJECT_DIR" --include=dev @aws/agentcore 2>&1
  AGENTCORE="$PROJECT_DIR/node_modules/.bin/agentcore"
  [[ -x "$AGENTCORE" ]] || fail "agentcore CLI not found after local install"
  # Provide a global tsc + cdk as a belt-and-braces fallback so the CLI's
  # generated CDK app can always build even if its local devDeps are missing.
  # Force TypeScript 5.x — the CLI's scaffolded tsconfig.json uses
  # `moduleResolution: "node10"` which TS 6+ rejects (TS5107).
  # Some AMIs ship an older `/usr/bin/tsc` (TS 6.x) that takes precedence; we
  # install TS 5.x via npm global and prepend its bin dir to PATH to win.
  #
  # When we're not root (e.g. Session Manager lands as ssm-user), the default
  # npm global prefix is system-owned (/usr/lib/nodejs*/lib/node_modules) and
  # `npm install -g` fails with EACCES. Detect that case and switch the
  # global prefix to a per-user dir so the install still succeeds.
  if [[ "$EUID" -ne 0 ]]; then
    export NPM_USER_PREFIX="${HOME}/.npm-global"
    mkdir -p "$NPM_USER_PREFIX/bin" "$NPM_USER_PREFIX/lib"
    npm config set prefix "$NPM_USER_PREFIX"
    export PATH="$NPM_USER_PREFIX/bin:$PATH"
    NPM_GLOBAL_BIN="$NPM_USER_PREFIX/bin"
    warn "Not running as root — using per-user npm prefix: $NPM_USER_PREFIX. For the supported flow run 'sudo -i' first."
  else
    NPM_GLOBAL_BIN="$(npm bin -g 2>/dev/null || npm config get prefix)/bin"
    # Fallback path resolution if `npm bin -g` is unavailable on newer npm
    [[ "$NPM_GLOBAL_BIN" == */bin/bin ]] && NPM_GLOBAL_BIN="${NPM_GLOBAL_BIN%/bin}"
  fi
  npm install -g typescript@5.9.3 aws-cdk 2>&1 || warn "npm install -g typescript/aws-cdk failed; cdk bootstrap may fail later"
  export PATH="$NPM_GLOBAL_BIN:$PATH"
  # Verify we got a TS 5.x on PATH
  if command -v tsc &>/dev/null; then
    TSC_VER=$(tsc --version 2>/dev/null | awk '{print $2}')
    echo "  tsc: $(command -v tsc) — version $TSC_VER"
  fi
  if ! command -v uv &>/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  git config --global user.name 2>/dev/null || git config --global user.name "CloudShell User"
  git config --global user.email 2>/dev/null || git config --global user.email "cloudshell@example.com"
  rm -rf /tmp/tmp.* 2>/dev/null || true
  ok "Tools installed"
}

# ---------------------------------------------------------------------------
# Bootstrap CDK for the current account/region.
#
# The agentcore CLI builds a CDK app during deploy and requires the target
# environment to be bootstrapped. CDK's default bootstrap tries to create a
# customer-managed KMS key; on minimally-privileged admin roles the call to
# `kms:CreateKey` fails and the whole deploy aborts. We bootstrap with
# `--bootstrap-kms-key-id AWS_MANAGED_KEY` to use the AWS-managed `aws/s3` key
# instead, avoiding the need for kms:CreateKey permission.
#
# Idempotent: if CDKToolkit stack is already CREATE_COMPLETE we skip. If it
# exists in ROLLBACK_COMPLETE (from a previous failed bootstrap) we delete it
# first so the new bootstrap can succeed.
# ---------------------------------------------------------------------------
bootstrap_cdk() {
  log "Bootstrapping CDK (AWS-managed KMS key)"
  local stack_status
  stack_status=$(aws cloudformation describe-stacks \
    --stack-name CDKToolkit --region "$REGION" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo "NONE")

  if [[ "$stack_status" == "CREATE_COMPLETE" || "$stack_status" == "UPDATE_COMPLETE" ]]; then
    ok "CDK already bootstrapped in $REGION ($stack_status)"
    return
  fi

  if [[ "$stack_status" == "ROLLBACK_COMPLETE" || "$stack_status" == "CREATE_FAILED" ]]; then
    warn "CDKToolkit stack is in $stack_status; deleting before re-bootstrap"
    aws cloudformation delete-stack --stack-name CDKToolkit --region "$REGION"
    aws cloudformation wait stack-delete-complete --stack-name CDKToolkit --region "$REGION" \
      2>/dev/null || true
  fi

  # Ensure cdk is on PATH (npm-global). install_tools already installed typescript
  # and aws-cdk when tsc was missing; make sure cdk is available either way.
  if ! command -v cdk &>/dev/null; then
    npm install -g aws-cdk 2>&1 || true
  fi
  if ! command -v cdk &>/dev/null; then
    fail "cdk CLI not found; install with: npm install -g aws-cdk"
  fi

  cdk bootstrap "aws://${ACCOUNT}/${REGION}" \
    --bootstrap-kms-key-id AWS_MANAGED_KEY \
    --region "$REGION" 2>&1
  ok "CDK bootstrapped in $REGION with AWS-managed KMS key"
}

# ---------------------------------------------------------------------------
# Resolve the Bedrock inference-profile ID for the deploy region.
#
# Claude Sonnet 4 (like most current Claude models) is available only via
# cross-region inference profiles, not as a bare foundation model ID.  The
# correct profile prefix is region-dependent, so we map $REGION to the right
# profile here and pass the result to the Unified Agent via BEDROCK_MODEL_ID.
#
# Mappings per https://docs.aws.amazon.com/bedrock/latest/userguide/inference-profiles-support.html
# (checked 2026-04):
#   us-*       → us.anthropic.claude-sonnet-4-20250514-v1:0
#   eu-*       → eu.anthropic.claude-sonnet-4-20250514-v1:0
#   ap-*       → apac.anthropic.claude-sonnet-4-20250514-v1:0
# Unknown regions fall back to `global.*`, which routes to any supported
# commercial region (higher latency but always works).
#
# Callers can override with `BEDROCK_MODEL_ID=...` in the shell environment
# before running deploy.sh agentcore; that wins over the region mapping.
#
# Usage: MODEL_ID=$(resolve_bedrock_model_id)
# ---------------------------------------------------------------------------
resolve_bedrock_model_id() {
  if [[ -n "${BEDROCK_MODEL_ID:-}" ]]; then
    echo "$BEDROCK_MODEL_ID"
    return
  fi
  local model_base="anthropic.claude-sonnet-4-20250514-v1:0"
  local prefix
  case "$REGION" in
    us-*)  prefix="us." ;;
    eu-*)  prefix="eu." ;;
    ap-*)  prefix="apac." ;;
    *)
      warn "Unrecognised region '$REGION' for Bedrock inference profile; falling back to global.*"
      prefix="global."
      ;;
  esac
  echo "${prefix}${model_base}"
}

# ---------------------------------------------------------------------------
# Attach Glue/Neptune/Bedrock permissions to the auto-created agent role.
# `agentcore create --defaults` generates a minimal execution role per agent;
# we discover it by name and attach inline policies so the agent can actually
# reach the data plane (Glue Catalog, Neptune, Bedrock foundation models).
#
# Usage: attach_agent_role_policies <AgentName> <policy-set>
#   policy-set: "ontology" (Glue read + Neptune write) or "unified"
#               (Neptune read + Athena + Bedrock + Gateway invoke)
# ---------------------------------------------------------------------------
attach_agent_role_policies() {
  local agent_name="$1"
  local policy_set="$2"
  log "Attaching IAM policies to $agent_name runtime role (set=$policy_set)"

  # Discover Neptune cluster resource ID. Try four sources in order:
  # 0. CFN stack output (preferred — no control-plane IAM needed)
  # 1. `<env>-neptune` cluster identifier
  # 2. NeptuneEndpoint prefix match
  # 3. List all clusters, match by endpoint
  local nep_cluster_id=""
  echo "  Looking up Neptune cluster (env=$ENV region=$REGION endpoint=$NEPTUNE_ENDPOINT)"

  # 0. stack-output lookup (added to infra/template.yaml as
  # NeptuneClusterResourceId). `get` is silent on missing outputs and
  # returns an empty string, so this falls through to the describe calls
  # if the output isn't present (older stacks pre-dating the output).
  nep_cluster_id=$(get NeptuneClusterResourceId 2>/dev/null || true)
  [[ "$nep_cluster_id" == "None" || "$nep_cluster_id" == "null" ]] && nep_cluster_id=""
  if [[ -n "$nep_cluster_id" ]]; then
    echo "  Neptune cluster resource ID (from stack output): $nep_cluster_id"
  else
    echo "  Stack output NeptuneClusterResourceId not found — falling back to describe-db-clusters"
  fi

  # 1. exact identifier match
  if [[ -z "$nep_cluster_id" ]]; then
    nep_cluster_id=$(aws neptune describe-db-clusters \
      --db-cluster-identifier "${ENV}-neptune" --region "$REGION" \
      --query 'DBClusters[0].DbClusterResourceId' --output text 2>/dev/null || true)
    [[ "$nep_cluster_id" == "None" ]] && nep_cluster_id=""
  fi

  # 2. prefix-of-endpoint match
  if [[ -z "$nep_cluster_id" && -n "${NEPTUNE_ENDPOINT:-}" ]]; then
    local ep_prefix
    ep_prefix=$(echo "$NEPTUNE_ENDPOINT" | cut -d. -f1)
    nep_cluster_id=$(aws neptune describe-db-clusters --region "$REGION" \
      --query "DBClusters[?DBClusterIdentifier=='${ep_prefix}'].DbClusterResourceId | [0]" \
      --output text 2>/dev/null || true)
    [[ "$nep_cluster_id" == "None" ]] && nep_cluster_id=""
  fi

  # 3. endpoint-substring match as a last resort
  if [[ -z "$nep_cluster_id" && -n "${NEPTUNE_ENDPOINT:-}" ]]; then
    nep_cluster_id=$(aws neptune describe-db-clusters --region "$REGION" \
      --query "DBClusters[?Endpoint=='${NEPTUNE_ENDPOINT}'].DbClusterResourceId | [0]" \
      --output text 2>/dev/null || true)
    [[ "$nep_cluster_id" == "None" ]] && nep_cluster_id=""
  fi

  if [[ -z "$nep_cluster_id" ]]; then
    warn "Could not resolve Neptune cluster resource ID — NeptuneAccess policy will be skipped"
    echo "    Clusters visible in $REGION:"
    aws neptune describe-db-clusters --region "$REGION" \
      --query 'DBClusters[*].{id:DBClusterIdentifier,rid:DbClusterResourceId,endpoint:Endpoint}' \
      --output table 2>/dev/null || echo "    (unable to list clusters)"
  else
    echo "  Neptune cluster resource ID: $nep_cluster_id"
  fi

  python3.11 << PYEOF
import boto3, json, sys

region = "$REGION"
account = "$ACCOUNT"
agent_name = "$agent_name"
policy_set = "$policy_set"
neptune_cluster_id = "$nep_cluster_id"
glue_db = "$GLUE_DB"
data_bucket = "$(get DataBucketName)"
identity_pool_id = "$IDENTITY_POOL_ID"

# Discover the auto-created runtime execution role for this agent.
ac = boto3.client("bedrock-agentcore-control", region_name=region)
iam = boto3.client("iam")
role_arn = None
token = None
while True:
    kw = {"maxResults": 100}
    if token: kw["nextToken"] = token
    resp = ac.list_agent_runtimes(**kw)
    for rt in resp.get("agentRuntimes", []):
        if rt.get("agentRuntimeName", "").startswith(agent_name):
            detail = ac.get_agent_runtime(agentRuntimeId=rt["agentRuntimeId"])
            role_arn = detail.get("roleArn")
            break
    token = resp.get("nextToken")
    if role_arn or not token: break
if not role_arn:
    print(f"  ⚠ Could not find runtime role for {agent_name}; skipping")
    sys.exit(0)
role_name = role_arn.rsplit("/", 1)[-1]
print(f"  Runtime role: {role_name}")

def put(name, doc):
    iam.put_role_policy(RoleName=role_name, PolicyName=name,
                        PolicyDocument=json.dumps(doc))
    print(f"    ✓ {name}")

if policy_set == "ontology":
    put("GlueCatalogRead", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["glue:GetDatabase","glue:GetDatabases","glue:GetTable",
                  "glue:GetTables","glue:GetPartitions"],
        "Resource":[
            f"arn:aws:glue:{region}:{account}:catalog",
            f"arn:aws:glue:{region}:{account}:database/{glue_db}",
            f"arn:aws:glue:{region}:{account}:table/{glue_db}/*",
        ]}]})
    if neptune_cluster_id:
        put("NeptuneAccess", {"Version":"2012-10-17","Statement":[{
            "Effect":"Allow",
            "Action":["neptune-db:connect","neptune-db:ReadDataViaQuery",
                      "neptune-db:WriteDataViaQuery","neptune-db:DeleteDataViaQuery"],
            "Resource": f"arn:aws:neptune-db:{region}:{account}:{neptune_cluster_id}/*",
            }]})
    put("BedrockModelInvoke", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["bedrock:InvokeModel","bedrock:InvokeModelWithResponseStream"],
        "Resource":[
            f"arn:aws:bedrock:{region}::foundation-model/anthropic.claude-*",
            f"arn:aws:bedrock:{region}::foundation-model/amazon.titan-embed-*",
        ]}]})

elif policy_set == "unified":
    if neptune_cluster_id:
        put("NeptuneRead", {"Version":"2012-10-17","Statement":[{
            "Effect":"Allow",
            "Action":["neptune-db:connect","neptune-db:ReadDataViaQuery"],
            "Resource": f"arn:aws:neptune-db:{region}:{account}:{neptune_cluster_id}/*",
            }]})
    put("BedrockModelInvoke", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["bedrock:InvokeModel","bedrock:InvokeModelWithResponseStream"],
        "Resource":[
            f"arn:aws:bedrock:{region}::foundation-model/anthropic.claude-*",
            f"arn:aws:bedrock:{region}::foundation-model/amazon.titan-embed-*",
        ]}]})
    put("AgentCoreGatewayInvoke", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["bedrock-agentcore:InvokeGateway"],
        "Resource": f"arn:aws:bedrock-agentcore:{region}:{account}:*gateway*",
        }]})
    put("AthenaAccess", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["athena:StartQueryExecution","athena:GetQueryExecution",
                  "athena:GetQueryResults","athena:StopQueryExecution",
                  "glue:GetDatabase","glue:GetTable","glue:GetTables"],
        "Resource":"*",
        },{
        "Effect":"Allow",
        "Action":["s3:GetBucketLocation","s3:GetObject","s3:ListBucket","s3:PutObject"],
        "Resource":[
            f"arn:aws:s3:::{data_bucket}",
            f"arn:aws:s3:::{data_bucket}/athena_results/*",
        ]}]})

    # Allow the Unified Agent's execution role to call
    # cognito-identity:GetId + cognito-identity:GetCredentialsForIdentity on
    # the demo's Identity Pool so the inbound Cognito JWT can be exchanged
    # for short-lived STS credentials scoped to the caller's persona role
    # (Admin or BI). Design §8 — Lake Formation identity propagation.
    if identity_pool_id:
        put("CognitoIdentityExchange", {"Version":"2012-10-17","Statement":[{
            "Effect":"Allow",
            "Action":[
                "cognito-identity:GetId",
                "cognito-identity:GetCredentialsForIdentity",
            ],
            "Resource": (
                f"arn:aws:cognito-identity:{region}:{account}:"
                f"identitypool/{identity_pool_id}"
            ),
        }]})

elif policy_set == "neptunemcp":
    # Neptune MCP server: needs SigV4-signed Gremlin access to the Neptune cluster
    if neptune_cluster_id:
        put("NeptuneAccess", {"Version":"2012-10-17","Statement":[{
            "Effect":"Allow",
            "Action":["neptune-db:connect","neptune-db:ReadDataViaQuery",
                      "neptune-db:WriteDataViaQuery"],
            "Resource": f"arn:aws:neptune-db:{region}:{account}:{neptune_cluster_id}/*",
            }]})

elif policy_set == "athenamcp":
    # Athena MCP: needs Athena + Glue + read access to the data bucket
    # (for Iceberg table files) and write to the athena_results/ prefix.
    put("AthenaAccess", {"Version":"2012-10-17","Statement":[{
        "Effect":"Allow",
        "Action":["athena:StartQueryExecution","athena:GetQueryExecution",
                  "athena:GetQueryResults","athena:StopQueryExecution",
                  "glue:GetDatabase","glue:GetTable","glue:GetTables",
                  "glue:GetPartitions"],
        "Resource":"*",
        },{
        "Effect":"Allow",
        "Action":["s3:GetBucketLocation","s3:GetObject","s3:ListBucket","s3:PutObject"],
        "Resource":[
            f"arn:aws:s3:::{data_bucket}",
            f"arn:aws:s3:::{data_bucket}/*",
        ]}]})
PYEOF
  ok "Policies attached to $agent_name role"
}

# ---------------------------------------------------------------------------
# Create/ensure Gateway
# ---------------------------------------------------------------------------
setup_gateway() {
  log "Creating AgentCore Gateway (reusing demo Cognito user pool)"
  python3.11 << PYEOF
import json, sys, boto3, time

region = "$REGION"
role_arn = "$GATEWAY_ROLE"
pool_id = "$COGNITO_POOL_ID"
gw_client_id = "$GW_M2M_CLIENT_ID"
gw_scope = "$GW_OAUTH_SCOPE"

issuer_url = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
discovery_url = f"{issuer_url}/.well-known/openid-configuration"

print(f"  Using existing Cognito pool: {pool_id}")
print(f"  OIDC discovery: {discovery_url}")
print(f"  Gateway client: {gw_client_id[:8]}...")

client = boto3.client("bedrock-agentcore-control", region_name=region)

# Check if gateway already exists before attempting creation
gateway_id = None
gateways = client.list_gateways()
for gw in gateways.get("items", []):
    if "semantic-lakehouse" in gw.get("name", ""):
        gateway_id = gw["gatewayId"]
        print(f"  Gateway already exists: {gateway_id} — skipping creation")
        break

if not gateway_id:
    print("  Creating new gateway...")
    resp = client.create_gateway(
        name="semantic-lakehouse-gateway",
        roleArn=role_arn,
        protocolType="MCP",
        protocolConfiguration={
            "mcp": {
                "supportedVersions": ["2025-06-18"],
                "searchType": "SEMANTIC",
            }
        },
        authorizerType="CUSTOM_JWT",
        authorizerConfiguration={
            "customJWTAuthorizer": {
                "discoveryUrl": discovery_url,
                "allowedClients": [gw_client_id],
                "allowedScopes": [gw_scope],
            }
        },
    )
    gateway_id = resp["gatewayId"]
    print(f"  Gateway ID: {gateway_id}")

for _ in range(30):
    gw_detail = client.get_gateway(gatewayIdentifier=gateway_id)
    status = gw_detail.get("status", "")
    gateway_url = gw_detail.get("gatewayUrl", "")
    if status == "READY" and gateway_url:
        break
    print(f"  Waiting for gateway (status={status})...")
    time.sleep(10)

print(f"  Gateway URL: {gateway_url}")
with open("/tmp/agentcore_gw.json", "w") as f:
    json.dump({"url": gateway_url, "id": gateway_id}, f)
print("  ✓ Gateway created")
PYEOF
  GW_URL=$(python3.11 -c "import json; print(json.load(open('/tmp/agentcore_gw.json'))['url'])")
  GW_ID=$(python3.11 -c "import json; print(json.load(open('/tmp/agentcore_gw.json'))['id'])")
  ok "Gateway: $GW_URL"
}

# ---------------------------------------------------------------------------
# Deploy Athena MCP Server
# Source: agents/athena_mcp/
# ---------------------------------------------------------------------------
deploy_athenamcp() {
  log "Deploying Athena MCP Server"
  S3_DIR=$(mktemp -d)
  # Copy server source from the repo so it's versioned + editor-friendly.
  cp "$PROJECT_DIR/agents/athena_mcp/mcp_server.py" "$S3_DIR/mcp_server.py"
  cp "$PROJECT_DIR/agents/athena_mcp/requirements.txt" "$S3_DIR/requirements.txt"
  touch "$S3_DIR/__init__.py"
  cd "$S3_DIR"
  "$AGENTCORE" create --name AthenaMcp --protocol MCP --language Python --build Container --region "$REGION" 2>&1
  cp mcp_server.py AthenaMcp/app/AthenaMcp/main.py
  cd AthenaMcp/app/AthenaMcp
  uv add boto3 2>&1 || true
  uv lock 2>&1 || touch uv.lock
  sed -i 's|CMD \["opentelemetry-instrument", "python", "-m", "main"\]|CMD ["python", "-m", "main"]|' Dockerfile
  cd "$S3_DIR/AthenaMcp"
  write_aws_targets "$S3_DIR/AthenaMcp"
  inject_envvars "$S3_DIR/AthenaMcp" "AthenaMcp" \
    "AWS_REGION=$REGION" \
    "GLUE_DATABASE=$GLUE_DB" \
    "ATHENA_WORKGROUP=primary" \
    "ATHENA_OUTPUT_LOCATION=s3://$(get DataBucketName)/athena_results/"
  "$AGENTCORE" deploy -y 2>&1 | tee /tmp/athena_mcp.log
  S3_ARN=$(grep -oE 'arn:aws:bedrock-agentcore:[^\"[:space:]]+' /tmp/athena_mcp.log | head -1 || echo "")
  if [[ -z "$S3_ARN" ]]; then S3_ARN=$(grep -oE 'arn:aws:[^\"[:space:]]+' /tmp/athena_mcp.log | head -1 || echo ""); fi
  cd "$PROJECT_DIR"
  rm -rf "$S3_DIR" 2>/dev/null || true
  uv cache clean 2>/dev/null || true
  pip cache purge 2>/dev/null || true
  rm -rf /tmp/tmp.* ~/.cache/uv ~/.cache/pip 2>/dev/null || true
  ok "Athena MCP: $S3_ARN"
  attach_agent_role_policies "AthenaMcp" "athenamcp"
}

# ---------------------------------------------------------------------------
# Deploy Neptune MCP Server — AWS Labs amazon-neptune-mcp-server wrapped in
# a streamable-http transport so AgentCore Gateway can target it.
# Source: agents/neptune_mcp/
# Docs: https://awslabs.github.io/mcp/servers/amazon-neptune-mcp-server
# ---------------------------------------------------------------------------
deploy_neptunemcp() {
  log "Deploying Neptune MCP Server (custom)"
  NEP_DIR=$(mktemp -d)
  cp "$PROJECT_DIR/agents/neptune_mcp/mcp_server.py" "$NEP_DIR/mcp_server.py"
  cp "$PROJECT_DIR/agents/neptune_mcp/requirements.txt" "$NEP_DIR/requirements.txt"
  touch "$NEP_DIR/__init__.py"
  cd "$NEP_DIR"
  "$AGENTCORE" create --name NeptuneMcp --protocol MCP --language Python --build Container --region "$REGION" \
    --network-mode VPC --subnets "$PRIVATE_SUBNET_A,$PRIVATE_SUBNET_B" --security-groups "$AGENTCORE_SG" 2>&1
  cp mcp_server.py NeptuneMcp/app/NeptuneMcp/main.py
  cd NeptuneMcp/app/NeptuneMcp
  # Minimal deps — custom server (agents/neptune_mcp/mcp_server.py) uses
  # FastMCP + boto3 SigV4 + requests for HTTP POST to Neptune's /gremlin.
  # No awslabs wrapper, no loguru.
  uv add boto3 requests 2>&1 || true
  uv lock 2>&1 || touch uv.lock
  sed -i 's|CMD \["opentelemetry-instrument", "python", "-m", "main"\]|CMD ["python", "-m", "main"]|' Dockerfile
  cd "$NEP_DIR/NeptuneMcp"
  write_aws_targets "$NEP_DIR/NeptuneMcp"
  # Our custom server expects the raw hostname (no scheme, no port in the
  # env var — port is configurable separately). Mirrors the shape the
  # Ontology Builder uses against the same cluster.
  inject_envvars "$NEP_DIR/NeptuneMcp" "NeptuneMcp" \
    "AWS_REGION=$REGION" \
    "NEPTUNE_ENDPOINT=$NEPTUNE_ENDPOINT" \
    "NEPTUNE_PORT=8182"
  "$AGENTCORE" deploy -y 2>&1 | tee /tmp/nep_mcp.log
  NEP_ARN=$(grep -oE 'arn:aws:bedrock-agentcore:[^\"[:space:]]+' /tmp/nep_mcp.log | head -1 || echo "")
  if [[ -z "$NEP_ARN" ]]; then NEP_ARN=$(grep -oE 'arn:aws:[^\"[:space:]]+' /tmp/nep_mcp.log | head -1 || echo ""); fi
  cd "$PROJECT_DIR"
  rm -rf "$NEP_DIR" 2>/dev/null || true
  uv cache clean 2>/dev/null || true
  pip cache purge 2>/dev/null || true
  rm -rf /tmp/tmp.* ~/.cache/uv ~/.cache/pip 2>/dev/null || true
  ok "Neptune MCP: $NEP_ARN"
  attach_agent_role_policies "NeptuneMcp" "neptunemcp"
}

# ---------------------------------------------------------------------------
# Deploy Unified Agent (Strands protocol, from repo agents/unified_agent/)
# ---------------------------------------------------------------------------
deploy_unified() {
  log "Deploying Unified Agent"
  UA_DIR=$(mktemp -d)
  cd "$UA_DIR"
  "$AGENTCORE" create --name UnifiedAgent --defaults --build Container \
    --skip-git --skip-python-setup 2>&1
  APP="UnifiedAgent/app/UnifiedAgent"
  # Copy our agent module files alongside the scaffolded main.py
  cp "$PROJECT_DIR/agents/unified_agent/agent.py" "$APP/agent.py"
  cp "$PROJECT_DIR/agents/unified_agent/gateway_auth.py" "$APP/gateway_auth.py"
  # Overwrite the CLI-scaffolded main.py with our versioned wrapper.
  cp "$PROJECT_DIR/agents/unified_agent/main.py" "$APP/main.py"
  # Add our dependencies
  cd "$APP"
  uv add strands-agents strands-agents-tools boto3 httpx requests 2>&1 || true
  uv lock 2>&1 || touch uv.lock
  # Fix Dockerfile CMD — remove opentelemetry-instrument
  sed -i 's|CMD \["opentelemetry-instrument", "python", "-m", "main"\]|CMD ["python", "-m", "main"]|' Dockerfile
  cd "$UA_DIR/UnifiedAgent"
  write_aws_targets "$UA_DIR/UnifiedAgent"
  # Inject the full set of env vars the unified agent needs to call the
  # AgentCore Gateway + Bedrock from inside the runtime. Without these,
  # handle_query() fails with "AGENTCORE_GATEWAY_URL not set".
  local S3_BUCKET
  S3_BUCKET=$(get DataBucketName)
  local BEDROCK_MODEL
  BEDROCK_MODEL=$(resolve_bedrock_model_id)
  log "Unified Agent will use Bedrock model: $BEDROCK_MODEL"
  inject_envvars "$UA_DIR/UnifiedAgent" "UnifiedAgent" \
    "AWS_REGION=$REGION" \
    "GLUE_DATABASE=$GLUE_DB" \
    "NEPTUNE_ENDPOINT=$NEPTUNE_ENDPOINT" \
    "S3_TABLE_BUCKET=$S3_BUCKET" \
    "AGENTCORE_GATEWAY_URL=$GW_URL" \
    "AGENTCORE_GATEWAY_TOKEN_ENDPOINT=$GW_TOKEN_EP" \
    "AGENTCORE_GATEWAY_CLIENT_ID=$GW_M2M_CLIENT_ID" \
    "AGENTCORE_GATEWAY_CLIENT_SECRET=$GW_CLIENT_SECRET" \
    "AGENTCORE_GATEWAY_SCOPE=$GW_OAUTH_SCOPE" \
    "IDENTITY_POOL_ID=$IDENTITY_POOL_ID" \
    "ADMIN_ROLE_ARN=$ADMIN_ROLE_ARN" \
    "BI_ROLE_ARN=$BI_ROLE_ARN" \
    "COGNITO_USER_POOL_ID=$COGNITO_POOL_ID" \
    "ATHENA_WORKGROUP=primary" \
    "ATHENA_OUTPUT_LOCATION=s3://$S3_BUCKET/athena_results/" \
    "BEDROCK_MODEL_ID=$BEDROCK_MODEL"
  # Enable CUSTOM_JWT Inbound Auth on the Unified Agent runtime so
  # AgentCore Runtime validates the caller's Cognito ID token before the
  # handler runs (design §6, task 7.1). Allowed audience is the end-user
  # web client — NOT the M2M gateway client.
  # If the CLI schema rejects this field at create time, the post-deploy
  # fallback block below will set it via UpdateAgentRuntime (task 7.2).
  if [[ -n "$COGNITO_APP_CLIENT_ID" ]]; then
    ( cd "$PROJECT_DIR" && python3.11 -m scripts.agentcore_config_patcher \
      "$UA_DIR/UnifiedAgent/agentcore/agentcore.json" \
      "UnifiedAgent" \
      "https://cognito-idp.${REGION}.amazonaws.com/${COGNITO_POOL_ID}/.well-known/openid-configuration" \
      "$COGNITO_APP_CLIENT_ID" ) \
      || warn "authorizerConfiguration patch at create time failed; will retry post-create"
  else
    warn "CognitoAppClientId stack output empty; skipping create-time Inbound Auth config (will try post-create)"
  fi
  "$AGENTCORE" deploy -y 2>&1 | tee /tmp/unified_agent.log
  # Task 7.2 — post-create fallback for Inbound Auth. If the agentcore CLI
  # silently stripped `authorizerConfiguration` (older CLI schema), the
  # runtime won't validate Cognito JWTs. Detect via GetAgentRuntime and
  # apply via UpdateAgentRuntime using the same block as the create-time
  # patch. Tolerates both paths being already-correct idempotently.
  if [[ -n "$COGNITO_APP_CLIENT_ID" ]]; then
    python3.11 << PYEOF
import boto3, re, sys

region = "$REGION"
discovery_url = (
    f"https://cognito-idp.{region}.amazonaws.com/"
    f"$COGNITO_POOL_ID/.well-known/openid-configuration"
)
allowed_audience = ["$COGNITO_APP_CLIENT_ID"]
desired = {
    "customJWTAuthorizer": {
        "discoveryUrl": discovery_url,
        "allowedAudience": allowed_audience,
    },
}
# Request-header allowlist so the runtime forwards the caller's
# ``Authorization`` header to agent code on ``context.request_headers``.
# Without this, the SDK strips the header and ``main.py`` reports
# ``inbound_token_missing``. See
# https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html
desired_headers = {"requestHeaderAllowlist": ["Authorization"]}

# Pull the runtime ARN out of the deploy log. The CLI prints the ARN in
# the final success banner; accept any bedrock-agentcore runtime ARN.
try:
    with open("/tmp/unified_agent.log") as f:
        log_content = f.read()
except OSError as exc:
    print(f"  ⚠ could not read deploy log: {exc}; skipping post-create Inbound Auth check")
    sys.exit(0)

m = re.search(r"arn:aws:bedrock-agentcore:[^\s\"']+?runtime/\S+", log_content)
if not m:
    print("  ⚠ could not find runtime ARN in deploy log; skipping post-create Inbound Auth check")
    sys.exit(0)
runtime_arn = m.group(0).rstrip(",.;:)\"'")
runtime_id = runtime_arn.rsplit("/", 1)[-1]
print(f"  UnifiedAgent runtime: {runtime_arn}")

ac = boto3.client("bedrock-agentcore-control", region_name=region)
try:
    detail = ac.get_agent_runtime(agentRuntimeId=runtime_id)
except Exception as exc:
    print(f"  ⚠ get_agent_runtime({runtime_id}) failed: {exc}; skipping")
    sys.exit(0)

current_auth = detail.get("authorizerConfiguration")
current_headers = detail.get("requestHeaderConfiguration")
if current_auth == desired and current_headers == desired_headers:
    print(f"  ✓ Inbound Auth + header allowlist already configured on {runtime_id} (create-time path)")
    sys.exit(0)

print(f"  Applying Inbound Auth + header allowlist post-create on {runtime_id} (update_agent_runtime path)")

# ``update_agent_runtime`` is a whole-resource replace — it requires
# ``agentRuntimeArtifact``, ``roleArn``, and ``networkConfiguration``
# even when we only want to change ``authorizerConfiguration`` and
# ``requestHeaderConfiguration``. Fetch the current values from
# ``get_agent_runtime`` and pass them through unchanged.
#
# Only a known set of keys is accepted by the API, so we build the
# update kwargs explicitly rather than forwarding the whole detail doc
# (which contains response-only fields like ``status``, ``createdAt``,
# and ``lastUpdatedAt`` that would trigger parameter-validation errors).
update_kwargs = {
    "agentRuntimeId": runtime_id,
    "agentRuntimeArtifact": detail["agentRuntimeArtifact"],
    "roleArn": detail["roleArn"],
    "networkConfiguration": detail["networkConfiguration"],
    "authorizerConfiguration": desired,
    "requestHeaderConfiguration": desired_headers,
}
# Optional fields — only pass when present on the existing runtime so
# we don't accidentally clear server-side defaults.
for optional in (
    "description",
    "protocolConfiguration",
    "lifecycleConfiguration",
    "metadataConfiguration",
    "environmentVariables",
    "filesystemConfigurations",
):
    if optional in detail:
        update_kwargs[optional] = detail[optional]

try:
    ac.update_agent_runtime(**update_kwargs)
    print(f"  ✓ Inbound Auth + header allowlist applied via UpdateAgentRuntime")
except Exception as exc:
    print(f"  ⚠ update_agent_runtime failed: {exc}")
    sys.exit(1)
PYEOF
  fi
  cd "$PROJECT_DIR"
  rm -rf "$UA_DIR" 2>/dev/null || true
  uv cache clean 2>/dev/null || true
  pip cache purge 2>/dev/null || true
  rm -rf /tmp/tmp.* ~/.cache/uv ~/.cache/pip 2>/dev/null || true
  attach_agent_role_policies "UnifiedAgent" "unified"
  ok "Unified Agent deployed"
}

# ---------------------------------------------------------------------------
# Deploy Ontology Builder Agent (Strands protocol, needs VPC for Neptune)
# ---------------------------------------------------------------------------
deploy_ontology() {
  log "Deploying Ontology Builder Agent"
  OB_DIR=$(mktemp -d)
  cd "$OB_DIR"
  "$AGENTCORE" create --name OntologyBuilder --defaults --build Container \
    --skip-git --skip-python-setup \
    --network-mode VPC --subnets "$PRIVATE_SUBNET_A,$PRIVATE_SUBNET_B" --security-groups "$AGENTCORE_SG" 2>&1
  APP="OntologyBuilder/app/OntologyBuilder"
  # Copy our agent module file alongside the scaffolded main.py
  cp "$PROJECT_DIR/agents/ontology_builder/agent.py" "$APP/agent.py"
  # Overwrite the CLI-scaffolded main.py with our versioned wrapper.
  cp "$PROJECT_DIR/agents/ontology_builder/main.py" "$APP/main.py"
  # Add our dependencies
  cd "$APP"
  # Pin to the same Strands + boto3 versions the Unified Agent uses.
  uv add \
    "strands-agents==1.29.0" \
    "boto3>=1.34.0,<2.0.0" \
    "requests>=2.32.0,<3.0.0" 2>&1 || true
  uv lock 2>&1 || touch uv.lock
  # Fix Dockerfile CMD — remove opentelemetry-instrument
  sed -i 's|CMD \["opentelemetry-instrument", "python", "-m", "main"\]|CMD ["python", "-m", "main"]|' Dockerfile
  cd "$OB_DIR/OntologyBuilder"
  write_aws_targets "$OB_DIR/OntologyBuilder"
  inject_envvars "$OB_DIR/OntologyBuilder" "OntologyBuilder" \
    "AWS_REGION=$REGION" \
    "GLUE_DATABASE=$GLUE_DB" \
    "NEPTUNE_ENDPOINT=$NEPTUNE_ENDPOINT"
  "$AGENTCORE" deploy -y 2>&1 | tee /tmp/ontology_agent.log
  cd "$PROJECT_DIR"
  rm -rf "$OB_DIR" 2>/dev/null || true
  uv cache clean 2>/dev/null || true
  pip cache purge 2>/dev/null || true
  rm -rf /tmp/tmp.* ~/.cache/uv ~/.cache/pip 2>/dev/null || true
  attach_agent_role_policies "OntologyBuilder" "ontology"
  ok "Ontology Builder Agent deployed"
}

# =============================================================================
# Dispatch by target
# =============================================================================
install_tools
bootstrap_cdk
setup_gateway

case "$TARGET" in
  all)
    deploy_athenamcp
    deploy_neptunemcp
    deploy_unified
    deploy_ontology
    ;;
  athenamcp)    deploy_athenamcp ;;
  neptunemcp)   deploy_neptunemcp ;;
  unified)      deploy_unified ;;
  ontology)     deploy_ontology ;;
  gateway)      ;; # already done above
esac

# ---------------------------------------------------------------------------
# Re-sync Lake Formation grants when the ontology builder role was just
# (re-)created. AgentCore's scaffolded CDK app names the execution role
# like `AgentCore-OntologyBuilder-Application<cdk-suffix>` with a fresh
# random suffix on every redeploy, so any grants issued by a previous
# `lf-setup` run against the old role ARN are now dangling. Re-running
# `lf-setup` is idempotent for admin/BI/Glue-ETL and will discover the
# new ontology builder role via the `AgentCore-OntologyBuilder-` prefix
# in scripts/lf_setup.py::discover_agentcore_role_arn.
#
# Only triggers on `all` or `ontology` — deploying only MCP servers or
# the unified agent doesn't rotate the ontology role so there's nothing
# to re-grant.
if [[ "$TARGET" = "all" || "$TARGET" = "ontology" ]]; then
  if [[ -x "$SCRIPT_DIR/lf-setup.sh" ]]; then
    echo ""
    log "Re-applying Lake Formation grants for new ontology builder role"
    bash "$SCRIPT_DIR/lf-setup.sh" \
      --stack-name "$STACK" --region "$REGION" \
      || warn "lf-setup reported errors after ontology deploy; run it manually"
  else
    warn "lf-setup.sh not found at $SCRIPT_DIR/lf-setup.sh — run it manually:"
    warn "  bash scripts/deploy.sh lf-setup --region $REGION"
  fi
fi

echo ""
echo "============================================================"
echo -e "\033[1;32m  AgentCore deploy complete!\033[0m"
echo "============================================================"
echo "  Gateway:  $GW_URL"
echo "  Gateway ID: $GW_ID"
echo "  Target:   $TARGET"
echo ""
echo "  Next: run 'deploy.sh bind' to register targets and wire Fargate."
echo ""
