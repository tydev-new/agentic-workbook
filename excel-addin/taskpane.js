/**
 * AgenticWorkbook task pane.
 * Excel.run writes replace and append grids, hides _lineage, and builds native charts.
 */

var LINEAGE_COLUMNS = [
  "applied_at_utc",
  "user_email",
  "target_tab",
  "prompt",
  "step",
  "as_of_utc",
  "row_count",
  "handbook_rules",
  "source",
  "sql",
];

var LEGACY_LINEAGE_COLUMNS = [
  "applied_at_utc",
  "user_email",
  "target_tab",
  "prompt",
  "row_count",
  "sql",
];

var DEMO_SHEETS = [
  "Blueberry Bash",
  "Summer Banana Days",
  "Winter Citrus Push",
  "Berry Burst Spring",
  "Avocado Fiesta",
  "Apple Harvest Week",
  "Spring Greens",
  "Grape Glow",
  "Promo Calendar",
  "SKU Margin",
  "Revenue Trend",
  "Shrink Trend",
  "Shrink YoY",
  "Store Drivers",
  "Exceptions",
];

var PRESETS = [
  {
    hero: true,
    label: "Blueberry Bash Promo Lift + Chart",
    hint: "June 2026 hero, eligible stores, column chart",
    prompt:
      "Blueberry Bash promo lift for June 2026. Include eligible stores, the prior window comparison, gross margin, and a column chart.",
  },
  {
    label: "Top 12 Produce SKUs by Margin + Chart",
    hint: "June gross margin dollars, bar chart",
    prompt: "Top 12 produce SKUs by gross margin dollars with a bar chart.",
  },
  {
    label: "Summer Banana Days Promo Lift + Chart",
    hint: "June 2025 banana event, column chart",
    prompt: "Summer Banana Days promo lift with a column chart.",
  },
  {
    label: "18-Month Produce Revenue Trend + Chart",
    hint: "2025-01 through 2026-06, line chart",
    prompt: "18 month produce revenue trend from 2025-01 through 2026-06 with a line chart.",
  },
];

var latest = null;
var previewVersion = 0;
var thread = [];
var chatSessionId = newChatSessionId();

function newChatSessionId() {
  var raw = "";
  if (typeof crypto !== "undefined" && crypto.randomUUID) raw = crypto.randomUUID().replace(/-/g, "");
  else raw = String(Date.now()) + Math.random().toString(16).slice(2);
  while (raw.length < 33) raw += "0";
  return raw;
}
var HISTORY_CAP = 6;

function clampSheetName(name) {
  var text = String(name == null ? "" : name).replace(/[:\\/?*\[\]]/g, " ");
  text = text.replace(/\s+/g, " ").trim();
  if (!text) text = "Sheet";
  if (text.length > 31) text = text.slice(0, 31).trim();
  return text;
}

function isYearMonth(value) {
  return typeof value === "string" && /^\d{4}-\d{2}$/.test(value);
}

function countFormulas(values) {
  var count = 0;
  (values || []).forEach(function (row) {
    (row || []).forEach(function (cell) {
      if (typeof cell === "string" && cell.charAt(0) === "=") count += 1;
    });
  });
  return count;
}

function previewPlan(writes, charts, existingNames) {
  var have = {};
  (existingNames || []).forEach(function (name) {
    have[name] = true;
  });
  var items = (writes || []).map(function (write) {
    var sheet = clampSheetName(write.sheet);
    var action = "new";
    if (write.mode === "append") action = "append";
    else if (have[sheet]) action = "replace";
    return { sheet: sheet, action: action, formulaCount: countFormulas(write.values) };
  });
  var chartNotes = (charts || []).map(function (chart) {
    return "+ 1 " + String(chart.type || "column").toLowerCase() + " chart";
  });
  var formulaCount = items.reduce(function (sum, item) {
    return sum + item.formulaCount;
  }, 0);
  return { items: items, chartNotes: chartNotes, formulaCount: formulaCount };
}

function sameHeader(row, header) {
  if (!row || row.length < header.length) return false;
  for (var i = 0; i < header.length; i += 1) {
    if (String(row[i]) !== header[i]) return false;
  }
  return true;
}

