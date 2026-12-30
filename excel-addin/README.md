# AgenticWorkbook for Microsoft Excel

Office.js task pane. Same four promotion first presets as the Sheets add-on, a freeform prompt, a diff preview, and native Excel charts.

The manifest id is an Office add-in identifier. It is not an OAuth client id.

Node.js 18 or newer is required.

## Run the task pane

From `excel-addin/`:

```bash
npm start
```

That serves `https://localhost:3000/taskpane.html`. The first launch writes `.certs/localhost.crt` and `.certs/localhost.key`. Trust the certificate before Excel will load the page.

macOS, from the repo root: `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain .certs/localhost.crt`
Or open `.certs/localhost.crt` in Keychain Access and set Secure Sockets Layer to Always Trust.

Windows, from the repo root: `certutil -addstore -user Root .certs\localhost.crt`
Restart Excel after the certificate is in the Current User Trusted Root store.

## Sideload

Mac: In Excel, choose Insert, then Add-ins, then My Add-ins, then Upload My Add-in, and select `excel-addin/manifest.xml`. The Home tab gains Open AgenticWorkbook.

Windows: Use the same Upload My Add-in path, or copy the manifest into a trusted catalog share and add that share under File, Options, Trust Center, Trusted Add-in Catalogs.

Excel on the web: Insert, then Add-ins, then Upload My Add-in, and select the manifest. The task pane host must be reachable from the browser. localhost works for desktop Excel. A web session needs a public HTTPS URL, so change the manifest SourceLocation before you upload it there.

## Settings

Open the Settings drawer in the task pane.

| Mode | What it sends |
| --- | --- |
| Entra ID | `Office.auth.getAccessToken({ allowSignInPrompt: true })` as a bearer token |
| Dev token | A bearer token you paste, for a runtime you can already call |
| Proxy | No Authorization header. Use this when a local proxy attaches identity |

Caller email is optional. When set, it is sent as `user_email` and stamped on `_lineage` if the token has no email claim.

Team role is sent as `role`. The default is `merchandising_analyst`. That setting is not verified sign-in. V1 refuses a missing or unknown role before any AWS Context call. An official preview shows the value, the metric definition, and that definition's source. Each official value cell is a sourced formula.

## Entra ID checklist

This matches `python scripts/deploy_agentcore_oidc.py --idp entra`. Do not commit the client id, tenant id, or audience.

1. Register an application in Microsoft Entra ID and copy its application (client) id into `ENTRA_CLIENT_ID`.
2. Copy the directory (tenant) id into `ENTRA_TENANT_ID`. The discovery URL is `https://login.microsoftonline.com/<TENANT_ID>/v2.0/.well-known/openid-configuration`.
3. Set an Application ID URI such as `api://localhost:3000/<ENTRA_CLIENT_ID>` and expose a scope the task pane can request. Put the value that appears in the access token `aud` claim into `ENTRA_AUDIENCE`.
4. Preauthorize the Office applications that call `Office.auth.getAccessToken`.
5. Add `WebApplicationInfo` to `manifest.xml` with that client id and resource only on your machine. Leave it out of git.
6. Load the variables, then deploy. `--client-id` overrides `ENTRA_CLIENT_ID` and is sent as `allowedClients`. `ENTRA_AUDIENCE` is `allowedAudience`.

```bash
set -a
source .env
set +a
python scripts/deploy_agentcore_oidc.py --idp entra --client-id "$ENTRA_CLIENT_ID" --with-dependencies
```

## What apply does

`Excel.run` replaces analysis sheets and appends `_lineage`. Tab names are clamped to 31 characters. Month labels that look like `YYYY-MM` are formatted as text. Charts are native `line`, `columnClustered`, or `barClustered`, 760 by 380. Bar charts set `reversePlotOrder` so the first SKU stays at the top. Clear demo tabs removes analysis sheets and leaves `_lineage`.

## Tests

```bash
node test/apply-sheet-writes.test.js
```
