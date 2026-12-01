/*
 * oSPARC - The SIMCORE frontend - https://osparc.io
 * Copyright: 2020 IT'IS Foundation - https://itis.swiss
 * License: MIT - https://opensource.org/licenses/MIT
 * Authors: Ignacio Pascual (ignapas)
 */

/**
 * Preferences page for managing the user's tags.
 */
qx.Class.define("osparc.desktop.preferences.pages.TagsPage", {
  extend: qx.ui.core.Widget,

  construct: function() {
    this.base(arguments);

    this._setLayout(new qx.ui.layout.VBox(15));

    const studiesLabel = osparc.product.Utils.getStudyAlias({plural: true});
    const studyLabel = osparc.product.Utils.getStudyAlias();
    const msg = this.tr("Tags help you organize the %1 in the Dashboard by categorizing topics, making it easier to search and filter. Once the tags are created, they can be assigned to the %2 via 'More options...' on the %2 cards.", studiesLabel, studyLabel);
    const intro = new qx.ui.basic.Label(msg).set({
      font: "text-13",
      rich: true,
      wrap: true
    });
    this._add(intro);

    this.__renderLayout();
  },

  members: {
    __tagsContainer: null,
    __defaultTagCheckboxes: null,
    __restoringDefaultTagSelection: false,
    __defaultTagSaving: false,
    __defaultColumnWidth: 0,
    __actionsHeader: null,

    __renderLayout: async function() {
      // Tags
      this.__tagsContainer = new qx.ui.container.Composite(new qx.ui.layout.VBox(2));
      this.__tagsContainer.set({
        paddingLeft: 10
      });
      this.__defaultTagCheckboxes = [];

      const header = new qx.ui.container.Composite(new qx.ui.layout.HBox(5)).set({
        paddingLeft: 15
      });
      header.add(new qx.ui.basic.Label(this.tr("Name")).set({
        width: osparc.form.tag.TagItem.NAME_COLUMN_WIDTH
      }));
      header.add(new qx.ui.basic.Label(this.tr("Description")).set({
        allowGrowX: true
      }), {
        flex: 1
      });
      this.__actionsHeader = new qx.ui.basic.Label(this.tr("Actions")).set({
        textAlign: "center"
      });
      header.add(this.__actionsHeader);
      const defaultLabel = new qx.ui.basic.Label(this.tr("Default")).set({
        textAlign: "center",
        toolTipText: this.tr("Selected tags are automatically added to new %1.", osparc.product.Utils.getStudyAlias({plural: true}))
      });
      this.__defaultColumnWidth = defaultLabel.getSizeHint().width;
      defaultLabel.setWidth(this.__defaultColumnWidth);
      header.add(defaultLabel);

      const tagContainerScroll = new qx.ui.container.Scroll(this.__tagsContainer);
      const pane = tagContainerScroll.getChildControl("pane");
      const alignHeader = () => {
        const scrollSize = tagContainerScroll.getInnerSize();
        const paneSize = pane.getInnerSize();
        if (scrollSize && paneSize) {
          header.setMarginRight(Math.max(0, scrollSize.width - paneSize.width));
        }
      };
      pane.addListener("resize", alignHeader);
      tagContainerScroll.addListener("resize", alignHeader);
      const listArea = new qx.ui.container.Composite(new qx.ui.layout.VBox(2));
      listArea.add(header);
      listArea.add(tagContainerScroll, {
        flex: 1
      });
      this._add(listArea, {
        flex: 1
      });

      const tagsStore = osparc.store.Tags.getInstance();
      let tags;
      try {
        await tagsStore.fetchTags();
        tags = tagsStore.getTags();
      } catch (err) {
        console.error("Failed to load tags for the tags preferences page", err);
        return;
      }
      for (const tag of tags) {
        await tagsStore.fetchAccessRights(tag);
      }
      const sortedTags = Array.from(tags).sort((a, b) =>
        Number(osparc.share.CollaboratorsTag.canIDelete(b.getMyAccessRights())) -
        Number(osparc.share.CollaboratorsTag.canIDelete(a.getMyAccessRights()))
      );
      const tagItems = sortedTags.map(tag => {
        const tagItem = new osparc.form.tag.TagItem().set({
          tag
        });
        tagItem.getChildControl("tag").set({
          font: "text-12"
        });
        return tagItem;
      });
      tagItems.forEach(tagItem => {
        this.__addTagItem(tagItem);
      });

      if (osparc.data.Permissions.getInstance().canDo("user.tag")) {
        const addTagButton = new qx.ui.form.Button().set({
          appearance: "strong-button",
          label: this.tr("New Tag"),
          icon: "@FontAwesomeSolid/plus/14"
        });
        osparc.utils.Utils.setIdToWidget(addTagButton, "addTagBtn");
        addTagButton.addListener("execute", () => {
          const newItem = new osparc.form.tag.TagItem().set({
            mode: osparc.form.tag.TagItem.modes.EDIT
          });
          this.__addTagItem(newItem);

          // scroll down
          const height = tagContainerScroll.getSizeHint().height;
          tagContainerScroll.scrollToY(height);
        });

        const buttonContainer = new qx.ui.container.Composite(new qx.ui.layout.HBox().set({
          alignX: "center"
        }));
        buttonContainer.add(addTagButton);
        this._add(buttonContainer);
      }
    },

    __addTagItem: function(tagItem) {
      const preferences = osparc.Preferences.getInstance();
      const tagId = tagItem.isPropertyInitialized("id") ? tagItem.getId() : null;
      const defaultTagCheckbox = new qx.ui.form.ToggleButton().set({
        width: this.__defaultColumnWidth,
        appearance: "form-button-transparent",
        alignY: "middle",
        center: true,
        value: tagId !== null && preferences.getDefaultStudyTagIds().includes(tagId),
        enabled: tagId !== null && !this.__defaultTagSaving,
        toolTipText: this.tr("Automatically add this tag to new studies")
      });
      this.__updateDefaultTagIcon(defaultTagCheckbox);
      const checkboxData = {
        checkbox: defaultTagCheckbox,
        tagId,
        tagItem,
      };
      this.__defaultTagCheckboxes.push(checkboxData);

      const row = new qx.ui.container.Composite(new qx.ui.layout.HBox(5));
      row.add(tagItem, {
        flex: 1
      });
      row.add(defaultTagCheckbox);
      this.__tagsContainer.add(row);

      const alignActionsHeader = () => {
        const actions = tagItem.getActions();
        if (actions) {
          const updateHeader = width => {
            this.__actionsHeader.setWidth(width);
            const spacing = this.__actionsHeader.getLayoutParent().getLayout().getSpacing();
            this.__actionsHeader.setMarginRight(tagItem.getInsets().right + spacing);
          };
          updateHeader(actions.getSizeHint().width);
          actions.addListener("resize", e => updateHeader(e.getData().width));
        }
      };
      alignActionsHeader();
      tagItem.addListener("changeMode", alignActionsHeader);
      const attachDefaultTagListener = () => {
        if (checkboxData.tagId === null && tagItem.isPropertyInitialized("id")) {
          checkboxData.tagId = tagItem.getId();
          defaultTagCheckbox.setValue(preferences.getDefaultStudyTagIds().includes(checkboxData.tagId));
          this.__updateDefaultTagIcon(defaultTagCheckbox);
          defaultTagCheckbox.setEnabled(!this.__defaultTagSaving);
          if (osparc.share.CollaboratorsTag.canIDelete(tagItem.getMyAccessRights())) {
            const firstShared = this.__defaultTagCheckboxes.findIndex(item =>
              item.tagItem.isPropertyInitialized("id") &&
              !osparc.share.CollaboratorsTag.canIDelete(item.tagItem.getMyAccessRights())
            );
            if (firstShared !== -1) {
              this.__tagsContainer.remove(row);
              this.__tagsContainer.addAt(row, firstShared);
              this.__defaultTagCheckboxes.splice(this.__defaultTagCheckboxes.indexOf(checkboxData), 1);
              this.__defaultTagCheckboxes.splice(firstShared, 0, checkboxData);
            }
          }
        }
        if (checkboxData.tagId !== null && !checkboxData.listenerAttached) {
          defaultTagCheckbox.addListener("changeValue", () => {
            this.__updateDefaultTagIcon(defaultTagCheckbox);
            if (!this.__restoringDefaultTagSelection) {
              this.__saveDefaultStudyTags();
            }
          });
          checkboxData.listenerAttached = true;
        }
      };
      attachDefaultTagListener();
      tagItem.addListener("tagSaved", attachDefaultTagListener, this);
      tagItem.addListener("cancelNewTag", () => {
        this.__tagsContainer.remove(row);
        this.__defaultTagCheckboxes = this.__defaultTagCheckboxes.filter(item => item !== checkboxData);
      }, this);
      tagItem.addListener("deleteTag", () => {
        this.__tagsContainer.remove(row);
        this.__defaultTagCheckboxes = this.__defaultTagCheckboxes.filter(item => item !== checkboxData);
      }, this);
    },

    __updateDefaultTagIcon: function(button) {
      const selected = button.getValue();
      button.setIcon(selected ? "@FontAwesomeSolid/check-circle/16" : "@FontAwesomeSolid/circle/16");
      button.getChildControl("icon").setTextColor(selected ? "strong-main" : "text");
    },

    __saveDefaultStudyTags: function() {
      const preferences = osparc.Preferences.getInstance();
      const oldTagIds = Array.from(preferences.getDefaultStudyTagIds());
      const newTagIds = this.__defaultTagCheckboxes
        .filter(item => item.tagId !== null && item.checkbox.getValue())
        .map(item => item.tagId);
      if (newTagIds.length === oldTagIds.length && newTagIds.every(tagId => oldTagIds.includes(tagId))) {
        return;
      }

      this.__defaultTagSaving = true;
      this.__defaultTagCheckboxes.forEach(item => item.checkbox.setEnabled(false));
      osparc.Preferences.patchPreference("defaultStudyTagIds", newTagIds)
        .then(() => preferences.setDefaultStudyTagIds(newTagIds))
        .catch(err => {
          osparc.FlashMessenger.logError(err);
          if (!this.isDisposed()) {
            this.__restoringDefaultTagSelection = true;
            this.__defaultTagCheckboxes.forEach(item => {
              if (item.tagId !== null) {
                item.checkbox.setValue(oldTagIds.includes(item.tagId));
              }
            });
            this.__restoringDefaultTagSelection = false;
          }
        })
        .finally(() => {
          this.__defaultTagSaving = false;
          if (!this.isDisposed()) {
            this.__defaultTagCheckboxes.forEach(item => item.checkbox.setEnabled(item.tagId !== null));
          }
        });
    }
  }
});
