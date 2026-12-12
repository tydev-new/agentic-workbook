# AgenticWorkbook for Microsoft Excel

Office.js task pane. Same four promotion first presets as the Sheets add-on, a freeform prompt, a diff preview, and native Excel charts.

The manifest id is an Office add-in identifier. It is not an OAuth client id.

## Run the task pane

From `excel-addin/`:

```bash
npm start
```

That serves `https://localhost:3000/taskpane.html` and creates a localhost certificate under `.certs/` on first launch. Trust that certificate in the OS before Excel will load the page.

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

For Entra ID, register the add-in in the tenant and add `WebApplicationInfo` to the manifest with your own `<ENTRA_CLIENT_ID>` and Application ID URI. Leave that block out until the registration exists. Do not commit a real client id.

## What apply does

`Excel.run` replaces analysis sheets and appends `_lineage`. Tab names are clamped to 31 characters. Month labels that look like `YYYY-MM` are formatted as text. Charts are native `line`, `columnClustered`, or `barClustered`, 760 by 380. Bar charts set `reversePlotOrder` so the first SKU stays at the top. Clear demo tabs removes analysis sheets and leaves `_lineage`.

## Tests

```bash
node test/apply-sheet-writes.test.js
```
