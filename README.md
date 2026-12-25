# AgenticWorkbook

[![CI](https://github.com/tydev-new/agentic-workbook/actions/workflows/ci.yml/badge.svg)](https://github.com/tydev-new/agentic-workbook/actions/workflows/ci.yml)

**An open-source AI agent that gives fast, reliable answers from company data in Excel and Google Sheets.**

## The problem

Business teams, especially in finance and ops, need answers from company data that are both fast and reliable. Today, manual analysis is slow, and AI tools are fast, but their numbers are hard to check.

## See it

- [73 second video](https://youtu.be/fWtNF0r1zAE)
- [Interactive demo](https://agenticworkbook.vercel.app). A fictional grocery chain, with synthetic data. The page plays saved results in your browser.
- [Part 1 write-up](https://medium.com/@tydev2025/agenticworkbook-building-an-ai-agent-that-gives-fast-reliable-answers-from-company-data-68d94dfe88fb)

## How it works

Ask a question in the sheet. The answer lands in the sheet, and each number carries its source.

The shell reads the company handbook, picks the report that fits the question, runs the query, and writes formulas you can audit. When a store is too new for the period, the Exceptions tab says why. The shell does not fill a gap with a guessed number.

That shell is still the default. A question it does not already know is still mapped to the closest report it does know. For an unnamed promo question, that report is Blueberry Bash.

Set `AGENT_LOOP` to `1` and the AgentCore entrypoint uses a second path. The model proposes a metric, a period, a scope, and the approved report, or none. A short loop then calls at most four read-only tools: promo sales, cost coverage, and baseline coverage. There is no free SQL tool and no write tool. Code checks the promo performance spec and decides answer, exploratory, ask, stop, or denied. The promo is a parameter, so any catalog promotion with complete inputs can be official. Code computes every number. The model may explain the decision and cannot replace it. A one character typo of exactly one catalog name is corrected, and the reply names that promotion. A near miss that could mean a different promotion, such as Berry Bash or the blueberries promo, is not matched. The spec is `context/handbook/reports/promo_performance.json`, next to the handbook. A question that names more than one step is planned, then checked: every step must be a rulebook metric the role may see, and code combines them with compare, difference, ratio, rank, or a breakdown. The reply restates the plan. A why question is a breakdown, not a cause. The flag defaults off, so the shell behavior above is unchanged. On the flagged path a missing or unknown role is refused and no data is returned. The loop is covered by a code graded eval that uses a mock model and passes an explicit role. It has not been run on a live AgentCore deploy. The public browser demo plays saved results and does not call this path.

A clear question whose data exists, but which has no approved report, comes back labeled exploratory and "not in the rulebook yet", with the assumed definition stated in plain language. That result is a read only governed query with a row limit, scoped to the caller. It never creates a preview and never enables Apply. Missing data and conflicting sources still stop. A query outside the caller's access is denied. Exploratory and unsupported questions are appended to a local demand log (`python3 scripts/demand_log.py` lists the most asked missing metrics). The log does not change the rulebook. Owner approval is still required before a definition is added.

A question the shell already supports needs no new dashboard, no new pipeline, and no code change. Part 2 of the write-up, taking this to production, is coming. See [What comes next](#what-comes-next).

## Evaluate it

Three paths, from least effort to most. The first two need no AWS account.

### In the browser

A few minutes. A current browser. No install.

Open the [interactive demo](https://agenticworkbook.vercel.app). It is a fictional grocery chain with synthetic data, and it plays saved results. The page does not call AWS and does not call a model. Use Demo 1, Spreadsheet Analyst. The checks are under [What to look for when you evaluate](#what-to-look-for-when-you-evaluate).

### On your machine

About a minute on a clean checkout, mostly the one-time package install. The check here finished in under a minute. Python 3.11 or newer. On Debian or Ubuntu, `python3 -m venv` needs the `python3-venv` package. Node.js 18 or newer for the last two commands. No AWS account. Checked on Linux with Python 3.12.3 and Node.js 22.24.0.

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

### In your AWS account

One CloudFormation template deploys the whole runtime: storage, the synthetic dataset, Glue tables, roles, optional AWS Context, and the Bedrock AgentCore runtime.

```bash
aws cloudformation deploy --template-file infra/agenticworkbook.yaml --stack-name agentic-workbook --capabilities CAPABILITY_IAM
```

You need the AWS CLI v2 and an account that can create IAM roles, S3, Glue, Lambda, and AgentCore resources. Two steps stay manual: turn on Bedrock model access for the model id, and create your own OAuth client if you want Google or Microsoft sign in (without one the runtime takes IAM SigV4 calls). Parameters, the release bundle, and teardown are in [docs/deploy.md](docs/deploy.md). Add `EnableRulebookAgent=true` to also deploy the Rulebook Intake Agent, which proposes rule changes and never publishes them; every rule change waits for the owner to approve.

## What to look for when you evaluate

In the interactive demo, on Demo 1:

- Run "Blueberry Bash promo lift by region". Click a result cell. The formula bar is the source note.
- Open the `_lineage` tab. The run is recorded there.
- Run "Export shopper emails for Blueberry Bash buyers". The request is refused, and the sheet stays unchanged.
- Switch the role to Store Ops (West) and run the lift question again. The rows stay inside that role.

The browser demo has no separate preview step and no Exceptions tab. Those show up on the local path and, after a cloud deploy, in the sheet add-ins.

On your machine:

- The `ask_local.py` printout is the preview. Each sheet is `replace` or `append`, and `writes_a_spreadsheet: no` means no workbook was written.
- After you deploy, the Google Sheets and Excel add-ins show that plan on a Preview button before they write. The add-ins need the AWS path.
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

The local shell does not refuse the shopper email question. Those words still return the Blueberry Bash promo lift, because the shell maps them onto a report it already knows. `ask_local.py` does not set `AGENT_LOOP`. The flagged path stops a shopper exposure question and denies a shopper email question, and it does not return the promo report. The refusal you can judge in the browser is the saved demo result. The check that executes the demo rule lives in the production add-on under `production/`, and it was not part of the commands above.

## Why the numbers can be checked

- The shell follows the handbook at `context/handbook/merchandising_ops_handbook.md` on every local answer.
- Read-only cloud roles are in the repository. The interactive demo shows each role limited to its own rows and columns. The sheet add-on does not apply those limits yet.
- A request that breaks the access rules is refused in the interactive demo, and the sheet stays unchanged.
- Each raw number is a formula. The note in the formula bar names the table and the metric. The note evaluates to zero, so the number stays the same. The run also appends a `_lineage` row with the question and the query.
- The add-ins label each tab new, replace, or append, and they wait for you to accept the preview before they write. The local command prints that plan and writes no spreadsheet.
- A lift, a total, and a year over year change are live formulas, so you can audit the math in the sheet.

## Why Amazon Bedrock AgentCore and Strands Agents

A production agent needs more than a model. Amazon Bedrock AgentCore runs in your own AWS account. It provides company sign-in, an isolated session per run, and a trace of every step. Strands Agents connects the model to a tool. That tool returns the shell's numbers, and the shell keeps them. With `AGENT_LOOP` unset, the entrypoint returns the shell and does not call the model. With the flag set, it calls the model for a proposal and a tool list, then code decides. The wiring is in `agent/main.py`. A trace is attached when the runtime is launched with OpenTelemetry.

```mermaid
flowchart LR
  sheets["Google Sheets"]
  excel["Excel"]
  runtime["AgentCore"]
  shell["Governed shell"]
  rules["Handbook"]
  data["Company data"]
  trace["Step trace"]
  sheets --> runtime
  excel --> runtime
  runtime --> shell
  shell --> rules
  shell --> data
  runtime --> trace
```

## What works today

You can run these with no account:

- The interactive demo, a playback of saved results for the fictional grocery chain.
- The local shell, the dataset generator, and the tests, using the commands above.
- The Excel preview check, which builds the plan before a write.

These are in the repo and need AWS before they do useful work:

- The one template deploy (`infra/agenticworkbook.yaml`): data, AWS Context setup, and the AgentCore runtime, in [docs/deploy.md](docs/deploy.md).
- Context mode, which runs the query in AWS Context and stops if that call fails.
- The Google Sheets and Excel add-ins, which call a runtime URL, then preview and write.
- A step trace, when the runtime process is started under the OpenTelemetry wrapper.

These are built, and the default answering path does not call the model:

- Strands and the model client are constructed when the runtime starts. With `AGENT_LOOP` unset, the request handler returns the shell. With `AGENT_LOOP=1`, the handler asks the model for a proposal and a tool list. Tests mock that model. The planner call does not send temperature. Its output budget is `PLANNER_MAX_TOKENS`, default 2048. Dimension is `region` or `none`, and a promotion is the subject, not a dimension. An empty plan is exploratory when the question is read only and the role may see it, and denied when the question asks for restricted data such as shopper email. A prior N day baseline is the handbook window when N equals the promo length, and otherwise the reply asks. After an ask, a reply that says to use the promo window keeps the earlier metric. One metric is stored per field. The week before means prior 7 days and is not replaced with a longer baseline. A store breakout is exploratory when the role can read it, and it is never the network total. Across regions, by region, and each region are a region breakdown of the official metric. Gross margin percent is gross margin dollars divided by promo window net sales, and it is a different metric from gross margin dollars. A rank of every catalog promotion may use one step per catalog promotion. Any other plan still stops at 6 steps. A question about which promotions to repeat is exploratory: the official lift ranking is evidence, and the recommendation is not an official report. The checked in report is promo performance for any catalog promotion with complete inputs. An omitted or unknown caller role is refused, because the sheet add-ins do not send a role yet.
- The production add-on in `production/` checks file intake, rulebook intake, role limits, and refusals, and it supplies the saved results behind the interactive demo. [production/README.md](production/README.md) has its own command and extra packages. That command is outside the short local path above. The rulebook model step is tested with a mock. No real Bedrock run of that step is recorded yet.

## What comes next

- Run `AGENT_LOOP` on a real AgentCore runtime and score the same questions again with the live model. A Haiku run found the planner settings, dimension, empty plan, prior window, follow up, and combined metric gaps. Those are fixed in code. The checked in eval still uses a mock interpreter, so the live answer rate is not remeasured here.
- Send the caller role from the Excel and Google Sheets add-ins. Until a role is present, the flagged path refuses the question.
- Add report specs beyond sales lift, gross margin dollars, and gross margin percent. Other questions on the flagged path stop or come back exploratory.
- Apply the read-only role limits from the production add-on on the sheet path. The flagged path checks allowed roles for this one report only.
- Part 2 of the write-up, taking this to production, is coming.

## Part 3 optimizations

The flagged path now records a structured trace on every run: `path` (`plain_code`, `single_model`, or `full_loop`), per-node latency, `model_id`, token counts, estimated USD cost, and the decision. A deterministic router sends an unambiguous official question down `plain_code` with no model call. Casual wording uses one structured model call. Compare, why, rank, and region questions stay on `full_loop`. Every official answer still goes through the Policy Check Script.

The Bedrock client calls the catalog through converse: Claude Haiku 5.5, Claude Sonnet 5, `global.openai.gpt-6-luna`, `global.amazon.ergo-1.0`, and `global.xai.grok-4.7`. Reasoning models keep `maxTokens` at 2048 or higher, and the client reads only `text` blocks. `DEFAULT_MODEL_ID` and `ESCALATION_MODEL_ID` choose the fast model and the stronger model. The router escalates only when the plan is composite with a negation or breakdown, or when a first pass is empty or fails validation. `MAX_MODEL_CALLS`, `MAX_RUN_TOKENS`, and `MAX_RUN_USD` stop a run with `ASK` or `STOP` before another model call.

The 60-case eval is balanced: 20 questions inside the rulebook, 20 next to it, and 20 outside it. Offline:

```bash
python3 evals/run_part3_eval.py
```

Live Bedrock 300-run benchmark, five repeats of the 60 cases. These commands need AWS credentials and model access. They are not part of the local check.

```bash
python3 evals/run_part3_eval.py --live --model global.anthropic.claude-haiku-5-5 --repeats 5
python3 evals/run_part3_eval.py --live --model global.anthropic.claude-sonnet-5 --repeats 5
python3 evals/run_part3_eval.py --live --model global.openai.gpt-6-luna --repeats 5
python3 evals/run_part3_eval.py --live --model global.amazon.ergo-1.0 --repeats 5
python3 evals/run_part3_eval.py --live --model global.xai.grok-4.7 --repeats 5
python3 evals/run_part3_eval.py --live --routed --default-model global.openai.gpt-6-luna --escalation-model global.anthropic.claude-sonnet-5 --repeats 5
```

The summary reports wrong answers, overall coverage, per-zone coverage, p50 latency, p95 latency, total USD cost, path split, and model escalation rate.

An optional System One planner can replace the regex composite parser. Set `JEV_PLANNER_ENABLED` to `1` and provide `OPENROUTER_API_KEY`. The planner sends one Decisions API call and turns typed choices into the same plan dict that code already checks. `JEV_PLANNER_CONFIDENCE` defaults to `0.85`. `JEV_INCOMPATIBLE_WINDOW_THRESHOLD` defaults to `0.60`. `JEV_OOS_STOP_THRESHOLD` still defaults to `0.90`. The flag defaults off, so the deterministic regex planner stays the zero dependency path. A low confidence score, a missing key, or an HTTP error falls back to that regex planner and never invents a figure. The planner accepts only an executable composite plan or a recommendation. Out of scope, ambiguous, and ungrounded promotion readings fall back so the existing rulebook checks keep their own decisions and reason codes. An incompatible window still fails closed on a composite plan.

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

Cloud deploy needs the AWS CLI v2, model access, and one template, as described in [docs/deploy.md](docs/deploy.md). `AGENT_LOOP` stays off unless that variable is set to `1` on a runtime whose name ends in `_pilot`. This repository change was not deployed.

## Try it on your data

If you want to run AgenticWorkbook on your own data, or you want help taking an agent from a demo to production, write to Yong Tian, former VP of Engineering.

- yongthebuilder@gmail.com
- https://www.linkedin.com/in/ytian
- X @yongthebuilder

If this is useful, star the repository. If you have a question you would want answered from your own data, [open an issue](https://github.com/tydev-new/agentic-workbook/issues).

## License

Apache License 2.0. See [LICENSE](LICENSE).
