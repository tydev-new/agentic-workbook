# AgenticWorkbook V2 reference implementation

Deterministic synthetic grocery merchandising data, rulebooks, and a two-layer eval harness. The pipeline never calls a network or a cloud service, and this tree contains no credentials.

The CloudFormation add-on that layers onto the V1 foundation stack (`infra/cloudformation.yaml`) is described in [v2/infra/README.md](infra/README.md).

## ingestion/

Synthetic messy source files, plus the curated tables the pipeline is expected to publish.

* `vendor_promos_q4.csv`: vendor promo CSV with duplicate rows.
* `store_openings.xlsx`: multi-sheet Excel workbook of store openings, with mixed date formats.
* `promo_calendar_q4.pdf`: promo calendar extracted from a PDF.
* `vendor_promos_q4_drift.csv`: planted schema-drift CSV. The header hash fails because Promo Start and Unit Cost are missing, so ingestion halts for human review.
* `schema_registry.json`: expected vendor header hash.
* `expected_curated/`: Parquet and CSV for `curated_promo_sales`, `curated_stores`, and `curated_promo_calendar`. Each table has 4 lineage columns: `source_file`, `ingest_run_id`, `approved_by`, and `ingested_at`.

## rulebooks/

* `HB-2.1`: published merchandising handbook. New stores are excluded for 60 days, and promo lift is gross unit lift.
* `HB-2.2`: pending update with exactly 2 diffs. The new-store exclusion moves from 60 to 90 days, and promo lift becomes net margin-adjusted (SKUs under 10% gross margin are left out). The structured diff is `HB-2.1_to_HB-2.2_diff.json`.
* `FIN-1.0`: brand-new Finance policy with no prior version. It adds a 3.5% co-op vendor rebate and keeps margin columns on the Finance role only. The structured diff is `FIN-1.0_new_diff.json`.

Each rulebook is stored as both Markdown and JSON.

## demo_matrix.json

27 mathematically reconciled results: 3 roles, 3 rulebook states (`HB-2.1`, `HB-2.2`, `HB-2.2 + FIN-1.0`), and 3 queries. Every number is the DuckDB result of the SQL stored in that same entry, run over the expected curated Parquet tables.

## observability/

* `run_logs.json`: 18 sanitized run logs (12 Applied, 3 Blocked, 3 Flagged), with role, rulebook, SQL, and a synthetic token cost. No personal data.
* `eval_suite.json`: 20-case Layer 2 suite. 10 Golden SQL, 6 Rule Edge, and 4 Adversarial Refusals.

## Run

From the repository root, with Poppler `pdftotext` on PATH:

```bash
pip install -r v2/requirements.txt && python3 v2/run_v2_harness.py
```

The harness reads the promo calendar with `pdftotext -layout`. That keeps the calendar ingest run id equal to the checked-in tables. If `pdftotext` is missing, pypdf layout text can change that id and three Layer 1 checks fail.

`v2_core.py` is the ingestion pipeline, role policy engine, and SQL query engine. `run_v2_harness.py` checks Layer 1 gates, the Layer 2 suite, and the demo matrix, then writes `v2/harness_report.json`. Exit code 0 means every check passed. `generate_v2_data.py` rebuilds this tree from the same engine.