function stampLineageRow(row, meta) {
  var next = (row || []).slice();
  while (next.length < LINEAGE_COLUMNS.length) next.push("");
  next[0] = (meta && meta.appliedAtUtc) || utcNow();
  next[1] = (meta && meta.userEmail) || next[1] || "";
  return next;
}

function migrateLegacyRow(row) {
  var src = row || [];
  return [
    src[0] || "",
    src[1] || "",
    src[2] || "",
    src[3] || "",
    "",
    "",
    src[4] == null ? "" : src[4],
    "",
    "",
    src[5] || "",
  ];
}

function composeLineageRows(existing, incoming, meta) {
  var rowsIn = (incoming || []).map(function (row) {
    return row.slice();
  });
  var data = rowsIn;
  if (rowsIn.length && sameHeader(rowsIn[0], LINEAGE_COLUMNS)) data = rowsIn.slice(1);
  var stamped = data.map(function (row) {
    return stampLineageRow(row, meta);
  });
  var current = (existing || []).map(function (row) {
    return row.slice();
  });
  if (!current.length) return [LINEAGE_COLUMNS.slice()].concat(stamped);
  if (sameHeader(current[0], LEGACY_LINEAGE_COLUMNS)) {
    var migrated = current
      .slice(1)
      .filter(function (row) {
        return row.some(function (cell) {
          return cell !== "" && cell !== null && cell !== undefined;
        });
      })
      .map(migrateLegacyRow);
    return [LINEAGE_COLUMNS.slice()].concat(migrated, stamped);
  }
  if (sameHeader(current[0], LINEAGE_COLUMNS)) return current.concat(stamped);
  return [LINEAGE_COLUMNS.slice()].concat(current, stamped);
}

function rectangular(values) {
  var width = 0;
  (values || []).forEach(function (row) {
    width = Math.max(width, row.length);
  });
  return (values || []).map(function (row) {
    var next = row.slice();
    while (next.length < width) next.push("");
    return next;
  });
}

function columnIndex(letter) {
  var n = 0;
  var text = String(letter || "").toUpperCase();
  for (var i = 0; i < text.length; i += 1) n = n * 26 + (text.charCodeAt(i) - 64);
  return n;
}

function utcNow() {
  return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
}

function chartType(type) {
  var key = String(type || "COLUMN").toUpperCase();
  if (key === "LINE") return Excel.ChartType.line;
  if (key === "BAR") return Excel.ChartType.barClustered;
  return Excel.ChartType.columnClustered;
}

function canApply(payload) {
  return !!payload && Array.isArray(payload.writes) && payload.writes.length > 0 &&
    (!Object.prototype.hasOwnProperty.call(payload, "decision") || payload.decision === "ANSWER");
}

async function applySheetWrites(payload, meta) {
  if (!canApply(payload)) throw new Error("No validated workbook preview to apply.");
  if (typeof Excel === "undefined" || !Excel.run) {
    throw new Error("Excel runtime is not available.");
  }
  var stamped = meta || { appliedAtUtc: utcNow(), userEmail: "" };
  return Excel.run(async function (context) {
    var writes = (payload && payload.writes) || [];
    var charts = (payload && payload.charts) || [];
    for (var i = 0; i < writes.length; i += 1) {
      await applyOneWrite(context, writes[i], stamped);
    }
    for (var c = 0; c < charts.length; c += 1) {
      await addNativeChart(context, charts[c]);
    }
    await context.sync();
    return { ok: true };
  });
}

async function applyOneWrite(context, write, meta) {
  var name = clampSheetName(write.sheet);
  var sheet = context.workbook.worksheets.getItemOrNullObject(name);
  sheet.load("isNullObject,name");
  await context.sync();
  if (sheet.isNullObject) {
    sheet = context.workbook.worksheets.add(name);
    await context.sync();
  }
  if (write.mode === "append") {
    var existing = await readUsed(context, sheet);
    var composed = composeLineageRows(existing, write.values || [], meta);
    replaceGrid(sheet, composed);
    sheet.visibility = Excel.SheetVisibility.hidden;
    await context.sync();
    return;
  }
  await clearSheet(context, sheet);
  var grid = rectangular(write.values || []);
  replaceGrid(sheet, grid);
  applyFormats(sheet, grid, write.formats || {});
  if (grid.length && grid[0].length) {
    var header = sheet.getRangeByIndexes(0, 0, 1, grid[0].length);
    header.format.fill.color = "#1f6a4a";
    header.format.font.color = "#fffdf8";
    header.format.font.bold = true;
    sheet.freezePanes.freezeRows(1);
  }
  await context.sync();
}

