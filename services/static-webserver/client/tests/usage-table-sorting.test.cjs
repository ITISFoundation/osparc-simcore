const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

test("Usage table disables tag sorting and preserves user sorting when initialized", () => {
  const definitions = {};
  const context = vm.createContext({
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      locale: { Manager: { tr: value => value } },
      ui: { table: { Table: class {}, model: { Remote: class {} } } },
    },
    osparc: {
      desktop: { credits: {} },
      product: { Utils: { getStudyAlias: () => "Study" } },
    },
  });
  for (const file of ["UsageTable.js", "UsageTableModel.js"]) {
    const source = path.join(__dirname, "../source/class/osparc/desktop/credits", file);
    vm.runInContext(fs.readFileSync(source, "utf8"), context);
  }
  const table = definitions["osparc.desktop.credits.UsageTable"];
  const modelDefinition = definitions["osparc.desktop.credits.UsageTableModel"];
  context.osparc.desktop.credits.UsageTable = table.statics;
  const model = {
    ...modelDefinition.members,
    base() {},
    setColumns(_labels, ids) { this.ids = ids; },
    setWalletId() {},
    setSortColumnIndexWithoutSortingData() {},
    setSortAscendingWithoutSortingData() {},
    setColumnSortable(index, sortable) { this.sortable[index] = sortable; },
    setOrderBy(orderBy) { this.orderBy = orderBy; },
    self: () => modelDefinition.statics,
    sortable: {},
  };
  modelDefinition.construct.call(model, null);

  assert.equal(model.sortable[model.ids.indexOf("tags")], false);
  assert.notEqual(model.sortable[model.ids.indexOf("user")], false);
  assert.equal(model.sortable[model.ids.indexOf("duration")], false);
  model.sortByColumn(model.ids.indexOf("user"), true);
  assert.equal(model.orderBy.field, "user_email");
  assert.equal(model.orderBy.direction, "asc");
});
