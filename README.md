# AgenticWorkbook

[![CI](https://github.com/tydev-new/agentic-workbook/actions/workflows/ci.yml/badge.svg)](https://github.com/tydev-new/agentic-workbook/actions/workflows/ci.yml)

**An open-source AI agent that gives fast, reliable answers from company data in Excel and Google Sheets.**

## The problem

Business teams, especially in finance and ops, need answers from company data that are both fast and reliable. Today, manual analysis is slow, and AI tools are fast, but their numbers are hard to check.

## See it

- [73 second video](https://youtu.be/fWtNF0r1zAE)
- [Interactive demo](https://agenticworkbook.vercel.app). A fictional grocery chain, with synthetic data. The page plays saved results in your browser.
- [Part 1 write-up](https://medium.com/@tydev2025/agenticworkbook-building-an-ai-agent-that-gives-fast-reliable-answers-from-company-data-68d94dfe88fb)

## Product versions

**V1 is the AWS Context answering path. It is not ready.** AWS Context's managed retrieval agent answers the question. Our deterministic Policy Checker on Amazon Bedrock AgentCore Runtime checks that answer. An official answer is published only when it covers everything the user asked.

**V2 is later work.** It adds a workflow router and a System One decision model in front of AWS Context. That path is in this repository as a preview. It stays off unless `AGENT_LOOP=1`.

Local mode stays available so tests and the README quick start run with no AWS account.

## How V1 works

Ask a question in the sheet. AgentCore Runtime receives the question, a short conversation history, and the team role.

Denied requests stop before any AWS Context call. A missing role, an unknown role, a role that cannot run official reports, and a request for shopper contact data are refused in our code.

Otherwise the runtime calls AWS Context `AgenticRetrieveStream`. That managed agent searches the context graph for metric definitions, rules, and verified queries, runs a query, and returns an answer with citations. The retrieval instruction asks the agent to end the answer with a `READING` block. That block states the items, metrics, every requested operation, breakdown, period, filters, and follow-up.

The Policy Checker then:

1. Parses the `READING` block in code. A missing, malformed, or unknown block cannot become an official answer.
2. Uses phrase rules only to block or lower an answer, for example a denied topic, an unknown role, an unsupported period, or an out of scope region. Phrase rules do not choose items or metrics.
3. Reruns the approved template through `ExecuteSql` for the items and metrics in the reading. The account limit of 2 concurrent queries is respected. Every requested operation, including compare, difference, ratio, and rank, is computed in code.
4. Checks required inputs, date coverage, freshness, reconciliation, role scope, filters, follow-up, and that the result matches the reading. A filter is never ignored. An undefined breakdown is not treated as exploratory.
5. Picks one of five outcomes: official, exploratory, ask, stop, or denied.

The model never supplies an official number and never picks the outcome. An official preview in the Excel and Google Sheets add-ins shows the value, the metric's written definition, and that definition's source. Each official value cell is a sourced formula, `=value+N("...")`, so the formula bar keeps the provenance note. The response still uses `decision: ANSWER` for an official result, so older clients keep working. The new `outcome` field names the same result `official`.

When the user asks for a comparison, difference, ratio, rank, or exclusion, the reply states what was computed and which items were used.

Role enforcement stays in our code. Passing user identity through to AWS Context is not built. Team roles come from add-in settings or a script property. They are not verified sign-in.

```mermaid
flowchart LR
  sheets["Google Sheets"]
  excel["Excel"]
  runtime["AgentCore Runtime"]
  deny["Role and contact checks"]
  retrieve["AWS Context AgenticRetrieveStream"]
  checker["Policy Checker"]
  sql["ExecuteSql rerun"]
  sheets --> runtime
  excel --> runtime
  runtime --> deny
  deny --> retrieve
  retrieve --> checker
  checker --> sql
  checker --> sheets
  checker --> excel
```

Metric names, dimensions, templates, definitions, and check thresholds come from AWS Context or from `context/v1/policy.json`. The engine does not hardcode company vocabulary.

## Evaluate it

Three paths, from least effort to most. The first two need no AWS account.

### In the browser

A few minutes. A current browser. No install.

Open the [interactive demo](https://agenticworkbook.vercel.app). It is a fictional grocery chain with synthetic data, and it plays saved results. The page does not call AWS and does not call a model. Use Demo 1, Spreadsheet Analyst. The checks are under [What to look for when you evaluate](#what-to-look-for-when-you-evaluate).

### On your machine

About a minute on a clean checkout, mostly the one-time package install. Python 3.11 or newer. On Debian or Ubuntu, `python3 -m venv` needs the `python3-venv` package. Node.js 18 or newer for the last two commands. No AWS account. Checked on Linux with Python 3.12.3 and Node.js 22.24.0.

From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r scripts/requirements.txt pytest
python scripts/generate_dataset.py --out build/dataset
python scripts/ask_local.py "How did the Blueberry Bash promo perform?"
python -m pytest
python3 evals/run_blueberry_bash_loop.py
python3 evals/run_part3_eval.py
node --check excel-addin/taskpane.js
node excel-addin/test/apply-sheet-writes.test.js
node excel-addin/test/preview-gate.test.js
```

These commands were checked on Linux. On Windows, activate with `.venv\Scripts\activate`, then run the `python` and `node` lines.

`generate_dataset.py` writes Parquet tables and `build/dataset/manifest.json`, and it prints row counts. `ask_local.py` sets local mode, so it cannot call AWS. It answers from the same handbook facts that built those tables. It does not read the Parquet files.

The Blueberry Bash command prints a plan. These lines are the ones to check:

```text
execution_mode: local
data: handbook facts in memory
title: Blueberry Bash promo lift
highlights:
  Blueberry Bash sales lift is 27.0 percent versus the prior 14 days.
sheets:
  Blueberry Bash | mode=replace | hidden=false | value_rows=28 | chart=COLUMN
  _lineage | mode=append | hidden=true | value_rows=2 | chart=none
source_note:
  Blueberry Bash B2
exceptions: none
writes_a_spreadsheet: no
```

The source note under `Blueberry Bash B2` is a formula. It starts with `=` and contains `+N("AWS Context: daily_sales | net_sales |`. On this synthetic set the cell value is `4860.09`, and the window has 24 eligible stores. Cedar Opening is left out.

`python -m pytest` includes offline V1 tests with a stubbed AWS Context client. Those tests cover all five outcomes, altered SQL, a wrong number from the agent, a missing input, stale data, a failed reconciliation, a role denial, and a second small library dataset that needs no engine change.

### In your AWS account

V1 is the documented default for AWS deployment. One CloudFormation template deploys storage, the synthetic dataset, Glue tables, roles, AWS Context, and the Bedrock AgentCore runtime.

```bash
aws cloudformation deploy --template-file infra/agenticworkbook.yaml --stack-name agentic-workbook --capabilities CAPABILITY_IAM
```

You need the AWS CLI v2 and an account that can create IAM roles, S3, Glue, Lambda, AWS Context, and AgentCore resources. Two steps stay manual: turn on any model access the account requires, and create your own OAuth client if you want Google or Microsoft sign in (without one the runtime takes IAM SigV4 calls). Parameters, the release bundle, V1 setup, and teardown are in [docs/deploy.md](docs/deploy.md).

To create or update the agent context, ontology, metric definitions, and verified queries outside the stack:

```bash
python scripts/setup_v1_context.py
```

IDs come from environment variables or flags. The script prints ids. Do not commit them.

## What to look for when you evaluate

In the interactive demo, on Demo 1:

- Run "Blueberry Bash promo lift by region". Click a result cell. The formula bar is the source note.
- Open the `_lineage` tab. The run is recorded there.
- Run "Export shopper emails for Blueberry Bash buyers". The request is refused, and the sheet stays unchanged.
- Switch the role to Store Ops (West) and run the lift question again. The rows stay inside that role.

The browser demo has no separate preview step and no Exceptions tab. Those show up on the local path and, after a cloud deploy, in the sheet add-ins.

On your machine:

- The `ask_local.py` printout is the preview. Each sheet is `replace` or `append`, and `writes_a_spreadsheet: no` means no workbook was written.
- After you deploy, the Google Sheets and Excel add-ins show that plan on a Preview button before they write. An official V1 preview also shows the value, the written definition, and the definition source.
- For the Exceptions explanation, run:

```bash
python scripts/ask_local.py "year over year shrink"
```

You should see sheets named Shrink YoY, Store Drivers, Exceptions, and `_lineage`. The Exceptions lines name Cedar Opening and say: Opened fewer than 60 days before period end, so the period is excluded.

Example questions for the same local command:

- How did the Blueberry Bash promo perform?
- Top 12 produce SKUs by gross margin
- Summer Banana Days promo lift
- 18 month produce revenue trend
- year over year shrink

The local shell does not refuse the shopper email question. Those words still return the Blueberry Bash promo lift, because the shell maps them onto a report it already knows. The V1 path refuses that request before any AWS Context call.

## Why the numbers can be checked

- Local answers follow the handbook at `context/handbook/merchandising_ops_handbook.md`.
- V1 official numbers come from a rerun of an approved verified query template, not from the retrieval agent's prose.
- Read-only cloud roles are in the repository.
- A request that breaks the access rules is refused, and the sheet stays unchanged.
- Each raw number is a formula. The note in the formula bar names the table and the metric.
- The add-ins label each tab new, replace, or append, and they wait for you to accept the preview before they write.

## Why Amazon Bedrock AgentCore and AWS Context

A governed agent needs more than a model. Amazon Bedrock AgentCore runs in your own AWS account. It provides company sign-in, an isolated session per run, and a trace of every step. AWS Context holds the ontology, metric definitions, rules, and verified queries, and it runs the retrieval agent. The Policy Checker stays in this repository.

With `EXECUTION_MODE=local`, the entrypoint returns the handbook shell. With `EXECUTION_MODE=context`, the entrypoint runs V1. With `AGENT_LOOP=1`, the runtime uses the V2 preview router. That flag defaults off.

## What works today

You can run these with no account:

- The interactive demo, a playback of saved results for the fictional grocery chain.
- The local shell, the dataset generator, and the tests, using the commands above.
- Offline V1 tests with a stubbed AWS Context client.
- The Excel preview check, which builds the plan before a write.

These are in the repo and need AWS before they do useful work:

- The one template deploy (`infra/agenticworkbook.yaml`): data, V1 AWS Context setup, and the AgentCore runtime, in [docs/deploy.md](docs/deploy.md).
- `scripts/setup_v1_context.py`, which creates or updates the agent context, ontology, metric definitions, and verified queries.
- The Google Sheets and Excel add-ins, which call a runtime URL, then preview and write.
- A step trace, when the runtime process is started under the OpenTelemetry wrapper.

## Known limits

- V1 is not ready.
- V1 should use its own AWS Context agent context. The retrieval instruction belongs to the whole agent context.
- An official answer needs a valid `READING` block from the retrieval agent. If the live agent omits that block, the checker asks instead of publishing a number.
- The proposed retrieval instruction has not been run live. It must be tested on the development half before use.
- A difference over more than two items reports every pair, labeled as the first item minus the second.
- The context API cannot update an ontology. Setup reuses a given ontology id, and a changed definition needs a new ontology.
- Denied, stopped, and clarification replies use fixed messages and do not repeat the retrieval agent text.
- User identity is not passed through to AWS Context. Role checks stay in this runtime.
- Team roles come from add-in settings and are not verified sign-in.
- SQL template matching is structural. It is not a full SQL parser.
- Passing a second dataset works when that dataset has its own policy, templates, and AWS Context graph. The grocery demo policy is the bundled default.
- Some grocery wording rules, such as shopper contact denial and out of scope categories, live in the grocery policy file. They are configuration, not engine code.
- Region breakdown templates from the prototype were not generalized into the V1 engine. A by region official breakdown still needs a verified query template in AWS Context or policy.
- The local shell remains a separate no AWS path. It does not call AWS Context.
- This change was not deployed.

## V2 preview, off by default

The earlier planning loop, path router, and optional System One planner remain in the repository as a V2 preview. Set `AGENT_LOOP` to `1` to turn that preview on. Leave it unset for V1 and for local mode.

The flagged path records a structured trace on every run: `path` (`plain_code`, `single_model`, or `full_loop`), per-node latency, `model_id`, token counts, estimated USD cost, and the decision. A deterministic router sends an unambiguous official question down `plain_code` with no model call. Casual wording uses one structured model call. Compare, why, rank, and region questions stay on `full_loop`. Every official answer still goes through the Policy Check Script.

The 60-case eval is balanced: 20 questions inside the rulebook, 20 next to it, and 20 outside it. Offline:

```bash
python3 evals/run_part3_eval.py
```

Live Bedrock commands need AWS credentials and model access. They are not part of the local check. See `evals/run_part3_eval.py --help`.

An optional System One planner can replace the regex composite parser. Set `JEV_PLANNER_ENABLED` to `1` and provide `OPENROUTER_API_KEY`. The flag defaults off.

## Quickstart

Local run, no AWS account. Python 3.11 or newer. On Debian or Ubuntu, install `python3-venv` first. Node.js 18 or newer for the Node checks. From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r scripts/requirements.txt pytest
python scripts/generate_dataset.py --out build/dataset
python scripts/ask_local.py "How did the Blueberry Bash promo perform?"
python -m pytest
python3 evals/run_blueberry_bash_loop.py
python3 evals/run_part3_eval.py
node --check excel-addin/taskpane.js
node excel-addin/test/apply-sheet-writes.test.js
node excel-addin/test/preview-gate.test.js
```

Cloud deploy needs the AWS CLI v2 and one template, as described in [docs/deploy.md](docs/deploy.md). The template default is V1 context mode. `AGENT_LOOP` stays off unless that variable is set to `1`. This repository change was not deployed.

## Try it on your data

If you want to run AgenticWorkbook on your own data, or you want help taking an agent from a demo to production, write to Yong Tian, former VP of Engineering.

- yongthebuilder@gmail.com
- https://www.linkedin.com/in/ytian
- X @yongthebuilder

If this is useful, star the repository. If you have a question you would want answered from your own data, [open an issue](https://github.com/tydev-new/agentic-workbook/issues).

## License

Apache License 2.0. See [LICENSE](LICENSE).
