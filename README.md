# Semantic Lakehouse Demo

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Node.js 18+](https://img.shields.io/badge/node.js-18%2B-green.svg)](https://nodejs.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)
[![AWS CloudFormation](https://img.shields.io/badge/deploy-CloudFormation-orange.svg)](#aws-deployment)

A full-stack **Customer 360 analytics platform** that builds a semantic layer over a lakehouse architecture. Ingest Iceberg/S3 Tables data, construct an ontology graph in Amazon Neptune, and explore it through a React frontend with natural language queries powered by AI agents.

![Semantic Lakehouse Demo](/images/screenshot1.png)


## Key Features

- **Interactive Ontology Graph** — D3.js force-directed visualization with zoom, pan, drag, and detail panels
- **Natural Language Queries** — Ask questions in plain English; an AI agent translates them to SQL and runs them against your data
- **Semantic Graph Queries** — Traverse relationships between tables, columns, and business entities
- **AI Agents on AgentCore** — Strands Agents SDK + Claude Sonnet 4, deployed to AWS Bedrock AgentCore Runtime
- **Lake Formation identity propagation** — Per-caller STS credentials; Athena/Glue/S3 enforce LF policies against the end user, not the agent's role
- **MCP Integration** — Custom Athena MCP + custom Neptune MCP (modeled on [AWS Labs Neptune MCP](https://awslabs.github.io/mcp/servers/amazon-neptune-mcp-server)), fronted by AgentCore Gateway
- **One-Click Deploy** — Single CloudFormation template provisions the entire stack (VPC, Neptune, Fargate, Cognito, CloudFront)

---

## Table of Contents

- [Architecture](#architecture)
- [Components](#components)
- [Project Structure](#project-structure)
- [Quick Start (Local)](#local-development)
- [AWS Deployment](#aws-deployment)
- [Security](#security)
- [Tech Stack](#tech-stack)
- [Contributing](#contributing)
- [License](#license)

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    Frontend (CloudFront + S3)                │
│  ┌──────────┐  ┌──────────────┐  ┌───────────────────────┐  │
│  │ D3.js    │  │ Semantic     │  │ NLP Query / Semantic  │  │
│  │ Ontology │  │ Search       │  │ Query Panels          │  │
│  │ Graph    │  │ Toolbox      │  │                       │  │
│  └──────────┘  └──────────────┘  └───────────────────────┘  │
└──────────────────────────┬──────────────────────────────────┘
                           │ JWT (Cognito ID token)
                           ▼
┌──────────────────────────────────────────────────────────────┐
│              API Service (Fargate — Thin Proxy)              │
│  FastAPI + JWT validation (RS256, cached JWKS)               │
│  Forwards ID token to AgentCore Runtime via raw HTTPS        │
│  GET /ontology  POST /ontology/sync                          │
│  POST /query/nlp  POST /query/semantic                       │
└────────┬─────────────────────────────────────────────────────┘
         │ Authorization: Bearer <id_token>  (CUSTOM_JWT)
         ▼
┌──────────────────────────────────────────────────────────────┐
│                   AgentCore Runtime                           │
│  ┌──────────────────────┐  ┌──────────────────────────────┐  │
│  │ Unified Agent        │  │ Ontology Builder Agent       │  │
│  │ (Strands + Claude    │  │ (Strands + Glue + Neptune)   │  │
│  │  Sonnet 4)           │  │  Direct boto3 — no MCP       │  │
│  │                      │  │                              │  │
│  │ Local @tool:         │  │ Scrape → Build → Push        │  │
│  │   run_athena_query   │  │                              │  │
│  │   (Identity Pool →   │  │                              │  │
│  │    per-caller STS)   │  │                              │  │
│  │                      │  │                              │  │
│  │ Gateway MCP tools:   │  │                              │  │
│  │   Neptune MCP        │  │                              │  │
│  │   (list_tables only  │  │                              │  │
│  │    from Athena MCP)  │  │                              │  │
│  └──────────┬───────────┘  └──────────────────────────────┘  │
└─────────────┼────────────────────────────────────────────────┘
              │ OAuth client_credentials (Cognito M2M)
              ▼
┌──────────────────────────────────────────────────────────────┐
│                   AgentCore Gateway (MCP)                     │
│  ┌─────────────────────┐  ┌─────────────────────┐           │
│  │  Athena MCP Server  │  │ Neptune MCP Server  │           │
│  │   (list_tables —    │  │ (run_gremlin_query, │           │
│  │    schema only)     │  │  get_neptune_schema)│           │
│  └──────────┬──────────┘  └──────────┬──────────┘           │
└─────────────┼────────────────────────┼───────────────────────┘
              ▼                        ▼
        Athena → S3 Tables       Neptune (Gremlin)
        (Iceberg)                (IAM auth)
```

> **Note on the NLP data path.** The Athena MCP no longer exposes a `query_athena` tool; it only offers `list_tables` for schema discovery. All data-plane reads go through a **local** `@tool run_athena_query` in the Unified Agent, which uses per-caller STS credentials from the Cognito Identity Pool so Lake Formation can enforce policies against the caller's role (Admin or BI) instead of the MCP's execution role. See [Authentication and Access Control](#authentication-and-access-control).

### Auth Chain

```
Frontend → (Cognito ID token) → Fargate API → (raw HTTPS, Bearer id_token) → AgentCore Runtime (CUSTOM_JWT)
  → Unified Agent
     ├─ NLP reads  → Cognito Identity Pool → per-caller STS → Athena/Glue/S3 (Lake Formation enforced)
     └─ Semantic   → (Cognito M2M OAuth) → AgentCore Gateway → (IAM SigV4) → Neptune MCP → Neptune
```

Ontology sync takes a different path (`boto3 invoke_agent_runtime` + SigV4 → Ontology Builder → direct Gremlin). Details in [`AGENTS.md`](AGENTS.md).

---

## Components

### Data Layer
- **S3 Tables (Iceberg)** — 7 Customer 360 tables: customers, customers_external, sales_transactions, customer_profiles, products, promotions, interactions
- **AWS Glue Catalog** — Table metadata, schema definitions, partition info
- **Amazon Neptune** — Ontology graph store with table/column vertices and relationship edges

### API Service (`api/`)
- **FastAPI** thin proxy with JWT authentication (Cognito)
- Invokes agents via `boto3.client("bedrock-agent-runtime")` — no Strands SDK dependency
- Endpoints: `GET /ontology`, `POST /ontology/sync`, `POST /query/nlp`, `POST /query/semantic`
- 60-second timeout on agent invocations, structured JSON logging
- Mock mode when `SKIP_AUTH=true` or agent ARNs not configured
- Runs on Fargate behind an ALB

### AI Agents (`agents/`)

Built with [Strands Agents SDK](https://strandsagents.com/) + Claude Sonnet 4, deployed to AWS Bedrock AgentCore Runtime as independently deployable units. We run **two agents** with distinct responsibilities:

| Agent | Directory | What it does | Invoked by | Tools / Data |
|-------|-----------|--------------|-----------|--------------|
| **Unified Agent** | `agents/unified_agent/` | Serves user-facing queries. One Claude Sonnet 4 agent that routes on a ``queryType`` field. For ``nlp``: translates natural language to SQL and calls the **local** `run_athena_query` tool (per-caller STS credentials from the Cognito Identity Pool — Lake Formation enforces against the caller's IAM role). For ``semantic``: translates natural language to Gremlin and calls Neptune MCP tools over the AgentCore Gateway. Returns structured JSON consumable by the UI. | API (`POST /query/nlp`, `POST /query/semantic`) | Local: in-process Athena (per-caller STS). Gateway MCP: Neptune MCP + Athena MCP `list_tables` for schema discovery |
| **Ontology Builder** | `agents/ontology_builder/` | Materialises the ontology graph. Scrapes the Glue Catalog directly (boto3, no MCP), infers foreign-key / many-to-many relationships from column names and a known Customer 360 relationship map, then writes vertices + edges to Neptune via SigV4-signed Gremlin. | API (`POST /ontology/sync`) | Glue Catalog + Neptune (direct, no Gateway) |

The split exists because each agent has different needs:

- The **Unified Agent** is *reactive* — one invocation per user query, needs access to multiple data systems for ad-hoc exploration, and benefits from the Gateway's centralised auth/tool registry for the parts of the workload that don't need per-caller identity (Neptune reads).
- The **Ontology Builder** is a *pipeline step* — triggered from the UI as a one-off sync, does deterministic work on the Glue metadata, and writes a known graph shape. Going through a Gateway here would add latency and an extra auth hop for no benefit, so it talks to Glue and Neptune directly.

A third, subtler reason drives the local `run_athena_query` on the Unified Agent: Lake Formation authorizes against the principal making the Athena call. If the agent goes through the MCP/Gateway path for data reads, every call runs as the MCP's execution role and LF applies the same grants to every caller. Keeping the Athena reads in-process — with credentials the agent freshly exchanged for the caller via the Cognito Identity Pool — is what makes the admin / BI persona split real.

Each agent directory is self-contained with `agent.py` (logic), `main.py` (AgentCore Runtime entrypoint), and `requirements.txt`, deployed via the AgentCore CLI from `scripts/agentcore.sh`.

### MCP Servers (behind AgentCore Gateway)

The Unified Agent reaches Neptune through AWS Bedrock AgentCore Gateway, which brokers tool discovery, Cognito OAuth authorisation, and IAM SigV4 to the backend. Two MCP servers sit behind the Gateway:

| MCP Server | Directory | Source | Tools exposed | Purpose |
|------------|-----------|--------|---------------|---------|
| **Neptune MCP** | `agents/neptune_mcp/` | Custom (~300 LOC) — `FastMCP` + boto3 SigV4 + `requests` POST to `/gremlin`, with an in-process TTL cache for schema (5 min) and status (30 s) | `get_neptune_status`, `get_neptune_schema`, `run_gremlin_query`, `invalidate_neptune_schema_cache` | Query Neptune for the semantic graph |
| **Athena MCP** | `agents/athena_mcp/` | Custom (~60 LOC) — `FastMCP` + boto3 Glue client | `list_tables` | Schema discovery only. A prior `query_athena` tool was removed because MCP invocations run under the MCP's execution role and defeat Lake Formation; data-plane reads now go through the Unified Agent's in-process `run_athena_query` tool |

Both servers are deployed to AgentCore Runtime as containers, registered as Gateway targets with `GATEWAY_IAM_ROLE` credentials (service `bedrock-agentcore`), and reached by agents as normal MCP tools over HTTP. The Neptune MCP runs in **VPC mode** (private subnets + the `AgentCoreSecurityGroup`) so it can reach Neptune, which is VPC-private. The Athena MCP runs outside the VPC because Glue (its only backend now that `query_athena` has been removed) is a regional-public service.

> **Rename + removal note:** this MCP was previously called `s3_tables_mcp` with a primary tool `query_s3_tables`. It was renamed to `athena_mcp` / `query_athena` because the server was a thin Athena wrapper. `query_athena` has since been removed — MCP tool invocations run under the MCP's execution role, which defeats Lake Formation per-caller enforcement — so the MCP now exposes only `list_tables` (schema discovery). The name `athena_mcp` is kept to avoid churn in Gateway target IDs, stack outputs, and historical specs. The runtime name is `AthenaMcp` and the Gateway target name is `athena-mcp` (the old `S3TablesMcp` / `s3-tables-mcp` names will be replaced automatically on the next `deploy.sh agentcore` + `deploy.sh bind`).

### Frontend (`frontend/`)
- **Vite + React + TypeScript** SPA served via CloudFront + S3
- **D3.js** force-directed ontology graph with zoom, pan, drag, hover tooltips, click detail panels
- **Semantic Search** — debounced client-side filtering over ontology entities
- **NLP Query Panel** — natural language input with sortable, paginated results table
- **Semantic Query Panel** — graph query input with matched nodes/edges display
- **Cognito** authentication with JWT token management

### Infrastructure (`infra/`)
Single CloudFormation template provisioning: VPC, Neptune, ECS/Fargate, ALB, Cognito, S3, CloudFront, Glue, IAM roles (including AgentCore Runtime agent execution role), KMS, CloudWatch, ECR, and custom resources for automated setup.

### Data Generation (`scripts/`)
- `generate_data.py` — Generates 1000+ customers, 5000+ transactions, 500+ products, etc. with referential integrity using Faker
- `upload_data.py` — Uploads Parquet files to S3 and registers Iceberg tables in Glue Catalog

---

## Project Structure

```
semantic-lakehouse-demo/
├── agents/                         # AI agents + MCP servers (deployed to AgentCore Runtime)
│   ├── unified_agent/              # Unified NLP + semantic query agent
│   │   ├── agent.py                # Local @tool run_athena_query + Strands Agent factory
│   │   ├── main.py                 # AgentCore Runtime entrypoint (sets caller context)
│   │   ├── gateway_auth.py         # Cognito OAuth for AgentCore Gateway
│   │   ├── requirements.txt        # strands-agents, strands-agents-tools, boto3, PyJWT
│   │   └── .bedrock_agentcore.yaml # AgentCore Runtime deploy config (CUSTOM_JWT)
│   ├── ontology_builder/           # Ontology builder agent
│   │   ├── agent.py                # Glue scraping + Neptune graph push
│   │   ├── requirements.txt        # strands-agents, boto3, requests
│   │   └── .bedrock_agentcore.yaml # AgentCore Runtime deploy config (default SigV4)
│   ├── athena_mcp/                 # Athena MCP Server (FastMCP + boto3 Athena)
│   └── neptune_mcp/                # Neptune MCP Server (FastMCP + SigV4 Gremlin)
├── api/                            # FastAPI backend (thin proxy)
│   ├── app.py                      # Endpoints + JWT auth
│   ├── agent_client.py             # Dual-transport: raw HTTPS (CUSTOM_JWT) + boto3 (SigV4)
│   ├── neptune_client.py           # Neptune Gremlin HTTP client for GET /ontology
│   ├── Dockerfile                  # Container image (no agents/ copied)
│   └── tests/                      # Unit, property, and integration tests
├── frontend/                       # Vite + React + TypeScript
│   └── src/
│       ├── auth/                   # Cognito auth provider + protected routes
│       ├── api/                    # Axios client with JWT interceptor
│       ├── components/             # OntologyGraph (D3), SemanticSearch, Layout
│       ├── context/                # Shared ontology state + highlighting
│       └── pages/                  # OntologyPage, NLPQueryPage, SemanticQueryPage
├── infra/
│   ├── template.yaml               # CloudFormation template (full stack)
│   └── lambdas/                    # Custom-resource Lambdas (Cognito password setter)
├── scripts/
│   ├── deploy.sh                   # Entry point — dispatches to infra/update/agentcore/bind/lf-setup/teardown
│   ├── infra.sh                    # Stack deploy, API build, sample data, frontend
│   ├── update.sh                   # API + frontend rebuild (no CFN changes)
│   ├── agentcore.sh                # AgentCore Gateway + MCP servers + agents
│   ├── agentcore_config_patcher.py # Patches `.bedrock_agentcore.yaml` with CUSTOM_JWT + header allowlist
│   ├── bind.sh                     # Register gateway targets + wire Fargate env vars
│   ├── lf-setup.sh                 # boto3 entrypoint for Lake Formation grants
│   ├── lf_setup.py                 # LF grants + data-cell filter (idempotent)
│   ├── common.sh                   # Shared helpers sourced by the above
│   ├── generate_data.py            # Sample data generation (Faker + Parquet)
│   ├── upload_data.py              # S3 upload + Glue Catalog registration
│   └── tests/                      # Data generation, LF setup, and password policy tests
├── .kiro/specs/                    # Design specs (historical; see AGENTS.md for current state)
├── pyproject.toml                  # Python deps (strands-agents in optional [agents] group)
├── AGENTS.md                       # Guidance for coding agents working in this repo
├── docker-compose.yml              # Local development
└── .env.example                    # Environment variable reference
```

---

## Local Development

### Prerequisites
- Python 3.10+
- [uv](https://docs.astral.sh/uv/) (Python package manager)
- Node.js 18+
- Docker

### Quick Start

```bash
# 1. Install Python dependencies
uv sync --extra test

# 2. Install frontend dependencies
cd frontend && npm ci && cd ..

# 3. Create .env from example
cp .env.example .env
# Edit .env — for local dev, set BOTH:
#   SKIP_AUTH=true
#   ALLOW_UNSAFE_DEV_MODE=1

# 4. Start the API (Docker)
docker compose up --build

# 5. Start the frontend (separate terminal)
cd frontend && npm run dev
```

The app is at **http://localhost:3000**. With the dev-mode flags set, authentication is bypassed and the API returns mock data for all agent endpoints.

**Dev-mode safety.** `SKIP_AUTH=true` alone is not sufficient to activate the auth bypass. Three independent signals must coincide:

1. `SKIP_AUTH=true`
2. `ALLOW_UNSAFE_DEV_MODE=1`
3. The `/workspace/.dev-mode-allowed` marker file inside the container (baked into the `dev` Docker stage by `docker-compose.yml` — absent from the production `api/Dockerfile` default target).

Additionally, dev mode is refused at startup when `ECS_CONTAINER_METADATA_URI` is set (Fargate/ECS), so a production task definition that accidentally ships `SKIP_AUTH=true` cannot bypass auth — the fail-closed behaviour is logged as an error. See `api/dev_mode.py` for the implementation and `/api/_dev_mode` for a probe endpoint that returns 200 only when dev mode is active (useful for CloudWatch alarms).

#### Verifying the dev-mode gate

The gate has five distinct branches. You can exercise all of them locally with Docker; each scenario has a deterministic expected outcome.

| # | Scenario | Probe (`GET /api/_dev_mode`) | Auth-gated call | Log signal |
|---|---|---|---|---|
| 1 | `SKIP_AUTH=false` (production defaults) | `404` | `401` | (none) |
| 2 | `SKIP_AUTH=true` only | `404` | `401` | `WARNING dev_mode: partial match ... Missing: ALLOW_UNSAFE_DEV_MODE=1` |
| 3 | All three signals (env + env + dev image) | `200` + `"dev_mode": true` payload | `200` + `"_mock": true` mock body | `WARNING dev_mode: ... DEV MODE ACTIVE` banner |
| 4 | Both env flags but base (production) image | `404` | `401` | `WARNING dev_mode: partial match ... Missing: marker=/workspace/.dev-mode-allowed` |
| 5 | All three signals + `ECS_CONTAINER_METADATA_URI` set | `404` | — | `ERROR dev_mode: refusing to enable ... managed compute` |

Run-through commands:

```bash
# Wait-for-ready helper you can source into each block
wait_ready() {
  local url="$1"
  for i in $(seq 1 30); do
    code=$(curl -sS -o /dev/null -w "%{http_code}" "$url" 2>/dev/null)
    [[ "$code" = "200" ]] && return 0
    sleep 1
  done
  return 1
}

# --- 1. production-like boot ---
docker compose down -v 2>/dev/null || true
SKIP_AUTH=false ALLOW_UNSAFE_DEV_MODE=0 docker compose up --build -d api
wait_ready http://localhost:8000/
curl -sS -o /dev/null -w "probe: %{http_code}\n" http://localhost:8000/api/_dev_mode
curl -sS -o /dev/null -w "sync:  %{http_code}\n" -X POST http://localhost:8000/api/ontology/sync
docker compose logs api | grep -E "DEV MODE|dev_mode:" || echo "(no dev-mode log lines — expected)"
docker compose down

# --- 2. partial signals (SKIP_AUTH only) ---
docker compose down -v 2>/dev/null || true
SKIP_AUTH=true ALLOW_UNSAFE_DEV_MODE=0 docker compose up --build -d api
wait_ready http://localhost:8000/
curl -sS -o /dev/null -w "probe: %{http_code}\n" http://localhost:8000/api/_dev_mode
curl -sS -o /dev/null -w "sync:  %{http_code}\n" -X POST http://localhost:8000/api/ontology/sync
docker compose logs api | grep -E "partial match|dev_mode:"
docker compose down

# --- 3. full dev-mode activation ---
docker compose down -v 2>/dev/null || true
SKIP_AUTH=true ALLOW_UNSAFE_DEV_MODE=1 docker compose up --build -d api
wait_ready http://localhost:8000/
curl -sS http://localhost:8000/api/_dev_mode
curl -sS -X POST http://localhost:8000/api/ontology/sync -H 'Content-Type: application/json' -d '{}'
docker compose logs api | grep -E "DEV MODE ACTIVE|JWT validation bypassed"
docker compose down

# --- 4. missing marker (production image with both env flags) ---
docker compose down -v 2>/dev/null || true
docker build -f api/Dockerfile -t sl-api-prod:local --target base .
docker run --rm -d --name sl-api-prod -p 8001:8000 \
  -e SKIP_AUTH=true -e ALLOW_UNSAFE_DEV_MODE=1 -e AWS_REGION=us-east-1 \
  sl-api-prod:local
wait_ready http://localhost:8001/
curl -sS -o /dev/null -w "probe: %{http_code}\n" http://localhost:8001/api/_dev_mode
curl -sS -o /dev/null -w "sync:  %{http_code}\n" -X POST http://localhost:8001/api/ontology/sync
docker logs sl-api-prod | grep -E "partial match|marker="
docker stop sl-api-prod

# --- 5. managed-compute refusal (Fargate simulation) ---
docker build -f api/Dockerfile -t sl-api-dev:local --target dev .
docker run --rm -d --name sl-api-fargate-sim -p 8002:8000 \
  -e SKIP_AUTH=true -e ALLOW_UNSAFE_DEV_MODE=1 \
  -e ECS_CONTAINER_METADATA_URI=http://169.254.170.2/v3/fake \
  -e AWS_REGION=us-east-1 \
  sl-api-dev:local
wait_ready http://localhost:8002/
curl -sS -o /dev/null -w "probe: %{http_code}\n" http://localhost:8002/api/_dev_mode
docker logs sl-api-fargate-sim | grep -E "refusing to enable|ECS_CONTAINER_METADATA_URI"
docker stop sl-api-fargate-sim
```

Production monitoring hook: in any environment where dev mode must be off, alarm on `GET /api/_dev_mode` returning `200`. The endpoint is deliberately unauthenticated so external probes can reach it without credentials; its sole purpose is tamper evidence.

### Running Tests

```bash
# All tests
uv run pytest -v

# API tests (unit + property + integration)
uv run pytest api/tests/ -v

# Data generation tests
uv run pytest scripts/tests/ -v
```

### Environment Variables

| Variable | Description | Local Default |
|----------|-------------|---------------|
| `AWS_REGION` | AWS region | `us-east-1` |
| `COGNITO_USER_POOL_ID` | Cognito User Pool ID | placeholder |
| `COGNITO_APP_CLIENT_ID` | Cognito App Client ID | placeholder |
| `NEPTUNE_ENDPOINT` | Neptune cluster endpoint | `localhost` |
| `S3_TABLE_BUCKET` | S3 data bucket name | placeholder |
| `GLUE_DATABASE` | Glue Catalog database name | `customer360` |
| `AGENTCORE_GATEWAY_URL` | AgentCore Gateway base URL (populated by deploy) | (empty) |
| `AGENTCORE_GATEWAY_TOKEN_ENDPOINT` | Cognito token URL for Gateway OAuth | (empty) |
| `AGENTCORE_GATEWAY_CLIENT_ID` | Cognito M2M client ID for Gateway auth | (empty) |
| `AGENTCORE_GATEWAY_CLIENT_SECRET` | Cognito M2M client secret for Gateway auth | (empty) |
| `AGENTCORE_GATEWAY_SCOPE` | OAuth scope for Gateway access | (empty) |
| `AGENTCORE_RUNTIME_AGENT_ARN` | Unified agent ARN on AgentCore Runtime | (empty) |
| `AGENTCORE_ONTOLOGY_AGENT_ARN` | Ontology builder ARN on AgentCore Runtime | (empty) |
| `SKIP_AUTH` | Skip JWT auth + return mock data. Requires `ALLOW_UNSAFE_DEV_MODE=1` AND the `/workspace/.dev-mode-allowed` marker from the dev Docker stage. Refused on ECS/Fargate. | `false` |
| `ALLOW_UNSAFE_DEV_MODE` | Second flag required to activate dev-mode bypass. Set to `1` alongside `SKIP_AUTH=true`. | `0` |
| `FRONTEND_ORIGIN` | CORS origin for frontend | `http://localhost:3000` |

---

## AWS Deployment

This demo uses a **two-host deployment model** to avoid CloudShell disk-space limits:

- **AWS CloudShell** — for the initial CloudFormation stack (`deploy.sh infra`) and for app updates (`deploy.sh update`). Fast to spin up, no setup needed, and it has enough headroom for `docker build` of the API image and the Vite frontend build.
- **Admin EC2 instance** (provisioned by the stack) — for `deploy.sh agentcore`. The AgentCore CLI scaffolds and builds CDK + multiple agent containers, which easily exceeds the 1 GB CloudShell `/home` quota. The Admin instance has Docker, Node.js, Python, uv, and the AgentCore CLI pre-installed, and you connect via AWS Systems Manager Session Manager (no SSH, no public IP).

### Prerequisites

- An AWS account with **AdministratorAccess** (or equivalent IAM permissions)
- AWS CLI v2 installed locally with the [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
- A supported region for Bedrock AgentCore (e.g., `us-east-1`, `us-west-2`, `eu-north-1`)

Verify AgentCore is available in your region:
```bash
aws bedrock-agentcore-control list-gateways --region us-east-1
```
If this returns an endpoint error, pick a different region.

### Step 1: Deploy the CloudFormation Stack from CloudShell

> **Time estimate:** ~25 minutes (Neptune provisioning takes 15-20 min)
> **Where:** AWS CloudShell

Open CloudShell in your target region. Clone the repo and deploy:

```bash
git clone <your-repo-url> semantic-layer
cd semantic-layer

# Package the project
zip -r project.zip . \
  -x '.venv/*' 'node_modules/*' '.git/*' '__pycache__/*' \
  '*.pyc' 'frontend/dist/*' 'scripts/output/*' 'frontend/node_modules/*'

# Deploy the stack (CloudFormation + build API image + frontend + upload sample data)
bash scripts/deploy.sh infra project.zip \
  --email your@email.com \
  --region us-east-1
```

`deploy.sh infra` creates the stack (VPC, Neptune, Admin EC2, ECR, Cognito, ECS/ALB, CloudFront), builds and pushes the API Docker image, uploads sample data to S3 + Glue, builds the frontend, invalidates CloudFront, applies **Lake Formation grants** for the two demo personas (via `lf-setup.sh`), and **uploads `project.zip` to `s3://<data-bucket>/bootstrap/project.zip`** so the Admin EC2 can bootstrap from it. At the end it prints the CloudFront URL, the **admin + BI user passwords** (copy them now — they are not persisted), and the exact commands to run on the Admin EC2.

> **Lake Formation setup is automatic.** `deploy.sh infra` invokes `scripts/lf-setup.sh` once the CFN stack settles, which idempotently registers the data bucket with Lake Formation, grants the admin role full access to all Customer 360 tables, grants the BI role a PII-filtered view, and **revokes the default `IAMAllowedPrincipals → Super` grant** from each managed table so LF (not IAM) is the sole authoriser on the data plane. Without that revoke step LF silently falls back to plain IAM and both personas see the same data — see the [Authentication and Access Control](#authentication-and-access-control) section for the why. Preview the full plan with `bash scripts/deploy.sh lf-setup --dry-run --region us-east-1`.

<details>
<summary><strong>Stack parameters</strong></summary>

| Parameter | Flag | Default |
|-----------|------|---------|
| `DemoUserEmail` | `--email` | (empty) |
| `EnvironmentName` | `--env-name` | `demo` |
| `NeptuneInstanceSize` | `--neptune-size` | `db.t3.medium` |
| Region | `--region` | `us-east-1` |
| Stack name | `--stack-name` | `semantic-lakehouse-demo` |

</details>

<details>
<summary><strong>What gets created</strong></summary>

| Resource | Details |
|----------|---------|
| VPC + 2 public + 2 private subnets + NAT | Network isolation for Neptune, Fargate, and Admin instance |
| Admin EC2 instance (t3.medium) | Private subnet, Session Manager access, pre-installed tools |
| Amazon Neptune cluster | Encrypted, in private subnets, IAM auth |
| ECS/Fargate service + ALB | API container proxied through CloudFront at `/api/*` |
| Amazon Cognito User Pool | JWT auth for frontend + M2M OAuth client for Gateway |
| S3 buckets (data + frontend) | AES-256 encryption; data bucket has Retain policy |
| CloudFront distribution | HTTPS, SPA routing |
| AWS Glue Database | Iceberg table catalog (`customer360`) |
| ECR repository | API container image |
| AgentCore IAM roles | Gateway role + Runtime agent role |
| AgentCore security group | VPC access for MCP servers to reach Neptune |
| Lake Formation personas | Two Cognito users (`admin@unicornsells.com`, `biuser@unicornsells.com`), two IAM roles (`LakeFormationAdminRole`, `LakeFormationBIUserRole`), Cognito Identity Pool, auto-generated passwords in Secrets Manager |
| KMS key + VPC Flow Logs | Encryption + network audit |

</details>

At this point the app is live with **mock data**. Log in at the CloudFront URL and explore the UI while continuing to Step 2.

### Step 2: Connect to the Admin EC2 Instance

> **Where:** your local machine (or any shell with AWS CLI + Session Manager plugin)

```bash
# Get the instance ID from stack outputs
INSTANCE_ID=$(aws cloudformation describe-stacks \
  --stack-name semantic-lakehouse-demo --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='AdminInstanceId'].OutputValue" \
  --output text)

# Connect via Session Manager (no SSH keys needed)
aws ssm start-session --target $INSTANCE_ID --region us-east-1
```

Once connected, **immediately elevate to root** with `sudo -i`. The Session Manager default user (`ssm-user`) cannot write to `/usr/lib/nodejs*/lib/node_modules`, which breaks `npm install -g aws-cdk` during `deploy.sh agentcore`:

```bash
sudo -i
```

The Admin EC2 is dedicated and ephemeral — running the deploy as root is the intended workflow. Session Manager sessions do not time out, so long-running deploys will not be interrupted.

### Step 3: Download the Project on the Admin EC2

> **Where:** Admin EC2 (Session Manager session, as `root` after `sudo -i`)

When `deploy.sh infra` finished in CloudShell, it printed the exact commands. They look like this (replace `<region>` with yours and use the bucket name from the CloudShell output — typically `${EnvironmentName}-data-${AccountId}-${Region}`):

```bash
# Resolve the data bucket from stack outputs so you always get the right name
DATA_BUCKET=$(aws cloudformation describe-stacks \
  --stack-name semantic-lakehouse-demo --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='DataBucketName'].OutputValue" \
  --output text)

# Download the zip deploy.sh infra uploaded
aws s3 cp s3://$DATA_BUCKET/bootstrap/project.zip ~/project.zip --region us-east-1

# Extract (clean any previous copy first)
rm -rf ~/semantic-demo && mkdir ~/semantic-demo
unzip -oq ~/project.zip -d ~/semantic-demo
cd ~/semantic-demo
```

> **Note:** the Admin EC2 prints these same commands in the Session Manager welcome banner — just log in, `sudo -i`, and copy-paste.

### Step 4: Deploy AgentCore from the Admin Instance

> **Time estimate:** ~15 minutes
> **Where:** Admin EC2 (Session Manager session)
> **Why not CloudShell:** the AgentCore CLI scaffolds a CDK project and builds multiple agent containers, easily exceeding CloudShell's 1 GB disk quota.

```bash
bash scripts/deploy.sh agentcore --region us-east-1
```

This sets up the AgentCore Gateway, deploys MCP servers and AI agents to AgentCore Runtime, registers the MCP servers as gateway targets (with IAM SigV4 auth and VPC networking for Neptune), waits for targets to become READY, and wires everything into the Fargate task.

<details>
<summary><strong>What it does (in order)</strong></summary>

1. Installs the `@aws/agentcore` CLI (local + `typescript@5` global fallback for the scaffolded CDK build) and bootstraps CDK with the AWS-managed KMS key
2. Creates the AgentCore Gateway with Cognito JWT auth + semantic search
3. Deploys the **Athena MCP Server** (custom, `agents/athena_mcp/`) to AgentCore Runtime with `AWS_REGION`, `GLUE_DATABASE`, `ATHENA_WORKGROUP`, and `ATHENA_OUTPUT_LOCATION` env vars
4. Deploys the **Neptune MCP Server** (custom, `agents/neptune_mcp/`, modeled on AWS Labs' [amazon-neptune-mcp-server](https://awslabs.github.io/mcp/servers/amazon-neptune-mcp-server)) to AgentCore Runtime in **VPC mode** (private subnets + `AgentCoreSecurityGroup` + `NEPTUNE_ENDPOINT`)
5. Registers both MCP servers as Gateway targets with `GATEWAY_IAM_ROLE` credentials (`service: bedrock-agentcore`)
6. Polls each target until status is `READY` (tool sync complete)
7. Deploys `agents/unified_agent/` to AgentCore Runtime **with CUSTOM_JWT Inbound Auth** + `Authorization` in the request-header allowlist (so the agent can read the caller's ID token off `context.request_headers`)
8. Deploys `agents/ontology_builder/` to AgentCore Runtime (VPC mode, Neptune access, default SigV4 auth — no CUSTOM_JWT)
9. Updates the Fargate ECS task with gateway URL, OAuth credentials, and agent ARNs
10. Forces a new ECS deployment

</details>

<details>
<summary><strong>Deploying a single component</strong></summary>

```bash
bash scripts/deploy.sh agentcore <target> --region us-east-1
# target: all | athenamcp | neptunemcp | unified | ontology | gateway
```

</details>

After this step, refresh the CloudFront URL — the mock-data banner disappears and real AI queries work.

### Step 5: Build the Ontology

Log in to the frontend and click the **Sync Ontology** button. The ontology builder agent scrapes the Glue Catalog and populates Neptune; the graph populates in 30–60 seconds.

### Updating After Code Changes

> **Where:** CloudShell

Re-upload the zip to CloudShell (or re-clone + re-zip) and run:

```bash
bash scripts/deploy.sh update project.zip --region us-east-1
```

Rebuilds the API Docker image + frontend, pushes to ECR/S3, registers a new ECS task definition revision, forces a new deployment, invalidates CloudFront, and **refreshes `s3://<data-bucket>/bootstrap/project.zip`** so the Admin EC2 can pull the latest code. ~5 minutes.

If you changed **agent** code (in `agents/unified_agent/` or `agents/ontology_builder/`) — or **any script under `scripts/`**, including `agentcore.sh`, `lf-setup.sh`, etc. — you need to redeploy those from the Admin EC2. The Admin EC2 runs from a local copy of the project zip, so you must re-pull it first:

```bash
# On the Admin EC2, re-pull the refreshed zip and re-extract
DATA_BUCKET=$(aws cloudformation describe-stacks \
  --stack-name semantic-lakehouse-demo --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='DataBucketName'].OutputValue" \
  --output text)
aws s3 cp "s3://$DATA_BUCKET/bootstrap/project.zip" ~/project.zip --region us-east-1
rm -rf ~/semantic-demo && mkdir ~/semantic-demo
unzip -oq ~/project.zip -d ~/semantic-demo
cd ~/semantic-demo

# Then redeploy whichever agent(s) changed
bash scripts/deploy.sh agentcore unified --region us-east-1
# or: bash scripts/deploy.sh agentcore ontology --region us-east-1
# or: bash scripts/deploy.sh agentcore all      --region us-east-1
```

> **Stale-code gotcha:** `deploy.sh update` refreshes the S3 bootstrap zip but does NOT touch the Admin EC2's extracted `~/semantic-demo` directory. Skipping the `aws s3 cp ... && unzip ...` step above means `agentcore` on the Admin EC2 runs the old code it had at `infra`-time, which can silently skip new behaviours like the `NeptuneClusterResourceId` stack-output lookup.

### Re-applying Lake Formation Grants

> **Where:** CloudShell or Admin EC2

`lf-setup` runs automatically on `deploy.sh infra` (with `--disable-iam-allowed-principals` by default — see below). Re-run it if you change the allowed tables, PII-excluded columns, or denied tables in `scripts/lf_setup.py`:

```bash
# Preview the grants without applying them (mirrors what `infra` runs)
bash scripts/deploy.sh lf-setup --dry-run --disable-iam-allowed-principals --region us-east-1

# Apply the grants (idempotent — safe to re-run)
bash scripts/deploy.sh lf-setup --disable-iam-allowed-principals --region us-east-1

# Revoke everything this script created (best-effort teardown)
bash scripts/deploy.sh lf-setup --revoke --region us-east-1

# If you need LF to stay side-by-side with the IAM fallback (e.g. another
# tool in the account expects IAM-only auth), drop the flag and re-run.
# Be aware: without the flag, LF silently defers to IAM on every managed
# table and the admin/BI personas become indistinguishable.
bash scripts/deploy.sh lf-setup --region us-east-1
```

### Teardown

> **Where:** CloudShell (or anywhere with AWS CLI)
> **Time estimate:** ~15 minutes (most of it waiting for the CFN stack delete)

The demo creates resources in **three planes** and only one of them is managed by CloudFormation. A full teardown therefore has three parts, in this order:

1. **AgentCore** — Gateway + Runtime agents + MCP servers (live outside CFN)
2. **Lake Formation** — grants against the admin / BI role ARNs (live outside CFN)
3. **CloudFormation stack** — everything else, including Neptune, Fargate, Cognito, CloudFront, ECR, VPC, IAM roles

Skipping step 1 orphans AgentCore resources that keep costing money. Skipping step 2 leaves harmless-but-cosmetic grants dangling against deleted role ARNs. Both are worth doing.

#### 1. Delete AgentCore resources

AgentCore Gateway, Runtime agents, and MCP servers are created imperatively by `scripts/agentcore.sh` and are **not** part of the CloudFormation stack. CFN will not touch them. Delete them first so their network interfaces release cleanly before the VPC is torn down.

```bash
REGION=us-east-1

# --- Gateway (delete targets first, then the gateway itself) ---
aws bedrock-agentcore-control list-gateways --region $REGION \
  --query 'items[].{name:name,id:gatewayIdentifier}' --output table

# For each gateway you want to delete:
GW_ID=<gateway-identifier>

aws bedrock-agentcore-control list-gateway-targets \
  --gateway-identifier $GW_ID --region $REGION \
  --query 'items[].targetId' --output text | tr '\t' '\n' | while read TID; do
    [ -n "$TID" ] && aws bedrock-agentcore-control delete-gateway-target \
      --gateway-identifier $GW_ID --target-id $TID --region $REGION
done

aws bedrock-agentcore-control delete-gateway \
  --gateway-identifier $GW_ID --region $REGION

# --- Runtime agents + MCP servers (4 total: unified, ontology, s3_tables_mcp, neptune_mcp) ---
aws bedrock-agentcore-control list-agent-runtimes --region $REGION \
  --query 'agentRuntimes[].{name:agentRuntimeName,id:agentRuntimeId}' --output table

# Delete each one by ID:
aws bedrock-agentcore-control delete-agent-runtime \
  --agent-runtime-id <runtime-id> --region $REGION
```

#### 2. Revoke Lake Formation grants

`deploy.sh teardown` does **not** revoke Lake Formation grants. Run the revoke step while the CFN stack (and therefore the admin / BI role ARNs) still exists:

```bash
bash scripts/deploy.sh lf-setup --revoke --region us-east-1
```

Running this after the stack is deleted still works, but LF will emit warnings about missing principals. The grants are harmless at that point — they just clutter `GetResourceLFTags` output — but cleaning them up while the roles exist is the tidiest path.

#### 3. Delete the CloudFormation stack

```bash
bash scripts/deploy.sh teardown --region us-east-1
```

This script prompts for confirmation, then:

- Empties the frontend S3 bucket (`${ENV}-frontend-${ACCOUNT}-${REGION}`) so CFN can drop it.
- Deletes the `:latest` ECR image so CFN can drop the repository.
- Runs `aws cloudformation delete-stack` and waits for completion (~10–15 min).

#### 4. Clean up resources left behind by the stack delete

CFN does not delete every resource the demo touches. Check for and manually remove these:

- **Data bucket** (`${ENV}-data-${ACCOUNT}-${REGION}`) — the `DataBucket` has `DeletionPolicy: Retain` in `infra/template.yaml`, so CFN leaves it behind (and the contents: sample data, Glue outputs, Athena query results, the `bootstrap/project.zip` for the Admin EC2). Delete it when you are sure you no longer need the data:
  ```bash
  aws s3 rm s3://${ENV}-data-${ACCOUNT}-${REGION} --recursive --region us-east-1
  aws s3api delete-bucket --bucket ${ENV}-data-${ACCOUNT}-${REGION} --region us-east-1
  ```
- **CF templates bucket** (`${ENV}-cf-templates-${ACCOUNT}-${REGION}`) — created imperatively by `scripts/infra.sh` when the template exceeds CloudFormation's 51 KB inline limit. Out-of-stack, not deleted by teardown:
  ```bash
  aws s3 rm s3://${ENV}-cf-templates-${ACCOUNT}-${REGION} --recursive --region us-east-1
  aws s3api delete-bucket --bucket ${ENV}-cf-templates-${ACCOUNT}-${REGION} --region us-east-1
  ```
- **ECR images other than `:latest`** — `deploy.sh teardown` only removes the `:latest` tag. If previous `update` runs pushed other tags, the repository delete can fail. List and purge first:
  ```bash
  aws ecr list-images --repository-name ${ENV}-semantic-lakehouse-api --region us-east-1
  aws ecr batch-delete-image --repository-name ${ENV}-semantic-lakehouse-api \
    --image-ids "$(aws ecr list-images --repository-name ${ENV}-semantic-lakehouse-api \
       --region us-east-1 --query 'imageIds' --output json)" --region us-east-1
  ```
- **AgentCore deploy logs / CodeBuild artifacts** — the AgentCore CLI creates CodeBuild projects and pushes images to its own ECR repos (one per agent / MCP server). Inspect:
  ```bash
  aws ecr describe-repositories --region us-east-1 --query 'repositories[].repositoryName'
  aws codebuild list-projects --region us-east-1
  ```
  Delete any that start with `bedrock-agentcore-` once you are done.

> **Resource-name cheat sheet.** Defaults assume `EnvironmentName=demo` and the stack name `semantic-lakehouse-demo`. If you overrode either with `--env-name` or `--stack-name` at deploy time, substitute those values.
>
> | Resource | Name pattern |
> |---|---|
> | Data bucket (retained) | `${ENV}-data-${ACCOUNT}-${REGION}` |
> | Frontend bucket (in-stack) | `${ENV}-frontend-${ACCOUNT}-${REGION}` |
> | CF templates bucket (out-of-stack) | `${ENV}-cf-templates-${ACCOUNT}-${REGION}` |
> | API ECR repository (in-stack) | `${ENV}-semantic-lakehouse-api` |
> | AgentCore ECR repositories (out-of-stack) | `bedrock-agentcore-*` |

---

## Troubleshooting

<details>
<summary><strong>CloudFormation stack stuck in CREATE_IN_PROGRESS for >30 minutes</strong></summary>

Neptune takes 15-20 min to provision. Check the Events tab in CloudFormation console for specific errors.
</details>

<details>
<summary><strong>Session Manager connection drops</strong></summary>

Reconnect with `aws ssm start-session --target <instance-id> --region <region>` and re-run the command. The scripts are idempotent (CloudFormation skips existing resources, `agentcore deploy` detects existing deploys). Unlike CloudShell, Session Manager does not have a 20-minute inactivity timeout.
</details>

<details>
<summary><strong>agentcore deploy fails with "command not found"</strong></summary>

Install it manually: `npm install -g @aws/agentcore`
</details>

<details>
<summary><strong>agentcore deploy completes but ARN is empty</strong></summary>

The script greps deploy logs for an ARN pattern. Check `/tmp/unified_agent_deploy.log` to find the ARN. You can manually set `AGENTCORE_RUNTIME_AGENT_ARN` and `AGENTCORE_ONTOLOGY_AGENT_ARN` and re-run the Fargate update step.
</details>

<details>
<summary><strong>Gateway targets stuck in CREATING / FAILED</strong></summary>

Run `aws bedrock-agentcore-control get-gateway-target --gateway-identifier <gw-id> --target-id <target-id> --region us-east-1` and check `statusReasons`. Common causes: MCP server not reachable (VPC/SG issue), tool schema uses unsupported `$ref` keywords.
</details>

<details>
<summary><strong>NLP queries return "Gateway URL not configured"</strong></summary>

Fargate didn't pick up the new env vars. Force a redeployment:
```bash
aws ecs update-service --cluster demo-cluster --service demo-api-service \
  --force-new-deployment --region us-east-1
```
</details>

<details>
<summary><strong>Neptune MCP server can't connect to Neptune</strong></summary>

The Neptune MCP server runs in VPC mode inside the same private subnets as Neptune. Verify the `AgentCoreSecurityGroup` exists and Neptune's security group allows inbound port 8182 from it. Check CloudFormation stack resources for `AgentCoreSecurityGroup`.
</details>

<details>
<summary><strong>Frontend shows Cognito auth errors</strong></summary>

CloudFront domain is auto-patched into Cognito callback URLs. If deployment just completed, wait ~5 min for CloudFront propagation and try again.
</details>

<details>
<summary><strong>BI user (biuser@unicornsells.com) sees PII columns (email / first_name / last_name)</strong></summary>

The `bi_customers_no_pii` data-cell filter is being bypassed by the default `IAMAllowedPrincipals → Super` grant on the `customers` table. Fresh `deploy.sh infra` applies `--disable-iam-allowed-principals` automatically, but older deploys didn't. Run:

```bash
bash scripts/deploy.sh lf-setup --disable-iam-allowed-principals --region us-east-1
```

Then retry the query. To confirm the fix, list the table's LF grants and verify `IAMAllowedPrincipals` is no longer listed:

```bash
aws lakeformation list-permissions \
  --resource '{"Table": {"DatabaseName": "demo_customer360", "Name": "customers"}}' \
  --region us-east-1 \
  --query 'PrincipalResourcePermissions[?Principal.DataLakePrincipalIdentifier==`IAM_ALLOWED_PRINCIPALS`]'
```
Empty array means the fallback is revoked and LF is now the sole authoriser.
</details>

---

## Security

> **This is a demo, not a production deployment.** The stack uses real AWS services (Cognito, Lake Formation, IAM, Fargate, Neptune) and applies several best practices — JWT validation with cached JWKS, per-caller LF identity propagation, private-subnet Neptune/Fargate, least-privilege IAM on most roles, CloudFront HTTPS, KMS-encrypted S3/Neptune/CloudWatch. **Do not deploy it as-is to production.** There are deliberate shortcuts documented below that you must close before handling real customer data. See [Before taking this to production](#before-taking-this-to-production) for the full checklist.

### What's in place

| Area | Implementation |
|------|---------------|
| **Authentication** | Cognito User Pool with username/password auth, JWT tokens validated on every API request |
| **Authorization** | Least-privilege IAM roles — AgentCore Runtime agent role for Bedrock/Gateway/Glue/Neptune/S3, Fargate task role for Neptune/S3/Glue/AgentCore invoke |
| **Per-caller data access** | Cognito Identity Pool → STS → per-request creds → Athena/Glue/S3; Lake Formation enforces column filters against the caller, not the agent's execution role |
| **Encryption at rest** | S3 (AES-256), Neptune (encrypted), CloudWatch Logs (KMS) |
| **Encryption in transit** | CloudFront (HTTPS), ALB (HTTP for demo — add ACM cert for production) |
| **Network isolation** | Neptune and Fargate in private subnets, ALB in public subnets; Neptune MCP deployed VPC-attached |
| **Dev mode bypass** | `SKIP_AUTH=true` alone is not enough — requires `ALLOW_UNSAFE_DEV_MODE=1` AND a filesystem marker only present in the dev Docker stage. Refused on ECS/Fargate. See `api/dev_mode.py` and `/api/_dev_mode` probe. |

### Authentication and Access Control

The demo ships with **two Cognito personas** that exercise per-caller Lake Formation enforcement on Athena queries. The same JWT the user signs in with is forwarded end-to-end to AgentCore Runtime, where the Unified Agent exchanges it (via the Cognito Identity Pool) for short-lived STS credentials scoped to the caller's IAM role. Athena/Glue/S3 calls then run under those credentials, so Lake Formation applies column and row policies against the end user — not the agent's execution role.

| Persona | Cognito group | IAM role | Access |
|---------|---------------|----------|--------|
| `admin@unicornsells.com` | `admins` | `LakeFormationAdminRole` | All 7 Customer 360 tables, all columns |
| `biuser@unicornsells.com` | `biusers` | `LakeFormationBIUserRole` | Column-filtered (PII excluded: `email`, `phone`, `address`, etc.) |

Both passwords are generated at deploy time and printed at the **end** of `bash scripts/deploy.sh infra` output — copy them from the terminal; they are not persisted. Neptune queries are unaffected (read-only, no LF enforcement).

See [`.kiro/specs/lakeformation-identity-propagation/design.md`](.kiro/specs/lakeformation-identity-propagation/design.md) for the full architecture (inbound JWT forwarding, CUSTOM_JWT Inbound Auth on AgentCore Runtime, Identity Pool STS exchange, and the teardown caveat that LF grants survive stack deletion).

### Before taking this to production

The shortcuts below are acceptable for a demo where the threat model is "an AWS admin exploring the stack in a throwaway account". Address each one before real workloads touch this.

**Transport & edge**
- **ALB terminates HTTP, not HTTPS.** `ALBListener` in `infra/template.yaml` listens on port 80. Provision an ACM certificate for your domain, add an HTTPS listener on 443, redirect 80→443, and turn the existing HTTP listener off.
- **ALB access logging is disabled.** Enable it to an S3 bucket and point a CloudWatch alarm at unusual 4xx/5xx spikes (relevant cfn-nag W52).
- **CloudFront uses the default certificate and minimum protocol.** With a custom domain + ACM cert you can also enforce TLS 1.2 minimum (cfn-nag W70). Enable access logging (W10).
- **No WAF.** Attach AWS WAF to the CloudFront distribution and/or the ALB with managed rule groups (core, SQLi, known-bad IPs) and rate-based rules for login endpoints.

**Identity & Cognito**
- **Demo personas ship with generated passwords printed to the terminal.** Delete `admin@unicornsells.com` and `biuser@unicornsells.com`, disable `AdminCreateUser` for interactive sign-up, and integrate with your IdP of record via Cognito's SAML/OIDC federation instead of password auth.
- **No MFA.** Enable MFA (TOTP or WebAuthn) on the User Pool and require it for privileged groups.
- **Advanced security mode is off.** Enable it to get automatic risk-based adaptive auth, compromised-credential detection, and user-agent/IP anomaly alerts.
- **Session lengths are short (1 h ID/access, 1 d refresh) but still demo-grade.** Decide your session policy — shorter for privileged, refresh-token revocation on role change, device tracking — and apply it deliberately rather than inheriting the demo defaults.
- **The `authenticated` fallback role on the Identity Pool points at `BiRole`.** It is never chosen at runtime thanks to `AmbiguousRoleResolution: Deny`, but treat it as defence-in-depth: swap it for a zero-privilege role so a future template edit can't accidentally expose BI data.

**IAM & least privilege**
- **AdminInstanceRole has `CloudFormationAndCDKBootstrap` with `cloudformation:*`, `iam:*Role*`, `iam:*Policy*` on `Resource: "*"`.** This is what cfn-nag F3/F38 flag. CDK bootstrap legitimately needs broad IAM, but once bootstrap is done the Admin EC2 should run with a tighter profile. Either:
  - scope the bootstrap policy to `arn:aws:iam::*:role/cdk-*` and `arn:aws:cloudformation:*:*:stack/CDKToolkit/*`, or
  - run bootstrap once from a separate short-lived role and strip the policy after.
- **`bedrock-agentcore:*` on `Resource: "*"`** is attached to the AgentCore runtime agent role and the Admin EC2 role. Tighten to `:InvokeAgent`, `:InvokeGateway` and a wildcarded ARN under your account.
- **`lakeformation:*` on `Resource: "*"`** is attached to AdminInstanceRole for `lf_setup.py`. Lake Formation doesn't support resource-level scoping for grant/revoke (documented in `infra/.cfn_nag_suppress.yaml`), so the action list is the lever — after initial setup, remove `lakeformation:Grant*` / `Revoke*` from the steady-state role and re-add only when re-running `lf-setup`.
- **Ontology Builder's IAM policy includes `neptune-db:WriteDataViaQuery`** across the entire cluster. Keep write access but tag-scope it to the ontology graph if you have more than one in the cluster.

**Data plane & Lake Formation**
- **`CreateTableDefaultPermissions` / `CreateDatabaseDefaultPermissions` still default to `IAMAllowedPrincipals: ALL`.** `deploy.sh infra` revokes this for the seven existing tables, but the **next** table created by any tool in the account will have the IAM fallback again. Run `PutDataLakeSettings` with both defaults set to `[]` to close this.
- **Data-cell filter covers three PII columns.** Review `PII_EXCLUDED_COLUMNS` in `scripts/lf_setup.py` against your actual PII/PCI surface (phone, address, DOB, government IDs) before giving any role SELECT on any customer table.
- **No row-level filters.** The demo uses column filters only. Row filters (e.g. "BI can see customers in their region") are configured the same way — add them under the `RowFilter` field of the data-cell filter and re-run `lf-setup`.
- **S3 access logging and object-level CloudTrail are off.** Enable both on the data bucket. S3 bucket has no deny-insecure-transport policy — add one.
- **Neptune audit logs are not exported.** Enable `neptune-audit` log export and ship to CloudWatch with a retention policy.

**AgentCore & LLM surface**
- **`query_athena` was removed from the Athena MCP.** The previous guardrail — "the prompt tells the LLM not to use `query_athena`" — was not enforceable because a prompt-injected query could have called the MCP path anyway, which runs under the MCP's execution role and bypasses LF. The tool is now removed from the MCP entirely; the only path that can reach Athena is the Unified Agent's in-process `run_athena_query`. The system prompt was also cleaned up to stop mentioning `query_athena` at all, since there is no longer anything to warn about.
- **No output guardrails.** Wire Amazon Bedrock Guardrails (PII redaction, denied topics, prompt-injection detection) on the Sonnet invocation.
- **No content moderation on the NLP query input.** Add Guardrails on the user-provided prompt before it reaches the agent.

**Operations**
- **Secrets Manager secrets use the default AWS-managed KMS key.** Switch to a customer-managed KMS key per environment so cross-account sharing and rotation are controllable.
- **No Secrets Manager rotation.** Configure automatic rotation on the demo-user password secrets (or delete those secrets and move to federated auth).
- **No CloudWatch dashboards or alarms.** Wire alarms on: Fargate task failures, Cognito sign-in anomalies, Lake Formation `AccessDenied` rate, AgentCore runtime errors, Bedrock throttling.
- **VPC Flow Logs are enabled** but no alerting on them. Pipe them through GuardDuty or a SIEM.
- **Single-region, single-AZ-ish deploy.** Add a DR plan before putting anything business-critical behind it.
- **The `.env` file is git-ignored but `.env.example` is real code.** Keep it that way — scrub before every push.

This list is scoped to what the demo explicitly skips or weakens. A full production review should also cover your broader AWS account hygiene (Control Tower, IAM Access Analyzer, Security Hub, Config, GuardDuty, Macie) and your SDLC (dependency scanning, container image scanning, IaC linting in CI).

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Frontend | React 18, TypeScript, Vite 5, D3.js 7, Cloudscape Design System, aws-amplify 6 |
| API | Python 3.12, FastAPI, PyJWT, boto3, uvicorn |
| Agents | Strands Agents SDK, Claude Sonnet 4, Bedrock AgentCore Runtime |
| MCP Servers | Athena MCP Server, Neptune MCP Server (via AgentCore Gateway) |
| Data | Apache Iceberg on S3 Tables, Parquet, Athena |
| Graph | Amazon Neptune (Gremlin) |
| Auth | Amazon Cognito (JWT + OAuth client_credentials) |
| Infra | CloudFormation, Fargate, ALB, CloudFront, S3, KMS |
| Testing | pytest, hypothesis (property-based testing) |
| Dev Tools | uv, Docker |

---

## Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

---

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