async function readUsed(context, sheet) {
  var used = sheet.getUsedRangeOrNullObject();
  used.load("isNullObject,values");
  await context.sync();
  if (used.isNullObject) return [];
  return used.values || [];
}

function replaceGrid(sheet, grid) {
  if (!grid.length || !grid[0].length) return;
  var range = sheet.getRangeByIndexes(0, 0, grid.length, grid[0].length);
  range.formulas = grid;
  var formats = grid.map(function (row) {
    return row.map(function (cell) {
      return isYearMonth(cell) ? "@" : "General";
    });
  });
  range.numberFormat = formats;
}

function applyFormats(sheet, grid, formats) {
  var kinds = { percent: "0.0%", currency: "$#,##0.00", number: "#,##0.00" };
  if (grid.length < 2) return;
  Object.keys(kinds).forEach(function (kind) {
    (formats[kind] || []).forEach(function (letter) {
      var col = columnIndex(letter) - 1;
      if (col < 0) return;
      var column = [];
      for (var r = 1; r < grid.length; r += 1) {
        var cell = grid[r][col];
        column.push([isYearMonth(cell) ? "@" : kinds[kind]]);
      }
      var range = sheet.getRangeByIndexes(1, col, grid.length - 1, 1);
      range.numberFormat = column;
    });
  });
}

async function clearSheet(context, sheet) {
  var charts = sheet.charts;
  charts.load("items");
  var used = sheet.getUsedRangeOrNullObject();
  used.load("isNullObject");
  await context.sync();
  charts.items.slice().forEach(function (chart) {
    chart.delete();
  });
  if (!used.isNullObject) used.clear();
  await context.sync();
}

async function addNativeChart(context, spec) {
  var sheet = context.workbook.worksheets.getItem(clampSheetName(spec.sheet));
  var range = sheet.getRange(spec.range);
  var chart = sheet.charts.add(chartType(spec.type), range, Excel.ChartSeriesBy.columns);
  var anchor = spec.anchor || "A20";
  chart.setPosition(anchor, anchor);
  chart.width = spec.width || 760;
  chart.height = spec.height || 380;
  chart.title.text = spec.title || "";
  chart.legend.position = "Bottom";
  if (spec.reverseCategories || String(spec.type || "").toUpperCase() === "BAR") {
    chart.axes.categoryAxis.reversePlotOrder = true;
  }
  await context.sync();
}

async function clearDemoTabs() {
  if (typeof Excel === "undefined" || !Excel.run) {
    throw new Error("Excel runtime is not available.");
  }
  return Excel.run(async function (context) {
    var sheets = context.workbook.worksheets;
    sheets.load("items/name");
    await context.sync();
    var doomed = sheets.items.filter(function (sheet) {
      return DEMO_SHEETS.indexOf(sheet.name) !== -1;
    });
    if (sheets.items.length - doomed.length < 1) sheets.add("Sheet1");
    doomed.forEach(function (sheet) {
      sheet.delete();
    });
    await context.sync();
    return { cleared: doomed.length };
  });
}

function readSettings() {
  var stored = {};
  try {
    stored = JSON.parse(localStorage.getItem("agenticworkbook.settings") || "{}");
  } catch (err) {
    stored = {};
  }
  return {
    endpoint: stored.endpoint || "https://<AGENT_RUNTIME_HOST>/invocations",
    authMode: stored.authMode || "entra",
    devToken: stored.devToken || "",
    callerEmail: stored.callerEmail || "",
    callerRole: stored.callerRole || "merchandising_analyst",
  };
}

function saveSettings(settings) {
  localStorage.setItem("agenticworkbook.settings", JSON.stringify(settings));
}

