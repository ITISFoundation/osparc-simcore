/* global require, __dirname */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

/** Loads UsageTable without a browser and returns its COLS statics. */
function loadCols() {
  const definitions = {};
  const context = vm.createContext({
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      locale: { Manager: { tr: value => value } },
      ui: { table: { Table: class {} } },
    },
    osparc: {
      product: { Utils: { getStudyAlias: () => "Study" } },
    },
  });
  const sourcePath = path.join(__dirname, "../source/class/osparc/desktop/credits/UsageTable.js");
  vm.runInContext(fs.readFileSync(sourcePath, "utf8"), context);
  return definitions["osparc.desktop.credits.UsageTable"].statics.COLS;
}

test("usage table declares one column per billed attribute", () => {
  const cols = loadCols();
  const ids = Object.values(cols).map(col => col.id);
  assert.deepEqual(ids, ["project", "node", "service", "start", "duration", "status", "cost", "user", "tags", "group"]);
});

test("usage table addresses every column by a distinct index when widths are applied", () => {
  const cols = loadCols();
  const columns = Object.values(cols).map(col => col.column);
  assert.deepEqual([...new Set(columns)].sort((a, b) => a - b), columns.map((_, i) => i));
});

test("usage table labels the task column Task name and the group column Run name", () => {
  const cols = loadCols();
  assert.equal(cols.PROJECT.id, "project");
  assert.equal(cols.PROJECT.label, "Task name");
  assert.equal(cols.GROUP.id, "group");
  assert.equal(cols.GROUP.label, "Run name");
});

test("usage table keeps Tags and User on separate columns", () => {
  const cols = loadCols();
  assert.equal(cols.USER.column, 7);
  assert.equal(cols.TAGS.column, 8);
});
