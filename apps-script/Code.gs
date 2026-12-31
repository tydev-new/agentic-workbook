var chatSessionId = "";

function newChatSessionId() {
  var raw = (typeof Utilities !== "undefined" && Utilities.getUuid) ? Utilities.getUuid().replace(/-/g, "") : String(Date.now());
  while (raw.length < 33) raw += "0";
  return raw;
}

function resetChatSession() {
  chatSessionId = newChatSessionId();
  return chatSessionId;
}

/**
 * AgenticWorkbook for Google Sheets.
 * Bearer token: ScriptApp.getIdentityToken().
 * Writes support replace and append. _lineage is hidden and append-only.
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

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu("AgenticWorkbook")
    .addItem("Open Sidebar", "openSidebar")
    .addItem("Copy OIDC Client ID (Setup)", "copyOidcClientId")
    .addItem("Clear Demo Tabs", "clearDemoTabs")
    .addToUi();
}

function openSidebar() {
  var html = HtmlService.createHtmlOutputFromFile("Sidebar")
    .setTitle("AgenticWorkbook")
    .setWidth(360);
  SpreadsheetApp.getUi().showSidebar(html);
}

function copyOidcClientId() {
  var id =
    PropertiesService.getScriptProperties().getProperty("GOOGLE_OIDC_CLIENT_ID") ||
    "<GOOGLE_OIDC_CLIENT_ID>";
  var html = HtmlService.createHtmlOutput(
    '<div style="font-family:Georgia,serif;padding:16px">' +
      "<p>Paste this audience into the AgentCore OIDC runtime.</p>" +
      '<input id="cid" readonly style="width:100%;font-family:monospace" value="' +
      escapeHtml(id) +
      '" />' +
      "</div>"
  ).setWidth(420).setHeight(140);
  SpreadsheetApp.getUi().showModalDialog(html, "Copy OIDC Client ID (Setup)");
}

function listSheetNames() {
  return SpreadsheetApp.getActive()
    .getSheets()
    .map(function (sheet) {
      return sheet.getName();
    });
}

// Prior turns only. The runtime reads history as {role: "user", content: "..."}
// and ignores every other role. The current prompt is sent beside that list.
function recentUserHistory(history) {
  var cap = 6;
  var items = [];
  (history || []).forEach(function (turn) {
    if (!turn || typeof turn !== "object") {
      return;
    }
    var role = turn.role || (turn.prompt != null ? "user" : "");
    if (role !== "user") {
      return;
    }
    var content = turn.content != null ? turn.content : turn.prompt;
    content = String(content == null ? "" : content).trim();
    if (!content) {
      return;
    }
    items.push({ role: "user", content: content });
  });
  if (items.length > cap) {
    return items.slice(items.length - cap);
  }
  return items;
}

function callerRole() {
  return PropertiesService.getScriptProperties().getProperty("CALLER_ROLE") || "merchandising_analyst";
}

function agentRequestBody(prompt, history, email, role, sessionId) {
  var body = {
    prompt: String(prompt || ""),
    history: recentUserHistory(history),
    session_id: sessionId || chatSessionId || newChatSessionId(),
  };
  if (email) {
    body.user_email = email;
  }
  var teamRole = role || callerRole();
  if (teamRole) {
    body.role = teamRole;
  }
  return body;
}

function callAgent(prompt, history, sessionId) {
  var url = PropertiesService.getScriptProperties().getProperty("AGENT_RUNTIME_URL");
  if (!url) {
    throw new Error("Set script property AGENT_RUNTIME_URL to the AgentCore invocations URL.");
  }
  var token = ScriptApp.getIdentityToken();
  var response = UrlFetchApp.fetch(url, {
    method: "post",
    contentType: "application/json",
    muteHttpExceptions: true,
    headers: { Authorization: "Bearer " + token, "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": sessionId || chatSessionId || newChatSessionId() },
    payload: JSON.stringify(agentRequestBody(prompt, history, identityEmail(), callerRole(), sessionId)),
  });
  var code = response.getResponseCode();
  if (code < 200 || code >= 300) {
    throw new Error("Agent runtime returned HTTP " + code + ".");
  }
  return JSON.parse(response.getContentText());
}

function applySheetWrites(payload) {
  if (!payload || !Array.isArray(payload.writes) || payload.writes.length === 0 ||
      (Object.prototype.hasOwnProperty.call(payload, "decision") && payload.decision !== "ANSWER")) {
    throw new Error("No validated workbook preview to apply.");
  }
  var ss = SpreadsheetApp.getActive();
  var meta = {
    appliedAtUtc: utcNow(),
    userEmail: identityEmail() || (payload && payload.user_email) || "",
  };
  var writes = (payload && payload.writes) || [];
  var charts = (payload && payload.charts) || [];
  writes.forEach(function (write) {
    applyOneWrite(ss, write, meta);
  });
  charts.forEach(function (chart) {
    addNativeChart(ss, chart);
  });
  return { ok: true };
}

function clearDemoTabs() {
  var ss = SpreadsheetApp.getActive();
  var keep = ss.getSheets().filter(function (sheet) {
    return DEMO_SHEETS.indexOf(sheet.getName()) === -1;
  });
  if (!keep.length) {
    ss.insertSheet("Sheet1");
  }
  ss.getSheets().forEach(function (sheet) {
    if (DEMO_SHEETS.indexOf(sheet.getName()) !== -1) {
      ss.deleteSheet(sheet);
    }
  });
}

function applyOneWrite(ss, write, meta) {
  var name = clampSheetName(write.sheet);
  var sheet = ss.getSheetByName(name);
  if (!sheet) {
    sheet = ss.insertSheet(name);
  }
  if (write.mode === "append") {
    var existing = readRows(sheet);
    var composed = composeLineageRows(existing, write.values || [], meta);
    writeGrid(sheet, composed, {});
    if (ss.getSheets().length > 1) {
      sheet.hideSheet();
    }
    return;
  }
  clearSheet(sheet);
  var grid = rectangular(write.values || []);
  writeGrid(sheet, grid, write.formats || {});
  if (grid.length && grid[0].length) {
    var header = sheet.getRange(1, 1, 1, grid[0].length);
    header.setFontWeight("bold");
    header.setBackground("#1f6a4a");
    header.setFontColor("#fffdf8");
    sheet.setFrozenRows(1);
  }
}

function clearSheet(sheet) {
  sheet.getCharts().forEach(function (chart) {
    sheet.removeChart(chart);
  });
  sheet.clear();
}

function writeGrid(sheet, grid, formats) {
  if (!grid.length || !grid[0].length) {
    return;
  }
  var range = sheet.getRange(1, 1, grid.length, grid[0].length);
  range.setNumberFormat("@");
  range.setValues(grid);
  for (var r = 0; r < grid.length; r += 1) {
    for (var c = 0; c < grid[r].length; c += 1) {
      if (isYearMonth(grid[r][c])) {
        sheet.getRange(r + 1, c + 1).setNumberFormat("@");
      }
    }
  }
  applyColumnFormats(sheet, grid, formats);
}

function applyColumnFormats(sheet, grid, formats) {
  var kinds = { percent: "0.0%", currency: "$#,##0.00", number: "#,##0.00" };
  Object.keys(kinds).forEach(function (kind) {
    (formats[kind] || []).forEach(function (letter) {
      var col = columnIndex(letter);
      if (!col || grid.length < 2) {
        return;
      }
      sheet.getRange(2, col, grid.length - 1, 1).setNumberFormat(kinds[kind]);
    });
  });
}

function addNativeChart(ss, spec) {
  var sheet = ss.getSheetByName(clampSheetName(spec.sheet));
  if (!sheet || !spec.range) {
    return;
  }
  var types = {
    LINE: Charts.ChartType.LINE,
    COLUMN: Charts.ChartType.COLUMN,
    BAR: Charts.ChartType.BAR,
  };
  var builder = sheet
    .newChart()
    .setChartType(types[spec.type] || Charts.ChartType.COLUMN)
    .addRange(sheet.getRange(spec.range))
    .setOption("title", spec.title || "")
    .setOption("width", spec.width || 760)
    .setOption("height", spec.height || 380)
    .setOption("legend", { position: "bottom" });
  if (spec.type === "BAR" || spec.reverseCategories) {
    builder.setOption("reverseCategories", true);
    builder.setOption("vAxis", { reverseCategories: true });
  }
  var anchor = sheet.getRange(spec.anchor || "A20");
  builder.setPosition(anchor.getRow(), anchor.getColumn(), 0, 0);
  sheet.insertChart(builder.build());
}

function readRows(sheet) {
  var lastRow = sheet.getLastRow();
  var lastCol = sheet.getLastColumn();
  if (!lastRow || !lastCol) {
    return [];
  }
  return sheet.getRange(1, 1, lastRow, lastCol).getValues();
}

function composeLineageRows(existing, incoming, meta) {
  var rowsIn = (incoming || []).map(function (row) {
    return row.slice();
  });
  var data = rowsIn;
  if (rowsIn.length && sameHeader(rowsIn[0], LINEAGE_COLUMNS)) {
    data = rowsIn.slice(1);
  }
  var stamped = data.map(function (row) {
    return stampLineageRow(row, meta);
  });
  var current = (existing || []).map(function (row) {
    return row.slice();
  });
  if (!current.length) {
    return [LINEAGE_COLUMNS.slice()].concat(stamped);
  }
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
  if (sameHeader(current[0], LINEAGE_COLUMNS)) {
    return current.concat(stamped);
  }
  return [LINEAGE_COLUMNS.slice()].concat(current, stamped);
}

function stampLineageRow(row, meta) {
  var next = (row || []).slice();
  while (next.length < LINEAGE_COLUMNS.length) {
    next.push("");
  }
  next[0] = (meta && meta.appliedAtUtc) || utcNow();
  var email = (meta && meta.userEmail) || next[1] || "";
  next[1] = email;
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

function sameHeader(row, header) {
  if (!row || row.length < header.length) {
    return false;
  }
  for (var i = 0; i < header.length; i += 1) {
    if (String(row[i]) !== header[i]) {
      return false;
    }
  }
  return true;
}

function rectangular(values) {
  var width = 0;
  (values || []).forEach(function (row) {
    width = Math.max(width, row.length);
  });
  return (values || []).map(function (row) {
    var next = row.slice();
    while (next.length < width) {
      next.push("");
    }
    return next;
  });
}

function clampSheetName(name) {
  var text = String(name == null ? "" : name).replace(/[:\\/?*\[\]]/g, " ");
  text = text.replace(/\s+/g, " ").trim();
  if (!text) {
    text = "Sheet";
  }
  if (text.length > 31) {
    text = text.slice(0, 31).trim();
  }
  return text;
}

function columnIndex(letter) {
  var n = 0;
  var text = String(letter || "").toUpperCase();
  for (var i = 0; i < text.length; i += 1) {
    n = n * 26 + (text.charCodeAt(i) - 64);
  }
  return n;
}

function isYearMonth(value) {
  return typeof value === "string" && /^\d{4}-\d{2}$/.test(value);
}

function utcNow() {
  return Utilities.formatDate(new Date(), "Etc/UTC", "yyyy-MM-dd'T'HH:mm:ss'Z'");
}

function identityEmail() {
  try {
    var token = ScriptApp.getIdentityToken();
    if (!token) {
      return "";
    }
    var parts = String(token).split(".");
    if (parts.length < 2) {
      return "";
    }
    var body = parts[1].replace(/-/g, "+").replace(/_/g, "/");
    while (body.length % 4) {
      body += "=";
    }
    var json = Utilities.newBlob(Utilities.base64Decode(body)).getDataAsString();
    var payload = JSON.parse(json);
    return payload.email || "";
  } catch (err) {
    return "";
  }
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