function settingsFromForm() {
  return {
    endpoint: document.getElementById("endpoint").value.trim(),
    authMode: document.getElementById("authMode").value,
    devToken: document.getElementById("devToken").value.trim(),
    callerEmail: document.getElementById("callerEmail").value.trim(),
    callerRole: document.getElementById("callerRole").value.trim(),
  };
}

function fillSettingsForm(settings) {
  document.getElementById("endpoint").value = settings.endpoint;
  document.getElementById("authMode").value = settings.authMode;
  document.getElementById("devToken").value = settings.devToken;
  document.getElementById("callerEmail").value = settings.callerEmail;
  document.getElementById("callerRole").value = settings.callerRole;
}

async function authHeaders(settings) {
  var headers = { "Content-Type": "application/json", "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": chatSessionId };
  if (settings.authMode === "entra") {
    if (typeof Office === "undefined" || !Office.auth || !Office.auth.getAccessToken) {
      throw new Error("Entra ID needs Office.auth. Use a dev token or proxy mode in Settings.");
    }
    var token = await Office.auth.getAccessToken({ allowSignInPrompt: true });
    headers.Authorization = "Bearer " + token;
  } else if (settings.authMode === "devtoken") {
    if (!settings.devToken) throw new Error("Paste a dev token in Settings.");
    headers.Authorization = "Bearer " + settings.devToken;
  }
  return headers;
}

// Prior turns only. The runtime reads history as {role: "user", content: "..."}
// and ignores every other role. The current prompt is sent beside that list.
function recentUserHistory(turns) {
  var items = [];
  (turns || []).forEach(function (turn) {
    if (!turn || typeof turn !== "object") return;
    var role = turn.role || (turn.prompt != null ? "user" : "");
    if (role !== "user") return;
    var content = turn.content != null ? turn.content : turn.prompt;
    content = String(content == null ? "" : content).trim();
    if (!content) return;
    items.push({ role: "user", content: content });
  });
  if (items.length > HISTORY_CAP) return items.slice(items.length - HISTORY_CAP);
  return items;
}

function agentRequestBody(prompt, history, email, role) {
  var body = {
    prompt: prompt,
    history: recentUserHistory(history),
    session_id: chatSessionId,
  };
  if (email) body.user_email = email;
  if (role) body.role = role;
  return body;
}

function officialPreviewLines(payload) {
  if (!payload || payload.decision !== "ANSWER") return [];
  var preview = payload.preview || {};
  var lines = [];
  var display = preview.display || (preview.value != null ? String(preview.value) : "");
  if (display) lines.push("Value: " + display);
  var definition = payload.metric_definition || preview.metric_definition || "";
  var source = payload.metric_source || preview.metric_source || "";
  if (definition) lines.push("Definition: " + definition);
  if (source) lines.push("Source: " + source);
  return lines;
}

function askOptions(payload) {
  if (!payload || payload.decision !== "ASK" || !Array.isArray(payload.options)) return [];
  var options = [];
  payload.options.forEach(function (item) {
    var label = "";
    var value = "";
    if (typeof item === "string") {
      label = item;
      value = item;
    } else if (item && typeof item === "object") {
      label = item.label || item.text || item.prompt || "";
      value = item.prompt || item.value || item.label || item.text || "";
    }
    label = String(label || "").trim();
    value = String(value || "").trim();
    if (!label || !value) return;
    options.push({ label: label, prompt: value });
  });
  return options;
}

function outcomeLabel(payload) {
  if (payload && payload.decision) return String(payload.decision);
  if (canApply(payload)) return "ANSWER";
  return "Reply";
}

function replyText(payload) {
  return payload && payload.message ? String(payload.message) : "";
}

function extraHighlights(payload) {
  var message = replyText(payload);
  return ((payload && payload.highlights) || []).filter(function (text) {
    return text != null && String(text) !== "" && String(text) !== message;
  });
}

