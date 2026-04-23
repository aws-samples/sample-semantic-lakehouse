# AGENTS.md

This file provides guidance to coding agents (Kiro, Claude Code, etc.) working in this repository.

## Project Overview

Semantic Lakehouse Demo: a full-stack Customer 360 analytics platform. Ingests Iceberg/S3 Tables data, builds a semantic ontology graph in Amazon Neptune, and exposes a React frontend for ontology exploration and natural language queries. AI agents run on AWS Bedrock AgentCore Runtime (Strands Agents SDK + Claude Sonnet 4).

## Build & Run Commands

### Python (always use uv, never pip)
```bash
uv sync                          # Install runtime deps
uv sync --extra test             # Install with test extras
uv run pytest -v                 # All tests
uv run pytest api/tests/ -v      # API tests only
uv run pytest scripts/tests/ -v  # Data generation tests only
```

### Frontend
```bash
cd frontend && npm ci            # Install deps
npm run dev                      # Vite dev server (port 3000)
npm run build                    # Production build → dist/
```

### Docker
```bash
docker compose up --build        # API on port 8000
```

### Deploy (scripts/deploy.sh)
```bash
bash scripts/deploy.sh infra <project.zip> --email EMAIL --region us-east-1
bash scripts/deploy.sh update <project.zip> --region us-east-1
bash scripts/deploy.sh agentcore [all|athenamcp|neptunemcp|unified|ontology|gateway] --region us-east-1
bash scripts/deploy.sh bind --region us-east-1
bash scripts/deploy.sh lf-setup [--dry-run] [--revoke] [--disable-iam-allowed-principals] --region us-east-1
bash scripts/deploy.sh teardown --region us-east-1
```

`deploy.sh infra` calls `lf-setup` automatically once the stack settles. See the "Lake Formation Identity Propagation" section below for details, including the teardown caveat (LF grants are NOT removed by `deploy.sh teardown`).

### Two-host stale-code gotcha

The deploy model splits work between **CloudShell** (stack + API + frontend) and the **Admin EC2** (AgentCore CLI). `deploy.sh update` refreshes `s3://<data-bucket>/bootstrap/project.zip` and all AWS resources managed from CloudShell, but it does NOT sync the Admin EC2's local `~/semantic-demo` working copy. If you change anything under `scripts/` or `agents/` and then run `deploy.sh agentcore` on the Admin EC2 without re-pulling, the Admin EC2 runs the code it had at `infra`-time.

