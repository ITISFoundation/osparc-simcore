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
  rendererDefinition.construct.call(renderer);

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

function createHeaderCellWidget() {
  const listeners = {};
  return {
    // "themed" stands for the value the appearance provides once the user value is removed
    icon: "stale",
    cursor: "themed",
    setSortIcon(source) { this.icon = source; },
    resetSortIcon() { this.icon = undefined; },
    setCursor(value) { this.cursor = value; },
    resetCursor() { this.cursor = "themed"; },
    addListener(type, callback) { listeners[type] = callback; },
    hover() { listeners.pointerover(); },
    unhover() { listeners.pointerout(); },
    addState() {},
    removeState() {},
  };
}

// the table caches and reuses header cell widgets, so re-rendering passes the same widget
function renderHeaderCell({ model, renderer }, columnId, { sorted = false, ascending = true } = {}, cellWidget) {
  if (cellWidget === undefined) {
    cellWidget = createHeaderCellWidget();
  }
  const cellInfo = {
    col: model.ids.indexOf(columnId),
    sorted,
    sortedAscending: ascending,
    table: {
      getTableModel: () => ({
        isColumnSortable: index => model.sortable[index] !== false,
      }),
    },
  };
  renderer.updateHeaderCell(cellInfo, cellWidget);
  return cellWidget;
}

test("Usage table header shows no neutral icon when a sortable column is not hovered", () => {
  const harness = createHarness();

  assert.equal(renderHeaderCell(harness, "project").icon, undefined);
});

test("Usage table header shows a neutral icon when a sortable column is hovered", () => {
  const harness = createHarness();
  const cell = renderHeaderCell(harness, "project");

  cell.hover();
  assert.equal(cell.icon, SORT_ICONS["table-sortable"]);
  cell.unhover();
  assert.equal(cell.icon, undefined);
});

test("Usage table header keeps the active sort arrow when a sorted column is hovered", () => {
  const harness = createHarness();

  const ascending = renderHeaderCell(harness, "user", { sorted: true });
  assert.equal(ascending.icon, SORT_ICONS["table-ascending"]);
  ascending.hover();
  assert.equal(ascending.icon, SORT_ICONS["table-ascending"]);

  const descending = renderHeaderCell(harness, "user", { sorted: true, ascending: false });
  assert.equal(descending.icon, SORT_ICONS["table-descending"]);
  descending.hover();
  assert.equal(descending.icon, SORT_ICONS["table-descending"]);
});

test("Usage table header shows no icon when an unsortable column is hovered", () => {
  const harness = createHarness();

  const tags = renderHeaderCell(harness, "tags");
  const duration = renderHeaderCell(harness, "duration");
  tags.hover();
  duration.hover();
  assert.equal(tags.icon, undefined);
  assert.equal(duration.icon, undefined);
});

test("Usage table header keeps the arrow when a newly sorted column is re-rendered", () => {
  const harness = createHarness();
  const cell = renderHeaderCell(harness, "user");
  assert.equal(cell.icon, undefined);

  // re-render the same cached widget after sorting happened elsewhere
  cell.hover();
  renderHeaderCell(harness, "user", { sorted: true, ascending: false }, cell);
  assert.equal(cell.icon, SORT_ICONS["table-descending"]);
  cell.unhover();
  assert.equal(cell.icon, SORT_ICONS["table-descending"]);
});

test("Usage table header keeps the neutral icon when a hovered column is re-rendered", () => {
  const harness = createHarness();
  const cell = renderHeaderCell(harness, "project");

  cell.hover();
  renderHeaderCell(harness, "project", {}, cell);
  assert.equal(cell.icon, SORT_ICONS["table-sortable"]);
  cell.unhover();
  assert.equal(cell.icon, undefined);
});

test("Usage table header drops the pointer cursor on unsortable columns", () => {
  const harness = createHarness();

  const project = renderHeaderCell(harness, "project");
  const user = renderHeaderCell(harness, "user");
  assert.equal(project.cursor, "themed");
  assert.equal(user.cursor, "themed");

  const tags = renderHeaderCell(harness, "tags");
  const duration = renderHeaderCell(harness, "duration");
  assert.equal(tags.cursor, "default");
  assert.equal(duration.cursor, "default");

  // a widget reused for a sortable column must get the themed cursor back
  renderHeaderCell(harness, "project", {}, tags);
  assert.equal(tags.cursor, "themed");
});
