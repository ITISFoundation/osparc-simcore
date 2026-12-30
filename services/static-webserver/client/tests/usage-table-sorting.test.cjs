const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const SORT_ICONS = {
  "table-ascending": "arrow-up.svg",
  "table-descending": "arrow-down.svg",
  "table-sortable": "swap-vert.svg",
};

function createHarness() {
  const definitions = {};
  const context = vm.createContext({
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      locale: { Manager: { tr: value => value } },
      ui: {
        table: {
          Table: class {},
          columnmodel: { Basic: {} },
          headerrenderer: { Default: class { updateHeaderCell() {} } },
          model: { Remote: class {} },
        },
      },
    },
    osparc: {
      desktop: { credits: {} },
      product: { Utils: { getStudyAlias: () => "Study" } },
      theme: { common: { Image: { URLS: SORT_ICONS } } },
      ui: { table: { headerrenderer: {} } },
    },
  });
  const sources = [
    "desktop/credits/UsageTable.js",
    "desktop/credits/UsageTableModel.js",
    "ui/table/headerrenderer/SortableHeader.js",
  ];
  for (const file of sources) {
    const source = path.join(__dirname, "../source/class/osparc", file);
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

  const rendererDefinition = definitions["osparc.ui.table.headerrenderer.SortableHeader"];
  // qx.Class.define registers the class in its namespace; mimic that so the
  // class can refer to itself by name
  context.osparc.ui.table.headerrenderer.SortableHeader = rendererDefinition;
  const renderer = { ...rendererDefinition.members, base() {} };

  return { context, model, renderer, rendererDefinition };
}

test("SortableHeader replaces the framework default header renderer when registered as default", () => {
  const { context, rendererDefinition } = createHarness();

  rendererDefinition.statics.registerAsDefault();
  assert.equal(context.qx.ui.table.columnmodel.Basic.DEFAULT_HEADER_RENDERER, rendererDefinition);
});

test("Usage table disables tag sorting and preserves user sorting when initialized", () => {
  const { model } = createHarness();

  assert.equal(model.sortable[model.ids.indexOf("tags")], false);
  assert.notEqual(model.sortable[model.ids.indexOf("user")], false);
  assert.equal(model.sortable[model.ids.indexOf("duration")], false);
  model.sortByColumn(model.ids.indexOf("user"), true);
  assert.equal(model.orderBy.field, "user_email");
  assert.equal(model.orderBy.direction, "asc");
});

function renderHeaderCell({ model, renderer }, columnId, { sorted = false, ascending = true } = {}) {
  const col = model.ids.indexOf(columnId);
  const cellWidget = {
    icon: "stale",
    setSortIcon(source) { this.icon = source; },
    resetSortIcon() { this.icon = undefined; },
    addState() {},
    removeState() {},
  };
  const cellInfo = {
    col,
    sorted,
    sortedAscending: ascending,
    table: {
      getTableModel: () => ({
        isColumnSortable: index => model.sortable[index] !== false,
      }),
    },
  };
  renderer.updateHeaderCell(cellInfo, cellWidget);
  return cellWidget.icon;
}

test("Usage table header shows the active sort arrow when a sortable column is sorted", () => {
  const harness = createHarness();

  assert.equal(renderHeaderCell(harness, "user", { sorted: true }), SORT_ICONS["table-ascending"]);
  assert.equal(renderHeaderCell(harness, "user", { sorted: true, ascending: false }), SORT_ICONS["table-descending"]);
});

test("Usage table header shows a neutral icon when a sortable column is not sorted", () => {
  const harness = createHarness();

  assert.equal(renderHeaderCell(harness, "project"), SORT_ICONS["table-sortable"]);
});

test("Usage table header shows no icon when the column is not sortable", () => {
  const harness = createHarness();

  assert.equal(renderHeaderCell(harness, "tags"), undefined);
  assert.equal(renderHeaderCell(harness, "duration"), undefined);
});
