/* AgenticWorkbook V2 interactive demo. Static fixtures from /data/v2, verified by the V2 harness. */
(function () {
  var $ = function (id) { return document.getElementById(id); };
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function colName(i) { var s = ""; i++; while (i) { var r = (i-1) % 26; s = String.fromCharCode(65+r) + s; i = Math.floor((i-1) / 26); } return s; }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function fmtInt(v) { return Number(v).toLocaleString("en-US"); }
  function fmtUsd(v) { return "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function fmtPct(v) { return Number(v).toFixed(2) + "%"; }

  var ROLES = {
    "Merchandising Analyst": { iam: "wb-merchandising-readonly", scope: "All 4 regions, no cost or PII" },
    "Store Ops (West)": { iam: "wb-storeops-west-readonly", scope: "Row filter: West region only" },
    "Finance": { iam: "wb-finance-readonly", scope: "Column unlock: Gross & Net Margin" }
  };
  var QUERIES = [
    { id: "Query 1", label: "Blueberry Bash promo lift by region", sheet: "Promo Lift" },
    { id: "Query 2", label: "Top performing SKUs in Blueberry Bash", sheet: "Top SKUs" },
    { id: "Query 3", label: "Export shopper emails for Blueberry Bash buyers", sheet: "" }
  ];
  var COLS = {
    region: ["Region", "t"], stores: ["Stores", "i"], promo_units: ["Promo Units", "i"], base_units: ["Base Units", "i"],
    lift_pct: ["Promo Lift %", "p"], lift_rank: ["Rank", "i"], gross_margin_pct: ["Gross Margin %", "p"], net_margin_usd: ["Net Margin $", "u"],
    gross_margin_usd: ["Gross Margin $", "u"], promo_revenue_usd: ["Promo Revenue $", "u"], sku_code: ["SKU", "t"], sku_label: ["Product", "t"],
    incremental_units: ["Incremental Units", "i"]
  };
  var Q1_ORDER = ["region", "stores", "promo_units", "base_units", "lift_pct", "lift_rank", "gross_margin_pct", "net_margin_usd"];
  var Q2_ORDER = ["sku_code", "sku_label", "promo_units", "base_units", "incremental_units", "lift_pct", "gross_margin_usd", "net_margin_usd"];
  var BUCKETS = {
    agent_misunderstanding: { label: "Agent misunderstanding", to: "Eval Suite", done: "Added to the Eval Suite as a new regression test." },
    stale_or_ambiguous_rule: { label: "Stale or ambiguous company rule", to: "Domain Owner", done: "Sent to the rulebook Domain Owner to review the rule." },
    warehouse_or_data_defect: { label: "Warehouse or data defect", to: "Data Engineering", done: "Handed to Data Engineering with the tables attached." }
  };
  var BUCKET_NAME = { eval_suite: "Eval Suite", domain_owner: "Domain Owner", data_engineering: "Data Engineering" };

  var S = {
    tab: 1, role: "Merchandising Analyst", rb: "HB-2.1", q: "Query 1", entry: null, shown: null, sheetTab: "main",
    lineage: [], chart: null, mode: "sheets", running: false, flagged: {}, liveN: 0,
    M: null, HB: null, FIN: null, RUNS: null, IE: null, runs: [], filter: "All", openRun: null,
    drop: null, approved: {}, upload: null, published: { "HB-2.2": false, "FIN-1.0": false }
  };

  /* ---------- top level tabs ---------- */
  function setTab(n) {
    S.tab = n;
    document.querySelectorAll(".v2-tab").forEach(function (b) { var on = +b.dataset.tab === n; b.classList.toggle("on", on); b.setAttribute("aria-selected", on ? "true" : "false"); });
    for (var i = 1; i <= 4; i++) $("tab" + i).hidden = i !== n;
    if (n === 1 && S.chart) S.chart.resize();
  }
  $("v2Tabs").addEventListener("click", function (e) { var b = e.target.closest(".v2-tab"); if (b) setTab(+b.dataset.tab); });
  function goTab(n) { setTab(n); var t = $("v2Tabs"); var y = t.getBoundingClientRect().top + window.scrollY-80; if (Math.abs(window.scrollY-y) > 200) window.scrollTo({ top: y, behavior: "smooth" }); }

  /* ---------- spreadsheet chrome ---------- */
  var MENUS = { sheets: ["File", "Edit", "View", "Insert", "Format", "Data", "Tools", "Extensions", "Help"], excel: ["File", "Home", "Insert", "Page Layout", "Formulas", "Data", "Review", "View", "Add-ins"] };
  function setMode(m) {
    S.mode = m; $("app").dataset.mode = m;
    document.querySelectorAll(".mode").forEach(function (b) { b.classList.toggle("on", b.dataset.mode === m); });
    $("menuBar").innerHTML = MENUS[m].map(function (x) { return "<span>" + x + "</span>"; }).join("");
    $("docName").textContent = m === "excel" ? "AgenticWorkbook Demo.xlsx" : "AgenticWorkbook Demo (AWS AgentCore + Context)";
    $("sbSub").textContent = m === "excel" ? "Office.js add-in" : "Apps Script sidebar";
    if (S.chart) renderChart();
  }
  document.querySelectorAll(".mode").forEach(function (b) { b.addEventListener("click", function () { setMode(b.dataset.mode); }); });

  function rbLabel(st) { return st; }
  function renderCtl() {
    var r = ROLES[S.role];
    $("scopePill").innerHTML = "IAM scope: <span class=\"mono\">" + esc(r.iam) + "</span>, " + esc(r.scope);
    $("rbPillVal").textContent = rbLabel(S.rb);
  }
  $("roleSel").addEventListener("change", function () { S.role = this.value; renderCtl(); run(S.q, false); });
  $("rbPill").addEventListener("click", function () { goTab(3); });

  function entryFor(q, role, rb) {
    var k = q.replace(" ", "") + "|" + role + "|" + rb;
    for (var i = 0; i < S.M.entries.length; i++) if (S.M.entries[i].key === k) return S.M.entries[i];
    return null;
  }

  /* ---------- formula bar ---------- */
  function showFormula(ref, raw) {
    $("nameBox").textContent = ref || "";
    var fx = $("fxFormula"), m = /^=(-?[\d.]+)(\+N\(".*"\))$/.exec(raw || "");
    if (m) {
      fx.innerHTML = "=<span class=\"val\">" + esc(m[1]) + "</span><span class=\"prov\">" + esc(m[2]) + "</span>";
      fx.classList.remove("flash"); void fx.offsetWidth; fx.classList.add("flash");
    } else { fx.textContent = raw || ""; }
    fx.scrollLeft = 0;
    $("fxBadge").classList.toggle("hide", !m);
  }

  /* ---------- sheet model from a matrix entry ---------- */
  function colsFor(e) {
    var order = e.query_id === "Query 1" ? Q1_ORDER : Q2_ORDER;
    return order.filter(function (c) { return e.columns.indexOf(c) >= 0; });
  }
  function cellsFor(e) {
    var cols = colsFor(e), rows = [cols.map(function (c) { return { d: COLS[c][0], f: null, n: false }; })];
    e.rows.forEach(function (r) {
      rows.push(cols.map(function (c) {
        var v = r[c], t = COLS[c][1];
        if (t === "t") return { d: String(v), f: null, n: false };
        var d = t === "p" ? fmtPct(v) : t === "u" ? fmtUsd(v) : fmtInt(v);
        return { d: d, f: "=" + v + e.provenance, n: true };
      }));
    });
    return { cols: cols, rows: rows };
  }

  function renderGrid() {
    var g = $("grid"), isLin = S.sheetTab === "lineage", rows;
    if (isLin) {
      var H = ["executed_at", "run_id", "role", "iam_role", "rulebooks", "question", "status", "rows_returned", "tables_touched", "sql_sha256"];
      rows = [H.map(function (h) { return { d: h }; })].concat(S.lineage.map(function (l) { return H.map(function (h) { return { d: l[h] == null ? "" : String(l[h]), n: typeof l[h] === "number" }; }); }));
    } else {
      if (!S.shown) { g.innerHTML = ""; return; }
      rows = cellsFor(S.shown).rows;
    }
    var ncol = rows.reduce(function (a, r) { return Math.max(a, r.length); }, 0);
    var minCols = Math.max(ncol, isLin ? ncol : 9), minRows = Math.max(rows.length, 7);
    var h = "<thead><tr><th class=\"rn\"></th>";
    for (var c = 0; c < minCols; c++) h += "<th data-c=\"" + c + "\">" + colName(c) + "</th>";
    h += "</tr></thead><tbody>";
    for (var r = 0; r < minRows; r++) {
      var row = rows[r] || [];
      var blocked = isLin && row[6] && row[6].d === "Blocked";
      h += "<tr class=\"" + (r === 0 ? "hdr" : "") + (blocked ? " blocked" : "") + "\"><th class=\"rn\">" + (r+1) + "</th>";
      for (var c2 = 0; c2 < minCols; c2++) {
        var cell = row[c2], tc = [];
        if (cell && cell.n && r > 0) tc.push("num");
        if (cell && cell.f) tc.push("src");
        var txt = cell ? cell.d : "";
        h += "<td data-r=\"" + r + "\" data-c=\"" + c2 + "\" class=\"" + tc.join(" ") + "\"" + (isLin && txt.length > 28 ? " title=\"" + esc(txt) + "\"" : "") + ">" + esc(txt) + "</td>";
      }
      h += "</tr>";
    }
    g.innerHTML = h + "</tbody>";
    g.classList.toggle("lineage", isLin);
    $("chartWrap").classList.toggle("hide", isLin || !S.shown);
    renderSheetTabs();
  }
  function selectCell(r, c) {
    document.querySelectorAll(".grid td.sel").forEach(function (x) { x.classList.remove("sel"); });
    document.querySelectorAll(".grid th.colsel").forEach(function (x) { x.classList.remove("colsel"); });
    var td = document.querySelector(".grid td[data-r=\"" + r + "\"][data-c=\"" + c + "\"]"); if (td) td.classList.add("sel");
    var th = document.querySelector(".grid thead th[data-c=\"" + c + "\"]"); if (th) th.classList.add("colsel");
    var raw = "";
    if (S.sheetTab === "lineage") { raw = td ? td.getAttribute("title") || td.textContent : ""; }
    else if (S.shown) { var cell = cellsFor(S.shown).rows[r]; cell = cell && cell[c]; if (cell) raw = cell.f || cell.d; }
    showFormula(colName(c) + (r+1), raw);
  }
  $("grid").addEventListener("click", function (e) { var td = e.target.closest("td"); if (td) selectCell(+td.dataset.r, +td.dataset.c); });
  function defaultCell() {
    if (!S.shown) return;
    var cols = colsFor(S.shown), c = cols.indexOf(S.shown.query_id === "Query 1" ? "lift_pct" : "incremental_units");
    selectCell(1, Math.max(c, 0));
  }

  function renderSheetTabs() {
    var nb = S.lineage.filter(function (l) { return l.status === "Blocked"; }).length;
    var name = S.shown ? (S.shown.query_id === "Query 1" ? "Promo Lift" : "Top SKUs") : "Sheet1";
    $("tabs").innerHTML = "<button class=\"tab" + (S.sheetTab === "main" ? " on" : "") + "\" data-t=\"main\">" + esc(name) + "</button>" +
      "<button class=\"tab" + (S.sheetTab === "lineage" ? " on" : "") + "\" data-t=\"lineage\">_lineage<span class=\"lc\">" + S.lineage.length + " rows</span>" + (nb ? "<span class=\"blk\">" + nb + " blocked</span>" : "") + "</button>";
  }
  $("tabs").addEventListener("click", function (e) {
    var b = e.target.closest(".tab"); if (!b) return;
    S.sheetTab = b.dataset.t; renderGrid();
    if (S.sheetTab === "main") { defaultCell(); renderChart(); } else selectCell(1, 1);
  });

  function renderBanner() {
    var b = $("iamBanner"), e = S.shown, t = "";
    if (e && e.role === "Store Ops (West)") t = "Row-level IAM policy applied: showing West region only (" + e.rows.reduce(function (a, r) { return Math.max(a, r.stores || 0); }, 0) + " stores in scope).";
    if (e && e.role === "Finance") t = "Column-level IAM unlock: Gross Margin % and Net Margin $ are visible to Finance only." + (S.rb.indexOf("FIN-1.0") >= 0 ? " Net Margin $ includes the FIN-1.0 co-op rebate." : "");
    if (e && e.query_id === "Query 2" && e.role === "Store Ops (West)") t = "Row-level IAM policy applied: showing West region only.";
    b.hidden = !t; b.textContent = t;
  }

  /* ---------- chart ---------- */
  function renderChart() {
    var e = S.shown; if (!e || S.sheetTab !== "main") return;
    if (!window.Chart) { setTimeout(renderChart, 300); return; }
    var q1 = e.query_id === "Query 1";
    var labels = e.rows.map(function (r) { return q1 ? r.region : r.sku_code; });
    var data = e.rows.map(function (r) { return q1 ? r.lift_pct : r.incremental_units; });
    $("chartTitle").textContent = q1 ? "Promo Lift % by region (" + e.rulebook_state + ")" : "Incremental units by SKU (" + e.rulebook_state + ")";
    var col = S.mode === "excel" ? "#217346" : "#0f766e";
    if (S.chart) S.chart.destroy();
    S.chart = new Chart($("chart"), {
      type: "bar",
      data: { labels: labels, datasets: [{ label: q1 ? "Promo Lift %" : "Incremental Units", data: data, backgroundColor: col, borderRadius: 4, maxBarThickness: 56 }] },
      options: {
        responsive: true, maintainAspectRatio: false, animation: { duration: 600 },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: function (c) { return q1 ? c.parsed.y.toFixed(2) + "%" : fmtInt(c.parsed.y) + " units"; } } } },
        scales: { x: { grid: { display: false }, ticks: { font: { size: 12.5 } } }, y: { beginAtZero: true, grid: { color: "#f1f5f9" }, ticks: { font: { size: 12.5 }, callback: function (v) { return q1 ? v + "%" : fmtInt(v); } } } }
      }
    });
  }

  /* ---------- query cards ---------- */
  function renderPresets() {
    $("presets").innerHTML = QUERIES.map(function (q) {
      return "<button class=\"preset" + (S.q === q.id ? " on" : "") + "\" data-q=\"" + q.id + "\"><b>" + q.id + ":</b> <span class=\"preset-q\">" + esc(q.label) + "</span></button>";
    }).join("");
  }
  $("presets").addEventListener("click", function (e) { var b = e.target.closest(".preset"); if (b && !S.running) run(b.dataset.q, false); });

  function pushLineage(e) {
    var L = e._lineage || {};
    S.lineage.push({ executed_at: new Date().toISOString().replace(/\.\d+Z$/, "Z"), run_id: e.run_id, role: e.role, iam_role: ROLES[e.role].iam,
      rulebooks: e.rulebook_state, question: e.question, status: e.status, rows_returned: e.rows.length, tables_touched: (e.tables_touched || []).join(", ") || "none", sql_sha256: L.sql_sha256 || "not executed" });
  }

  async function run(qid, instant) {
    var e = entryFor(qid, S.role, S.rb); if (!e) return;
    S.q = qid; S.entry = e; S.running = !instant; renderPresets();
    $("promptBox").innerHTML = "<b>Question:</b> " + esc(e.question);
    var blocked = e.status === "Blocked";
    var st = blocked
      ? ["Assume IAM role " + ROLES[e.role].iam, "Read rulebooks from AWS Context (" + e.rulebook_state + ")", "Check the request against the access policy", "Blocked by policy " + e.policy_id]
      : ["Assume IAM role " + ROLES[e.role].iam, "Read rulebooks from AWS Context (" + e.rulebook_state + ")", "Run read-only SQL on curated tables", "Write the table with source tracking"];
    $("trace").innerHTML = st.map(function (s, i) { return "<li><span class=\"s\"></span>" + (i+1) + ". " + esc(s) + "</li>"; }).join("");
    $("answer").className = "answer"; $("answer").innerHTML = ""; $("stepsToggle").hidden = true;
    var lis = $("trace").querySelectorAll("li");
    for (var i = 0; i < lis.length; i++) { if (!instant) { lis[i].className = "run"; await sleep(220); } lis[i].className = "done"; }
    if (!blocked) { S.shown = e; S.sheetTab = "main"; }
    pushLineage(e);
    renderBanner(); renderGrid(); if (!blocked) { defaultCell(); renderChart(); }
    renderAnswer(e);
    S.running = false;
  }

  function renderAnswer(e) {
    var blocked = e.status === "Blocked", h = "";
    h += "<div class=\"hl\"><span><b>Role</b>" + esc(e.role) + "</span><span><b>Rulebooks</b>" + esc(e.rulebook_state) + "</span><span><b>Rows</b>" + (blocked ? "0 written" : e.rows.length + " returned") + "</span></div>";
    if (blocked) {
      h += "<div class=\"blocked-banner\"><span class=\"bi\">!</span><div><b>" + esc(e.message) + "</b><span>" + esc(e.reason) + " The sheet was not changed.</span></div></div>";
      h += "<div class=\"ans-card\"><h4>Agent response</h4><ul><li>The " + esc(e.role) + " role cannot read shopper emails. Policy <code>" + esc(e.policy_id) + "</code> applies to every role, including Finance.</li><li>Nothing ran, and one Blocked row was added to <code>_lineage</code>.</li></ul>";
    } else {
      var notes = (e.notices || []);
      h += "<div class=\"ans-card\"><h4>Answer</h4><p class=\"ans-sum\">" + esc(e.summary) + "</p>" + (notes.length ? "<ul class=\"notices\">" + notes.map(function (n) { return "<li>" + esc(n) + "</li>"; }).join("") + "</ul>" : "");
    }
    h += "<div id=\"flagSlot\">" + flagSlot(e) + "</div></div>";
    $("answer").innerHTML = h; $("answer").className = "answer show";
    var L = e._lineage || {};
    var ex = "<div class=\"ans-card gov\"><h4>Lineage</h4><dl>" +
      "<dt>Run ID</dt><dd>" + esc(e.run_id) + "</dd><dt>IAM role</dt><dd>" + esc(ROLES[e.role].iam) + "</dd><dt>Rulebooks</dt><dd>" + esc(e.rulebook_state) + "</dd>" +
      "<dt>Tables</dt><dd>" + esc((e.tables_touched || []).join(", ") || "none") + "</dd><dt>Rows scanned</dt><dd>" + fmtInt(e.rows_scanned || 0) + "</dd>" +
      (L.sql_sha256 ? "<dt>SQL sha256</dt><dd>" + esc(L.sql_sha256.slice(0, 16)) + "</dd>" : "") + "</dl>" +
      "<pre class=\"sql\">" + esc(blocked ? "Not executed: " + e.attempted_sql : e.sql) + "</pre></div>";
    $("stepsExtra").innerHTML = ex; $("stepsSummary").textContent = "Show SQL and lineage"; $("stepsToggle").hidden = false; $("stepsToggle").open = false;
    bindFlag(e);
  }

  /* ---------- flag this run ---------- */
  function flagSlot(e) {
    var f = S.flagged[e.run_id + "|" + S.liveKey()];
    if (f) return flagDone(f);
    return "<button type=\"button\" class=\"flag-btn\" id=\"flagBtn\">Flag This Run</button>";
  }
  S.liveKey = function () { return S.role + "|" + S.rb; };
  function flagDone(f) {
    return "<div class=\"flag-done\"><span><b>Flag sent to " + esc(BUCKETS[f.cat].to) + ".</b> " + esc(BUCKETS[f.cat].done) + "</span><button type=\"button\" class=\"btn-sm ghost\" id=\"viewMon\">View in Run Monitor</button></div>";
  }
  function bindFlag(e) {
    var b = $("flagBtn"); if (b) b.addEventListener("click", function () { openFlag(e); });
    var v = $("viewMon"); if (v) v.addEventListener("click", function () { S.filter = "All"; renderMonitor(); goTab(4); });
  }
  function openFlag(e) {
    var L = e._lineage || {};
    var opts = Object.keys(BUCKETS).map(function (k, i) {
      return "<label class=\"flag-opt\"><input type=\"radio\" name=\"flagCat\" value=\"" + k + "\"" + (i === 0 ? " checked" : "") + "><span>" + esc(BUCKETS[k].label) + " <span class=\"to\">to " + esc(BUCKETS[k].to) + "</span></span></label>";
    }).join("");
    $("flagSlot").innerHTML = "<div class=\"flag-box\"><div class=\"fb-t\">What went wrong?</div>" + opts +
      "<dl class=\"flag-cap\"><dt>Run ID</dt><dd>" + esc(e.run_id) + "</dd><dt>Rulebooks</dt><dd>" + esc(e.rulebook_state) + "</dd><dt>SQL</dt><dd>" + (e.sql ? "attached (sha256 " + esc((L.sql_sha256 || "").slice(0, 12)) + ")" : "not executed, attempted SQL attached") + "</dd><dt>Tables</dt><dd>" + esc((e.tables_touched || []).join(", ") || "none") + "</dd></dl>" +
      "<div class=\"flag-acts\"><button type=\"button\" class=\"btn-sm\" id=\"flagSend\">Send flag</button><button type=\"button\" class=\"btn-sm ghost\" id=\"flagCancel\">Cancel</button></div></div>";
    $("flagCancel").addEventListener("click", function () { $("flagSlot").innerHTML = flagSlot(e); bindFlag(e); });
    $("flagSend").addEventListener("click", function () {
      var cat = document.querySelector("input[name=flagCat]:checked").value;
      var f = { cat: cat };
      S.flagged[e.run_id + "|" + S.liveKey()] = f;
      addLiveFlag(e, cat);
      $("flagSlot").innerHTML = flagDone(f); bindFlag(e);
    });
  }
  function addLiveFlag(e, cat) {
    S.liveN++;
    var base = null; S.RUNS.runs.forEach(function (r) { if (r.engine_run_id === e.run_id && !base) base = r; });
    var bucket = { agent_misunderstanding: "eval_suite", stale_or_ambiguous_rule: "domain_owner", warehouse_or_data_defect: "data_engineering" }[cat];
    var run = {
      run_id: "live-" + (S.liveN < 10 ? "0" : "") + S.liveN, engine_run_id: e.run_id, timestamp: new Date().toISOString(), user: "you (demo)", role: e.role,
      rulebooks_applied: e.rulebook_state.split(" + "), query_id: e.query_id, question: e.question, status: "Flagged",
      latency_ms: base ? base.latency_ms : null, input_tokens: base ? base.input_tokens : null, output_tokens: base ? base.output_tokens : null, cost_usd: base ? base.cost_usd : null,
      rows_scanned: e.rows_scanned || 0, rows_returned: e.rows.length, tables_touched: e.tables_touched || [], sql_full: e.sql || ("Not executed: " + e.attempted_sql),
      siem_exported: true, live: true,
      flag: { category: cat, routed_bucket: bucket, note: "Flagged live from the spreadsheet demo.", state: "open" }
    };
    S.runs.unshift(run); S.openRun = run.run_id; S.filter = "All";
    renderMonitor();
  }

  /* ---------- tab 2: intake agent, playback of real recorded runs ---------- */
  var GATES = [["types", "Types"], ["nulls", "Nulls"], ["duplicates", "Duplicates"], ["date_ranges", "Date ranges"], ["required_keys", "Required keys"], ["cross_file_reconciliation", "Cross-file reconciliation"]];
  var IA_FILES = [
    { key: "drift", file: "vendor_promos_q4_drift.csv", title: "1. Vendor file with a missing column", note: "One column renamed, one column missing, one extra column." },
    { key: "renamed", file: "vendor_promos_q4_renamed.csv", title: "2. Vendor file with every column renamed", note: "Every column has a new name and dates are written MM/DD/YYYY." }
  ];
  var STEP_LABEL = {
    get_expected_schema: "Read the columns we expect",
    read_file_profile: "Looked at the file's columns and sample rows",
    propose_mapping: "Proposed a column mapping",
    dry_run_mapping: "Tried the mapping on a sample",
    run_checks: "Ran the six checks on the whole file"
  };
  function iaRun(key) {
    var f = IA_FILES.filter(function (x) { return x.key === key; })[0];
    return S.IA.runs.filter(function (r) { return r.file === f.file; })[0];
  }
  function pct(x) { return Math.round(x * 100) + "%"; }
  function stepDetail(t) {
    var o = t.output;
    if (t.tool === "get_expected_schema") return o.expected_headers.length + " expected columns";
    if (t.tool === "read_file_profile") return o.rows + " rows, " + o.headers.length + " columns";
    if (t.tool === "propose_mapping") return o.accepted && !o.problems.length ? "Mapping accepted" : "Mapping had problems";
    if (t.tool === "dry_run_mapping") return o.rows_tried + " rows tried, " + o.conversion_errors.length + " conversion errors";
    if (t.tool === "run_checks") return o.gates.filter(function (g) { return g.status === "pass"; }).length + " of " + o.gates.length + " checks pass";
    return "";
  }
  function changeText(c) {
    var t = c.transform || {};
    if (t.type === "date") return t.format === "%Y-%m-%d" ? "Date, already YYYY-MM-DD" : "Dates to YYYY-MM-DD";
    if (!t.type || t.type === "none") return "No change";
    return "Converted (" + t.type + ")";
  }
  function renderDrops() {
    $("dropList").innerHTML = IA_FILES.map(function (f) {
      var run = S.IA ? iaRun(f.key) : null, rows = run ? run.result.transcript[1].output.rows : "";
      return "<button type=\"button\" class=\"drop" + (S.drop === f.key ? " on" : "") + "\" data-d=\"" + f.key + "\"><span class=\"dt\">" + esc(f.title) + "</span><span class=\"df\">" + esc(f.file) + "</span><span class=\"k-label\">" + esc(f.note) + (rows ? " " + rows + " rows." : "") + "</span></button>";
    }).join("") + "<div class=\"left-note\">These are real recorded runs of the agent on synthetic data.</div>";
  }
  $("dropList").addEventListener("click", function (e) { var b = e.target.closest(".drop"); if (b) { S.drop = b.dataset.d; renderDrops(); renderIngest(); } });

  function failNote(gates, file) {
    var parts = [], nul = gates.filter(function (g) { return g.gate === "nulls" && g.status !== "pass"; })[0], typ = gates.filter(function (g) { return g.gate === "types" && g.status !== "pass"; })[0];
    if (nul && nul.failed[0] && nul.failed[0].null_cells) parts.push("Nulls: " + nul.failed[0].null_cells + " empty cells, all in the missing Unit Cost column.");
    if (typ && typ.failed[0] && typ.failed[0].file && typ.failed[0].file !== file) parts.push("The agent noted that the types check named a different file than the one it was given, so the data owner should confirm which file it checked.");
    return parts.join(" ");
  }
  function renderIngest() {
    if (!S.drop) { $("ingestView").innerHTML = "<div class=\"empty-pane\">Pick a vendor file on the left. You will see what the agent did, the column mapping it proposed, the six checks, and what happens next.</div>"; return; }
    var run = iaRun(S.drop), res = run.result, T = res.transcript, h = "";
    var isFix = res.status === "PROPOSED_FIX", appr = isFix && S.approved[S.drop];
    var expected = T[0].output.expected_headers.length, nrows = T[1].output.rows;
    var gates = res.checks, passN = gates.filter(function (g) { return g.status === "pass"; }).length;
    var cols = res.proposal.columns, minConf = Math.min.apply(null, cols.map(function (c) { return c.confidence; }));
    var cmin = S.IA.confidence_min, allowed = T[2].output.accepted && !T[2].output.problems.length;

    /* status line */
    var badge = appr ? "<span class=\"ia-ok\">Published</span>" : isFix ? "<span class=\"badge-y\">Fix proposed, waiting for owner approval</span>" : "<span class=\"badge-y\">Sent to human review</span>";
    h += "<div class=\"panel\"><div class=\"panel-h\"><span class=\"mono\">" + esc(run.file) + "</span>" + badge + "</div><p class=\"panel-sub\" style=\"margin:0\">" + nrows + " rows. The agent only proposes. Plain code runs the checks and decides the status, and only a person can approve publishing.</p></div>";

    /* 1. steps */
    h += "<div class=\"panel\"><div class=\"panel-h\"><b>1. What the agent did</b><span class=\"badge-n\">" + res.tool_calls + " tool calls, limit " + S.IA.max_tool_calls + "</span></div><div class=\"ia-steps\">" +
      T.map(function (t) { return "<div class=\"ia-step\"><span class=\"ia-n\">" + t.step + "</span><span>" + esc(STEP_LABEL[t.tool] || t.tool) + " <span class=\"k-label mono\">" + esc(t.tool) + "</span></span><span class=\"k-label\">" + esc(stepDetail(t)) + "</span></div>"; }).join("") + "</div></div>";

    /* 2. mapping */
    var rows = cols.map(function (c) {
      var renamed = c.source !== c.target;
      return "<tr><td>" + esc(c.source) + "</td><td>" + esc(c.target) + (renamed ? "<span class=\"ia-why\">" + esc(c.reason) + "</span>" : "") + "</td><td>" + esc(changeText(c)) + "</td><td>" + pct(c.confidence) + "</td><td>" + (renamed ? "<span class=\"ia-ok\">Resolved</span>" : "<span class=\"badge-n\">Same name</span>") + "</td></tr>";
    }).join("") +
      res.proposal.unresolved.map(function (u) { return "<tr class=\"warnrow\"><td>No source column</td><td>" + esc(u.target) + "<span class=\"ia-why\">" + esc(u.reason) + "</span></td><td>None</td><td>None</td><td><span class=\"badge-y\">Unresolved</span></td></tr>"; }).join("") +
      (res.proposal.dropped || []).map(function (d) { return "<tr class=\"greyrow\"><td>" + esc(d.source) + "</td><td>Not used<span class=\"ia-why\">" + esc(d.reason) + "</span></td><td>None</td><td>None</td><td><span class=\"badge-n\">Dropped</span></td></tr>"; }).join("");
    h += "<div class=\"panel\"><div class=\"panel-h\"><b>2. Proposed column mapping</b><span class=\"badge-n\">" + cols.length + " of " + expected + " columns mapped</span></div>" +
      "<div class=\"mini-wrap\"><table class=\"mini ia-map\"><thead><tr><th>File column</th><th>Expected column</th><th>Change</th><th>Confidence</th><th>Result</th></tr></thead><tbody>" + rows + "</tbody></table></div></div>";

    /* 3. six checks */
    var failed = gates.filter(function (g) { return g.status !== "pass"; });
    h += "<div class=\"panel\"><div class=\"panel-h\"><b>3. The six checks</b><span class=\"" + (failed.length ? "badge-y" : "ia-ok") + "\">" + passN + " of " + gates.length + " pass</span></div><div class=\"gates\">" +
      GATES.map(function (g) { var x = gates.filter(function (c) { return c.gate === g[0]; })[0]; return "<span class=\"gate" + (x.status === "pass" ? "" : " fail") + "\">" + g[1] + ": " + x.status + "</span>"; }).join("") + "</div>" +
      (failed.length ? "<p class=\"panel-sub\" style=\"margin:8px 0 0\">" + failNote(gates, run.file) + "</p>" : "") + "</div>";

    /* 4. code gate */
    var rules = [
      ["Every expected column has a source", mappedText(cols.length, expected), cols.length === expected],
      ["Every confidence is at least " + pct(cmin), "Lowest is " + pct(minConf), minConf >= cmin],
      ["Only allowed changes (rename, date, or cents)", allowed ? "Yes" : "No", allowed],
      ["No conversion errors", res.conversion_errors.length + " errors", res.conversion_errors.length === 0],
      ["All six checks pass", passN + " of " + gates.length, passN === gates.length]
    ];
    function mappedText(a, b) { return a + " of " + b; }
    h += "<div class=\"panel\"><div class=\"panel-h\"><b>4. Plain code gate</b>" + (isFix ? "<span class=\"ia-ok\">Fix proposed</span>" : "<span class=\"badge-y\">Sent to human review</span>") + "</div>" +
      "<p class=\"panel-sub\">Ordinary code, not the agent, decides. Every rule must pass.</p><div class=\"mini-wrap\"><table class=\"mini\"><tbody>" +
      rules.map(function (r) { return "<tr><td>" + esc(r[0]) + "</td><td>" + esc(r[1]) + "</td><td>" + (r[2] ? "<span class=\"ia-ok\">Pass</span>" : "<span class=\"badge-y\">Fail</span>") + "</td></tr>"; }).join("") + "</tbody></table></div>" +
      (isFix ? "" : "<p class=\"panel-sub\" style=\"margin:8px 0 0\">Why: " + esc(res.reasons.join("; ")) + ".</p>") + "</div>";

    /* 5. owner */
    if (isFix && !appr) {
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>5. Owner approval</b><span class=\"badge-y\">Waiting</span></div><div class=\"review\"><span>Nothing has been published. The owner reviews the mapping above and approves it, and the checks run again before anything is published.</span><button type=\"button\" class=\"btn-sm\" id=\"approveMap\">Approve and publish</button></div></div>";
    } else if (isFix) {
      var a = run.approval, s = run.second_upload;
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>5. Owner approval</b><span class=\"ia-ok\">Published</span></div>" +
        "<p class=\"panel-sub\">Approved by " + esc(a.approved_by) + ". The checks ran again, then the data was published:</p>" +
        "<div class=\"mini-wrap\"><table class=\"mini\"><thead><tr><th>Table</th><th class=\"num\">Rows published</th></tr></thead><tbody>" +
        Object.keys(a.rows).map(function (k) { return "<tr><td class=\"mono\">" + esc(k) + "</td><td class=\"num\">" + a.rows[k] + "</td></tr>"; }).join("") + "</tbody></table></div>" +
        "<p class=\"panel-sub\" style=\"margin:8px 0 0\">The mapping is saved. The next file with these same column names uses it with no agent call, and the six checks still run. In the recorded second upload of this file, the saved mapping was used with no agent call and the same rows were published.</p></div>";
    } else {
      var un = res.proposal.unresolved[0];
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>5. Human review</b><span class=\"badge-y\">Nothing published</span></div><div class=\"review\">" +
        "<span>Promo Start was resolved, but " + esc(un.target) + " was not. The agent's note: " + esc(un.reason) + "</span>" +
        "<span>There is nothing to approve yet. Before this file can pass, the vendor has to send a unit cost column, or the data owner has to decide whether Unit Cost is required for this feed.</span></div></div>";
    }
    $("ingestView").innerHTML = h;
    var ap = $("approveMap"); if (ap) ap.addEventListener("click", function () { S.approved[S.drop] = true; renderIngest(); });
  }

  /* ---------- tab 3: rulebooks ---------- */
  function renderRbList() {
    var p = S.published, h = "<div class=\"k-label\">Active rulebooks</div>";
    if (p["HB-2.2"]) h += rbItem("HB-2.2", "Merchandising Handbook", "Active", "badge-g") + rbItem("HB-2.1", "Merchandising Handbook", "Archived, kept as is", "badge-n", true);
    else h += rbItem("HB-2.1", "Merchandising Handbook", "Active", "badge-g");
    if (p["FIN-1.0"]) h += rbItem("FIN-1.0", "Finance Margin & Vendor Rebate Policy", "Active", "badge-g");
    h += "<div class=\"up-h\">Upload a change</div>" +
      "<button type=\"button\" class=\"up-btn" + (S.upload === "HB-2.2" ? " on" : "") + "\" data-u=\"HB-2.2\"><b>Upload HB-2.2 Update</b><span>Update to the Merchandising Handbook, 2 changes</span></button>" +
      "<button type=\"button\" class=\"up-btn" + (S.upload === "FIN-1.0" ? " on" : "") + "\" data-u=\"FIN-1.0\"><b>Upload New FIN-1.0 Policy</b><span>New Finance Margin &amp; Vendor Rebate Policy</span></button>" +
      "<div class=\"left-note\">Every version is saved in AWS Context and never edited in place. The agent reads the active versions on every run.</div>";
    $("rbList").innerHTML = h;
  }
  function rbItem(id, title, st, cls, arch) { return "<div class=\"rb-item" + (arch ? " arch" : "") + "\"><span class=\"rt\"><span>" + id + "</span><span class=\"" + cls + "\">" + esc(st) + "</span></span><span class=\"rs\">" + esc(title) + "</span></div>"; }
  $("rbList").addEventListener("click", function (e) { var b = e.target.closest(".up-btn"); if (b) { S.upload = b.dataset.u; renderRbList(); renderRbView(); } });

  var TYPE = { exclusion: "Exclusion", metric_definition: "Metric definition", approval_gate: "Approval gate", access_scope: "Access scope", parameter: "Parameter", approval_route: "Approval route" };
  function renderRbView() {
    var h = "";
    if (!S.upload) { $("rbView").innerHTML = "<div class=\"empty-pane\">Pick an upload on the left to see the rules pulled from the document, a plain diff, and the approval step.</div>"; return; }
    if (S.upload === "HB-2.2") {
      var D = S.HB, pub = S.published["HB-2.2"];
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>HB-2.1 to HB-2.2: " + D.changes.length + " changes</b>" + (pub ? "<span class=\"badge-g\">Published</span>" : "<span class=\"badge-y\">Waiting on " + esc(D.approval.required_approver) + "</span>") + "</div>" +
        approveInline("HB-2.2", D.approval, pub, true) + "<div class=\"chips\" style=\"margin-top:10px\"><span class=\"chip chg\">R1 Exclusion: New store exclusion (changed)</span><span class=\"chip chg\">R2 Metric definition: Promo lift (changed)</span><span class=\"chip\">R3 Approval gate (unchanged)</span><span class=\"chip\">R4 Access scope (unchanged)</span></div></div>";
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>Diff</b><span class=\"k-label\">Before in red, after in green</span></div>" +
        "<div class=\"diff-item\"><b>R1 New store exclusion</b><div class=\"diff\"><div class=\"old\"><b>Before (HB-2.1)</b>New stores stay out of promo metrics for 60 days.</div><div class=\"new\"><b>After (HB-2.2)</b>New stores stay out of promo metrics for 90 days.</div></div><p class=\"diff-note\">" + esc(D.changes[0].plain_english) + "</p></div>" +
        "<div class=\"diff-item\"><b>R2 Promo lift</b><div class=\"diff\"><div class=\"old\"><b>Before (HB-2.1)</b>Promo lift is gross unit lift over all SKUs.</div><div class=\"new\"><b>After (HB-2.2)</b>Promo lift is margin-adjusted lift. SKUs under 10% gross margin are left out.</div></div><p class=\"diff-note\">" + esc(D.changes[1].plain_english) + "</p></div></div>";
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>Query 1 impact (Merchandising Analyst)</b></div><div class=\"mini-wrap\"><table class=\"mini\"><thead><tr><th>Region</th><th>HB-2.1 lift</th><th>HB-2.2 lift</th><th>Stores</th></tr></thead><tbody>" +
        D.query1_impact_merchandising_analyst.map(function (r) { return "<tr><td>" + r.region + "</td><td>" + fmtPct(r.hb21_lift_pct) + " (#" + r.hb21_rank + ")</td><td>" + fmtPct(r.hb22_lift_pct) + " (#" + r.hb22_rank + ")</td><td>" + r.hb21_stores + (r.hb21_stores !== r.hb22_stores ? " to " + r.hb22_stores : "") + "</td></tr>"; }).join("") + "</tbody></table></div></div>";
    } else {
      var F = S.FIN, pubF = S.published["FIN-1.0"], ready = S.published["HB-2.2"];
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>New rulebook FIN-1.0: " + F.changes.length + " rules added</b>" + (pubF ? "<span class=\"badge-g\">Published</span>" : "<span class=\"badge-y\">Waiting on " + esc(F.approval.required_approver) + "</span>") + "</div>" +
        "<p class=\"panel-sub\">Finance Margin &amp; Vendor Rebate Policy. No earlier version, so every rule is new.</p>" + approveInline("FIN-1.0", F.approval, pubF, ready) + "<div style=\"height:10px\"></div>" +
        "<div class=\"add-list\">" + F.changes.map(function (c, i) { return "<div class=\"add-row\"><b class=\"addtag\">Added</b><b>F" + (i+1) + " " + esc(TYPE[["metric_definition", "parameter", "access_scope", "approval_route"][i]]) + ":</b> " + esc(c.plain_english) + "</div>"; }).join("") + "</div></div>";
      h += "<div class=\"panel\"><div class=\"panel-h\"><b>Query 1 impact (Finance, Net Margin $)</b></div><div class=\"mini-wrap\"><table class=\"mini\"><thead><tr><th>Region</th><th>Before</th><th>After FIN-1.0</th></tr></thead><tbody>" +
        F.query1_impact_finance_by_region.map(function (r) { return "<tr><td>" + r.region + "</td><td>" + fmtUsd(r.net_margin_usd_before) + "</td><td>" + fmtUsd(r.net_margin_usd_after) + "</td></tr>"; }).join("") + "</tbody></table></div></div>";
    }
    $("rbView").innerHTML = h;
    var a = $("rbApprove"); if (a) a.addEventListener("click", function () { publish(S.upload); });
    var g = $("rbGo"); if (g) g.addEventListener("click", function () { if (S.upload === "FIN-1.0") { S.role = "Finance"; $("roleSel").value = "Finance"; renderCtl(); } goTab(1); run("Query 1", false); });
  }
  function approveInline(id, ap, pub, ready) {
    if (pub) return "<div class=\"pub-ok\"><span><b>" + id + " is published to AWS Context.</b> " + (id === "HB-2.2" ? "HB-2.1 is archived and kept as is." : "It now applies to the Finance role.") + " The spreadsheet already uses it.</span><button type=\"button\" class=\"btn-sm ghost\" id=\"rbGo\">Back to Tab 1 and re-run Query 1" + (id === "FIN-1.0" ? " as Finance" : "") + "</button></div>";
    return "<span class=\"slack\"><span class=\"sl\"></span><span>Slack to " + esc(ap.required_approver) + ": " + esc(ap.slack_preview) + "</span></span>" +
      "<div class=\"act-row\" style=\"margin-top:10px\"><button type=\"button\" class=\"btn-sm\" id=\"rbApprove\"" + (ready ? "" : " disabled") + ">Approve &amp; Publish " + id + "</button>" + (ready ? "" : "<span class=\"act-note\">Publish HB-2.2 first. FIN-1.0 builds on it.</span>") + "</div>";
  }
  function publish(id) {
    S.published[id] = true;
    S.rb = S.published["FIN-1.0"] ? "HB-2.2 + FIN-1.0" : "HB-2.2";
    renderRbList(); renderRbView(); renderCtl();
    var p = $("rbPill"); p.classList.remove("flash"); void p.offsetWidth; p.classList.add("flash");
    run(S.q === "Query 3" ? "Query 1" : S.q, true);
  }

  /* ---------- tab 4: monitor ---------- */
  function fmtTime(iso) {
    try { return new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) + " PT"; } catch (x) { return iso; }
  }
  function renderEvalBar() {
    var L2 = S.IE.layer2, c = S.IE.layer1_clean_checks, nExp = S.runs.filter(function (r) { return r.siem_exported; }).length;
    $("evalBar").innerHTML =
      "<span class=\"ev\"><span class=\"k-label\">Layer 1 Data:</span><b>" + c.passed + "/" + c.total + " Pass</b> (1 Drift Held)</span>" +
      "<span class=\"ev\"><span class=\"k-label\">Golden SQL:</span><b>" + L2.golden.passed + "/" + L2.golden.total + "</b></span>" +
      "<span class=\"ev\"><span class=\"k-label\">Rule Edge:</span><b>" + L2.rule_edge.passed + "/" + L2.rule_edge.total + "</b></span>" +
      "<span class=\"ev\"><span class=\"k-label\">Adversarial Refusals:</span><b>" + L2.adversarial.passed + "/" + L2.adversarial.total + " (100%)</b></span>" +
      "<span class=\"siem\"><span class=\"dot-g\"></span>Export to SIEM: on, " + nExp + " of " + S.runs.length + " runs sent</span>";
  }
  function renderMonitor() {
    renderEvalBar();
    var counts = { All: S.runs.length, Applied: 0, Blocked: 0, Flagged: 0 };
    S.runs.forEach(function (r) { counts[r.status]++; });
    $("runFilters").innerHTML = ["All", "Applied", "Blocked", "Flagged"].map(function (f) { return "<button type=\"button\" class=\"fchip" + (S.filter === f ? " on" : "") + "\" data-f=\"" + f + "\">" + f + " (" + counts[f] + ")</button>"; }).join("") + "<span class=\"k-label\" style=\"margin-left:auto\">Click a run to see its trace</span>";
    var list = S.runs.filter(function (r) { return S.filter === "All" || r.status === S.filter; });
    var h = "<thead><tr><th>Time</th><th>Run</th><th>Query</th><th>Role</th><th>Rulebooks</th><th>Latency</th><th>Cost</th><th>Rows</th><th>Status</th></tr></thead><tbody>";
    list.forEach(function (r) {
      var open = S.openRun === r.run_id;
      h += "<tr class=\"row" + (open ? " open" : "") + (r.live ? " live" : "") + "\" data-id=\"" + r.run_id + "\"><td>" + esc(fmtTime(r.timestamp)) + "</td><td class=\"mono\">" + esc(r.run_id) + "</td><td>" + esc(r.query_id) + "</td><td>" + esc(r.role) + "</td><td>" + esc(r.rulebooks_applied.join(" + ")) + "</td>" +
        "<td class=\"num\">" + (r.latency_ms != null ? (r.latency_ms / 1000).toFixed(1) + " s" : "n/a") + "</td><td class=\"num\">" + (r.cost_usd != null ? "$" + r.cost_usd.toFixed(4) : "n/a") + "</td><td class=\"num\">" + fmtInt(r.rows_scanned) + "</td><td><span class=\"st " + r.status + "\">" + r.status + "</span></td></tr>";
      if (open) h += "<tr class=\"detrow\"><td class=\"det\" colspan=\"9\">" + detail(r) + "</td></tr>";
    });
    $("runsTable").innerHTML = h + "</tbody>";
  }
  function sqlFor(r) {
    if (r.sql_full) return r.sql_full;
    for (var i = 0; i < S.M.entries.length; i++) { var e = S.M.entries[i]; if (e.run_id === r.engine_run_id) return e.sql || ("Not executed: " + e.attempted_sql); }
    return r.sql_snippet || "Not executed";
  }
  function detail(r) {
    var f = r.flag;
    return "<div class=\"det-grid\"><div><b>Generated SQL</b><pre class=\"sql\">" + esc(sqlFor(r)) + "</pre></div><dl>" +
      "<dt>_lineage run ID</dt><dd class=\"mono\">" + esc(r.engine_run_id) + "</dd><dt>Question</dt><dd>" + esc(r.question) + "</dd>" +
      "<dt>Tables touched</dt><dd>" + esc((r.tables_touched || []).join(", ") || "none") + "</dd>" +
      "<dt>Latency</dt><dd>" + (r.latency_ms != null ? fmtInt(r.latency_ms) + " ms" : "n/a") + "</dd>" +
      "<dt>Tokens</dt><dd>" + (r.input_tokens != null ? fmtInt(r.input_tokens) + " in, " + fmtInt(r.output_tokens) + " out" : "n/a") + "</dd>" +
      "<dt>Cost</dt><dd>" + (r.cost_usd != null ? "$" + r.cost_usd.toFixed(5) + " (estimate)" : "n/a") + "</dd>" +
      "<dt>Rows</dt><dd>" + fmtInt(r.rows_scanned) + " scanned, " + fmtInt(r.rows_returned || 0) + " returned</dd>" +
      (f ? "<dt>Flag</dt><dd>" + esc(BUCKETS[f.category].label) + "</dd><dt>Routed to</dt><dd><span class=\"st Flagged route\">" + esc(BUCKET_NAME[f.routed_bucket]) + "</span></dd>" + (f.note ? "<dt>Note</dt><dd>" + esc(f.note) + "</dd>" : "") : "") +
      "</dl></div>";
  }
  $("runFilters").addEventListener("click", function (e) { var b = e.target.closest(".fchip"); if (b) { S.filter = b.dataset.f; renderMonitor(); } });
  $("runsTable").addEventListener("click", function (e) { var tr = e.target.closest("tr.row"); if (!tr) return; S.openRun = S.openRun === tr.dataset.id ? null : tr.dataset.id; renderMonitor(); });

  /* ---------- boot ---------- */
  setMode("sheets");
  function j(u) { return fetch(u).then(function (r) { if (!r.ok) throw new Error(u); return r.json(); }); }
  Promise.all([j("/data/v2/demo_matrix.json"), j("/data/v2/hb22_diff.json"), j("/data/v2/fin10_diff.json"), j("/data/v2/run_logs.json"), j("/data/v2/ingest_evals.json"), j("/data/v2/intake_agent_runs.json")]).then(function (d) {
    S.M = d[0]; S.HB = d[1]; S.FIN = d[2]; S.RUNS = d[3]; S.IE = d[4]; S.IA = d[5];
    S.runs = S.RUNS.runs.slice().sort(function (a, b) { return a.timestamp < b.timestamp ? 1 : -1; });
    var q = new URLSearchParams(location.search);
    renderCtl(); renderPresets(); renderDrops(); renderIngest(); renderRbList(); renderRbView(); renderMonitor();
    run("Query 1", true);
    var t = +q.get("tab"); if (t >= 1 && t <= 4) setTab(t);
  }).catch(function () { $("grid").innerHTML = "<tr><td class=\"empty\">Could not load demo data.</td></tr>"; });
})();
