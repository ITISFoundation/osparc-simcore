/*
 * oSPARC - The SIMCORE frontend - https://osparc.io
 * Copyright: 2026 IT'IS Foundation - https://itis.swiss
 * License: MIT - https://opensource.org/licenses/MIT
 * Authors: Odei Maiz (odeimaiz)
 */

/**
 * Header cells of sortable columns show an arrow while holding the current
 * sort order and a neutral icon while hovered. Unsortable columns show none.
 */
qx.Class.define("osparc.ui.table.headerrenderer.SortableHeader", {
  extend: qx.ui.table.headerrenderer.Default,

  statics: {
    /**
     * Makes Qooxdoo create this renderer (instead of its own default) for
     * every table column that does not set a header renderer explicitly.
     * Call once at startup, before any table is built.
     */
    registerAsDefault: function() {
      qx.ui.table.columnmodel.Basic.DEFAULT_HEADER_RENDERER = osparc.ui.table.headerrenderer.SortableHeader;
    }
  },

  construct: function() {
    this.base(arguments);
    this.__cells = new WeakMap();
  },

  members: {
    // overridden
    updateHeaderCell(cellInfo, cellWidget) {
      this.base(arguments, cellInfo, cellWidget);
      const tableModel = cellInfo.table.getTableModel();
      if (!tableModel || typeof tableModel.isColumnSortable !== "function") {
        return;
      }
      let info = this.__cells.get(cellWidget);
      if (!info) {
        info = { hoverBound: false };
        this.__cells.set(cellWidget, info);
      }
      info.sortable = tableModel.isColumnSortable(cellInfo.col);
      info.sorted = cellInfo.sorted;
      info.sortedAscending = cellInfo.sortedAscending;
      if (!info.hoverBound) {
        info.hoverBound = true;
        cellWidget.addListener("pointerover", () => this.__updateSortIcon(cellWidget, true), this);
        cellWidget.addListener("pointerout", () => this.__updateSortIcon(cellWidget, false), this);
      }
      this.__updateSortIcon(cellWidget, false);
    },

    __updateSortIcon(cellWidget, hovered) {
      const info = this.__cells.get(cellWidget);
      const URLS = osparc.theme.common.Image.URLS;
      if (!info.sortable) {
        cellWidget.resetSortIcon();
      } else if (info.sorted) {
        cellWidget.setSortIcon(URLS[info.sortedAscending ? "table-ascending" : "table-descending"]);
      } else if (hovered) {
        cellWidget.setSortIcon(URLS["table-sortable"]);
      } else {
        cellWidget.resetSortIcon();
      }
    }
  }
});
