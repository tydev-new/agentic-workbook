# Deploy on AWS

This is the full cloud path for AgenticWorkbook. The short local path, which needs no AWS account, is in the README under Evaluate it. The local commands are repeated here so this page stands alone.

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
```

`scripts/ask_local.py` sets `EXECUTION_MODE=local` and does not call AWS. `python -m pytest` covers quote escaping and the 255 character formula cap, intent routing, the 60 day store window (including the exact boundary), and all four sheet builders: live formulas, `+N()` notes, chart specs, and the append-only lineage schema.

`node --check excel-addin/taskpane.js` is a syntax check. `node excel-addin/test/apply-sheet-writes.test.js` checks the preview plan: new, replace, append, formula counts, and chart notes. It does not need `npm install`.

## Prerequisites

1. AWS CLI v2, configured for an account where you can create IAM roles, S3 buckets, and Glue databases, and where you can call Bedrock.
2. Model access enabled for the model id in that region. The default is `us.anthropic.claude-haiku-5-5`.
3. Python 3.11 or newer for the dataset scripts and the local shell. The AgentCore code package itself targets Python 3.13.
4. Node.js 18 or newer, only if you sideload the Excel add-in.

## Foundation stack

```bash
aws cloudformation deploy --template-file infra/cloudformation.yaml --stack-name agentic-workbook-foundation --capabilities CAPABILITY_NAMED_IAM
```

This creates the demo bucket (public access blocked, server side encryption on), the Glue database, and the least privilege roles. Copy the stack outputs into `.env`: `DemoBucketName`, `GlueDatabaseName`, `RuntimeRoleArn`, `IngestionRoleArn`, and `DataAccessRoleArn`.

`DataAccessRole` is optional at query time. Leave `DATA_ACCESS_ROLE_ARN` unset and AWS Context reads with the caller credentials. `AgentContextId` defaults to `*` so the runtime role can exist before the agent context does. After `setup_context.py` prints `AGENT_CONTEXT_ID`, update the stack parameter to that id if you want the ExecuteSql permission narrowed.

AWS Context and Bedrock AgentCore Runtime are not in this template. The scripts provision them after the foundation stack: `scripts/setup_context.py`, then `scripts/deploy_agentcore.py` or `scripts/deploy_agentcore_oidc.py`.

Fallback: create the same roles by hand from `iam/`. Replace `<ACCOUNT_ID>`, `<REGION>`, `<DEMO_BUCKET>`, and `<AGENT_CONTEXT_ID>` in those JSON files before you attach them. The stack above does that substitution with `${AWS::AccountId}` and `${AWS::Region}`.

## Data, context, and the runtime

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
python scripts/setup_context.py
python scripts/deploy_agentcore_oidc.py --idp google --client-id "$GOOGLE_OIDC_CLIENT_ID" --with-dependencies
```

`set -a` exports every variable `source .env` assigns. `set +a` turns that export behavior off again. Run those three lines in the same shell you use for the Python scripts, so `DEMO_BUCKET`, `INGESTION_ROLE_ARN`, and `RUNTIME_ROLE_ARN` are visible. Put `AGENT_CONTEXT_ID` and `CONNECTION_ID` from the `setup_context.py` output into `.env` before the deploy if the runtime should call ExecuteSql.

`provision_data.py` uploads Parquet plus the handbook, ontology, and memos, then registers the Glue tables. `setup_context.py` prints `ONTOLOGY_ID`, `CONNECTION_ID`, and `AGENT_CONTEXT_ID`.

Company sign-in for Microsoft Entra ID instead of Google:

```bash
python scripts/deploy_agentcore_oidc.py --idp entra --client-id "$ENTRA_CLIENT_ID" --with-dependencies
```

`--package-only` writes the zip and does not call AWS. The zip root `main.py` is the shim in `agent/runtime_entry.py`. Dependencies are installed for `manylinux2014_aarch64` and Python 3.13. Set `MODEL_ID` to override the default.

Google Sheets sends `ScriptApp.getIdentityToken()`. Excel sends an Entra ID token from `Office.auth.getAccessToken()`, a pasted dev token, or no bearer token when a proxy adds identity.

