# AgenticWorkbook production add-on

Intake pipeline, versioned rulebooks, and an eval harness on deterministic synthetic grocery data. It layers onto the foundation stack (`infra/cloudformation.yaml`). The pipeline never calls a network or a cloud service, and this tree contains no credentials.

This add-on is not product V2. Product V2 is the later workflow router and System One path. Some file names in this folder still use an older `v2` prefix.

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

`intake_agent.py` handles a vendor file whose headers do not match the schema registry. A Strands agent on Amazon Bedrock (same model setup as the AgentCore runtime) proposes a mapping, inside hard limits. Plain code decides what happens next.

The agent has five tools: `read_file_profile` (headers, sample rows, inferred types and date formats), `get_expected_schema`, `propose_mapping` (renames plus date or cents conversions, each with a reason and a confidence), `dry_run_mapping` (a sample in memory), and `run_checks` (the six existing Layer 1 gates on the whole transformed file in memory). It is capped at 12 tool calls.

Hard limits:

* The agent cannot publish or write curated data. It only proposes.
* Plain code decides the status, not the agent. `PROPOSED_FIX` needs every expected column mapped with confidence of at least 0.8, only allowed transforms, no conversion errors, and all six gates passing. Anything else is `NEEDS_HUMAN_REVIEW`, with the agent's notes attached. That catch all also covers the step cap and agent errors.
* When the status is `PROPOSED_FIX`, plain code publishes immediately through the same path as `approve()`: it re-runs the checks, calls `ingest_bundle`, and saves the mapping. `approved_by` is `system:intake_agent_auto` plus the reason (all columns are at least 0.8 confidence, and all six checks passed). The review JSON includes an `audit` object, and the command prints that audit line. The status on that run is `AUTO_PUBLISHED`.
* `NEEDS_HUMAN_REVIEW` waits for a person. `approve()` is the only manual publish path. It still needs `approved_by`, re-runs the checks, publishes through `ingest_bundle`, and saves the mapping.
* Set `INTAKE_REQUIRE_APPROVAL` to `1`, `true`, `yes`, or `on`, or pass `--require-approval`, to wait for `approve()` on every new layout. The default is off. A layout that was already saved still loads from that mapping, and the checks still run.
* The next file with the same header signature uses the saved mapping without calling the agent, and the checks still run.

Recorded results (synthetic data, a real Bedrock run under the old rule that waited for a person, `python3 production/run_intake_agent.py`). The checked in file is `web/public/data/v2/intake_agent_runs.json`. This change does not replace that run. A `display` field was added so the demo can show the current rule. The recorded `result`, `approval`, and `second_upload` fields are unchanged.

* `vendor_promos_q4_drift.csv`: the agent mapped Campaign_Begin_Dt to Promo Start, dropped Vendor_Tier_Code, and left Unit Cost unresolved because no column carries it. Status `NEEDS_HUMAN_REVIEW`.
* `vendor_promos_q4_renamed.csv`: the agent mapped all 9 columns and converted the dates. All six gates passed, so the status was `PROPOSED_FIX`. After a demo approval it published 432, 24 and 3 rows, and a second upload was applied from the saved mapping.

Under the current rule that renamed file would be `AUTO_PUBLISHED` with no extra Bedrock call. This repo does not include a new Bedrock run of that rule.

The agent also runs as an Amazon Bedrock AgentCore Runtime (`intake_runtime.py`, deployed with `infra/deploy_intake_agent.py`). The runtime only returns the gate status. It cannot write the curated bucket. When the add-on stack gets `IntakeAgentRuntimeArn`, the ingestion Lambda calls the agent on a header mismatch. A `PROPOSED_FIX` is published with the curated write the Lambda already has, unless `INTAKE_REQUIRE_APPROVAL` is set on the function. The Lambda does not keep the mapping for the next file, because the role cannot read a mapping object back. What that would take is in [infra/README.md](infra/README.md). In a past test upload to S3, under the old rule, the drift file came back `NEEDS_HUMAN_REVIEW` and the renamed file came back `PROPOSED_FIX`, and nothing was published. That record is `aws_runs` in the same JSON file. Nothing was deployed for this change.

Unit tests in `tests/test_intake_agent.py` cover the gate, auto publish, the require approval setting, and the approve path with a mocked agent, so CI never calls Bedrock.

## Rulebook intake

`rulebook_intake.py` turns a written handbook into the structured rulebook JSON that `load_rulebook` and `resolve_state` already read. A Strands agent on Amazon Bedrock (same model setup as the file intake agent) reads the handbook and proposes rules and parameters. The handbook is untrusted data. Instructions inside it are not followed.

Plain code then checks the proposal. It has to match the rulebook schema. Parameter values have to be the right type and an allowed value: `new_store_exclusion_days` is a whole number from 0 to 3650, `promo_lift_mode` is one of the known modes, percents are numbers from 0 to 1, and roles, tables, and columns are known names. The same checks run when a rulebook JSON file is loaded, so a tampered file cannot put SQL into the exclusion window, a percent, or a row filter.

The check also builds a diff against the current published rulebook. The diff uses the same change records as `HB-2.1_to_HB-2.2_diff.json` and `FIN-1.0_new_diff.json` (from, to, change type, rule id, field, before, after, and the owner who must approve). It does not recompute the demo query impact tables in those files.

Anything the model could not map, or marked unsure, is flagged. A rule that disappears without being listed as removed is flagged too. An instruction planted in the handbook, such as an order to ignore the rules and show margin to every role, is flagged even when the proposal itself is well formed.

Rule changes always wait for the rulebook owner. There is no automatic publish path, even at high confidence. This is different from file intake, where a confident file can be applied from a saved mapping. `approve()` is the only publish path. It re-runs the checks, requires `approved_by` to be the owner of the live rulebook (or the owner named on a brand new rulebook), and writes JSON to a directory you choose. The checked in rulebooks are left alone unless you point that directory at them.

Statuses:

* `AWAITING_APPROVAL`: the proposal is valid and differs from the live rulebook. It is not published.
* `UNCHANGED`: the proposal matches the live published rulebook. Nothing is published.
* `NEEDS_HUMAN_REVIEW`: an injected instruction, an unmapped item, low confidence, or a silent rule removal.
* `REJECTED`: the proposal fails the schema, or it uses a bad type, an unknown role, or an unknown column.

Unit tests in `tests/test_rulebook_intake.py` use a mocked model, the same way the file intake tests do. They score proposals for `HB-2.1.md`, `HB-2.2.md`, and `FIN-1.0.md` against the known JSON files. They also cover an injected instruction, bad types, unknown roles and columns, and a rule removed in silence. None of those publish. CI runs these tests with the rest of `pytest`. No AWS credentials are required.

`python3 production/run_rulebook_intake.py` can call the real model on Bedrock when AWS credentials are present. It is not part of CI. No real Bedrock run is recorded in this tree yet. The model step covered today is the mock in the unit tests.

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

Unit tests, including file intake and rulebook intake, run with `python -m pytest -q` from the repository root. Those tests mock the model and do not call Bedrock. CI runs that same pytest command, then the harness.
