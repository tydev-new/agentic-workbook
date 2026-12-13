# AgenticWorkbook web demo

`web/` is the standalone static landing page and interactive demo. It is deployed at [https://agentic-workbook.vercel.app](https://agentic-workbook.vercel.app).

Vercel serves the files in `public/` using `vercel.json`. The page is HTML, CSS, and JavaScript. The spreadsheet preview replays canned answers from `public/data/presets.json`. Those answers use synthetic grocery data. This folder is static only: there is no live backend, and there are no backend secrets.

To preview it locally, serve `public/` as the site root. From `web/public`, run `python3 -m http.server` and open the local URL it prints. The page loads `/styles.css`, `/app.js`, and `/data/presets.json` from that root. To deploy, set the Vercel project root to `web/`.