## Debug runtime

SigV4 debug runtime, with no JWT authorizer:

```bash
python scripts/deploy_agentcore.py --with-dependencies
```

A second runtime without a JWT authorizer accepts SigV4 for debugging.

## Call the runtime

```bash
python scripts/invoke_agentcore.py --auth sigv4 --prompt "Blueberry Bash promo lift"
python scripts/invoke_agentcore.py --auth jwt --prompt "Blueberry Bash promo lift"
```

JWT mode reads `AGENT_RUNTIME_URL` and `AGENT_JWT`. SigV4 mode reads `AGENT_RUNTIME_ARN`.

To emit traces, launch the process under `opentelemetry-instrument` in the runtime entry point and keep the runtime role's X-Ray permissions. The shell also sets span attributes when an OpenTelemetry SDK is already configured.

## What the runtime returns

The entrypoint in `agent/main.py` returns `run_governed`. Numbers come from the handbook in `context/handbook/merchandising_ops_handbook.md` (HB-1.1 through HB-4.4). Strands and the Bedrock model are constructed in `build_runtime`. The request handler does not call them.

`EXECUTION_MODE=local` (the default) evaluates the handbook in process. That is what the unit tests run. `EXECUTION_MODE=context` calls AWS Context `ExecuteSql` and stops if that call fails. Glue tables are queried through AWS Context, not by copying data into the agent.

The shell records the ExecuteSql statement in `_lineage`. It writes:

1. A plan the client can preview before any write. Each tab is `new`, `replace`, or `append`, with a formula count and a chart count (`+ 1 line/column/bar chart`).
2. Live formulas for anything derived. The promotion sheet uses `=B2/C2-1`, `=I2/G2`, `=E2-I2*K2`, and `=SUM(...)`.
3. A formula bar note on every raw number: `=value+N("AWS Context: <table> | <metric> | <scope> | <rules> | <timestamp> | _lineage")`. The same formula works in Google Sheets and Excel. Notes are capped so the whole formula stays inside Excel's 255 character limit.
4. An append-only `_lineage` tab plus CloudWatch when tracing is on. The hidden tab has 10 columns: `applied_at_utc`, `user_email`, `target_tab`, `prompt`, `step`, `as_of_utc`, `row_count`, `handbook_rules`, `source`, `sql`. The add-on stamps the apply time and the sign-in email.

A store that opened fewer than 60 days before the period end is left out. W-128 is 50 days old on 2026-06-30, so June 2026 excludes it and the Exceptions tab says why. A promotion is compared with the prior window of the same length. No ad hoc adjustment is applied.

Bring your own ontology is published when `CreateOntology` accepts the Turtle in `context/ontology/merchandising.ttl`. The Glue connection is mapped to the AWS managed Data ontology, because a Glue source does not take a customer ontology as its mapping target.

## Client setup

Google Sheets: [apps-script/README.md](../apps-script/README.md). The menu name is AgenticWorkbook. In the spreadsheet, open Extensions, then Apps Script, and copy `appsscript.json`, `Code.gs`, and `Sidebar.html` into the project. Link the script to a standard cloud project so `ScriptApp.getIdentityToken()` can mint a token. Set script property `AGENT_RUNTIME_URL` to the AgentCore invocations URL, and set `GOOGLE_OIDC_CLIENT_ID` to the OAuth client id from that project. Pass that same client id to `deploy_agentcore_oidc.py`. Do not commit the real value.

Excel: [excel-addin/README.md](../excel-addin/README.md). From `excel-addin/`, `npm start` serves `https://localhost:3000/taskpane.html`. The Home tab button is Open AgenticWorkbook. The task pane can send an Entra ID token, a pasted dev token, or no bearer token when a proxy adds identity.

Both clients lead with the same four presets:

1. Blueberry Bash Promo Lift + Chart
2. Top 12 Produce SKUs by Margin + Chart
3. Summer Banana Days Promo Lift + Chart
4. 18-Month Produce Revenue Trend + Chart

A freeform box still accepts a shrink question. Year over year shrink writes Shrink YoY, Store Drivers, and Exceptions.

## Repository

