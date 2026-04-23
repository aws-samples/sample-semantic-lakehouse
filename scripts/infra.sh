#!/usr/bin/env bash
# =============================================================================
# Semantic Lakehouse Demo — Full infrastructure deploy
#
# Usage:
#   infra.sh <project.zip> [--email EMAIL] [--region R] [--stack-name S]
# =============================================================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/common.sh"

parse_args "$@"
init_aws

ensure_python311
extract_zip "infra"
echo "  Account: $ACCOUNT | Region: $REGION | Stack: $STACK"

# --- CF Stack ---
log "Deploying CloudFormation stack"
CF_PARAMS=("ParameterKey=EnvironmentName,ParameterValue=$ENV" "ParameterKey=NeptuneInstanceSize,ParameterValue=$NEPTUNE_SIZE")
[[ -n "$DEMO_EMAIL" ]] && CF_PARAMS+=("ParameterKey=DemoUserEmail,ParameterValue=$DEMO_EMAIL")

# CloudFormation's --template-body inline limit is 51 KB; beyond that the
# template must be uploaded to S3 and passed via --template-url. Resolve
# the right argument once so both create and update take the same path.
TSIZE=$(wc -c < infra/template.yaml)
if [[ "$TSIZE" -gt 51200 ]]; then
  TBUCKET="${ENV}-cf-templates-${ACCOUNT}-${REGION}"
  aws s3 mb "s3://${TBUCKET}" --region "$REGION" 2>/dev/null || true
  aws s3 cp infra/template.yaml "s3://${TBUCKET}/template.yaml" --region "$REGION" --quiet
  TEMPLATE_ARG=(--template-url "https://${TBUCKET}.s3.amazonaws.com/template.yaml")
else
  TEMPLATE_ARG=(--template-body "file://infra/template.yaml")
fi

STATUS=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
  --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo "DOES_NOT_EXIST")
echo "  Stack status: $STATUS"

if [[ "$STATUS" == "DOES_NOT_EXIST" ]]; then
  aws cloudformation create-stack --stack-name "$STACK" --region "$REGION" \
    "${TEMPLATE_ARG[@]}" \
    --capabilities CAPABILITY_NAMED_IAM --parameters "${CF_PARAMS[@]}" \
    --tags Key=Project,Value=SemanticLakehouseDemo --output text > /dev/null
  echo "  Waiting for stack creation (~15-20 min)..."
  aws cloudformation wait stack-create-complete --stack-name "$STACK" --region "$REGION" \
    || fail "Stack creation failed — see CloudFormation events"
  ok "Stack created"
elif [[ "$STATUS" == *COMPLETE* && "$STATUS" != *DELETE* ]]; then
  # Capture stdout + stderr so we can distinguish "no changes" from real errors.
  UPDATE_OUT=$(aws cloudformation update-stack --stack-name "$STACK" --region "$REGION" \
    "${TEMPLATE_ARG[@]}" --capabilities CAPABILITY_NAMED_IAM \
    --parameters "${CF_PARAMS[@]}" --output text 2>&1) && UPDATE_RC=0 || UPDATE_RC=$?

  if [[ $UPDATE_RC -eq 0 ]]; then
    echo "  Update-stack submitted; waiting for completion (~5-15 min)..."
    aws cloudformation wait stack-update-complete --stack-name "$STACK" --region "$REGION" \
      || fail "Stack update failed — see CloudFormation events"
    ok "Stack updated"
  elif echo "$UPDATE_OUT" | grep -q "No updates are to be performed"; then
    ok "Stack up to date (no changes)"
  else
    # Any other error — print what AWS actually said and abort.
    echo "  update-stack error:"
    echo "$UPDATE_OUT" | sed 's/^/    /'
    fail "Stack update failed"
  fi
else
  fail "Stack in state $STATUS — resolve manually before re-running"
fi

# --- Build + push ---
build_api
restart_ecs

# --- Data ---
log "Generating and uploading sample data"
python3.11 -m venv .venv 2>/dev/null || true; source .venv/bin/activate
pip install --quiet faker pyarrow pandas boto3
python3.11 scripts/generate_data.py
python3.11 scripts/upload_data.py --bucket "$(get DataBucketName)" --region "$REGION"
ok "Data uploaded"

# --- Iceberg conversion via Glue PySpark ---
log "Running Glue job to materialise Iceberg tables"
DATA_BUCKET=$(get DataBucketName)
JOB_NAME="${ENV}-iceberg-convert"
SCRIPT_S3="s3://${DATA_BUCKET}/glue-scripts/iceberg_convert.py"

echo "  Data bucket : $DATA_BUCKET"
echo "  Job name    : $JOB_NAME"
echo "  Script path : $SCRIPT_S3"

# 1. Verify the local script exists before uploading — a typo here would
#    otherwise upload nothing and Glue would fail with a cryptic
#    "missing metadata" error at StartJobRun time.
[[ -f scripts/glue/iceberg_convert.py ]] || fail "scripts/glue/iceberg_convert.py not found in project"

# 2. Upload the script (fail loudly if S3 rejects it).
aws s3 cp scripts/glue/iceberg_convert.py "$SCRIPT_S3" --region "$REGION" \
  || fail "Failed to upload Glue script to $SCRIPT_S3"

# 3. Verify the object is visible via HeadObject before firing StartJobRun;
#    S3 is strongly consistent but this catches IAM / bucket-name bugs.
aws s3api head-object --bucket "$DATA_BUCKET" --key "glue-scripts/iceberg_convert.py" \
  --region "$REGION" > /dev/null \
  || fail "Glue script not reachable at $SCRIPT_S3 — check bucket/IAM"

