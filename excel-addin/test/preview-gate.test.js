const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "../..");
const read = (pathname) => fs.readFileSync(path.join(root, pathname), "utf8");
const answer = { decision: "ANSWER", writes: [{ sheet: "Pilot" }], charts: [] };
const stop = { decision: "STOP", message: "Exposure data is missing.", writes: [], charts: [] };
const spoof = { ...stop, writes: answer.writes };
function documentStub() {
  const nodes = {};
  return { getElementById: (id) => (nodes[id] ||= { value: "prompt", textContent: "", disabled: true }) };
}

async function excel() {
  const document = documentStub();
  const requests = [];
  const c = vm.createContext({ document, Excel: { run: fn => fn({
    workbook: { worksheets: { load() {}, items: [] } }, sync: async () => {},
  }) }, console });
  vm.runInContext(read("excel-addin/taskpane.js"), c);
  c.callAgent = () => new Promise(resolve => requests.push(resolve));
  c.renderHighlights = c.renderPreview = () => {};

  const first = c.onPreview();
  requests.shift()(answer);
  await first;
  assert.equal(document.getElementById("apply").disabled, false);

  const slower = c.onPreview();
  const latest = c.onPreview();
  const [resolveSlower, resolveLatest] = requests;
  resolveLatest(stop);
  await latest;
  resolveSlower(answer);
  await slower;
  assert.equal(c.latest, null);
  assert.equal(document.getElementById("apply").disabled, true);
  assert.equal(document.getElementById("status").textContent, stop.message);
  await assert.rejects(c.applySheetWrites(spoof), /No validated workbook preview/);
}

function sheets() {
  const document = documentStub();
  document.addEventListener = () => {};
  const requests = [];
  const runner = {
    withSuccessHandler(fn) { this.success = fn; return this; },
    withFailureHandler() { return this; },
    listSheetNames() { this.success([]); },
    callAgent() { requests.push(this.success); },
    applySheetWrites() { assert.fail("No write was authorized"); },
  };
  const c = vm.createContext({document, google: {script: {run: runner}}, console});
  vm.runInContext(read("apps-script/Sidebar.html").split("<script>")[1].split("</script>")[0], c);
  c.renderHighlights = c.renderPreview = () => {};

  c.onPreview();
  requests.shift()(answer);
  assert.equal(document.getElementById("apply").disabled, false);

  c.onPreview();
  c.onPreview();
  requests[1](stop);
  requests[0](answer);
  assert.equal(c.latest, null);
  assert.equal(document.getElementById("apply").disabled, true);
  assert.equal(document.getElementById("status").textContent, stop.message);
  c.onApply();

  const server = vm.createContext({});
  vm.runInContext(read("apps-script/Code.gs"), server);
  // No SpreadsheetApp exists: the write guard must reject before touching it.
  assert.throws(() => server.applySheetWrites(spoof), /No validated workbook preview/);
}

excel().then(() => {
  sheets();
  console.log("Excel and Sheets preview-gate tests passed");
}).catch(error => { console.error(error); process.exitCode = 1; });
