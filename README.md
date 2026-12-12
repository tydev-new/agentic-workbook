# AgenticWorkbook

Governed AI analytics in Google Sheets and Excel, with cell-level lineage (`+N("...")`), an append-only `_lineage` tab, native charts, and AWS Context plus Bedrock AgentCore.

The hero story is promotion lift and margin. **Blueberry Bash** (June 2026) is the walkthrough, with **Top 12 Produce SKUs by Gross Margin**, **Summer Banana Days**, and the **18 month produce revenue trend** beside it. The same backend still answers year over year shrink. Nothing in the synthetic merchandising set is removed to make the hero look better: 25 stores (including W-128 Cedar Opening, opened 2026-05-11), 12 produce SKUs, 18 months from 2025-01 through 2026-06, and 8 promotions.

Numbers are not invented by the model. A deterministic shell applies `context/handbook/merchandising_ops_handbook.md` (HB-1.1 through HB-4.4) and writes formulas the grid can audit.

## Four layer trust model

1. **Diff preview** before any write. Each tab is `new`, `replace`, or `append`, with a formula count and a chart count (`+ 1 line/column/bar chart`).
2. **Live native formulas** for anything derived. The promo exhibit uses `=B2/C2-1`, `=I2/G2`, `=E2-I2*K2`, and `=SUM(...)`.
3. **Formula bar provenance** on every raw number: `=value+N("AWS Context: <table> | <metric> | <scope> | <rules> | <timestamp> | _lineage")`. The same formula works in Google Sheets and Microsoft Excel. Notes are capped so the whole formula stays inside Excel's 255 character limit.
4. **Append-only `_lineage`** plus CloudWatch GenAI Observability. The hidden tab has 10 columns: `applied_at_utc`, `user_email`, `target_tab`, `prompt`, `step`, `as_of_utc`, `row_count`, `handbook_rules`, `source`, `sql`. The add-on stamps the apply time and the OIDC email. Traces land in CloudWatch when the runtime is launched under the OpenTelemetry wrapper.

HB-2.1 drops a store that opened fewer than 60 days before the period end. W-128 is 50 days old on 2026-06-30, so June 2026 excludes it and the Exceptions tab says why. HB-2.2 compares a promotion with the prior window of the same length and does not apply an ad hoc adjustment.

## Architecture

```text
Google Sheets Apps Script          Excel Office.js
            \                            /
             \                          /
              v                        v
                 Bedrock AgentCore Runtime
                 inbound auth: OIDC JWT
                          |
                          v
           Strands Agent + Deterministic Shell
              handbook HB-1.1 through HB-4.4
                          |
            +-------------+-------------+
            |                           |
            v                           v
      AWS Context                 S3 handbook
      ontology + Glue             and memos
      ExecuteSql
            |
            v
      CloudWatch GenAI Observability
```

```mermaid
flowchart LR
  sheets[Google Sheets Apps Script]
  excel[Excel Office.js]
  runtime[Bedrock AgentCore Runtime]
  shell[Strands Agent plus Deterministic Shell]
  context[AWS Context ontology and Glue]
  s3[S3 handbook and memos]
  cw[CloudWatch GenAI Observability]
  sheets -->|OIDC JWT| runtime
  excel -->|OIDC JWT| runtime
  runtime --> shell
  shell --> context
  shell --> s3
  runtime --> cw
```

Google Sheets sends `ScriptApp.getIdentityToken()`. Excel sends an Entra ID token from `Office.auth.getAccessToken()`, a pasted dev token, or no bearer token when a proxy adds identity. A second runtime without a JWT authorizer accepts SigV4 for debugging.

The shell records the ExecuteSql statement in `_lineage`. `EXECUTION_MODE=local` (the default) evaluates those rules in process, which is what the unit tests run. `EXECUTION_MODE=context` calls AWS Context `ExecuteSql` and does not fall back if that call fails. Glue tables are queried through AWS Context, not by copying data into the agent.

Bring your own ontology is published when `CreateOntology` accepts the Turtle in `context/ontology/merchandising.ttl`. The Glue connection is mapped to the AWS managed Data ontology, because a Glue source does not take a customer ontology as its mapping target.

## Quickstart

Set the placeholders in `.env.example` before any AWS call. The scripts refuse a value that still contains `<` or `>`.

