# Deploy on AWS

This is the full cloud path for AgenticWorkbook V1. V1 is not ready. The short local path, which needs no AWS account, is in the README under Evaluate it. The local commands are repeated here so this page stands alone.

The scripts refuse an environment value that still contains `<` or `>`.

## Local check

Python 3.11 or newer. On Debian or Ubuntu, `python3 -m venv` needs the `python3-venv` package. Node.js 18 or newer for the Node checks. From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r scripts/requirements.txt pytest
python scripts/generate_dataset.py --out build/dataset
python scripts/ask_local.py "How did the Blueberry Bash promo perform?"
python -m pytest
node --check excel-addin/taskpane.js
node excel-addin/test/apply-sheet-writes.test.js
node excel-addin/test/preview-gate.test.js
```

`scripts/ask_local.py` sets `EXECUTION_MODE=local` and does not call AWS. `python -m pytest` covers the local shell and the offline V1 tests with a stubbed AWS Context client.

`node --check excel-addin/taskpane.js` is a syntax check. `node excel-addin/test/apply-sheet-writes.test.js` checks the preview plan: new, replace, append, formula counts, and chart notes. It does not need `npm install`. `node excel-addin/test/preview-gate.test.js` checks that an official preview shows the value, the written definition, and the definition source.

## Deploy with one template

One CloudFormation stack creates everything the runtime needs: the demo bucket with the synthetic dataset, the Glue database and tables, least privilege roles, the Bedrock AgentCore runtime, and, in the default `context` mode, the AWS Context ontology, Glue connection, agent context, metric definitions, and verified queries.

V1 is the documented default for AWS deployment. `AGENT_LOOP` stays `0`. That flag is the V2 preview.

### Before you start

1. AWS CLI v2, signed in to an account where you can create IAM roles, S3 buckets, Glue databases, Lambda functions, AWS Context resources, and AgentCore runtimes. Region `us-east-1` is the tested region.
2. Any Bedrock or AWS Context model access the account requires for retrieval.
3. For sign in from Google Sheets or Excel, create the OAuth client yourself (a Google Cloud OAuth client, or a Microsoft Entra ID app registration). Without one, the runtime accepts IAM SigV4 calls only.

### Deploy

```bash
aws cloudformation deploy \
  --template-file infra/agenticworkbook.yaml \
  --stack-name agentic-workbook \
  --capabilities CAPABILITY_IAM
```

That uses every default: SigV4 sign in, V1 `context` mode, planning loop off. Add `--parameter-overrides` to change any of these:

| Parameter | Default | What it does |
| --- | --- | --- |
| `NamePrefix` | `agentic_workbook` | Runtime name and Glue database prefix. Use a new prefix for a second stack in the same account. |
| `ModelId` | `us.anthropic.claude-haiku-5-5` | Bedrock model or inference profile id. |
| `ExecutionMode` | `context` | `context` is V1. It creates AWS Context and answers through AgenticRetrieveStream plus the Policy Checker. `local` evaluates the handbook inside the runtime. |
| `OidcDiscoveryUrl` | empty | OpenID Connect discovery URL. Empty means SigV4 only. Google: `https://accounts.google.com/.well-known/openid-configuration`. Entra ID: `https://login.microsoftonline.com/<TENANT_ID>/v2.0/.well-known/openid-configuration`. |
| `OidcAudience` | empty | Allowed token audience. Google: the OAuth client id. Entra ID: the API audience. |
| `AgentLoop` | `0` | V2 preview. `1` turns on the workflow router and planning loop. The runtime name then ends in `_pilot`. |
| `ReleaseBundleUrl` | latest GitHub release asset | HTTPS URL of the release bundle. See below. |
| `EnableRulebookAgent` | `false` | `true` adds a separate runtime for the Rulebook Intake Agent. See below. |

Example with Google sign in:

```bash
aws cloudformation deploy \
  --template-file infra/agenticworkbook.yaml \
  --stack-name agentic-workbook \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    OidcDiscoveryUrl=https://accounts.google.com/.well-known/openid-configuration \
    OidcAudience=<GOOGLE_OIDC_CLIENT_ID>
```

The stack outputs `AgentRuntimeArn` for SigV4 calls and `AgentRuntimeUrl` for the Sheets and Excel clients.

### V1 setup script

The stack custom resource publishes the V1 graph. You can also create or update the same graph with the setup script. IDs come from environment variables or flags.

```bash
export AWS_REGION=us-east-1
export AWS_ACCOUNT_ID=<ACCOUNT_ID>
export GLUE_DATABASE=<GLUE_DATABASE>
export INGESTION_ROLE_ARN=<INGESTION_ROLE_ARN>
python scripts/setup_v1_context.py
```

