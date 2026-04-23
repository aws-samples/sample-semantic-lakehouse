#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Register gateway targets + wire Fargate env vars
#
# Usage:
#   bind.sh [--region R] [--stack-name S]
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

parse_args "$@"
init_aws

ensure_python311
echo "  Account: $ACCOUNT | Region: $REGION | Stack: $STACK"

COGNITO_POOL_ID=$(get CognitoUserPoolId)
GW_M2M_CLIENT_ID=$(get CognitoGatewayClientId)
GW_TOKEN_EP=$(get CognitoGatewayTokenEndpoint)
GW_OAUTH_SCOPE=$(get CognitoGatewayScope)
GW_CLIENT_SECRET=$(aws cognito-idp describe-user-pool-client \
  --user-pool-id "$COGNITO_POOL_ID" \
  --client-id "$GW_M2M_CLIENT_ID" \
  --region "$REGION" \
  --query 'UserPoolClient.ClientSecret' --output text)

# --- Discover runtimes and register gateway targets ---
log "Discovering runtimes and registering gateway targets"
python3.11 << PYEOF
import boto3, urllib.parse, json, sys, time

region = "$REGION"
client = boto3.client("bedrock-agentcore-control", region_name=region)

# Find gateway
gateway_id = None
gateway_url = None
gateways = client.list_gateways()
for gw in gateways.get("items", []):
    if "semantic-lakehouse" in gw.get("name", ""):
        gateway_id = gw["gatewayId"]
        break
if not gateway_id:
    print("  ✗ No semantic-lakehouse gateway found")
    sys.exit(1)

gw_detail = client.get_gateway(gatewayIdentifier=gateway_id)
gateway_url = gw_detail.get("gatewayUrl", "")
print(f"  Gateway: {gateway_id} → {gateway_url}")

# Find runtimes via list_agent_runtimes
runtime_arns = {}
agent_arns = {}
paginator_token = None
while True:
    kwargs = {"maxResults": 100}
    if paginator_token:
        kwargs["nextToken"] = paginator_token
    resp = client.list_agent_runtimes(**kwargs)
    for rt in resp.get("agentRuntimes", []):
        name = rt.get("agentRuntimeName", "")
        arn = rt.get("agentRuntimeArn", "")
        if "AthenaMcp" in name:
            runtime_arns["athena-mcp"] = arn
        elif "NeptuneMcp" in name:
            runtime_arns["neptune-mcp"] = arn
        elif "UnifiedAgent" in name:
            agent_arns["unified"] = arn
        elif "OntologyBuilder" in name:
            agent_arns["ontology"] = arn
    paginator_token = resp.get("nextToken")
    if not paginator_token:
        break

for name, arn in {**runtime_arns, **agent_arns}.items():
    print(f"  Runtime: {name} → {arn}")

if not runtime_arns:
    print("  ✗ No MCP runtimes found. Run 'deploy.sh agentcore' first.")
    sys.exit(1)

# Register targets
def arn_to_endpoint(arn):
    encoded = urllib.parse.quote(arn, safe="")
    return f"https://bedrock-agentcore.{region}.amazonaws.com/runtimes/{encoded}/invocations?qualifier=DEFAULT"

# Check existing targets
existing_targets = {}
try:
    targets_resp = client.list_gateway_targets(gatewayIdentifier=gateway_id)
    for t in targets_resp.get("items", targets_resp.get("targets", [])):
        existing_targets[t.get("name", "")] = t.get("targetId", "")
except Exception as e:
    print(f"  ⚠ Could not list targets: {e}")