### 1. Provision the synthetic dataset and AWS Context

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements.txt
python scripts/generate_dataset.py --out build/dataset
python scripts/provision_data.py --data build/dataset
python scripts/setup_context.py
```

`provision_data.py` uploads Parquet plus the handbook, ontology, and memos, then registers Glue database `merchandising`. `setup_context.py` prints `ONTOLOGY_ID`, `CONNECTION_ID`, and `AGENT_CONTEXT_ID`.

Create the roles in `iam/` first. Replace `<ACCOUNT_ID>`, `<REGION>`, `<DEMO_BUCKET>`, and `<AGENT_CONTEXT_ID>` in the JSON, then attach the trust and permissions documents. The runtime role is read only. The ingestion role is what Glue assumes to push catalog metadata. The data access role is optional. Omit `DATA_ACCESS_ROLE_ARN` and AWS Context uses the caller credentials.

### 2. Deploy Bedrock AgentCore Runtime

SigV4 debug runtime, direct Python 3.13 code, no JWT authorizer:

```bash
python scripts/deploy_agentcore.py --with-dependencies
```

OIDC runtime for Google Sheets or Entra ID:

```bash
python scripts/deploy_agentcore_oidc.py --idp google --with-dependencies
python scripts/deploy_agentcore_oidc.py --idp entra --with-dependencies
```

`--package-only` writes the zip and does not call AWS. The zip root `main.py` is the shim in `agent/runtime_entry.py`. Dependencies are installed for `manylinux2014_aarch64` and Python 3.13, which is what AgentCore direct code deploy expects. Set `MODEL_ID` to override the default `us.anthropic.claude-haiku-5-5`.

Invoke a check:

```bash
python scripts/invoke_agentcore.py --auth sigv4 --prompt "Blueberry Bash promo lift"
python scripts/invoke_agentcore.py --auth jwt --prompt "Blueberry Bash promo lift"
```

JWT mode reads `AGENT_RUNTIME_URL` and `AGENT_JWT`.

To emit GenAI traces, launch the process under `opentelemetry-instrument` in the runtime entry point and keep the runtime role's X-Ray permissions. The shell also sets span attributes when an OpenTelemetry SDK is already configured.

### 3. Install a client

Google Sheets: follow `apps-script/README.md`. The menu name is AgenticWorkbook.

Excel: follow `excel-addin/README.md`. `npm start` serves `https://localhost:3000/taskpane.html`. The Home tab button is Open AgenticWorkbook.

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
scripts/          Dataset, Glue, AWS Context, AgentCore deploy
iam/              Runtime, ingestion, and data access role templates
tests/            pytest for the shell
```

| Path | Role |
| --- | --- |
| `agent/main.py` | AgentCore entrypoint, re-exports the shell |
| `agent/sheets.py` | `_sourced`, sheet builders, `build_lineage` |
| `context/handbook/merchandising_ops_handbook.md` | HB-1.1 through HB-4.4 |
| `context/ontology/merchandising.ttl` | Store, Product, Region, Promotion, DailySales, Shipment |
| `context/memos/` | Pacific, Atlantic, and Central merchandising notes |

The 12 SKUs are Bananas, Strawberries 1lb, Blueberries 1pt, Hass Avocados, Honeycrisp Apples, Roma Tomatoes, Baby Spinach 5oz, Seedless Grapes, Navel Oranges, Organic Carrots 2lb, Raspberries 6oz, and Red Bell Peppers.

The 8 promotions include Blueberry Bash `PR-2602` (2026-06-10 through 2026-06-23) and Summer Banana Days `PR-2503` (2025-06-12 through 2025-06-25).

## Develop

```bash
python -m pytest
node --check excel-addin/taskpane.js
node excel-addin/test/apply-sheet-writes.test.js
```

`tests/test_agent.py` covers quote escaping and the 255 character formula cap, intent routing, the HB-2.1 window (including the exact 60 day boundary), and all four sheet builders: live formulas, `+N()` tags, chart specs, and the append-only lineage schema.

No account id, access key, personal email, or OIDC client id belongs in this tree. Use `<ACCOUNT_ID>`, `<DEMO_BUCKET>`, `<AGENT_CONTEXT_ID>`, `<CONNECTION_ID>`, and `<GOOGLE_OIDC_CLIENT_ID>`.

## License

Apache License 2.0. See `LICENSE`.