Optional ids, when the ontology, connection, or agent context already exist: `ONTOLOGY_ID`, `CONNECTION_ID`, `AGENT_CONTEXT_ID`. If `ONTOLOGY_ID` is set, setup reuses that ontology and does not create a second one. The context API cannot update an ontology. If the stored definitions differ from the policy, setup stops and says a new ontology is needed, unless `--allow-ontology-mismatch` is passed. Optional policy and ontology paths: `POLICY_PATH`, `ONTOLOGY_PATH`. `python scripts/setup_v1_context.py --dry-run` prints the metric and template ids and does not call AWS.

Use a dedicated agent context for V1. The retrieval instruction applies to the whole agent context. Setup writes that instruction from the policy file and ontology, including the subject type, default period, breakdown dimensions, and the `READING` block the agent must return. The generated instruction must stay within 2048 characters. Setup refuses to replace a retrieval instruction it did not write, unless you pass `--overwrite-instruction`. Running setup again with the same ids updates the existing graph.

The script prints `ONTOLOGY_ID`, `CONNECTION_ID`, and `AGENT_CONTEXT_ID`. Put those values in the runtime environment. Do not commit them.

### The release bundle

The runtime code is a zip with its Python dependencies, so the stack copies it from a release bundle instead of building it. The bundle holds the runtime zip, the dataset Parquet files, the handbook and memos, the V1 policy, and the AWS Context setup function.

1. `.github/workflows/release.yml` builds the bundle and attaches it to a GitHub release when a `v*` tag is pushed. The default `ReleaseBundleUrl` points at the latest release.
2. To build it yourself (for a fork or a code change), run `python scripts/build_release_bundle.py`, upload `build/release/agenticworkbook-bundle.zip` to any HTTPS location the stack can read (for example `aws s3 presign` on a private object), and pass that URL as `ReleaseBundleUrl`.

To ship new code, update the stack with a new bundle URL. The runtime picks up the new zip because its S3 key follows the zip checksum.

### What is native and what is not

1. Native CloudFormation: the S3 bucket, Glue database and tables, IAM roles, Lambda functions, and the runtime (`AWS::BedrockAgentCore::Runtime`).
2. Custom resource `SeedBundle`: a small Lambda copies the release bundle into the bucket on create, and empties the bucket on delete so the stack deletes cleanly.
3. Custom resource `AgentContext` (context mode only): CloudFormation has no AWS Context resource types, so a Lambda creates the ontology, Glue connection, and agent context, publishes metric definitions and verified queries, passes their ids to the runtime, and deletes them with the stack.

### Rulebook Intake Agent (optional)

Add `EnableRulebookAgent=true` to deploy the Rulebook Intake Agent on its own AgentCore runtime, `<NamePrefix>_rulebook_intake`, with IAM SigV4 sign in. With the default `false`, nothing changes.

1. It reads a handbook and proposes a structured rulebook. Plain code checks the proposal and returns a status such as `AWAITING_APPROVAL`, `NEEDS_HUMAN_REVIEW`, `UNCHANGED`, or `REJECTED`.
2. It never publishes. The runtime has no approval path, it ignores approval fields in a request, and its role can only call the model and write logs. Rule changes always wait for the rulebook owner to approve them outside this runtime.
3. It needs a release bundle that includes `agentcore/rulebook-intake.zip`. Bundles built by this version do.

```bash
aws cloudformation deploy \
  --template-file infra/agenticworkbook.yaml \
  --stack-name agentic-workbook \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides EnableRulebookAgent=true ReleaseBundleUrl=<BUNDLE_URL>
```

### Call it and remove it

```bash
export AGENT_RUNTIME_ARN=$(aws cloudformation describe-stacks --stack-name agentic-workbook \
  --query "Stacks[0].Outputs[?OutputKey=='AgentRuntimeArn'].OutputValue" --output text)
python scripts/invoke_agentcore.py --auth sigv4 --prompt "Blueberry Bash promo lift"
aws cloudformation delete-stack --stack-name agentic-workbook
```

A V1 call also needs a team role in the payload. The invoke script can send the prompt. For a full V1 check, include `role`, for example `merchandising_analyst`.

Deleting the stack removes the runtime, the AWS Context resources, the bucket and its objects, the Glue tables, and the roles. CloudWatch log groups stay until you delete them.

The production intake add-on is still a separate, optional stack: [production/infra/README.md](../production/infra/README.md).

## Step by step scripts

The scripts below are the older, longer path. They still work and give finer control. The one template path above replaces them for a normal V1 deploy.

### Prerequisites

1. AWS CLI v2, configured for an account where you can create IAM roles, S3 buckets, and Glue databases.
2. Python 3.11 or newer for the dataset scripts and the local shell. The AgentCore code package itself targets Python 3.13.
3. Node.js 18 or newer, only if you sideload the Excel add-in.

### Foundation stack

```bash
aws cloudformation deploy --template-file infra/cloudformation.yaml --stack-name agentic-workbook-foundation --capabilities CAPABILITY_NAMED_IAM
```

This creates the demo bucket (public access blocked, server side encryption on), the Glue database, and the least privilege roles. Copy the stack outputs into `.env`: `DemoBucketName`, `GlueDatabaseName`, `RuntimeRoleArn`, `IngestionRoleArn`, and `DataAccessRoleArn`.

