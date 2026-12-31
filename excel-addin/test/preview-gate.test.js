const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "../..");
const read = (pathname) => fs.readFileSync(path.join(root, pathname), "utf8");
const answer = {
  decision: "ANSWER",
  message: "Blueberry Bash sales lift is 27.0 percent.",
  preview: { display: "27.00%", value: 0.27 },
  metric_definition: "Promo window net sales divided by baseline net sales, minus 1.",
  metric_source: "Merchandising Operations Handbook HB-2.2",
  highlights: ["Blueberry Bash sales lift is 27.0 percent.", "Eligible stores only."],
  writes: [{ sheet: "Pilot", values: [["Store"], ["W-101"]] }],
  charts: [{ type: "COLUMN" }],
};
const stop = { decision: "STOP", message: "Exposure data is missing.", writes: [], charts: [] };
const spoof = { ...stop, writes: answer.writes };
const ask = {
  decision: "ASK",
  message: "Which catalog promotion should I use?",
  options: ["Blueberry Bash", { label: "Banana", prompt: "Summer Banana Days promo lift" }],
  writes: [],
};

function documentStub() {
  const nodes = {};
  function make(tag) {
    const children = [];
    const node = {
      tag: tag || "",
      value: "",
      disabled: false,
      className: "",
      type: "",
      children,
      style: {},
      _on: {},
      appendChild(child) {
        children.push(child);
        child.parent = node;
        return child;
      },
      addEventListener(type, fn) {
        (node._on[type] = node._on[type] || []).push(fn);
      },
    };
    let text = "";
    Object.defineProperty(node, "textContent", {
      get() {
        return text;
      },
      set(value) {
        text = value == null ? "" : String(value);
        children.length = 0;
      },
    });
    return node;
  }
  return {
    getElementById(id) {
      if (!nodes[id]) nodes[id] = make(id);
      return nodes[id];
    },
    createElement(tag) {
      return make(tag);
    },
    addEventListener() {},
  };
}

function walk(node, visit) {
  if (!node) return;
  visit(node);
  (node.children || []).forEach((child) => walk(child, visit));
}

function matching(root, pred) {
  const found = [];
  walk(root, (node) => {
    if (pred(node)) found.push(node);
  });
  return found;
}

function buttons(root, className) {
  return matching(root, (node) => node.tag === "button" && (!className || node.className === className));
}

function outcomes(root) {
  return matching(root, (node) => node.className === "tag" && node.parent && node.parent.className === "reply")
    .map((node) => node.textContent);
}

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

function plain(value) {
  return JSON.parse(JSON.stringify(value));
}