```text
agent/            Strands entrypoint and the deterministic shell
apps-script/      Google Sheets add-on
excel-addin/      Excel Office.js task pane
context/          Handbook, Turtle ontology, regional memos
docs/             This deploy guide
infra/            CloudFormation foundation stack
scripts/          Dataset, Glue, AWS Context, AgentCore deploy, local ask
iam/              Role JSON fallback, same permissions as the stack
tests/            pytest for the shell
production/      Production add-on: intake, rulebooks, eval harness, infra
```

| Path | Role |
| --- | --- |
| `agent/main.py` | AgentCore entrypoint, re-exports the shell |
| `agent/sheets.py` | `_sourced`, sheet builders, `build_lineage` |
| `scripts/ask_local.py` | One local question, no AWS call |
| `context/handbook/merchandising_ops_handbook.md` | HB-1.1 through HB-4.4 |
| `context/ontology/merchandising.ttl` | Store, Product, Region, Promotion, DailySales, Shipment |
| `context/memos/` | Pacific, Atlantic, and Central merchandising notes |

## Production intake

A vendor file whose headers do not match the registry is handled by `production/intake_agent.py`. The agent only proposes. Plain code publishes a confident fix (`AUTO_PUBLISHED`) and leaves a low confidence or failed file for a person (`NEEDS_HUMAN_REVIEW`). `INTAKE_REQUIRE_APPROVAL` restores a wait for `approve()` on every new layout. The recorded Bedrock run is still the older flow, where that confident file waited for a person. The Lambda can publish a confident fix with the curated write it already has, and it still cannot store the mapping for the next file. Details are in [production/README.md](../production/README.md) and [production/infra/README.md](../production/infra/README.md).

## Secrets and placeholders

No account id, access key, runtime id, context id, or OIDC client id belongs in this tree. Use `<ACCOUNT_ID>`, `<DEMO_BUCKET>`, `<AGENT_CONTEXT_ID>`, `<CONNECTION_ID>`, and `<GOOGLE_OIDC_CLIENT_ID>`. The contact email in `README.md` and on the demo page is the only personal email.

## Optional synthetic answerability pilot

The default runtime still runs the V1 report shell. Set
`ANSWERABILITY_PILOT=1` only on a separately named test runtime using the
repository's synthetic dataset. This is not a tenant-authorization layer.
Do not point it at customer data or replace the existing endpoint.

The pilot covers net sales and net sales lift for named promotions in the
catalog, at network scope. Code checks the requested scope against the
catalog, confirms the Strands proposal, and runs a fixed, read-only query
for those metrics in Context mode. It checks every eligible store and
expected day before calculating a result. Promotion-period net sales does
not require baseline data; lift requires both windows and a positive
baseline. The checked-in dates, store list, and rules are specific to the
synthetic example, not a general freshness or cross-source reconciliation
policy. The metric catalog is authored in the repo; AWS Context executes
the data query, it does not publish business definitions from the handbook.

Only `ANSWER` returns a workbook preview. `ASK`, `STOP`, and `DENIED` return
a reason and no writes or charts. The add-ins must use the corresponding
branch code to recognize these outcomes. The pilot uses a bounded model
call to propose a catalog request, not a general model-driven SQL loop.
The conservative scope check intentionally stops some novel phrasings.
Clear requests, unsupported exposure questions, and stale previews all
have regression tests. A clarifying response asks the user to resubmit
with the missing detail; there is no cross-request session state.

Before provisioning anything:
1. Run the Python and Node tests below on the code you plan to deploy.
2. Use `--package-only` to inspect the artifact without making an AWS change.
3. Agree on an isolated runtime name, synthetic Context connection, and
   least-privilege roles. Verify read-only query and model invocation access.
4. In a disposable workbook, first preview an answer, then ask an unsupported
   exposure question. Check that Apply stays disabled and that no old plan is
   usable. Verify valid and invalid baselines against the test source and record
   the runtime version, response and workbook state. Local CI is not a live run.

From the repository root, with the test environment activated:

```sh
python -m pytest -q tests/test_answerability.py
npm --prefix excel-addin test
python scripts/deploy_agentcore.py --package-only --zip /tmp/answerability-pilot.zip
```
