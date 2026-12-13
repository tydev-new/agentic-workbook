# AgenticWorkbook V2 static site

Static client-side landing page and interactive demo. It is powered by synthetic grocery merchandising data and has zero backend credentials.

`vercel.json` serves `public/` as the output directory. The page is `public/index.html`, `public/styles.css`, and `public/app.js`. Demo inputs live in `public/data/` (presets, the 27 result matrix, rulebook diffs, sanitized run logs, and ingestion evals). Chart.js is vendored at `public/vendor/chart.umd.min.js`.

The browser reads those local JSON files only. There is no server, no environment file, and no API key. Open `public/index.html` locally, or deploy the `web/` directory as a static site. This tree matches the public deployment at https://agentic-workbook.vercel.app.