async function callAgent(prompt, history) {
  var settings = settingsFromForm();
  saveSettings(settings);
  if (!settings.endpoint || settings.endpoint.indexOf("<") !== -1) {
    throw new Error("Set the runtime endpoint in Settings.");
  }
  var headers = await authHeaders(settings);
  var body = agentRequestBody(prompt, history, settings.callerEmail, settings.callerRole);
  var response = await fetch(settings.endpoint, {
    method: "POST",
    headers: headers,
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error("Agent runtime returned HTTP " + response.status + ".");
  return response.json();
}

var booted = false;

function bootUi() {
  if (booted) return;
  booted = true;
  var host = document.getElementById("presets");
  PRESETS.forEach(function (preset) {
    var button = document.createElement("button");
    button.type = "button";
    button.className = "preset" + (preset.hero ? " hero" : "");
    var title = document.createElement("strong");
    title.textContent = preset.label;
    var hint = document.createElement("span");
    hint.textContent = preset.hint;
    button.appendChild(title);
    button.appendChild(hint);
    button.addEventListener("click", function () {
      document.getElementById("prompt").value = preset.prompt;
      onPreview();
    });
    host.appendChild(button);
  });
  fillSettingsForm(readSettings());
  document.getElementById("saveSettings").addEventListener("click", function () {
    saveSettings(settingsFromForm());
    setStatus("Settings saved on this machine.");
  });
  document.getElementById("preview").addEventListener("click", onPreview);
  document.getElementById("newConversation").addEventListener("click", onNewConversation);
  document.getElementById("clear").addEventListener("click", function () {
    clearDemoTabs()
      .then(function () {
        setStatus("Demo tabs cleared. _lineage was left in place.");
      })
      .catch(fail);
  });
}

function onNewConversation() {
  previewVersion += 1;
  chatSessionId = newChatSessionId();
  thread = [];
  latest = null;
  var box = document.getElementById("prompt");
  if (box) box.value = "";
  renderThread();
  setStatus("Conversation cleared.");
}

async function onPreview() {
  var box = document.getElementById("prompt");
  var prompt = box.value.trim();
  if (!prompt) {
    setStatus("Enter a prompt.", true);
    return;
  }
  var version = ++previewVersion;
  latest = null;
  var history = recentUserHistory(thread);
  box.value = "";
  setStatus("Running the governed shell...");
  try {
    var payload = await callAgent(prompt, history);
    if (version !== previewVersion) return;
    if (canApply(payload) && typeof Excel !== "undefined" && Excel.run) {
      await Excel.run(async function (context) {
        var sheets = context.workbook.worksheets;
        sheets.load("items/name");
        await context.sync();
        if (version !== previewVersion) return;
        var names = sheets.items.map(function (sheet) { return sheet.name; });
        commitTurn(version, prompt, payload, names);
      });
      return;
    }
    commitTurn(version, prompt, payload, []);
  } catch (error) {
    if (version !== previewVersion) return;
    if (!box.value) box.value = prompt;
    fail(error);
  }
}

function commitTurn(version, prompt, payload, names) {
  if (version !== previewVersion) return;
  var plan = null;
  if (canApply(payload)) {
    plan = previewPlan(payload.writes, payload.charts, names || []);
    latest = payload;
  } else {
    latest = null;
  }
  thread.push({ prompt: prompt, payload: payload, plan: plan });
  if (thread.length > HISTORY_CAP) thread = thread.slice(thread.length - HISTORY_CAP);
  renderThread();
  if (canApply(payload)) setStatus("Review the diff, then apply.");
  else setStatus((payload && payload.message) || "No workbook preview was created.");
}

async function onApply(payload, button) {
  var target = payload || latest;
  if (!canApply(target)) {
    setStatus("Preview a result before applying.", true);
    return;
  }
  if (!payload) latest = null;
  if (button) button.disabled = true;
  setStatus("Writing the workbook...");
  try {
    var settings = settingsFromForm();
    await applySheetWrites(target, {
      appliedAtUtc: utcNow(),
      userEmail: settings.callerEmail || "",
    });
    setStatus("Applied. _lineage was appended.");
  } catch (error) {
    if (button) button.disabled = false;
    fail(error);
  }
}

function renderThread() {
  var host = document.getElementById("thread");
  if (!host) return;
  host.textContent = "";
  thread.forEach(function (turn) {
    host.appendChild(renderTurn(turn));
  });
  if (host.scrollHeight) host.scrollTop = host.scrollHeight;
}

function renderTurn(turn) {
  var card = document.createElement("div");
  card.className = "turn";
  var user = document.createElement("p");
  user.className = "user-line";
  user.textContent = turn.prompt;
  card.appendChild(user);

  var reply = document.createElement("div");
  reply.className = "reply";
  var label = document.createElement("p");
  label.className = "tag";
  label.textContent = outcomeLabel(turn.payload);
  reply.appendChild(label);

  var message = replyText(turn.payload);
  if (message) {
    var body = document.createElement("p");
    body.className = "reply-text";
    body.textContent = message;
    reply.appendChild(body);
  }

  var official = officialPreviewLines(turn.payload);
  if (official.length) {
    var officialBox = document.createElement("div");
    officialBox.className = "official-preview";
    official.forEach(function (line) {
      var item = document.createElement("p");
      item.className = "official-line";
      item.textContent = line;
      officialBox.appendChild(item);
    });
    reply.appendChild(officialBox);
  }

  var highlights = extraHighlights(turn.payload);
  if (highlights.length) {
    var chips = document.createElement("div");
    chips.className = "chips";
    renderHighlights(highlights, chips);
    reply.appendChild(chips);
  }

  if (turn.plan) {
    var diff = document.createElement("div");
    diff.className = "diff";
    renderPreview(turn.plan, diff);
    reply.appendChild(diff);
  }

  var options = askOptions(turn.payload);
  if (options.length) {
    var optionRow = document.createElement("div");
    optionRow.className = "chips";
    options.forEach(function (option) {
      var chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip";
      chip.textContent = option.label;
      chip.addEventListener("click", function () {
        var box = document.getElementById("prompt");
        box.value = option.prompt;
        onPreview();
      });
      optionRow.appendChild(chip);
    });
    reply.appendChild(optionRow);
  }

  if (canApply(turn.payload)) {
    var apply = document.createElement("button");
    apply.type = "button";
    apply.className = "apply";
    apply.textContent = "Apply to Sheet";
    apply.addEventListener("click", function () {
      onApply(turn.payload, apply);
    });
    reply.appendChild(apply);
  }

  card.appendChild(reply);
  return card;
}

function renderHighlights(highlights, host) {
  var node = host || document.getElementById("highlights");
  if (!node) return;
  node.textContent = "";
  (highlights || []).forEach(function (text) {
    var chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = text;
    node.appendChild(chip);
  });
}

function renderPreview(plan, host) {
  var node = host || document.getElementById("diff");
  if (!node || !plan) return;
  node.textContent = "";
  plan.items.forEach(function (item) {
    var row = document.createElement("div");
    row.className = "diff-row";
    var name = document.createElement("span");
    name.textContent = item.sheet;
    var action = document.createElement("span");
    action.className = "tag";
    action.textContent = item.action;
    var count = document.createElement("span");
    count.textContent = String(item.formulaCount);
    row.appendChild(name);
    row.appendChild(action);
    row.appendChild(count);
    node.appendChild(row);
  });
  plan.chartNotes.forEach(function (note) {
    var line = document.createElement("p");
    line.className = "chart-note";
    line.textContent = note;
    node.appendChild(line);
  });
}

function setStatus(message, isError) {
  var node = document.getElementById("status");
  node.textContent = message;
  node.className = isError ? "error" : "";
}

function fail(error) {
  setStatus(error && error.message ? error.message : "The governed call failed.", true);
}

if (typeof Office !== "undefined" && typeof Office.onReady === "function") {
  Office.onReady(function () {
    bootUi();
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    LINEAGE_COLUMNS: LINEAGE_COLUMNS,
    DEMO_SHEETS: DEMO_SHEETS,
    clampSheetName: clampSheetName,
    isYearMonth: isYearMonth,
    countFormulas: countFormulas,
    previewPlan: previewPlan,
    composeLineageRows: composeLineageRows,
    canApply: canApply,
    applySheetWrites: applySheetWrites,
    clearDemoTabs: clearDemoTabs,
    recentUserHistory: recentUserHistory,
    agentRequestBody: agentRequestBody,
    askOptions: askOptions,
    officialPreviewLines: officialPreviewLines,
  };
}
