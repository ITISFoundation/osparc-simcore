/* global require, __dirname */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

/** Loads the usage table classes without a browser. */
function loadUsageModel() {
  const definitions = {};
  const context = vm.createContext({
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      locale: { Manager: { tr: value => value } },
      ui: { table: { Table: class {}, model: { Remote: class {} } } },
    },
    osparc: {
      product: { Utils: { getStudyAlias: () => "Study" } },
      data: {},
      desktop: {},
    },
  });
  for (const file of ["desktop/credits/UsageTable.js", "desktop/credits/UsageTableModel.js"]) {
    const sourcePath = path.join(__dirname, "../source/class/osparc", file);
    vm.runInContext(fs.readFileSync(sourcePath, "utf8"), context);
  }
  const usageCols = definitions["osparc.desktop.credits.UsageTable"].statics.COLS;
  const model = definitions["osparc.desktop.credits.UsageTableModel"];

  /**
   * Sorts by the given table column and returns the database field requested.
   * @param {number} columnIndex Positional index of the clicked column.
   */
  function sortBy(columnIndex) {
    let orderBy = null;
    const self = {
      base() {},
      self: () => model.statics,
      setOrderBy: value => {
        orderBy = value;
      },
    };
    model.members.sortByColumn.call(self, columnIndex, true);
    return orderBy;
  }

  return { usageCols, sortBy };
}

test("usage table requests the displayed name when sorting the project column", () => {
  const { usageCols, sortBy } = loadUsageModel();
  // The order object comes from the script's realm, so compare its members instead of the object.
  const orderBy = sortBy(usageCols.PROJECT.column);
  assert.equal(orderBy.field, "project_display_name");
  assert.equal(orderBy.direction, "asc");
});

test("usage table requests the tags when sorting the tags column", () => {
  const { usageCols, sortBy } = loadUsageModel();
  assert.equal(sortBy(usageCols.TAGS.column).field, "project_tags");
});

test("usage table requests the group name when sorting the group column", () => {
  const { usageCols, sortBy } = loadUsageModel();
  assert.equal(sortBy(usageCols.GROUP.column).field, "group_name");
});

test("usage table requests the user email when sorting the user column", () => {
  const { usageCols, sortBy } = loadUsageModel();
  assert.equal(sortBy(usageCols.USER.column).field, "user_email");
});

test("usage table maps no database field to the duration column", () => {
  const { usageCols, sortBy } = loadUsageModel();
  assert.equal(sortBy(usageCols.DURATION.column).field, undefined);
});