Always re-pull from the bootstrap S3 object before running `agentcore` on the Admin EC2. Run as `root` (Session Manager's default `ssm-user` cannot write to `/usr/lib/nodejs*/lib/node_modules`, which breaks `npm install -g` during `agentcore.sh`):

```bash
sudo -i   # elevate from ssm-user to root
DATA_BUCKET=$(aws cloudformation describe-stacks \
  --stack-name semantic-lakehouse-demo --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='DataBucketName'].OutputValue" \
  --output text)
aws s3 cp "s3://$DATA_BUCKET/bootstrap/project.zip" ~/project.zip --region us-east-1
rm -rf ~/semantic-demo && mkdir ~/semantic-demo
unzip -oq ~/project.zip -d ~/semantic-demo
cd ~/semantic-demo
```

## Architecture

### Auth Chain
```
Frontend (Cognito user-pool ID token, cognito:groups + cognito:preferred_role claims)
  → Fargate API (JWT validation, RS256, cached JWKS)
    │
    ├─ /query/nlp, /query/semantic (Unified Agent path)
    │    → Raw HTTPS POST to bedrock-agentcore.{region}.amazonaws.com
    │      with Authorization: Bearer <idToken>  (NO SigV4 — see
    │      "Transport asymmetry" below)
    │      → AgentCore Runtime (CUSTOM_JWT Inbound Auth, Cognito OIDC
    │                           discovery, audience = end-user web client
    │                           — NOT the M2M gateway client)
    │        → Unified Agent
    │            (reads Authorization header off context.request_headers;
    │             requires requestHeaderAllowlist: ["Authorization"])
    │            │
    │            ├─ NLP queries — LF-enforced data plane
    │            │   └─→ Cognito Identity Pool GetCredentialsForIdentity
    │            │       (ID token → per-persona STS credentials under
    │            │        LakeFormationAdminRole / LakeFormationBIUserRole)
    │            │       └─→ LOCAL @tool run_athena_query (Python, in-process)
    │            │           → Athena / Glue / S3 under caller's IAM role
    │            │             (Lake Formation enforced)
    │            │
    │            └─ Semantic queries — gateway-fronted MCP
    │                └─→ Cognito OAuth client_credentials (M2M gateway client)
    │                    → AgentCore Gateway → IAM SigV4 → Neptune MCP
    │                      (gateway execution role; Neptune has no LF)
    │
    └─ /ontology/sync (Ontology Builder path)
         → boto3 invoke_agent_runtime (SigV4)
           → AgentCore Runtime (default IAM auth, no CUSTOM_JWT)
             → Ontology Builder (Glue → Neptune direct via SigV4 Gremlin;
                                 no per-caller identity — Neptune has no
                                 LF enforcement)
```

Key points:
- The **ID token** (not the access token) carries `cognito:groups` and `cognito:preferred_role`; the Fargate API forwards the ID token to AgentCore Runtime.
- The Unified Agent runtime has CUSTOM_JWT Inbound Auth; the Ontology Builder runtime uses default SigV4 auth. See "Transport asymmetry" below for why.
- The Unified Agent exchanges the ID token for per-persona STS credentials via the Cognito Identity Pool, then scopes Athena/Glue/S3 boto3 clients to those credentials so Lake Formation enforces table/column policies against the caller — not the agent's execution role.
- **NLP data-plane reads bypass the MCP entirely.** The in-process `@tool run_athena_query` is the only path for reads. The Athena MCP does NOT expose a query tool — it exposes `list_tables` only (schema discovery). MCP tool invocations run under the MCP runtime's execution role, which defeats LF enforcement, so no MCP tool ever executes SQL against the lakehouse.

### Key Layers

- **`api/`** — FastAPI thin proxy. Validates Cognito JWT (RS256, cached JWKS). Invokes the **Unified Agent** over raw HTTPS with `Authorization: Bearer <idToken>` (OAuth path — required by AgentCore Runtime's CUSTOM_JWT Inbound Auth), and the **Ontology Builder** via boto3 `bedrock-agentcore.invoke_agent_runtime` (SigV4 path). Reads Neptune directly for `GET /ontology` via `api/neptune_client.py`. Mock mode when `SKIP_AUTH=true`. No Strands SDK dependency.
- **`agents/unified_agent/`** — NLP-to-SQL + semantic Gremlin queries. Local tools: `extract_ontology_entities`, `run_athena_query`. Connects to AgentCore Gateway for MCP tools (Neptune MCP's `get_neptune_status` / `get_neptune_schema` / `run_gremlin_query`, plus the Athena MCP's `list_tables` for schema discovery). The Athena MCP used to expose a `query_athena` tool; that tool was removed to eliminate the non-LF-safe data path. Deployed to AgentCore Runtime with CUSTOM_JWT Inbound Auth + `Authorization` in the request-header allowlist.
- **`agents/athena_mcp/`** — FastMCP + boto3 Glue client. Single tool: `list_tables` (schema discovery). Deployed as a Gateway target. The server is intentionally schema-discovery-only: its previous `query_athena` tool was removed because MCP tool invocations run under the MCP runtime's execution role, not the caller's, which defeats Lake Formation per-caller enforcement. The name `athena_mcp` is kept (rather than renamed to e.g. `glue_mcp`) to avoid churn in Gateway target IDs, stack outputs, and historical specs.
- **`agents/neptune_mcp/`** — FastMCP + boto3 SigV4 + `requests` to Neptune's `/gremlin` endpoint. Tools: `get_neptune_status`, `get_neptune_schema`, `run_gremlin_query`, `invalidate_neptune_schema_cache`. Deployed as a Gateway target. In-process TTL cache for schema (5 min) and status (30 s).
- **`agents/ontology_builder/`** — Scrapes Glue Catalog, builds graph vertices/edges, pushes to Neptune via Gremlin HTTP. Direct boto3 (no MCP/Gateway). Runtime uses default SigV4 auth (no CUSTOM_JWT) because Neptune has no Lake Formation enforcement.
- **`frontend/`** — React 18 + Vite 5 + TypeScript SPA. Cloudscape Design System. D3.js v7 force-directed ontology graph. aws-amplify 6 for Cognito auth.
- **`infra/template.yaml`** — Single CloudFormation template (~1581 lines): VPC, Neptune, Cognito (user pool + identity pool + roles), S3, CloudFront, ECS Fargate, ALB, IAM roles, Glue, ECR, Lambdas.

### Networking
Neptune and Fargate run in private subnets. ALB in public subnets. Neptune MCP runs in **VPC mode** (same private subnets + dedicated security group) so it can reach Neptune. Athena MCP runs outside the VPC (Glue is regional-public).

### Ontology Graph Model (Neptune/Gremlin)

**Two vertex labels**:
- `Table` — one vertex per Iceberg table. Properties: `tableName`, `databaseName`, `columns` (comma-separated). `id` = table name.
- `Column` — one vertex per column. Properties: `columnName`, `dataType`, `parentTable`. `id` = `<tableName>.<columnName>`.

**Seven Tables** (all in `customer360`): `customers`, `customers_external`, `sales_transactions`, `customer_profiles`, `products`, `promotions`, `interactions`.

**Edge labels**:
- `has_column` — every Table → each of its Columns.
- `purchased_by` — `sales_transactions` → `customers`
- `interacted_with` — `interactions` → `customers`
- `belongs_to` — `customer_profiles` → `customers`; `customers_external` → `customers`
- `involves_product` — `sales_transactions` → `products`
- `participated_in` — `customers` ↔ `promotions`
- `applies_to` — `promotions` ↔ `products`

The unified-agent system prompt embeds this ontology in full so the LLM can craft targeted traversals without probing the graph.

### Data Layer
7 Iceberg tables on S3 Tables (`customer360` Glue database), Neptune for ontology graph, Athena for SQL execution.

## Testing
- **pytest** for all Python tests (API, scripts, agents, infra)
- **hypothesis** for property-based tests (`api/tests/test_agent_client_properties.py`, `agents/tests/test_identity_propagation_properties.py`, `scripts/tests/test_lf_setup_properties.py`, `scripts/tests/test_password_generator_properties.py`)
- Test paths configured in `pyproject.toml`: `scripts/tests`, `api/tests`, `agents/tests`, `infra/tests`

## Key Design Specs
- `.kiro/specs/agentcore-mcp-integration/` — the completed migration from in-process Strands agent calls to AgentCore Runtime-hosted agents invoked via boto3.
- `.kiro/specs/lakeformation-identity-propagation/` — the LF identity propagation design (CFN vs. post-deploy split, Identity Pool exchange, per-request STS creds, MCP bypass for the data plane).
- `.kiro/specs/semantic-lakehouse-demo/` — the original product spec. Historical references to `S3_Tables_MCP_Server` in that spec refer to what became the Athena MCP (and which now exposes only `list_tables`).

## Lake Formation Identity Propagation

Per-caller Lake Formation enforcement across Athena queries issued by the Unified Agent. Two Cognito personas (`admin@unicornsells.com`, `biuser@unicornsells.com`) map to two IAM roles, and the agent executes Athena/Glue/S3 calls under short-lived STS credentials scoped to the caller's role — not the agent's execution role. Neptune queries are unaffected (read-only, no LF enforcement).

### Personas

Two demo users are created by `deploy.sh infra` (via `scripts/infra.sh` → Cognito `AdminCreateUser`):

| Email | Cognito group | IAM role (assumed via Identity Pool) | Access |
|-------|---------------|---------------------------------------|--------|
| `admin@unicornsells.com` | `admins` | `LakeFormationAdminRole` | All 7 Customer 360 tables, all columns |
| `biuser@unicornsells.com` | `biusers` | `LakeFormationBIUserRole` | Column-filtered subset (PII columns like `email`, `phone`, `address` excluded) |

Both passwords are generated at deploy time and printed at the **end** of `deploy.sh infra`'s output and stored as CloudFormation ouputs. Copy them from the terminal when the deploy finishes. Re-running `deploy.sh infra` on an existing stack does not reset these passwords.

### Why MCP is bypassed for data reads

MCP tools invoked through AgentCore Gateway run under the MCP runtime's execution role, not the caller's role — even when the Gateway itself forwards the caller's JWT. Any SQL executed inside an MCP tool would therefore authorize against the MCP's role, LF would apply the MCP role's grants to every caller, and the admin / BI persona distinction would collapse.

The Athena MCP (`agents/athena_mcp/`) used to expose a `query_athena` tool that did exactly this. That tool has been **removed** — the MCP now exposes `list_tables` only (schema discovery), which returns catalog metadata not row data and therefore can't leak column-filtered content. Every data-plane read happens through the in-process `@tool run_athena_query` in `agents/unified_agent/agent.py`, which:

1. Reads the caller's per-persona STS credentials from a `ContextVar` populated by `set_caller_context` during `invoke()`.
2. Constructs `boto3.client("athena", aws_access_key_id=..., aws_secret_access_key=..., aws_session_token=...)` scoped to those credentials.
3. Runs the SQL; Athena + LF authorize against the caller's role (Admin or BI).

The system prompt was updated to remove all mentions of `query_athena` — telling the model "don't use a tool that doesn't exist" was confusing and unenforceable. The only effective read path is `run_athena_query`, and that's what the prompt now describes.

### Deploy
```bash
bash scripts/deploy.sh lf-setup [--dry-run] [--revoke] [--disable-iam-allowed-principals] --region us-east-1
```

`scripts/infra.sh` invokes `lf-setup.sh` automatically after the CFN stack settles **and passes `--disable-iam-allowed-principals` by default**, so a fresh `deploy.sh infra` brings up LF grants with enforcement actually active end-to-end. Passwords for both personas print at the end of the deploy output; they are not persisted to any log.

### Why `--disable-iam-allowed-principals` is on by default

Every Glue table starts life with an `IAMAllowedPrincipals → Super` LF grant. That grant tells Lake Formation "for this table, fall back to plain IAM" — and since both the `LakeFormationAdminRole` and `LakeFormationBIUserRole` have IAM permission to call `lakeformation:GetDataAccess` and `glue:GetTable`, LF evaluates the IAM fallback, decides it passes, and never consults the data-cell filter. Net effect: the BI user sees `email` / `first_name` / `last_name` despite `bi_customers_no_pii` being configured correctly.

`maybe_disable_iam_allowed_principals` in `scripts/lf_setup.py` (lines ~820-895) revokes that fallback grant from each Customer 360 table, which forces LF to route all reads through the principal-named grants (admin role → ALL tables, BI role → 5 direct tables + filtered `customers`). If you ever want the IAM fallback back — e.g. another tool in the account needs the default permissive behaviour — drop the flag from the `bash "$SCRIPT_DIR/lf-setup.sh"` call in `scripts/infra.sh::138` and re-run `deploy.sh lf-setup --region ...` manually.

### Teardown
`deploy.sh teardown` does NOT clean up LF grants — run `deploy.sh lf-setup --revoke --region us-east-1` first when possible. Stack deletion leaves LF grants dangling against deleted role ARNs (harmless, cosmetic).

### SDK assumptions (design §Open Questions — Assumptions 1, 2)
The identity propagation path rests on two assumptions about the `bedrock-agentcore` SDK and AgentCore Runtime. Both have TODO markers at the relevant call sites and should be revisited when the SDK version pinned in `api/requirements.txt` exposes a typed API:

1. **Inbound JWT forwarding** — `api/agent_client.py::_invoke_agent` sidesteps the AWS SDK entirely for CUSTOM_JWT-authorized runtimes. AWS docs state explicitly ([InvokeAgentRuntime reference](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html)): *"If you plan on integrating your agent with OAuth, you can't use the AWS SDK to call InvokeAgentRuntime. Instead, make a HTTPS request to InvokeAgentRuntime."* Our client therefore splits on whether a caller JWT is present (see §Transport asymmetry below); the JWT path hits the raw data-plane REST endpoint with `Authorization: Bearer <jwt>`, and the no-JWT path falls back to `boto3`'s SigV4 `invoke_agent_runtime`.

2. **Inbound JWT read-back** — `agents/unified_agent/main.py::invoke` reads the validated JWT off `context.request_headers["Authorization"]` (case-insensitive), with `context.inbound_jwt` / `context.caller_identity_token` / `context.headers` as graceful fallbacks for older/newer SDK versions. For the Authorization header to reach agent code, the runtime must also have `requestHeaderConfiguration.requestHeaderAllowlist: ["Authorization"]` set — see [the runtime header-allowlist docs](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html). That block is applied together with the authorizer config by `scripts/agentcore_config_patcher.py` (create-time) and the `update_agent_runtime` fallback in `scripts/agentcore.sh::deploy_unified` (post-create).

### Transport asymmetry — why `/query/*` and `/ontology/sync` take different paths

The API deliberately uses two different transports to reach AgentCore Runtime:

| Endpoint | Downstream agent | Runtime Inbound Auth | API transport | Reason |
|---|---|---|---|---|
| `POST /query/nlp`, `POST /query/semantic` | Unified Agent | `authorizerType: CUSTOM_JWT` | **Raw HTTPS** (`requests.post`) with `Authorization: Bearer <jwt>` | Runtime's OAuth validator rejects SigV4 with "Authorization method mismatch". AWS docs forbid the AWS SDK for OAuth-configured runtimes. |
| `POST /ontology/sync` | Ontology Builder | SigV4 (default) | **boto3** `invoke_agent_runtime` (SigV4) | Neptune has no LF enforcement (spec §Property 8 — Neptune unaffected). Per-caller identity propagation brings no functional benefit, so we intentionally *don't* forward the JWT — `api/app.py::sync_ontology` passes `inbound_token=None` to force the SigV4 path in `agent_client._invoke_agent`. |

The split lives in one place: `api/agent_client.py::_invoke_agent` picks the transport based on whether `inbound_token` is truthy. Each caller owns the decision:

- `/query/nlp` + `/query/semantic` pull the caller's JWT from `get_persona_and_token` and forward it as `inbound_token=raw_token` → OAuth transport.
- `/ontology/sync` authenticates the caller at the FastAPI layer (still needs a valid JWT to reach the endpoint, via `Depends(get_persona_and_token)`) but deliberately passes `inbound_token=None` → SigV4 transport.

If you later want per-caller identity on Neptune writes too, add `authorizerType: CUSTOM_JWT` + `requestHeaderAllowlist: ["Authorization"]` to the Ontology Builder runtime (same two-step as the Unified Agent) and flip the `/ontology/sync` call site to forward `raw_token`. Until then, passing the JWT would break the endpoint with an "Authorization method mismatch" error since the Ontology Builder runtime only accepts SigV4.

### AgentCore Runtime Inbound Auth
The Unified Agent runtime has CUSTOM_JWT Inbound Auth configured via `authorizerConfiguration.customJWTAuthorizer` pointing at the Cognito user pool's OIDC discovery URL. Allowed audience is the **end-user web client** (`CognitoAppClientId` stack output) — NOT the M2M gateway client. The config is applied by `scripts/agentcore_config_patcher.py` before `agentcore deploy -y`; if the CLI schema rejects it at create time, a post-create `UpdateAgentRuntime` fallback in `scripts/agentcore.sh::deploy_unified` applies it via `bedrock-agentcore-control`.

### Related spec
`.kiro/specs/lakeformation-identity-propagation/` — full requirements, design, tasks, and property-based test plan.

## Recent changes — `athena_mcp` history

Two historical transitions that have shaped what `agents/athena_mcp/` contains today:

1. **Rename from `s3_tables_mcp`.** The MCP server previously at `agents/s3_tables_mcp/` and its primary tool `query_s3_tables` were renamed to `agents/athena_mcp/` and `query_athena`. The server was always a thin Athena wrapper — the old name implied a coupling to the AWS "S3 Tables" service that was never real. Specs under `.kiro/specs/` still reference the old name for historical reasons; they are not retroactively rewritten.
2. **Removal of `query_athena`.** The `query_athena` tool was subsequently removed because MCP tool invocations run under the MCP runtime's execution role, not the caller's — which defeats Lake Formation per-caller enforcement. The server now exposes only `list_tables`. The in-process `@tool run_athena_query` in `agents/unified_agent/agent.py` is the single data-plane entry point.

Impact on deploy:
- `deploy.sh agentcore athenamcp` is the target name (old: `s3tablesmcp`).
- Runtime name is `AthenaMcp` (old: `S3TablesMcp`). Re-running `deploy.sh agentcore all` on an account that previously deployed `S3TablesMcp` creates the new runtime alongside the old one; delete the old `S3TablesMcp` runtime manually after re-binding.
- Gateway target name is `athena-mcp` (old: `s3-tables-mcp`). `bind.sh` deletes+recreates the target so the name flips on next bind.
- The LLM now sees only `athena-mcp___list_tables` (old: `s3-tables-mcp___query_s3_tables` + `s3-tables-mcp___list_tables`). The Unified Agent prompt has been cleaned up to no longer mention `query_athena` at all.
