/* global require, __dirname */
/* eslint no-underscore-dangle: ["error", { "allow": ["_loadRowData", "_onRowDataLoaded", "_rowCount"] }] */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

/**
 * Loads the usage table classes without a browser.
 * @param {Array<Object>} rows Raw rows returned by the resource usages endpoint.
 */
function loadUsageRows(rows) {
  const definitions = {};
  const context = vm.createContext({
    console,
    Promise,
    Math,
    Date,
    JSON,
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      locale: { Manager: { tr: value => value } },
      lang: { String: { firstUp: value => value } },
      ui: { table: { Table: class {}, model: { Remote: class {} } } },
    },
    osparc: {
      product: { Utils: { getStudyAlias: () => "Study" } },
      data: {
        Resources: {
          fetch: () => Promise.resolve(rows),
        },
      },
      desktop: { credits: {} },
      utils: {
        Utils: {
          formatDateAndTime: () => "start",
          formatMsToHHMMSS: () => "00:00:00",
        },
      },
    },
  });
  for (const file of ["desktop/credits/UsageTable.js", "desktop/credits/UsageTableModel.js"]) {
    const sourcePath = path.join(__dirname, "../source/class/osparc", file);
    vm.runInContext(fs.readFileSync(sourcePath, "utf8"), context);
  }
  context.osparc.desktop.credits.UsageTable = definitions["osparc.desktop.credits.UsageTable"].statics;
  const model = definitions["osparc.desktop.credits.UsageTableModel"];
  const usageCols = context.osparc.desktop.credits.UsageTable.COLS;

  /** @returns {Promise<Object>} Mapped value of the requested column for the first row. */
  function fetchMappedRows() {
    return new Promise((resolve, reject) => {
      const self = {
        base() {},
        set() {},
        getWalletId: () => null,
        getFilters: () => null,
        getOrderBy: () => ({ field: "started_at", direction: "desc" }),
        setIsFetching() {},
        _rowCount: 1,
        _onRowDataLoaded: data => (data === null ? reject(Error("row load failed")) : resolve(data)),
      };
      self.self = () => ({
        SERVER_MAX_LIMIT: model.statics.SERVER_MAX_LIMIT,
      });
      model.members._loadRowData.call(self, 0, 0);
    });
  }

  return { usageCols, fetchMappedRows };
}

const RAW_RUN = {
  service_key: "simcore/services/comp/itis/s4l-layer",
  service_version: "6.1.0",
  started_at: "2026-12-14T10:00:00Z",
  stopped_at: "2026-12-14T10:05:00Z",
  service_run_status: "success",
  credit_cost: null,
  user_email: "student.example.com",
  project_id: "0d4f2b9e-0f1a-4a44-b8bb-1d0e4f5a6b7c",
  project_name: "Sim4Life-6.1.0",
  root_parent_project_id: "0d4f2b9e-0f1a-4a44-b8bb-1d0e4f5a6b7c",
  root_parent_project_name: "Sim4Life-6.1.0",
  node_id: "0f619e3f-6df4-4a7e-9dd0-3ca4b9dc0b70",
  node_name: "sim4life",
  project_tags: [],
  project_display_name: "Sim4Life-6.1.0",
  job_name: null,
  group_name: null,
};

test("usage table shows the displayed name the server computed for the run", async () => {
  const { usageCols, fetchMappedRows } = loadUsageRows([{ ...RAW_RUN, project_display_name: "spinal cord model" }]);
  const [row] = await fetchMappedRows();
  assert.equal(row[usageCols.PROJECT.id], "spinal cord model");
});

test("usage table shows the parent study name of runs without a job name", async () => {
  const { usageCols, fetchMappedRows } = loadUsageRows([RAW_RUN]);
  const [row] = await fetchMappedRows();
  assert.equal(row[usageCols.PROJECT.id], "Sim4Life-6.1.0");
});

test("usage table shows the group name of the run", async () => {
  const { usageCols, fetchMappedRows } = loadUsageRows([{ ...RAW_RUN, group_name: "batch 12" }]);
  const [row] = await fetchMappedRows();
  assert.equal(row[usageCols.GROUP.id], "batch 12");
});

test("usage table leaves the group cell empty when the run has no group name", async () => {
  const { usageCols, fetchMappedRows } = loadUsageRows([RAW_RUN]);
  const [row] = await fetchMappedRows();
  assert.equal(row[usageCols.GROUP.id], "");
});
