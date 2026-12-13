const assert = require("assert");
const { Excel } = require("./excel-mock");

global.Excel = Excel;
const app = require("../taskpane");

function sheet(name) {
  return Excel._workbook().worksheets.getItem(name);
}

async function run() {
  await test("preview reports new, replace, append, formulas, and chart", async () => {
    const plan = app.previewPlan(
      [
        { sheet: "Blueberry Bash", mode: "replace", values: [["Store", "Lift"], ["W-101", "=B2/C2-1"]] },
        { sheet: "_lineage", mode: "append", values: [app.LINEAGE_COLUMNS, ["", "", "Blueberry Bash"]] },
        { sheet: "SKU Margin", mode: "replace", values: [["SKU"], ["Bananas"]] },
      ],
      [{ type: "COLUMN" }],
      ["Blueberry Bash"]
    );
    assert.deepStrictEqual(
      plan.items.map((item) => item.action),
      ["replace", "append", "new"]
    );
    assert.strictEqual(plan.items[0].formulaCount, 1);
    assert.strictEqual(plan.formulaCount, 1);
    assert.deepStrictEqual(plan.chartNotes, ["+ 1 column chart"]);
  });

  await test("clamp keeps Excel's 31 character tab limit", async () => {
    assert.strictEqual(app.clampSheetName("A".repeat(40)).length, 31);
    assert.strictEqual(app.clampSheetName("Bad:Name?"), "Bad Name");
  });

  await test("replace writes live formulas, text months, and a bar chart", async () => {
    await app.applySheetWrites(
      {
        writes: [
          {
            sheet: "A".repeat(40),
            mode: "replace",
            values: [
              ["Month", "Net Sales"],
              ["2025-01", '=100+N("note")'],
              ["Total", "=SUM(B2:B2)"],
            ],
            formats: { currency: ["B"] },
          },
        ],
        charts: [
          {
            sheet: "A".repeat(40),
            type: "BAR",
            title: "Margin",
            range: "A1:B2",
            anchor: "A6",
            width: 760,
            height: 380,
            reverseCategories: true,
          },
        ],
      },
      { appliedAtUtc: "2026-12-12T00:00:00Z", userEmail: "analyst@example.com" }
    );
    const name = "A".repeat(31);
    const grid = sheet(name);
    assert.strictEqual(grid.rows[1][0], "2025-01");
    assert.strictEqual(grid.formats[1][0], "@");
    assert.strictEqual(grid.rows[1][1], '=100+N("note")');
    assert.strictEqual(grid.formats[1][1], "$#,##0.00");
    assert.strictEqual(grid.charts.items.length, 1);
    assert.strictEqual(grid.charts.items[0].type, "barClustered");
    assert.strictEqual(grid.charts.items[0].width, 760);
    assert.strictEqual(grid.charts.items[0].height, 380);
    assert.strictEqual(grid.charts.items[0].axes.categoryAxis.reversePlotOrder, true);
    assert.strictEqual(grid.frozenRows, 1);
  });

  await test("append stamps lineage, hides it, and does not duplicate the header", async () => {
    const row = ["", "", "Blueberry Bash", "lift", "promo_performance", "2026-06-30T23:59:59Z", 24, "HB-2.1", "daily_sales", "SELECT 1"];
    const payload = {
      writes: [{ sheet: "_lineage", mode: "append", hidden: true, values: [app.LINEAGE_COLUMNS, row] }],
    };
    const meta = { appliedAtUtc: "2026-12-12T00:00:00Z", userEmail: "analyst@example.com" };
    await app.applySheetWrites(payload, meta);
    await app.applySheetWrites(payload, meta);
    const grid = sheet("_lineage");
    assert.strictEqual(grid.visibility, "Hidden");
    assert.deepStrictEqual(grid.rows[0], app.LINEAGE_COLUMNS);
    assert.strictEqual(grid.rows.length, 3);
    assert.strictEqual(grid.rows[1][0], "2026-12-12T00:00:00Z");
    assert.strictEqual(grid.rows[1][1], "analyst@example.com");
    assert.strictEqual(grid.rows[1][9], "SELECT 1");
    assert.strictEqual(grid.rows.filter((line) => line[0] === "applied_at_utc").length, 1);
  });

  await test("legacy 6 column lineage migrates before the new row", async () => {
    Excel._seed("_lineage", [
      ["applied_at_utc", "user_email", "target_tab", "prompt", "row_count", "sql"],
      ["2026-01-01T00:00:00Z", "analyst@example.com", "Old", "old prompt", 3, "SELECT old"],
    ]);
    await app.applySheetWrites(
      {
        writes: [
          {
            sheet: "_lineage",
            mode: "append",
            values: [
              app.LINEAGE_COLUMNS,
              ["", "", "Blueberry Bash", "lift", "promo_performance", "2026-06-30T23:59:59Z", 24, "HB-2.1", "daily_sales", "SELECT 1"],
            ],
          },
        ],
      },
      { appliedAtUtc: "2026-12-12T00:00:00Z", userEmail: "analyst@example.com" }
    );
    const rows = sheet("_lineage").rows;
    assert.deepStrictEqual(rows[0], app.LINEAGE_COLUMNS);
    assert.strictEqual(rows[1][3], "old prompt");
    assert.strictEqual(rows[1][6], 3);
    assert.strictEqual(rows[1][9], "SELECT old");
    assert.strictEqual(rows[2][2], "Blueberry Bash");
    assert.strictEqual(rows[2][4], "promo_performance");
  });

  await test("clearDemoTabs removes analysis sheets and keeps Sheet1", async () => {
    Excel._seed("Blueberry Bash", [["Store"]]);
    Excel._seed("_lineage", [app.LINEAGE_COLUMNS]);
    const result = await app.clearDemoTabs();
    assert.strictEqual(result.cleared, 1);
    const names = Excel._workbook().worksheets.items.map((item) => item.name);
    assert.ok(names.indexOf("Blueberry Bash") === -1);
    assert.ok(names.indexOf("_lineage") !== -1);
    assert.ok(names.indexOf("Sheet1") !== -1);
  });

  console.log("excel applySheetWrites tests passed");
}

async function test(name, fn) {
  Excel._reset();
  try {
    await fn();
    console.log("ok " + name);
  } catch (error) {
    console.error("fail " + name);
    console.error(error);
    process.exitCode = 1;
  }
}

run().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