async function excel() {
  const document = documentStub();
  const requests = [];
  const c = vm.createContext({
    document,
    Excel: {
      run: (fn) => fn({
        workbook: { worksheets: { load() {}, items: [] } },
        sync: async () => {},
      }),
    },
    console,
  });
  vm.runInContext(read("excel-addin/taskpane.js"), c);
  c.callAgent = (prompt, history) => new Promise((resolve) => {
    requests.push({ prompt, history, resolve });
  });

  assert.deepEqual(
    plain(c.recentUserHistory([
      { role: "assistant", content: "ignored" },
      { prompt: " Blueberry Bash sales lift " },
      { role: "user", content: "same thing for July" },
    ])),
    [
      { role: "user", content: "Blueberry Bash sales lift" },
      { role: "user", content: "same thing for July" },
    ]
  );
  const eight = Array.from({ length: 8 }, (_, i) => ({ prompt: "q" + i }));
  assert.deepEqual(plain(c.recentUserHistory(eight)).map((turn) => turn.content), ["q2", "q3", "q4", "q5", "q6", "q7"]);
  const excelBody = plain(c.agentRequestBody("same thing for July", eight, "analyst@example.com", "merchandising_analyst"));
  assert.equal(typeof excelBody.session_id, "string");
  assert.ok(excelBody.session_id.length >= 33);
  assert.equal(excelBody.session_id, plain(c.agentRequestBody("again", eight, "analyst@example.com", "merchandising_analyst")).session_id);
  delete excelBody.session_id;
  assert.deepEqual(excelBody, {
    prompt: "same thing for July",
    history: plain(c.recentUserHistory(eight)),
    user_email: "analyst@example.com",
    role: "merchandising_analyst",
  });
  assert.deepEqual(plain(c.officialPreviewLines(answer)), [
    "Value: 27.00%",
    "Definition: Promo window net sales divided by baseline net sales, minus 1.",
    "Source: Merchandising Operations Handbook HB-2.2",
  ]);
  assert.deepEqual(plain(c.askOptions(ask)).map((option) => option.prompt), [
    "Blueberry Bash",
    "Summer Banana Days promo lift",
  ]);
  assert.deepEqual(plain(c.askOptions({ decision: "STOP", options: ["nope"] })), []);

  document.getElementById("prompt").value = "Blueberry Bash sales lift";
  const first = c.onPreview();
  assert.deepEqual(plain(requests[0].history), []);
  assert.equal(requests[0].prompt, "Blueberry Bash sales lift");
  requests[0].resolve(answer);
  await first;
  const thread = document.getElementById("thread");
  assert.equal(c.latest.decision, "ANSWER");
  assert.equal(buttons(thread, "apply").length, 1);
  assert.deepEqual(outcomes(thread), ["ANSWER"]);
  assert.deepEqual(
    matching(thread, (node) => node.className === "official-line").map((node) => node.textContent),
    [
      "Value: 27.00%",
      "Definition: Promo window net sales divided by baseline net sales, minus 1.",
      "Source: Merchandising Operations Handbook HB-2.2",
    ]
  );
  assert.deepEqual(
    matching(thread, (node) => node.tag === "span" && node.className === "chip").map((node) => node.textContent),
    ["Eligible stores only."]
  );

  document.getElementById("prompt").value = "same thing for July";
  const slower = c.onPreview();
  document.getElementById("prompt").value = "shopper exposure";
  const latest = c.onPreview();
  assert.deepEqual(plain(requests[1].history), [{ role: "user", content: "Blueberry Bash sales lift" }]);
  assert.deepEqual(plain(requests[2].history), [{ role: "user", content: "Blueberry Bash sales lift" }]);
  requests[2].resolve(stop);
  await latest;
  requests[1].resolve(answer);
  await slower;
  assert.equal(c.latest, null);
  assert.equal(c.thread.length, 2);
  assert.equal(buttons(thread, "apply").length, 1);
  assert.equal(document.getElementById("status").textContent, stop.message);
  await assert.rejects(c.applySheetWrites(spoof), /No validated workbook preview/);
  c.onApply();
  assert.equal(document.getElementById("status").textContent, "Preview a result before applying.");

  document.getElementById("prompt").value = "which promo";
  const asked = c.onPreview();
  requests.at(-1).resolve(ask);
  await asked;
  const chips = buttons(thread, "chip");
  assert.deepEqual(chips.map((chip) => chip.textContent), ["Blueberry Bash", "Banana"]);
  assert.equal(buttons(thread, "apply").length, 1);
  chips[1]._on.click[0]();
  assert.equal(requests.at(-1).prompt, "Summer Banana Days promo lift");
  assert.equal(requests.at(-1).history.at(-1).content, "which promo");
  requests.at(-1).resolve(stop);
  await flush();

  c.onNewConversation();
  assert.equal(c.thread.length, 0);
  assert.equal(thread.children.length, 0);
  document.getElementById("prompt").value = "still running";
  const pending = c.onPreview();
  c.onNewConversation();
  requests.at(-1).resolve(answer);
  await pending;
  assert.equal(c.thread.length, 0);

  c.thread = [
    { prompt: "explore", payload: { decision: "EXPLORATORY", message: "Exploratory.", writes: answer.writes }, plan: null },
    { prompt: "deny", payload: { decision: "DENIED", message: "Denied.", writes: answer.writes }, plan: null },
  ];
  c.renderThread();
  assert.equal(buttons(thread, "apply").length, 0);
  assert.deepEqual(outcomes(thread), ["EXPLORATORY", "DENIED"]);
}

