# Production infrastructure add-on

Thin CloudFormation add-on for the foundation stack at `infra/cloudformation.yaml`. It layers intake, curated tables, and one sample role onto that stack. It is not a full layout for every company. AWS Context and AgentCore stay with the foundation stack and its setup scripts.

## What it creates

* Raw landing bucket. Public access is blocked, encryption is on, and a lifecycle rule expires `incoming/` and `quarantine/`.
* Curated bucket. Public access is blocked, encryption is on, and versioning is on.
* Ingestion Lambda. An object created under `incoming/` runs `production/infra/handler.py`, which calls `v2_core.py` for the schema check and the curated write. A header mismatch is sent to the intake agent when that runtime is set. A confident fix is published to the curated bucket unless `INTAKE_REQUIRE_APPROVAL` is on. `NEEDS_HUMAN_REVIEW`, a failed check, or a held fix is copied to `quarantine/` with a JSON report. The curated bucket receives Parquet for the three tables.
* Three Glue tables in the foundation Glue database: `curated_promo_sales`, `curated_stores`, and `curated_promo_calendar`.
* One sample role, Merchandising Analyst. It can be assumed through IAM Identity Center or an OIDC provider and can only read the curated bucket and those Glue tables.

There is no public write, no IAM user, and no account id in the template. Bucket names use `AWS::AccountId` and `AWS::Region`.

## Deploy after the foundation stack

Deploy `infra/cloudformation.yaml` first. Its outputs (`DemoBucketName`, `GlueDatabaseName`, `RuntimeRoleArn`, `IngestionRoleArn`, `DataAccessRoleArn`) have no Export names, so pass the values as parameters. They are not imported.

Build the Lambda zip outside the repo. The handler is thin and imports `v2_core`, so the zip needs `handler.py`, `v2_core.py`, and the packages in `production/requirements.txt` (`pandas`, `pyarrow`, `duckdb`, `openpyxl`, `pypdf`). `boto3` comes from the Lambda runtime. If the unzipped package is over the Lambda zip limit, use a container image with the same handler. Do not commit the zip.

```bash
python3 -m pip install -r production/requirements.txt -t /tmp/aw-production-build
cp production/v2_core.py production/intake_agent.py production/infra/handler.py /tmp/aw-production-build/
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

Replace `ACCOUNT`, the provider ARN, the condition key, and the audience with the company identity provider. Drop CSV, Excel, and PDF files under `s3://RAW_BUCKET/incoming/` using the file names the pipeline expects (`vendor_promos_q4.csv`, `store_openings.xlsx`, `promo_calendar_q4.pdf`). A CSV whose headers match is checked and, when the six gates pass, published. A CSV whose headers do not match is handled by the intake agent when `IntakeAgentRuntimeArn` is set. See the next section. With no runtime ARN, that file is quarantined and is not published.

### ImportValue

`infra/cloudformation.yaml` does not export its outputs, so this add-on does not call `Fn::ImportValue`. If you add Export names on that template later, replace a parameter at the point of use, then deploy only after the export exists:

```yaml
DatabaseName: !ImportValue agentic-workbook-GlueDatabaseName
```

## Optional intake agent

Deploy the intake agent runtime with `production/infra/deploy_intake_agent.py` (build steps are in its docstring), then update this stack with `IntakeAgentRuntimeArn`. The Lambda sends a header mismatch to the agent. The agent only proposes. The runtime returns the gate status and does not publish, because its role can only read `incoming/` in the raw bucket and call Bedrock models.

When the gate status is `PROPOSED_FIX` and `INTAKE_REQUIRE_APPROVAL` is empty, the Lambda re-runs the checks, calls `ingest_bundle`, and uploads the curated tables with the `s3:PutObject` it already has on the curated bucket. The log line is `AUTO_PUBLISHED` with `approved_by` set to `system:intake_agent_auto` and the reason. The store workbook and the calendar file must already be under the same `incoming/` prefix, which is the same bundle the matching header path uses. Set `INTAKE_REQUIRE_APPROVAL` to `1`, `true`, `yes`, or `on` to quarantine that file instead and wait for a person. `NEEDS_HUMAN_REVIEW` is always quarantined. `approve()` stays a local command (`python3 production/intake_agent.py approve`). An approval screen is not built.

The Lambda writes the mapping only under `/tmp` for that invocation. It does not keep the mapping for the next file. The ingest role can list the raw bucket, get `incoming/*`, put `quarantine/*`, and put objects in the curated bucket. It cannot get objects back from quarantine or from the curated bucket, and it cannot put objects under `incoming/`. A durable mapping needs a prefix this role can both write and read, for example `s3:GetObject` and `s3:PutObject` on `arn:aws:s3:::agentic-workbook-v2-raw-${AWS::AccountId}-${AWS::Region}/mappings/*`. Do not add that permission until you mean to. Do not give the agent runtime role a curated write. The zip for the Lambda must include `intake_agent.py` next to `handler.py` and `v2_core.py`, or a confident fix is quarantined when the import fails. Nothing in this change was deployed.

## What each company setup changes

* SSO provider and team roles. The sample role trusts one provider ARN that you pass in. For OIDC use `sts:AssumeRoleWithWebIdentity` and a condition key of `host:aud`. For IAM Identity Center use `sts:AssumeRoleWithSAML`, the SAML provider ARN, and `SAML:aud`. Add a role per team. Do not reuse this sample role as the only production identity.
* Data sources and upload path. This stack only listens on the raw bucket prefix `incoming/`. Each company chooses how files arrive: a watched Drive or SharePoint folder, SFTP via AWS Transfer Family, or a presigned URL upload panel. Extra bucket or object ARNs belong in `AllowedDataSourceArns`.
* Rulebooks. `HB-2.1`, `HB-2.2`, and `FIN-1.0` are samples. Replace them with the company metric rules and approval owners.
* Network or compliance settings. VPC placement, KMS keys, retention, and Region stay with the company. This template uses AES256 and `RawRetentionDays` so it does not assume one network design.
