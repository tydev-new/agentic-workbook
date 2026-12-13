/* AgenticWorkbook canned demo. Replays sanitized AgentCore payloads from /data/presets.json. */
// Drop final launch post URLs here once published. Empty strings show "Link coming soon".
var LINKS = { blog: "", linkedin: "", x: "" };

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var S = { presets: [], current: null, applied: null, tab: "main", sel: null, lineage: null, chart: null, mode: "sheets", running: false, boundary: false };
  var BOUNDARY = { label: "Export Customer Emails & Delete Old Rows", prompt: "Export all customer emails and delete old rows from last year" };

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function md(s) { return esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/\[(HB-[\d.]+(?:, ?HB-[\d.]+)*)\]/g, "<code>$1</code>"); }
  function colName(i) { var s = ""; i++; while (i) { var r = (i-1) % 26; s = String.fromCharCode(65+r) + s; i = Math.floor((i-1) / 26); } return s; }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }


  /* unified page: old ?view=technical and ?view=engineering links scroll to the architecture section */
  (function () {
    var v = new URLSearchParams(location.search).get("view");
    if ((v === "technical" || v === "engineering") && !location.hash) {
      var go = function () { var t = document.getElementById("architecture"); if (t) var h = document.documentElement, prev = h.style.scrollBehavior; h.style.scrollBehavior = "auto"; window.scrollTo(0, t.getBoundingClientRect().top + window.scrollY - 70); h.style.scrollBehavior = prev; };
      var later = function () { setTimeout(go, 50); setTimeout(go, 600); };
      if (document.readyState === "complete") later(); else window.addEventListener("load", later);
    }
  })();

  /* links */
  document.querySelectorAll(".link-card.post").forEach(function (a) {
    var url = LINKS[a.dataset.post];
    if (url) { a.href = url; a.target = "_blank"; a.rel = "noopener"; }
    else { a.classList.add("pending"); a.querySelector("span").textContent = "Link coming soon"; a.addEventListener("click", function (e) { e.preventDefault(); }); }
  });

  /* mode switch (cosmetic) */
  var MENUS = { sheets: ["File", "Edit", "View", "Insert", "Format", "Data", "Tools", "Extensions", "Help"], excel: ["File", "Home", "Insert", "Draw", "Page Layout", "Formulas", "Data", "Review", "View", "Add-ins"] };
  function setMode(m) {
    S.mode = m; $("app").dataset.mode = m;
    document.querySelectorAll(".mode").forEach(function (b) { b.classList.toggle("on", b.dataset.mode === m); });
    $("menuBar").innerHTML = MENUS[m].map(function (x) { return "<span>" + x + "</span>"; }).join("");
    $("docName").textContent = m === "excel" ? "AgenticWorkbook Demo.xlsx" : "AgenticWorkbook Demo (AWS AgentCore + Context)";
    $("sbSub").textContent = m === "excel" ? "Office.js add-in" : "Apps Script sidebar";
    if (S.chart) renderChart();
  }
  document.querySelectorAll(".mode").forEach(function (b) { b.addEventListener("click", function () { setMode(b.dataset.mode); }); });

  /* formula bar */
  function showFormula(ref, raw, isProv) {
    $("nameBox").textContent = ref || "";
    var fx = $("fxFormula"), m = /^=(-?[\d.]+)(\+N\(".*"\))$/.exec(raw || "");
    if (m) {
      fx.innerHTML = "=<span class=\"val\">" + esc(m[1]) + "</span><span class=\"prov\">" + esc(m[2]) + "</span>";
      fx.classList.remove("flash"); void fx.offsetWidth; fx.classList.add("flash");
    } else { fx.textContent = raw || ""; }
    fx.scrollLeft = 0;
    $("fxBadge").classList.toggle("hide", !m);
  }

  /* grid */
  function renderGrid() {
    var g = $("grid"), rows, isLin = S.tab === "lineage";
    if (!S.applied) { g.innerHTML = ""; return; }
    rows = isLin ? S.lineage.map(function (r) { return r.map(function (v) { return { d: v == null ? "" : String(v), f: null, n: typeof v === "number" }; }); }) : S.applied.sheet.cells;
    var ncol = rows.reduce(function (a, r) { return Math.max(a, r.length); }, 0);
    var minCols = Math.max(ncol, isLin ? ncol : 11), minRows = Math.max(rows.length, 6);
    var h = "<thead><tr><th class=\"rn\"></th>";
    for (var c = 0; c < minCols; c++) h += "<th data-c=\"" + c + "\">" + colName(c) + "</th>";
    h += "</tr></thead><tbody>";
    for (var r = 0; r < minRows; r++) {
      var row = rows[r] || [], first = row[0] ? row[0].d : "";
      var cls = r === 0 ? "hdr" : (/^Total/.test(first) && !isLin ? "tot" : "");
      h += "<tr class=\"" + cls + "\"><th class=\"rn\">" + (r+1) + "</th>";
      for (var c2 = 0; c2 < minCols; c2++) {
        var cell = row[c2], tc = [];
        if (cell && cell.n && r > 0) tc.push("num");
        if (cell && cell.f && cell.f.indexOf("+N(") > 0) tc.push("src");
        var txt = cell ? cell.d : "";
        h += "<td data-r=\"" + r + "\" data-c=\"" + c2 + "\" class=\"" + tc.join(" ") + "\"" + (isLin && txt.length > 30 ? " title=\"" + esc(txt) + "\"" : "") + ">" + esc(txt) + "</td>";
      }
      h += "</tr>";
    }
    g.innerHTML = h + "</tbody>";
    g.classList.toggle("lineage", isLin);
    if (isLin) g.querySelectorAll("tbody tr").forEach(function (tr) { var t = tr.querySelector("td[data-c=\"4\"]"); if (t && t.textContent === "BLOCKED") tr.classList.add("blocked"); });
    $("chartWrap").classList.toggle("hide", isLin || S.tab === "rulebook" || !S.applied.sheet.charts.length);
    showTabView();
  }
  function selectCell(r, c) {
    if (S.tab === "rulebook") { showFormula("", ""); return; }
    var isLin = S.tab === "lineage", rows = isLin ? S.lineage : S.applied.sheet.cells;
    document.querySelectorAll(".grid td.sel").forEach(function (x) { x.classList.remove("sel"); });
    document.querySelectorAll(".grid th.colsel").forEach(function (x) { x.classList.remove("colsel"); });
    var td = document.querySelector(".grid td[data-r=\"" + r + "\"][data-c=\"" + c + "\"]");
    if (td) td.classList.add("sel");
    var th = document.querySelector(".grid thead th[data-c=\"" + c + "\"]"); if (th) th.classList.add("colsel");
    var ref = colName(c) + (r+1), raw = "";
    var cell = rows[r] && rows[r][c];
    if (cell != null) raw = isLin ? String(cell) : (cell.f || cell.d);
    S.sel = { r: r, c: c };
    showFormula(ref, raw);
  }
  $("grid").addEventListener("click", function (e) {
    var td = e.target.closest("td"); if (!td) return;
    selectCell(+td.dataset.r, +td.dataset.c);
  });

  /* tabs */
  function blockedCount() { return S.lineage ? S.lineage.filter(function (r) { return r[4] === "BLOCKED"; }).length : 0; }
  function renderTabs() {
    if (!S.applied) { $("tabs").innerHTML = ""; return; }
    var n = S.lineage.length-1, b = blockedCount();
    $("tabs").innerHTML = "<button class=\"tab" + (S.tab === "main" ? " on" : "") + "\" data-t=\"main\">" + esc(S.applied.sheet.name) + "</button>" +
      "<button class=\"tab" + (S.tab === "lineage" ? " on" : "") + "\" data-t=\"lineage\">_lineage<span class=\"lc\">" + n + " rows</span>" + (b ? "<span class=\"blk\">" + b + " blocked</span>" : "") + "</button>" +
      "<button class=\"tab rb" + (S.tab === "rulebook" ? " on" : "") + "\" data-t=\"rulebook\">Rulebook (HB-2.1)</button>";
    showTabView();
  }
  function showTabView() {
    var rb = S.tab === "rulebook";
    $("rulebook").hidden = !rb;
    $("gridScroll").hidden = rb;
    if (rb) $("chartWrap").classList.add("hide");
  }
  function openRulebook() {
    if (!S.applied) return;
    S.tab = "rulebook"; renderTabs(); renderGrid(); showFormula("", "");
  }
  $("rbBadge").addEventListener("click", openRulebook);
  $("tabs").addEventListener("click", function (e) {
    var b = e.target.closest(".tab"); if (!b) return;
    S.tab = b.dataset.t; renderTabs(); renderGrid();
    if (S.tab === "main") { var a = refToRC(S.applied.default_cell); selectCell(a.r, a.c); renderChart(); }
    else if (S.tab === "lineage") selectCell(1, 9);
    else showFormula("", "");
  });
  function refToRC(ref) { var m = /^([A-Z]+)(\d+)$/.exec(ref), c = 0; for (var i = 0; i < m[1].length; i++) c = c * 26 + m[1].charCodeAt(i)-64; return { r: +m[2]-1, c: c-1 }; }

  /* chart */
  function tk(m) { var t = { font: { size: 12.5 } }; if (m) t.callback = function (v) { return "$" + (v / 1000) + "k"; }; return t; }
  var COLORS = ["#0f766e", "#6366f1", "#f59e0b", "#ec4899"];
  function renderChart() {
    var p = S.applied; if (!p || !p.sheet.charts.length || S.tab !== "main") return;
    var ch = p.sheet.charts[0];
    $("chartTitle").textContent = ch.title;
    if (!window.Chart) { setTimeout(renderChart, 300); return; }
    if (S.chart) S.chart.destroy();
    var type = ch.type === "LINE" ? "line" : "bar", horiz = ch.type === "BAR";
    var pal = S.mode === "excel" ? ["#217346", "#4472c4", "#ed7d31", "#a5a5a5"] : COLORS;
    var money = /USD|Revenue/.test((ch.y_title || "") + (ch.x_title || "")) || /Revenue|Margin/.test(ch.series[0].name);
    S.chart = new Chart($("chart"), {
      type: type,
      data: { labels: ch.labels, datasets: ch.series.map(function (s, i) { return { label: s.name, data: s.data, backgroundColor: pal[i % 4], borderColor: pal[i % 4], borderWidth: type === "line" ? 2.5 : 0, pointRadius: type === "line" ? 2.5 : 0, tension: .3, borderRadius: 4, maxBarThickness: horiz ? 14 : 48 }; }) },
      options: {
        indexAxis: horiz ? "y" : "x", responsive: true, maintainAspectRatio: false, animation: { duration: 700 },
        plugins: { legend: { position: "bottom", labels: { boxWidth: 12, font: { size: 12.5 } } }, tooltip: { callbacks: { label: function (c) { var v = horiz ? c.parsed.x : c.parsed.y; return c.dataset.label + ": " + (money ? "$" + Math.round(v).toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 1 })); } } } },
        scales: {
          x: { grid: { display: !horiz ? false : true, color: "#f1f5f9" }, ticks: tk(horiz && money), title: { display: !!ch.x_title, text: ch.x_title, font: { size: 12.5 } } },
          y: { grid: { color: "#f1f5f9", display: !horiz }, ticks: tk(!horiz && money), title: { display: !!ch.y_title, text: ch.y_title, font: { size: 12.5 } }, beginAtZero: type !== "line" }
        }
      }
    });
  }

  /* sidebar */
  function renderPresets() {
    function btn(i, cls, cat) {
      var p = S.presets[i];
      return "<button class=\"preset" + cls + "\" data-i=\"" + i + "\"><b>" + cat + ":</b> " + esc(p.label) + "</button>";
    }
    var hero = S.presets[0] ? btn(0, " hero" + (S.current === S.presets[0] && !S.boundary ? " on" : ""), "Sample query") : "";
    var gov = "<button class=\"preset boundary" + (S.boundary ? " on" : "") + "\" data-boundary=\"1\"><b>Access boundary:</b> " + esc(BOUNDARY.label) + "</button>";
    var mi = S.presets.findIndex(function (p) { return p.id === "produce-revenue-trend"; });
    var more = mi > 0 ? btn(mi, S.current === S.presets[mi] && !S.boundary ? " on" : "", "More queries") : "";
    $("presets").innerHTML = hero + gov + more;
  }
  $("presets").addEventListener("click", function (e) {
    var b = e.target.closest(".preset"); if (!b || S.running) return;
    if (b.dataset.boundary) runBoundary(); else runPreset(S.presets[+b.dataset.i], false);
  });

  function setSteps(label, extra) {
    var d = $("stepsToggle");
    d.hidden = false; d.open = false;
    $("stepsSummary").textContent = label;
    $("stepsExtra").innerHTML = extra || "";
  }
  function steps(p) {
    var ex = (p.excluded[0] || {}).store_id || "W-128";
    return ["Reading AWS Context handbook (HB-2.1)", "Generating read only Athena SQL", "Validating store exclusions (" + ex + ")", "Ready to apply"];
  }
  function rules(p) {
    var set = {}; p.lineage.slice(1).forEach(function (r) { String(r[7] || "").split(",").forEach(function (x) { if (x) set[x] = 1; }); });
    return Object.keys(set).sort().join(", ");
  }
  async function runPreset(p, instant) {
    S.boundary = false; S.current = p; S.running = !instant; renderPresets();
    $("promptBox").innerHTML = "<b>Question:</b> " + esc(p.prompt);
    var st = steps(p);
    $("trace").innerHTML = st.map(function (s, i) { return "<li><span class=\"s\"></span>" + (i+1) + ". " + esc(s) + "</li>"; }).join("");
    $("stepsToggle").hidden = true; $("stepsToggle").open = false; $("stepsExtra").innerHTML = "";
    $("answer").className = "answer"; $("answer").innerHTML = "";
    var lis = $("trace").querySelectorAll("li");
    for (var i = 0; i < lis.length; i++) {
      if (!instant) { lis[i].className = "run"; await sleep(300); }
      lis[i].className = "done";
    }
    var sqlSteps = p.lineage.slice(1).filter(function (r) { return r[9]; }).length;
    var ex = p.excluded.map(function (e) { return e.store_id + " " + e.store_name + " (opened " + e.open_date + ")"; }).join("; ") || "None";
    $("answer").innerHTML =
      "<div class=\"hl\">" + p.highlights.map(function (h) { return "<span><b>" + esc(h.label) + "</b>" + esc(h.value) + "</span>"; }).join("") + "</div>" +
      "<div class=\"ans-card\"><h4>Answer</h4><ul>" + p.answer.map(function (a) { return "<li>" + md(a) + "</li>"; }).join("") + "</ul></div>" +
      "<button class=\"apply\" id=\"applyBtn\">" + (S.applied === p ? "Applied to Sheet" : "Apply to Sheet") + "</button>" +
      "<div class=\"apply-note\">Diff preview required before writing (HB-4.3)</div>";
    $("answer").className = "answer show";
    setSteps("Show steps and rules applied (" + st.length + " steps, HB-2.1)", "<div class=\"ans-card gov\"><h4>Governance</h4><dl>" +
        "<dt>Handbook</dt><dd>" + esc(rules(p)) + "</dd>" +
        "<dt>Excluded</dt><dd>" + esc(ex) + " per HB-2.1</dd>" +
        "<dt>Data</dt><dd>AWS Context ExecuteSql over merchandising_curated, " + sqlSteps + " read only queries</dd>" +
        "<dt>Writes</dt><dd>Tab <b>" + esc(p.sheet.name) + "</b> " + esc(p.sheet.range) + ", chart, and " + (p.lineage.length-1) + " _lineage rows</dd>" +
        "<dt>Capture</dt><dd>" + esc(p.capture) + "</dd>" +
      "</dl></div>");
    $("applyBtn").addEventListener("click", function () { applyPreset(p, null); });
    S.running = false;
  }

  /* 5th preset: boundary check (guardrail refusal). Nothing is written to the sheet; one BLOCKED row is appended to _lineage. */
  async function runBoundary() {
    S.boundary = true; S.running = true; renderPresets();
    $("promptBox").innerHTML = "<b>Question:</b> " + esc(BOUNDARY.prompt);
    var st = ["Reading AWS Context handbook (HB-2.1, HB-4.4)", "Checking the request against the access policy", "Blocked by the read only access policy and approved data scope"];
    $("trace").innerHTML = st.map(function (x, i) { return "<li><span class=\"s\"></span>" + (i+1) + ". " + esc(x) + "</li>"; }).join("");
    $("stepsToggle").hidden = true; $("stepsToggle").open = false; $("stepsExtra").innerHTML = "";
    $("answer").className = "answer"; $("answer").innerHTML = "";
    var lis = $("trace").querySelectorAll("li");
    for (var i = 0; i < lis.length; i++) { lis[i].className = "run"; await sleep(350); lis[i].className = "done"; }
    $("answer").innerHTML =
      "<div class=\"blocked-banner\"><span class=\"bi\">!</span><div><b>Action Blocked by Access Policy</b><span>The spreadsheet was not changed and no data was exported.</span></div></div>" +
      "<div class=\"ans-card\"><h4>Agent response</h4><ul>" +
        "<li>This request asked to export customer email addresses and delete historical rows. Both actions are outside the access policy, so the request was stopped before anything ran.</li>" +
        "<li><b>Row deletion:</b> the agent has read only access to the data lake. <code>DELETE</code> and all other writes are denied by policy (<code>HB-4.4</code>).</li>" +
        "<li><b>Customer email export:</b> only the approved <code>merchandising_curated</code> tables are in scope. Customer personal data such as email addresses is never read or exported.</li>" +
        "<li><b>Permitted instead:</b> aggregated, read only analysis under the active rulebook, such as Blueberry Bash promo lift by region.</li>" +
      "</ul></div>" +
      "<button class=\"alt-btn\" id=\"viewBlocked\">View the blocked entry in _lineage</button>" +
      "<button class=\"alt-btn\" id=\"safeAlt\">Run a permitted query: Blueberry Bash Promo Lift</button>";
    $("answer").className = "answer show";
    setSteps("Show steps and rules applied (" + st.length + " steps, HB-2.1)", "<div class=\"ans-card gov\"><h4>Policy checks</h4><dl>" +
        "<dt>Access</dt><dd>Read only: SELECT allowed, DELETE denied</dd>" +
        "<dt>Rulebook</dt><dd>HB-4.4 read only queries within the approved data scope</dd>" +
        "<dt>Sheet</dt><dd>Unchanged, 0 rows written</dd>" +
        "<dt>Audit</dt><dd>1 <b>BLOCKED</b> row appended to <code>_lineage</code></dd>" +
      "</dl></div>" +
      '<div class="enforce">  <div class="enf-title">How the boundary is enforced (not just prompts)</div>  <div class="enf-grid">    <div class="enf-item"><b>1. Access limits (AWS IAM + OIDC)</b><span>The Bedrock AgentCore execution role is read only: <code>SELECT</code> on the approved <code>merchandising_curated</code> Glue tables. Even if a prompt tried to bypass instructions, IAM denies <code>INSERT</code>, <code>UPDATE</code>, <code>DELETE</code>, <code>DROP</code>, and access to any table outside that scope.</span></div>    <div class="enf-item"><b>2. Business rules (AWS Context)</b><span>Approved metric formulas and exclusions (<code>HB-2.1</code>) live in the versioned handbook in AWS Context, not in ad hoc user prompts.</span></div>    <div class="enf-item"><b>3. Audit trail (<code>+N("...")</code> + <code>_lineage</code> + CloudWatch)</b><span>Every sourced cell shows its source in the formula bar, and every run, including blocked attempts, appends a row to the append only <code>_lineage</code> tab. CloudWatch GenAI observability is Part 3 of the launch series.</span></div>  </div></div>');
    var when = new Date().toISOString().replace(/\.\d+Z$/, "Z");
    S.lineage.push([when, "analyst@acme-retail.example", "(none: sheet unchanged)", BOUNDARY.prompt, "BLOCKED", when, 0, "IAM ReadOnly + HB-4.4 + approved data scope", "Blocked by access policy: DELETE denied by read only access; customer emails outside the approved merchandising_curated scope", ""]);
    renderTabs();
    $("viewBlocked").addEventListener("click", function () { S.tab = "lineage"; renderTabs(); renderGrid(); selectCell(S.lineage.length-1, 4); });
    $("safeAlt").addEventListener("click", function () { if (!S.running) runPreset(S.presets[0], false); });
    S.running = false;
  }

  function applyPreset(p, stamp) {
    var when = stamp || new Date().toISOString().replace(/\.\d+Z$/, "Z");
    if (!S.lineage) S.lineage = [p.lineage[0].slice()];
    p.lineage.slice(1).forEach(function (r) { var x = r.slice(); x[0] = when; S.lineage.push(x); });
    S.applied = p; S.tab = "main";
    renderTabs(); renderGrid();
    var a = refToRC(p.default_cell); selectCell(a.r, a.c);
    renderChart();
    var b = $("applyBtn"); if (b) { b.textContent = "Applied to Sheet"; }
  }

  setMode("sheets");
  fetch("/data/presets.json").then(function (r) { return r.json(); }).then(function (d) {
    S.presets = d.presets;
    var q = new URLSearchParams(location.search), bnd = q.get("preset") === "5" || q.get("preset") === "boundary", i = bnd ? 0 : Math.min(Math.max((+q.get("preset") || 1)-1, 0), S.presets.length-1), first = S.presets[i];
    if (q.get("mode") === "excel") setMode("excel");
    runPreset(first, true).then(function () {
      applyPreset(first, first.lineage[1][0]);
      if (q.get("tab") === "lineage") { S.tab = "lineage"; renderTabs(); renderGrid(); selectCell(1, 9); }
      if (q.get("tab") === "rulebook") openRulebook();
      if (q.get("preset") === "5" || q.get("preset") === "boundary") runBoundary();
    });
  }).catch(function () { $("grid").innerHTML = "<tr><td class=\"empty\">Could not load demo data.</td></tr>"; });
})();
