/*
 * oSPARC - The SIMCORE frontend - https://osparc.io
 * Copyright: 2026 IT'IS Foundation - https://itis.swiss
 * License: MIT - https://opensource.org/licenses/MIT
 * Authors: Odei Maiz (odeimaiz)
 */

/**
 * Header cells of sortable columns show an arrow when holding the current
 * sort order and a neutral icon otherwise. Unsortable columns show none.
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

  members: {
    // overridden
    updateHeaderCell(cellInfo, cellWidget) {
      this.base(arguments, cellInfo, cellWidget);
      const URLS = osparc.theme.common.Image.URLS;
      const sortable = cellInfo.table.getTableModel().isColumnSortable(cellInfo.col);
      if (!sortable) {
        cellWidget.resetSortIcon();
      } else if (cellInfo.sorted) {
        cellWidget.setSortIcon(URLS[cellInfo.sortedAscending ? "table-ascending" : "table-descending"]);
      } else {
        cellWidget.setSortIcon(URLS["table-sortable"]);
      }
    }
  }
});
