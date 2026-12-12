/**
 * Minimal Office.js stand-in for applySheetWrites.
 * One workbook persists until Excel._reset().
 */

function columnIndex(letter) {
  let n = 0;
  const text = String(letter || "").toUpperCase();
  for (let i = 0; i < text.length; i += 1) n = n * 26 + (text.charCodeAt(i) - 64);
  return n;
}

function parseA1(address) {
  const match = String(address).match(/^([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?$/i);
  if (!match) throw new Error("Bad range " + address);
  const col1 = columnIndex(match[1]) - 1;
  const row1 = Number(match[2]) - 1;
  const col2 = match[3] ? columnIndex(match[3]) - 1 : col1;
  const row2 = match[4] ? Number(match[4]) - 1 : row1;
  return { row: row1, col: col1, rowCount: row2 - row1 + 1, colCount: col2 - col1 + 1 };
}

class MockRange {
  constructor(sheet, row, col, rowCount, colCount) {
    this.sheet = sheet;
    this.row = row;
    this.col = col;
    this.rowCount = rowCount;
    this.colCount = colCount;
    this.isNullObject = false;
    this.format = { fill: {}, font: {} };
  }

  load() {
    return this;
  }

  set formulas(matrix) {
    this.sheet.write(this.row, this.col, matrix);
  }

  set numberFormat(matrix) {
    this.sheet.writeFormat(this.row, this.col, matrix);
  }

  get values() {
    return this.sheet.read(this.row, this.col, this.rowCount, this.colCount);
  }

  clear() {
    this.sheet.clearRegion(this.row, this.col, this.rowCount, this.colCount);
  }
}

class MockSheet {
  constructor(workbook, name) {
    this.workbook = workbook;
    this.name = name;
    this.rows = [];
    this.formats = [];
    this.visibility = "Visible";
    this.isNullObject = false;
    this.frozenRows = 0;
    this.charts = {
      items: [],
      load() {
        return this;
      },
      add: (type, range, by) => {
        const chart = {
          type,
          range,
          by,
          width: 0,
          height: 0,
          anchor: "",
          title: { text: "" },
          legend: { position: "" },
          axes: { categoryAxis: { reversePlotOrder: false } },
          setPosition(a) {
            chart.anchor = a;
          },
          delete: () => {
            this.charts.items = this.charts.items.filter((item) => item !== chart);
          },
        };
        this.charts.items.push(chart);
        return chart;
      },
    };
    this.freezePanes = {
      freezeRows: (count) => {
        this.frozenRows = count;
      },
    };
  }

  load() {
    return this;
  }

  write(row, col, matrix) {
    for (let r = 0; r < matrix.length; r += 1) {
      while (this.rows.length <= row + r) this.rows.push([]);
      for (let c = 0; c < matrix[r].length; c += 1) {
        while (this.rows[row + r].length <= col + c) this.rows[row + r].push("");
        this.rows[row + r][col + c] = matrix[r][c];
      }
    }
  }

  writeFormat(row, col, matrix) {
    for (let r = 0; r < matrix.length; r += 1) {
      while (this.formats.length <= row + r) this.formats.push([]);
      const line = Array.isArray(matrix[r]) ? matrix[r] : [matrix[r]];
      for (let c = 0; c < line.length; c += 1) {
        while (this.formats[row + r].length <= col + c) this.formats[row + r].push("");
        this.formats[row + r][col + c] = line[c];
      }
    }
  }

  read(row, col, rowCount, colCount) {
    const out = [];
    for (let r = 0; r < rowCount; r += 1) {
      const line = [];
      const source = this.rows[row + r] || [];
      for (let c = 0; c < colCount; c += 1) {
        line.push(source[col + c] == null ? "" : source[col + c]);
      }
      out.push(line);
    }
    return out;
  }

  clearRegion(row, col, rowCount, colCount) {
    for (let r = 0; r < rowCount; r += 1) {
      if (!this.rows[row + r]) continue;
      for (let c = 0; c < colCount; c += 1) this.rows[row + r][col + c] = "";
    }
    this.rows = this.rows.filter((line) => line.some((cell) => cell !== "" && cell != null));
  }

  getRangeByIndexes(row, col, rowCount, colCount) {
    return new MockRange(this, row, col, rowCount, colCount);
  }

  getRange(address) {
    const parsed = parseA1(address);
    return new MockRange(this, parsed.row, parsed.col, parsed.rowCount, parsed.colCount);
  }

  getUsedRangeOrNullObject() {
    if (!this.rows.length) {
      return {
        isNullObject: true,
        values: [],
        load() {
          return this;
        },
        clear() {},
      };
    }
    const colCount = this.rows.reduce((max, row) => Math.max(max, row.length), 0);
    return new MockRange(this, 0, 0, this.rows.length, colCount);
  }

  delete() {
    this.workbook.sheets = this.workbook.sheets.filter((sheet) => sheet !== this);
  }
}

class MockWorksheets {
  constructor(workbook) {
    this.workbook = workbook;
  }

  get items() {
    return this.workbook.sheets;
  }

  load() {
    return this;
  }

  add(name) {
    const sheet = new MockSheet(this.workbook, name);
    this.workbook.sheets.push(sheet);
    return sheet;
  }

  getItem(name) {
    const found = this.workbook.sheets.find((sheet) => sheet.name === name);
    if (!found) throw new Error("Sheet not found: " + name);
    return found;
  }

  getItemOrNullObject(name) {
    const found = this.workbook.sheets.find((sheet) => sheet.name === name);
    if (found) {
      found.isNullObject = false;
      return found;
    }
    return {
      isNullObject: true,
      name,
      load() {
        return this;
      },
    };
  }
}

function createContext() {
  const workbook = { sheets: [] };
  const worksheets = new MockWorksheets(workbook);
  worksheets.add("Sheet1");
  const context = {
    workbook: { worksheets },
    sync() {
      return Promise.resolve();
    },
  };
  return context;
}

let context = null;

const Excel = {
  ChartType: {
    line: "line",
    columnClustered: "columnClustered",
    barClustered: "barClustered",
  },
  ChartSeriesBy: { columns: "columns" },
  SheetVisibility: { hidden: "Hidden" },
  run(callback) {
    if (!context) context = createContext();
    return Promise.resolve(callback(context)).then(async (result) => {
      await context.sync();
      return result;
    });
  },
  _reset() {
    context = createContext();
  },
  _workbook() {
    if (!context) context = createContext();
    return context.workbook;
  },
  _seed(name, values) {
    if (!context) context = createContext();
    const sheet = context.workbook.worksheets.add(name);
    const width = values.reduce((max, row) => Math.max(max, row.length), 0);
    const grid = values.map((row) => {
      const next = row.slice();
      while (next.length < width) next.push("");
      return next;
    });
    sheet.getRangeByIndexes(0, 0, grid.length, width).formulas = grid;
    return sheet;
  },
};

module.exports = { Excel };