function sheets() {
  const document = documentStub();
  const requests = [];
  const runner = {
    withSuccessHandler(fn) { this.success = fn; return this; },
    withFailureHandler() { return this; },
    listSheetNames() { this.success([]); },
    callAgent(prompt, history) { requests.push({ success: this.success, prompt, history }); },
    applySheetWrites() { assert.fail("No write was authorized"); },
  };
  const c = vm.createContext({ document, google: { script: { run: runner } }, console });
  vm.runInContext(read("apps-script/Sidebar.html").split("<script>")[1].split("</script>")[0], c);

  document.getElementById("prompt").value = "Blueberry Bash sales lift";
  c.onPreview();
  assert.deepEqual(plain(requests[0].history), []);
  requests[0].success(answer);
  const thread = document.getElementById("thread");
  assert.equal(c.latest.decision, "ANSWER");
  assert.equal(buttons(thread, "apply").length, 1);

  document.getElementById("prompt").value = "same thing for July";
  c.onPreview();
  document.getElementById("prompt").value = "shopper exposure";
  c.onPreview();
  assert.deepEqual(plain(requests[1].history), [{ role: "user", content: "Blueberry Bash sales lift" }]);
  assert.deepEqual(plain(requests[2].history), [{ role: "user", content: "Blueberry Bash sales lift" }]);
  requests[2].success(stop);
  requests[1].success(answer);
  assert.equal(c.latest, null);
  assert.equal(c.thread.length, 2);
  assert.equal(buttons(thread, "apply").length, 1);
  assert.equal(document.getElementById("status").textContent, stop.message);
  c.onApply();

  document.getElementById("prompt").value = "which promo";
  c.onPreview();
  requests.at(-1).success(ask);
  const chips = buttons(thread, "chip");
  assert.deepEqual(chips.map((chip) => chip.textContent), ["Blueberry Bash", "Banana"]);
  chips[0]._on.click[0]();
  assert.equal(requests.at(-1).prompt, "Blueberry Bash");
  assert.equal(requests.at(-1).history.filter((turn) => turn.role === "user").at(-1).content, "which promo");

  c.onNewConversation();
  assert.equal(c.thread.length, 0);
  c.thread = [{ prompt: "stop", payload: spoof, plan: null }];
  c.renderThread();
  assert.equal(buttons(thread, "apply").length, 0);

  const server = vm.createContext({});
  vm.runInContext(read("apps-script/Code.gs"), server);
  server.PropertiesService = { getScriptProperties: () => ({ getProperty: () => "" }) };
  const sheetBody = plain(server.agentRequestBody("same thing for July", [
    { role: "user", content: "Blueberry Bash sales lift" },
    { role: "assistant", content: "27.0 percent" },
    { role: "user", content: "  " },
  ], "analyst@example.com", "merchandising_analyst"));
  assert.equal(typeof sheetBody.session_id, "string");
  assert.ok(sheetBody.session_id.length >= 33);
  delete sheetBody.session_id;
  assert.deepEqual(sheetBody, {
    prompt: "same thing for July",
    history: [{ role: "user", content: "Blueberry Bash sales lift" }],
    user_email: "analyst@example.com",
    role: "merchandising_analyst",
  });
  assert.equal(server.recentUserHistory(Array.from({ length: 8 }, (_, i) => ({ role: "user", content: "q" + i }))).length, 6);
  assert.throws(() => server.applySheetWrites(spoof), /No validated workbook preview/);
}

excel().then(() => {
  sheets();
  console.log("Excel and Sheets preview-gate tests passed");
}).catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
