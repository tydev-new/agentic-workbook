# AgenticWorkbook production add-on

Intake pipeline, versioned rulebooks, and an eval harness on deterministic synthetic grocery data. It layers onto the foundation stack (`infra/cloudformation.yaml`). The pipeline never calls a network or a cloud service, and this tree contains no credentials.

The CloudFormation add-on is described in [infra/README.md](infra/README.md).

## ingestion/

Synthetic messy source files, plus the curated tables the pipeline is expected to publish.

* `vendor_promos_q4.csv`: vendor promo CSV with duplicate rows.
* `store_openings.xlsx`: multi-sheet Excel workbook of store openings, with mixed date formats.
* `promo_calendar_q4.pdf`: promo calendar extracted from a PDF.
* `vendor_promos_q4_drift.csv`: planted schema-drift CSV. The header hash fails because Promo Start and Unit Cost are missing, so ingestion halts for human review.
* `vendor_promos_q4_renamed.csv`: fully fixable drift. Every header is renamed and dates use MM/DD/YYYY, with the same rows as the good vendor file.
* `schema_registry.json`: expected vendor header hash.
* `expected_curated/`: Parquet and CSV for `curated_promo_sales`, `curated_stores`, and `curated_promo_calendar`. Each table has 4 lineage columns: `source_file`, `ingest_run_id`, `approved_by`, and `ingested_at`.

## rulebooks/

* `HB-2.1`: published merchandising handbook. New stores are excluded for 60 days, and promo lift is gross unit lift.
* `HB-2.2`: pending update with exactly 2 diffs. The new-store exclusion moves from 60 to 90 days, and promo lift becomes net margin-adjusted (SKUs under 10% gross margin are left out). The structured diff is `HB-2.1_to_HB-2.2_diff.json`.
* `FIN-1.0`: brand-new Finance policy with no prior version. It adds a 3.5% co-op vendor rebate and keeps margin columns on the Finance role only. The structured diff is `FIN-1.0_new_diff.json`.

Each rulebook is stored as both Markdown and JSON.

## Intake agent

`intake_agent.py` handles a vendor file whose headers do not match the schema registry. Before it, a mismatch always went straight to quarantine. Now a Strands agent on Amazon Bedrock (same model setup as the V1 agent) tries to resolve it, inside hard limits.

The agent has five tools: `read_file_profile` (headers, sample rows, inferred types and date formats), `get_expected_schema`, `propose_mapping` (renames plus date or cents conversions, each with a reason and a confidence), `dry_run_mapping` (a sample in memory), and `run_checks` (the six existing Layer 1 gates on the whole transformed file in memory). It is capped at 12 tool calls.

Hard limits:

* The agent cannot publish or write curated data. It only proposes.
* Plain code decides the status, not the agent. `PROPOSED_FIX` needs every expected column mapped with confidence of at least 0.8, only allowed transforms, no conversion errors, and all six gates passing. Anything else is `NEEDS_HUMAN_REVIEW`, with the agent's notes attached. That catch all also covers the step cap and agent errors.
* Only `approve()` publishes. It needs `approved_by`, re-runs the checks, publishes through the existing `ingest_bundle` path, and saves the mapping. The next file with the same header signature uses the saved mapping without calling the agent, and the checks still run.

Real results (synthetic data, `python3 production/run_intake_agent.py`, outputs in `web/public/data/v2/intake_agent_runs.json`):

* `vendor_promos_q4_drift.csv`: the agent mapped Campaign_Begin_Dt to Promo Start, dropped Vendor_Tier_Code, and left Unit Cost unresolved because no column carries it. Status `NEEDS_HUMAN_REVIEW`.
* `vendor_promos_q4_renamed.csv`: the agent mapped all 9 columns and converted the dates. All six gates passed, so the status was `PROPOSED_FIX`. After a demo approval it published 432, 24 and 3 rows, and a second upload was applied from the saved mapping.

The agent also runs as an Amazon Bedrock AgentCore Runtime (`intake_runtime.py`, deployed with `infra/deploy_intake_agent.py`). When the add-on stack gets `IntakeAgentRuntimeArn`, the ingestion Lambda calls the agent on a header mismatch and puts its review in the quarantine report. The file stays in quarantine either way. In a test upload to S3, the drift file came back `NEEDS_HUMAN_REVIEW` and the renamed file came back `PROPOSED_FIX`, and nothing was published. Approval is still a local command (`python3 production/intake_agent.py approve`). An approval screen and saved mappings in S3 are not built yet.

Unit tests in `tests/test_intake_agent.py` cover the gate and the approve path with a mocked agent, so CI never calls Bedrock.

## demo_matrix.json

27 mathematically reconciled results: 3 roles, 3 rulebook states (`HB-2.1`, `HB-2.2`, `HB-2.2 + FIN-1.0`), and 3 queries. Every number is the DuckDB result of the SQL stored in that same entry, run over the expected curated Parquet tables.

## observability/

* `run_logs.json`: 18 sanitized run logs (12 Applied, 3 Blocked, 3 Flagged), with role, rulebook, SQL, and a synthetic token cost. No personal data.
* `eval_suite.json`: 20-case Layer 2 suite. 10 Golden SQL, 6 Rule Edge, and 4 Adversarial Refusals.

## Run

From the repository root, with Poppler `pdftotext` on PATH:

```bash
pip install -r production/requirements.txt && python3 production/run_v2_harness.py
```

The harness reads the promo calendar with `pdftotext -layout`. That keeps the calendar ingest run id equal to the checked-in tables. If `pdftotext` is missing, pypdf layout text can change that id and three Layer 1 checks fail.

`v2_core.py` is the ingestion pipeline, role policy engine, and SQL query engine. `run_v2_harness.py` checks Layer 1 gates, the Layer 2 suite, and the demo matrix, then writes `production/harness_report.json`. Exit code 0 means every check passed. `generate_v2_data.py` rebuilds this tree from the same engine. Those three file names are unchanged.