target_ids = []
for name, arn in runtime_arns.items():
    ep = arn_to_endpoint(arn)
    print(f"  Registering {name}...")

    # If the target exists in a failed state (UPDATE_UNSUCCESSFUL,
    # CREATE_FAILED, UPDATE_FAILED), neither CreateGatewayTarget nor
    # UpdateGatewayTarget recovers it — the control plane keeps returning
    # "internal error" until the target is deleted. Detect any stuck state
    # and force-delete + poll before the recreate below. Successful prior
    # targets (READY) are still refreshed via delete+recreate so the
    # endpoint URL picks up a new runtime ARN after an agentcore redeploy.
    if name in existing_targets:
        tid = existing_targets[name]
        stuck_state = None
        try:
            d = client.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
            stuck_state = d.get("status", "")
        except Exception:
            pass
        if stuck_state:
            print(f"    Existing target {tid} is in state {stuck_state}; deleting to recreate fresh")
        else:
            print(f"    Deleting old target {tid} to refresh endpoint...")
        try:
            client.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
        except Exception as e:
            print(f"    ⚠ Delete failed: {e}")

        # Poll-for-deletion instead of sleep(5) — the control plane is
        # async and a too-short wait races the next CreateGatewayTarget
        # and leaves the gateway in an inconsistent state.
        for attempt in range(30):
            time.sleep(5)
            try:
                d = client.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
                cur = d.get("status", "")
                if cur == "DELETING":
                    print(f"      poll {attempt + 1}/30: DELETING")
                    continue
            except Exception as exc:
                # ResourceNotFoundException (any variant): target is gone.
                # Some boto3 versions surface it as a generic ClientError
                # with ResourceNotFoundException in the message.
                msg = str(exc)
                if "ResourceNotFoundException" in msg or "ResourceNotFound" in msg:
                    print(f"      poll {attempt + 1}/30: deleted")
                    break
                print(f"      poll {attempt + 1}/30: {msg}")
                break
        else:
            print(f"    ⚠ Target {tid} did not finish deleting within 150s; attempting recreate anyway")

    try:
        resp = client.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=name,
            targetConfiguration={"mcp": {"mcpServer": {"endpoint": ep}}},
            credentialProviderConfigurations=[{
                "credentialProviderType": "GATEWAY_IAM_ROLE",
                "credentialProvider": {"iamCredentialProvider": {
                    "service": "bedrock-agentcore", "region": region,
                }},
            }],
        )
        tid = resp.get("targetId", name)
        target_ids.append((name, tid))
        print(f"    ✓ Created (targetId={tid})")
    except client.exceptions.ConflictException:
        # Look up the real targetId
        targets = client.list_gateway_targets(gatewayIdentifier=gateway_id)
        tid = None
        for t in targets.get("items", targets.get("targets", [])):
            if t.get("name", "") == name:
                tid = t.get("targetId", "")
                break
        if tid:
            print(f"    ✓ Already exists (targetId={tid})")
            target_ids.append((name, tid))
        else:
            print(f"    ⚠ Already exists but could not find targetId")
    except Exception as e:
        print(f"    ✗ {e}")

# Wait for READY
for name, tid in target_ids:
    print(f"  Waiting for {name}...")
    for _ in range(30):
        try:
            d = client.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)
            st = d.get("status", "")
            if st == "READY":
                print(f"    ✓ READY")
                break
            if "FAIL" in st.upper():
                print(f"    ✗ {st}: {d.get('statusReasons', [])}")
                break
            print(f"    {st}...")
        except Exception as e:
            print(f"    {e}")
        time.sleep(10)
    else:
        print(f"    ⚠ timeout")

# Save results
with open("/tmp/agentbind_results.json", "w") as f:
    json.dump({
        "gateway_url": gateway_url,
        "runtimes": runtime_arns,
        "agents": agent_arns,
    }, f)
PYEOF
ok "Targets registered"

# Read results
GW_URL=$(python3.11 -c "import json; print(json.load(open('/tmp/agentbind_results.json'))['gateway_url'])")
UNIFIED_AGENT_ARN=$(python3.11 -c "import json; print(json.load(open('/tmp/agentbind_results.json'))['agents'].get('unified',''))")
ONTOLOGY_AGENT_ARN=$(python3.11 -c "import json; print(json.load(open('/tmp/agentbind_results.json'))['agents'].get('ontology',''))")

# --- Update Fargate env vars ---
log "Updating Fargate task definition"
TASK_ARN=$(aws ecs describe-services --cluster "${ENV}-cluster" --services "${ENV}-api-service" \
  --region "$REGION" --query 'services[0].taskDefinition' --output text)
