# Production infrastructure add-on

Thin CloudFormation add-on for the foundation stack at `infra/cloudformation.yaml`. It layers intake, curated tables, and one sample role onto that stack. It is not a full layout for every company. AWS Context and AgentCore stay with the foundation stack and its setup scripts.

## What it creates

* Raw landing bucket. Public access is blocked, encryption is on, and a lifecycle rule expires `incoming/` and `quarantine/`.
* Curated bucket. Public access is blocked, encryption is on, and versioning is on.
* Ingestion Lambda. An object created under `incoming/` runs `production/infra/handler.py`, which calls `v2_core.py` for the schema check and the curated write. A header mismatch or any result other than `PUBLISHED` (including `NEEDS_HUMAN_REVIEW`) is copied to `quarantine/` with a JSON report. The curated bucket receives Parquet for the three tables.
* Three Glue tables in the foundation Glue database: `curated_promo_sales`, `curated_stores`, and `curated_promo_calendar`.
* One sample role, Merchandising Analyst. It can be assumed through IAM Identity Center or an OIDC provider and can only read the curated bucket and those Glue tables.

There is no public write, no IAM user, and no account id in the template. Bucket names use `AWS::AccountId` and `AWS::Region`.

## Deploy after the foundation stack

Deploy `infra/cloudformation.yaml` first. Its outputs (`DemoBucketName`, `GlueDatabaseName`, `RuntimeRoleArn`, `IngestionRoleArn`, `DataAccessRoleArn`) have no Export names, so pass the values as parameters. They are not imported.

Build the Lambda zip outside the repo. The handler is thin and imports `v2_core`, so the zip needs `handler.py`, `v2_core.py`, and the packages in `production/requirements.txt` (`pandas`, `pyarrow`, `duckdb`, `openpyxl`, `pypdf`). `boto3` comes from the Lambda runtime. If the unzipped package is over the Lambda zip limit, use a container image with the same handler. Do not commit the zip.

```bash
python3 -m pip install -r production/requirements.txt -t /tmp/aw-production-build
cp production/v2_core.py production/infra/handler.py /tmp/aw-production-build/
( cd /tmp/aw-production-build && zip -r /tmp/ingestion.zip . )
aws s3 cp /tmp/ingestion.zip s3://DEMO_BUCKET/production/ingestion.zip
```

`DEMO_BUCKET` is the `DemoBucketName` output from the foundation stack. Function and role names are fixed (`aw-v2-ingest` and `aw-v2-merchandising-analyst`), so deploy one add-on stack per account. Then:

```bash
aws cloudformation deploy \
  --template-file production/infra/v2-addon.yaml \
  --stack-name agentic-workbook-production \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides \
      GlueDatabaseName=merchandising \
      V1StackName=agentic-workbook \
      V1DemoBucketName=DEMO_BUCKET \
      LambdaCodeKey=production/ingestion.zip \
      IdentityProviderArn=arn:aws:iam::ACCOUNT:oidc-provider/example \
      IdentityConditionKey=example.com:aud \
      IdentityConditionValue=your-audience \
      AssumeRoleAction=sts:AssumeRoleWithWebIdentity
```

Replace `ACCOUNT`, the provider ARN, the condition key, and the audience with the company identity provider. Drop CSV, Excel, and PDF files under `s3://RAW_BUCKET/incoming/` using the file names the pipeline expects (`vendor_promos_q4.csv`, `store_openings.xlsx`, `promo_calendar_q4.pdf`). A CSV whose headers do not match the schema registry is quarantined and is not published.

### ImportValue

`infra/cloudformation.yaml` does not export its outputs, so this add-on does not call `Fn::ImportValue`. If you add Export names on that template later, replace a parameter at the point of use, then deploy only after the export exists:

```yaml
DatabaseName: !ImportValue agentic-workbook-GlueDatabaseName
```

## Optional intake agent

Deploy the intake agent runtime with `production/infra/deploy_intake_agent.py` (build steps are in its docstring), then update this stack with `IntakeAgentRuntimeArn`. The Lambda then sends a header mismatch to the agent and writes the agent's review, `PROPOSED_FIX` or `NEEDS_HUMAN_REVIEW`, into the quarantine report. The agent role can only read `incoming/` in the raw bucket and call Bedrock models. Nothing is published until an owner approves.

## What each company setup changes

* SSO provider and team roles. The sample role trusts one provider ARN that you pass in. For OIDC use `sts:AssumeRoleWithWebIdentity` and a condition key of `host:aud`. For IAM Identity Center use `sts:AssumeRoleWithSAML`, the SAML provider ARN, and `SAML:aud`. Add a role per team. Do not reuse this sample role as the only production identity.
* Data sources and upload path. This stack only listens on the raw bucket prefix `incoming/`. Each company chooses how files arrive: a watched Drive or SharePoint folder, SFTP via AWS Transfer Family, or a presigned URL upload panel. Extra bucket or object ARNs belong in `AllowedDataSourceArns`.
* Rulebooks. `HB-2.1`, `HB-2.2`, and `FIN-1.0` are samples. Replace them with the company metric rules and approval owners.
* Network or compliance settings. VPC placement, KMS keys, retention, and Region stay with the company. This template uses AES256 and `RawRetentionDays` so it does not assume one network design.