`DataAccessRole` is optional at query time. Leave `DATA_ACCESS_ROLE_ARN` unset and AWS Context reads with the caller credentials. `AgentContextId` defaults to `*` so the runtime role can exist before the agent context does. After setup prints `AGENT_CONTEXT_ID`, update the stack parameter to that id if you want the permission narrowed.

AWS Context and Bedrock AgentCore Runtime are not in this template. The scripts provision them after the foundation stack: `scripts/setup_v1_context.py`, then `scripts/deploy_agentcore.py` or `scripts/deploy_agentcore_oidc.py`.

Fallback: create the same roles by hand from `iam/`. Replace `<ACCOUNT_ID>`, `<REGION>`, `<DEMO_BUCKET>`, and `<AGENT_CONTEXT_ID>` in those JSON files before you attach them.

### Data, context, and the runtime

```bash
cp .env.example .env
python -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt
set -a
source .env
set +a
python scripts/generate_dataset.py --out build/dataset
python scripts/provision_data.py --data build/dataset
python scripts/setup_v1_context.py
python scripts/deploy_agentcore_oidc.py --idp google --client-id "$GOOGLE_OIDC_CLIENT_ID" --with-dependencies
```

`setup_v1_context.py` prints `ONTOLOGY_ID`, `CONNECTION_ID`, and `AGENT_CONTEXT_ID`. Put those values into `.env` before the deploy. Set `EXECUTION_MODE=context` for V1.

Company sign-in for Microsoft Entra ID instead of Google:

```bash
python scripts/deploy_agentcore_oidc.py --idp entra --client-id "$ENTRA_CLIENT_ID" --with-dependencies
```

`--package-only` writes the zip and does not call AWS. The zip root `main.py` is the shim in `agent/runtime_entry.py`.

## Call the runtime

```bash
python scripts/invoke_agentcore.py --auth sigv4 --prompt "Blueberry Bash promo lift"
python scripts/invoke_agentcore.py --auth jwt --prompt "Blueberry Bash promo lift"
```

JWT mode reads `AGENT_RUNTIME_URL` and `AGENT_JWT`. SigV4 mode reads `AGENT_RUNTIME_ARN`.

## What the runtime returns

The entrypoint in `agent/main.py` uses local mode unless `EXECUTION_MODE` is `context`. Local mode returns `run_governed`. V1 context mode returns the Policy Checker result.

V1 writes:

1. A plan the client can preview before any write, when the outcome is official.
2. The official value, the metric's written definition, and that definition's source.
3. A sourced value cell, `=value+N("...")`, so the formula bar keeps the provenance note.
4. `decision` values `ANSWER`, `EXPLORATORY`, `ASK`, `STOP`, and `DENIED`, plus `outcome` values `official`, `exploratory`, `ask`, `stop`, and `denied`.

Role enforcement stays in our code. Passing user identity through to AWS Context is not built. Team roles come from add-in settings and are not verified sign-in.

## Client setup

Google Sheets: [apps-script/README.md](../apps-script/README.md). Set script property `CALLER_ROLE` to the team role. The default is `merchandising_analyst`.

Excel: [excel-addin/README.md](../excel-addin/README.md). Set Team role in Settings. The default is `merchandising_analyst`.

Both clients send the question, a short history, and the team role.

## Repository

```text
agent/            AgentCore entrypoint, local shell, and V1 Policy Checker
apps-script/      Google Sheets add-on
excel-addin/      Excel Office.js task pane
context/          Handbook, Turtle ontology, V1 policy, regional memos
docs/             This deploy guide
infra/            One template stack, its Context setup function, and the older foundation stack
scripts/          Dataset, Glue, V1 AWS Context setup, AgentCore deploy, local ask
iam/              Role JSON fallback, same permissions as the stack
tests/            pytest for the shell and the offline V1 path
production/       Optional intake add-on
```

## Live checks still needed

This change was completed offline. These checks still need a live AWS account:

1. Create the stack in `context` mode and confirm the custom resource publishes the ontology, metric definitions, and verified queries.
2. Call `AgenticRetrieveStream` on a live agent context and confirm citations include metric nodes.
3. Confirm `ExecuteSql` reruns stay within 2 concurrent queries per account.
4. Confirm an official add-in preview shows the value, definition, and source from a live run.
5. Confirm a missing role and a shopper contact request are refused before any AWS Context call on the deployed runtime.
6. Confirm least privilege runtime permissions are enough for retrieve, search, and ExecuteSql, and no broader.

## Secrets and placeholders

No account id, access key, runtime id, context id, or OIDC client id belongs in this tree. Use `<ACCOUNT_ID>`, `<DEMO_BUCKET>`, `<AGENT_CONTEXT_ID>`, `<CONNECTION_ID>`, and `<GOOGLE_OIDC_CLIENT_ID>`. The contact email in `README.md` and on the demo page is the only personal email.