python3.11 << PYEOF
import boto3
ecs = boto3.client("ecs", region_name="$REGION")
td = ecs.describe_task_definition(taskDefinition="$TASK_ARN")["taskDefinition"]

injected = {
    "AGENTCORE_GATEWAY_URL": "$GW_URL",
    "AGENTCORE_GATEWAY_TOKEN_ENDPOINT": "$GW_TOKEN_EP",
    "AGENTCORE_GATEWAY_CLIENT_ID": "$GW_M2M_CLIENT_ID",
    "AGENTCORE_GATEWAY_CLIENT_SECRET": "$GW_CLIENT_SECRET",
    "AGENTCORE_GATEWAY_SCOPE": "$GW_OAUTH_SCOPE",
    "AGENTCORE_RUNTIME_AGENT_ARN": "$UNIFIED_AGENT_ARN",
    "AGENTCORE_ONTOLOGY_AGENT_ARN": "$ONTOLOGY_AGENT_ARN",
}

for c in td["containerDefinitions"]:
    env = [e for e in c.get("environment", []) if e["name"] not in injected]
    for k, v in injected.items():
        if v:
            env.append({"name": k, "value": v})
    c["environment"] = env

new = ecs.register_task_definition(
    family=td["family"],
    taskRoleArn=td.get("taskRoleArn", ""),
    executionRoleArn=td.get("executionRoleArn", ""),
    networkMode=td.get("networkMode", "awsvpc"),
    containerDefinitions=td["containerDefinitions"],
    requiresCompatibilities=td.get("requiresCompatibilities", ["FARGATE"]),
    cpu=td.get("cpu", "512"),
    memory=td.get("memory", "1024"),
)
new_td_arn = new["taskDefinition"]["taskDefinitionArn"]
print(f"  New task definition: {new_td_arn}")

import time

cluster = "${ENV}-cluster"
service = "${ENV}-api-service"

# Snapshot old task ARNs before updating
old_tasks = ecs.list_tasks(cluster=cluster, serviceName=service).get("taskArns", [])
print(f"  Old tasks: {len(old_tasks)}")

ecs.update_service(
    cluster=cluster,
    service=service,
    taskDefinition=new_td_arn,
    forceNewDeployment=True,
)
print("  ✓ Service updated — forcing new deployment")

# Wait for new task to reach RUNNING
print("  Waiting for new task to start...")
for attempt in range(60):
    time.sleep(5)
    current_tasks = ecs.list_tasks(cluster=cluster, serviceName=service).get("taskArns", [])
    new_tasks = [t for t in current_tasks if t not in old_tasks]
    if new_tasks:
        details = ecs.describe_tasks(cluster=cluster, tasks=new_tasks).get("tasks", [])
        running = [t for t in details if t.get("lastStatus") == "RUNNING"]
        if running:
            print(f"  ✓ New task RUNNING: {running[0]['taskArn'].split('/')[-1]}")
            break
        statuses = [t.get("lastStatus", "?") for t in details]
        print(f"    New task: {statuses}...")
else:
    print("  ⚠ New task did not reach RUNNING within timeout")

# Stop old tasks for faster cutover
for task_arn in old_tasks:
    try:
        ecs.stop_task(cluster=cluster, task=task_arn, reason="Replaced by agentbind deploy")
        print(f"  ✓ Stopped old task: {task_arn.split('/')[-1]}")
    except Exception as e:
        print(f"  ⚠ Could not stop old task: {e}")
PYEOF
ok "Fargate task updated"

# --- Summary ---
echo ""
echo "============================================================"
echo -e "\033[1;32m  Bind complete!\033[0m"
echo "============================================================"
python3.11 << PYEOF
import json
r = json.load(open("/tmp/agentbind_results.json"))
print(f"  Gateway:          {r['gateway_url']}")
for name, arn in r.get("runtimes", {}).items():
    print(f"  Target {name}:  {arn}")
for name, arn in r.get("agents", {}).items():
    print(f"  Agent {name}:   {arn}")
PYEOF
echo ""