# 4. Confirm the Glue job itself exists (it should — CFN created it).
aws glue get-job --job-name "$JOB_NAME" --region "$REGION" > /dev/null 2>&1 \
  || fail "Glue job $JOB_NAME not found — stack may need a redeploy"

# 5. Kick off the run.
RUN_ID=$(aws glue start-job-run --job-name "$JOB_NAME" --region "$REGION" \
  --query 'JobRunId' --output text) \
  || fail "start-job-run failed for $JOB_NAME"
echo "  Glue job run: $RUN_ID"

# Poll until the run finishes (or fails).
for _ in $(seq 1 60); do
  STATE=$(aws glue get-job-run --job-name "$JOB_NAME" --run-id "$RUN_ID" \
    --region "$REGION" --query 'JobRun.JobRunState' --output text 2>/dev/null || echo "UNKNOWN")
  case "$STATE" in
    SUCCEEDED) ok "Iceberg tables materialised"; break ;;
    FAILED|TIMEOUT|STOPPED|ERROR)
      echo "  Glue job $STATE. Recent log:"
      aws logs tail /aws-glue/jobs/output --region "$REGION" --since 5m 2>/dev/null | tail -30 || true
      fail "Glue job $STATE — see CloudWatch /aws-glue/jobs/output"
      ;;
    *) echo "  Glue job state: $STATE (waiting)"; sleep 20 ;;
  esac
done

# --- Frontend ---
build_frontend
invalidate_cf

# --- Lake Formation grants (scripts/lf_setup.py via scripts/lf-setup.sh) ---
# Runs AFTER the CFN stack has settled and the Glue database + tables exist,
# but BEFORE the success banner so any LF failure turns into a non-zero exit
# for this script (set -euo pipefail kicks in). See design.md §Components
# and Interfaces item 13.
#
# `--disable-iam-allowed-principals` is passed by default because without it
# LF silently falls back to plain IAM for every table that still has the
# default `IAMAllowedPrincipals: Super` grant — and the BI role's IAM policy
# is broad enough to read every column. That collapses the admin / BI
# distinction and makes the bi_customers_no_pii data-cell filter unreachable.
# Operators who explicitly want the IAM fallback (e.g. tables managed by
# external tools expecting IAM-only auth) can drop the flag here and
# re-run `deploy.sh lf-setup` manually.
log "Applying Lake Formation permissions (scripts/lf-setup.sh)"
bash "$SCRIPT_DIR/lf-setup.sh" --disable-iam-allowed-principals \
  --stack-name "$STACK" --region "$REGION"
ok "Lake Formation permissions applied"

# --- Upload project.zip to S3 so the Admin EC2 can pull it ---
log "Uploading project.zip for Admin EC2 bootstrap"
DATA_BUCKET=$(get DataBucketName)
S3_KEY="bootstrap/project.zip"
S3_URI="s3://${DATA_BUCKET}/${S3_KEY}"
aws s3 cp "$ZIP" "$S3_URI" --region "$REGION" --quiet
ok "Project zip uploaded to $S3_URI"

# --- Summary ---
# Read the LF-identity-propagation persona passwords from stack outputs so we
# can (a) export them in the calling shell for convenience and (b) echo them
# to stdout exactly once. The passwords are the only runtime secrets this
# feature surfaces; the SecretsManager entries themselves stay in-account and
# are never written to disk or shipped over the network by this script.
# See design.md §Components and Interfaces item 13 — Surfacing passwords.
ADMIN_PW=$(get AdminUserPassword 2>/dev/null || echo "")
BI_PW=$(get BiUserPassword 2>/dev/null || echo "")
if [[ -n "$ADMIN_PW" ]]; then export AdminUserPassword="$ADMIN_PW"; fi
if [[ -n "$BI_PW" ]];    then export BiUserPassword="$BI_PW"; fi

echo ""
echo "============================================================"
echo -e "\033[1;32m  Deployment complete!\033[0m"
echo "============================================================"
echo "  App:    $(get CloudFrontURL)"
[[ -n "$DEMO_EMAIL" ]] && echo "  Login:  $DEMO_EMAIL / Demo1234!"
if [[ -n "$ADMIN_PW" || -n "$BI_PW" ]]; then
  echo ""
  echo "  Lake Formation personas:"
  [[ -n "$ADMIN_PW" ]] && echo "    Admin user: admin@unicornsells.com"
  [[ -n "$ADMIN_PW" ]] && echo "    Admin password: $ADMIN_PW"
  [[ -n "$BI_PW" ]]    && echo "    BI user:    biuser@unicornsells.com"
  [[ -n "$BI_PW" ]]    && echo "    BI password:    $BI_PW"
fi
echo ""
echo "  Next — deploy AgentCore from the Admin EC2:"
echo "    1) Connect:   aws ssm start-session --target $(get AdminInstanceId) --region $REGION"
echo "    2) On EC2:    sudo -i"
echo "                  aws s3 cp $S3_URI ~/project.zip --region $REGION"
echo "                  rm -rf ~/semantic-demo && mkdir ~/semantic-demo"
echo "                  unzip -oq ~/project.zip -d ~/semantic-demo"
echo "                  cd ~/semantic-demo"
echo "                  bash scripts/deploy.sh agentcore --region $REGION"
echo ""
