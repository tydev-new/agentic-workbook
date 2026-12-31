# AgenticWorkbook for Google Sheets

The add-on calls a Bedrock AgentCore runtime with `ScriptApp.getIdentityToken()` and writes the governed workbook back into the active spreadsheet.

## What the sidebar does

1. Four promotion first presets, plus a freeform prompt.
2. Diff preview before any write: `new`, `replace`, or `append`, a formula count, and `+ 1 line/column/bar chart` when a chart is attached.
3. Apply writes live formulas, `+N("...")` provenance, native charts (760 by 380, `reverseCategories: true` on bar charts), and an append-only hidden `_lineage` tab.

`YYYY-MM` month labels are written as text so Sheets does not turn them into dates.

## Install

1. In the spreadsheet, open Extensions, then Apps Script.
2. Copy `appsscript.json`, `Code.gs`, and `Sidebar.html` into the project. Keep the file names.
3. Link the script to a standard Google Cloud project so `ScriptApp.getIdentityToken()` can mint an OIDC token. The OAuth scopes are `spreadsheets.currentonly`, `script.external_request`, `script.container.ui`, `openid`, and `userinfo.email`.
4. Set script property `AGENT_RUNTIME_URL` to the AgentCore invocations URL for the OIDC runtime.
5. Set script property `GOOGLE_OIDC_CLIENT_ID` to the OAuth client id from the linked Google Cloud project. See below. Do not commit the real value.
6. Set script property `CALLER_ROLE` to the team role. The default is `merchandising_analyst`. That setting is not verified sign-in.
7. Reload the spreadsheet. The AgenticWorkbook menu has Open Sidebar, Copy OIDC Client ID (Setup), and Clear Demo Tabs.

## Where `GOOGLE_OIDC_CLIENT_ID` comes from

`ScriptApp.getIdentityToken()` mints a Google OIDC token only after the Apps Script project is linked to a standard Google Cloud project.

1. In the Apps Script editor, open Project Settings and link a standard Google Cloud project.
2. In that Google Cloud project, open APIs and Services, then Credentials, and create an OAuth 2.0 client ID. Use the Web application type. That client is the one Apps Script uses for the identity token.
3. Copy the client id into the script property `GOOGLE_OIDC_CLIENT_ID`.

Pass that same value to the runtime deploy. `--client-id` sets the JWT `allowedAudience`, which is the `aud` claim on the Apps Script identity token:

```bash
python scripts/deploy_agentcore_oidc.py --idp google --client-id "$GOOGLE_OIDC_CLIENT_ID"
```

If you omit `--client-id`, the script reads `GOOGLE_OIDC_CLIENT_ID` from the environment. Copy OIDC Client ID (Setup) shows the script property so you can confirm it matches the value you deployed.

## Lineage

`_lineage` is hidden. Each apply appends rows and stamps `applied_at_utc` plus the email claim from the identity token. A legacy 6 column header (`applied_at_utc`, `user_email`, `target_tab`, `prompt`, `row_count`, `sql`) is rewritten to the 10 column schema before the new rows land. Clear Demo Tabs removes analysis tabs and leaves `_lineage` in place.

## Menu

| Item | Action |
| --- | --- |
| Open Sidebar | Opens the AgenticWorkbook sidebar |
| Copy OIDC Client ID (Setup) | Shows `GOOGLE_OIDC_CLIENT_ID` |
| Clear Demo Tabs | Deletes the demo analysis tabs |
