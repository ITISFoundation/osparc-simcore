const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const flush = () => new Promise(resolve => setImmediate(resolve));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

function setup(tags = [], initiallySelected = [], patchPreference = () => Promise.resolve(), canManageTags = true) {
  let definition;
  const controls = [];
  const selectedTagIds = Array.from(initiallySelected);
  const errors = [];
  let fetchCount = 0;

  class Control {
    constructor(label = "") {
      this.label = label;
      this.children = [];
      this.listeners = {};
      controls.push(this);
    }

    set(properties) { Object.assign(this, properties); return this; }
    add(child, options) { this.children.push({ child, options }); }
    addAt(child, index) { this.children.splice(index, 0, { child }); }
    remove(child) { this.children.splice(this.children.findIndex(item => item.child === child), 1); }
    addListener(event, callback) { this.listeners[event] = callback; }
    getValue() { return this.value; }
    setValue(value) { assert.notEqual(this.disposed, true); this.value = value; this.listeners.changeValue?.(); }
    getSizeHint() { return { height: this.children.length * 24, width: 120 }; }
    setEnabled(value) { assert.notEqual(this.disposed, true); this.enabled = value; }
    setWidth(value) { this.width = value; }
    setMarginRight(value) { this.marginRight = value; }
    getLayoutParent() { return { getLayout: () => ({ getSpacing: () => 5 }) }; }
    setIcon(value) { this.icon = value; }
    setTextColor(value) { this.textColor = value; }
    isDisposed() { return false; }
  }

  class ToggleButton extends Control {
    constructor() {
      super();
      this.iconControl = new Control();
    }

    getChildControl() { return this.iconControl; }
  }

  class TagItem extends Control {
    constructor() {
      super();
      this.actions = new Control();
      this.actions.getSizeHint = () => ({ width: 85 });
    }

    set(properties) {
      Object.assign(this, properties);
      if (properties.tag) {
        this.id = properties.tag.getTagId();
        this.idInitialized = true;
      }
      return this;
    }

    getChildControl(id) { return id === "actions" ? this.actions : new Control(); }
    getActions() { return this.mode === TagItem.modes.EDIT ? null : this.actions; }
    getInsets() { return { right: 5 }; }
    isPropertyInitialized(property) { return property === "id" && this.idInitialized; }
    getId() { return this.id; }
    getMyAccessRights() { return this.tag ? this.tag.getMyAccessRights() : this.myAccessRights; }
  }
  TagItem.NAME_COLUMN_WIDTH = 220;
  TagItem.modes = { EDIT: "edit", DISPLAY: "display" };

  const preferences = {
    getDefaultStudyTagIds: () => selectedTagIds,
    setDefaultStudyTagIds: ids => {
      selectedTagIds.splice(0, selectedTagIds.length, ...ids);
    },
  };
  const tagStore = {
    getTags: () => tags,
    fetchTags: () => {
      fetchCount++;
      return Promise.resolve(tags);
    },
    fetchAccessRights: () => Promise.resolve(),
  };
  const context = vm.createContext({
    qx: {
      Class: { define: (_name, value) => { definition = value; } },
      ui: {
        core: { Widget: Control, Spacer: Control },
        container: {
          Composite: Control,
          Scroll: class extends Control {
            constructor(content) {
              super();
              this.add(content);
              this.pane = new Control();
              this.pane.getInnerSize = () => ({ width: 580 });
            }
            scrollToY() {}
            getChildControl() { return this.pane; }
            getInnerSize() { return { width: 600 }; }
          },
        },
        form: { Button: Control, CheckBox: Control, ToggleButton },
        layout: { HBox: Control, VBox: Control },
        basic: { Label: Control },
      },
    },
    osparc: {
      form: { tag: { TagItem } },
      product: { Utils: { getStudyAlias: () => "study" } },
      store: { Tags: { getInstance: () => tagStore } },
      share: { CollaboratorsTag: { canIDelete: rights => rights.delete } },
      Preferences: {
        getInstance: () => preferences,
        patchPreference,
      },
      FlashMessenger: { logError: error => errors.push(error) },
      data: { Permissions: { getInstance: () => ({ canDo: () => canManageTags }) } },
      utils: { Utils: { setIdToWidget() {} } },
    },
  });
  const file = path.join(__dirname, "../source/class/osparc/desktop/preferences/pages/TagsPage.js");
  vm.runInContext(fs.readFileSync(file, "utf8"), context);

  const page = Object.assign({}, definition.members, {
    children: [],
    base() {},
    _setLayout() {},
    _add(child) { this.children.push(child); },
    tr: (text, value) => value ? text.replace("%1", value) : text,
    isDisposed() { return !!this.disposed; },
  });
  definition.construct.call(page);
  return { page, controls, selectedTagIds, errors, getFetchCount: () => fetchCount };
}

function tag(id, name, rights = { read: true, write: true, delete: true }) {
  return { getTagId: () => id, getName: () => name, getMyAccessRights: () => rights };
}

for (const canManageTags of [false, true]) {
  test(`My Account ${canManageTags ? "shows" : "hides"} Tags when tag management is ${canManageTags ? "allowed" : "denied"}`, () => {
    let definition;
    const context = vm.createContext({
      qx: { Class: { define: (_name, value) => { definition = value; } } },
      osparc: {
        ui: { window: { TabbedView: class {} } },
        desktop: { account: {} },
        store: { StaticInfo: { isBillableProduct: () => true } },
        data: { Permissions: { getInstance: () => ({ canDo: () => canManageTags }) } },
        product: { Utils: { showPreferencesTokens: () => false } },
      },
    });
    const file = path.join(__dirname, "../source/class/osparc/desktop/account/MyAccount.js");
    vm.runInContext(fs.readFileSync(file, "utf8"), context);
    context.osparc.desktop.account.MyAccount = {
      ...definition.statics,
      createMiniProfileView: () => ({ set() { return this; } }),
    };
    let tagsPageAdded = false;
    const account = Object.assign({}, definition.members, {
      base() {},
      addWidgetToTabs() {},
      __addProfilePage() {},
      __addGeneralSettings() {},
      __addConfirmationSettings() {},
      __addTagsPage() { tagsPageAdded = true; },
    });

    definition.construct.call(account);

    assert.equal(tagsPageAdded, canManageTags);
  });
}

test("Tags page places its header outside the scrolling list when tags are displayed", async () => {
  const { page, controls, getFetchCount } = setup([tag(1, "First"), tag(2, "Second")], [2]);
  await flush();

  const header = controls.find(control => control.label === "Default");
  assert.ok(header);
  const listArea = page.children.find(child => child.children.some(item => item.child.pane));
  assert.ok(listArea);
  const scroll = listArea.children.find(item => item.child.pane).child;
  assert.equal(listArea.children[0].child.children.some(item => item.child === header), true);
  assert.equal(scroll.children[0].child.children.some(item => item.child === header), false);
  const headings = listArea.children[0].child.children.map(item => item.child);
  assert.deepEqual(headings.map(item => item.label), ["Name", "Description", "Actions", "Default"]);
  assert.equal(headings[1].allowGrowX, true);
  assert.equal(header.toolTipText, "Selected tags are automatically added to new study.");
  scroll.pane.listeners.resize();
  assert.equal(listArea.children[0].child.marginRight, 20);
  scroll.pane.getInnerSize = () => ({ width: 600 });
  scroll.listeners.resize();
  assert.equal(listArea.children[0].child.marginRight, 0);
  assert.notEqual(listArea.children[0].child.allowGrowX, false);
  assert.equal(header.width, page.__defaultTagCheckboxes[0].checkbox.width);
  const row = page.__tagsContainer.children[0].child;
  assert.equal(headings[2].width, 85);
  row.children[0].child.actions.listeners.resize({ getData: () => ({ width: 96 }) });
  assert.equal(headings[2].width, 96);
  assert.equal(headings[2].marginRight, 10);
  assert.equal(row.children[1].child.center, true);
  assert.equal(controls.some(control => control.label === "Choose default study tags in Settings"), false);
  assert.equal(getFetchCount(), 1);
  assert.deepEqual(Array.from(page.__defaultTagCheckboxes, item => item.checkbox.getValue()), [false, true]);
});

test("Tags page lists owner-role tags first when tags have mixed permissions", async () => {
  const tags = [
    tag(1, "Shared viewer", { read: true, write: false, delete: false }),
    tag(2, "Owned first"),
    tag(3, "Shared editor", { read: true, write: true, delete: false }),
    tag(4, "Owned second"),
  ];
  const { page } = setup(tags);
  await flush();

  assert.deepEqual(Array.from(page.__defaultTagCheckboxes, item => item.tagId), [2, 4, 1, 3]);
  assert.deepEqual(Array.from(page.__tagsContainer.children, row => row.child.children[0].child.getId()), [2, 4, 1, 3]);
  assert.deepEqual(tags.map(item => item.getTagId()), [1, 2, 3, 4]);
});

test("Tags page updates circled selection icons when a default is toggled", async () => {
  const { page } = setup([tag(1, "First"), tag(2, "Second")], [2]);
  await flush();
  const [first, second] = page.__defaultTagCheckboxes.map(item => item.checkbox);

  assert.equal(first.icon, "@FontAwesomeSolid/circle/16");
  assert.equal(first.iconControl.textColor, "text");
  assert.equal(second.icon, "@FontAwesomeSolid/check-circle/16");
  assert.equal(second.iconControl.textColor, "strong-main");
  first.setValue(true);
  await flush();
  assert.equal(first.icon, "@FontAwesomeSolid/check-circle/16");
  assert.equal(first.iconControl.textColor, "strong-main");
});

test("Tags page keeps default selection available when the user cannot manage tags", async () => {
  const patches = [];
  const { page, controls } = setup([tag(1, "First")], [], (_key, ids) => {
    patches.push(Array.from(ids));
    return Promise.resolve();
  }, false);
  await flush();

  assert.equal(page.__defaultTagCheckboxes.length, 1);
  assert.equal(controls.some(control => control.label === "New Tag"), false);
  page.__defaultTagCheckboxes[0].checkbox.setValue(true);
  await flush();
  assert.deepEqual(patches, [[1]]);
});

test("Tags page saves changed selections when a default checkbox is toggled", async () => {
  const patches = [];
  const { page, selectedTagIds } = setup(
    [tag(1, "First"), tag(2, "Second")],
    [1],
    (key, ids) => {
      assert.equal(key, "defaultStudyTagIds");
      patches.push(Array.from(ids));
      return Promise.resolve();
    }
  );
  await flush();

  page.__defaultTagCheckboxes[1].checkbox.setValue(true);
  await flush();

  assert.deepEqual(patches, [[1, 2]]);
  assert.deepEqual(selectedTagIds, [1, 2]);

  page.__defaultTagCheckboxes[0].checkbox.setValue(false);
  await flush();
  assert.deepEqual(patches, [[1, 2], [2]]);
  assert.deepEqual(selectedTagIds, [2]);
});

for (const outcome of ["success", "failure"]) {
  test(`Tags page re-enables default selection when a pending save ends in ${outcome}`, async () => {
    const save = deferred();
    const { page, selectedTagIds, errors } = setup([tag(1, "First"), tag(2, "Second")], [1], () => save.promise);
    await flush();
    const checkboxes = page.__defaultTagCheckboxes.map(item => item.checkbox);

    checkboxes[1].setValue(true);
    assert.deepEqual(Array.from(checkboxes, checkbox => checkbox.enabled), [false, false]);
    assert.deepEqual(selectedTagIds, [1]);

    if (outcome === "success") {
      save.resolve();
    } else {
      save.reject(new Error("save failed"));
    }
    await flush();

    assert.deepEqual(Array.from(checkboxes, checkbox => checkbox.enabled), [true, true]);
    assert.deepEqual(selectedTagIds, outcome === "success" ? [1, 2] : [1]);
    assert.deepEqual(Array.from(checkboxes, checkbox => checkbox.value), [true, outcome === "success"]);
    assert.equal(errors.length, outcome === "failure" ? 1 : 0);
  });

  test(`Tags page leaves disposed controls untouched when a pending save ends in ${outcome}`, async () => {
    const save = deferred();
    const { page, selectedTagIds, errors } = setup([tag(1, "First")], [], () => save.promise);
    await flush();
    const checkbox = page.__defaultTagCheckboxes[0].checkbox;
    checkbox.setValue(true);
    page.disposed = true;
    checkbox.disposed = true;

    if (outcome === "success") {
      save.resolve();
    } else {
      save.reject(new Error("save failed"));
    }
    await flush();

    assert.deepEqual(selectedTagIds, outcome === "success" ? [1] : []);
    assert.equal(errors.length, outcome === "failure" ? 1 : 0);
    assert.equal(checkbox.enabled, false);
  });
}

test("Tags page restores selections when saving a default preference fails", async () => {
  const patches = [];
  const { page, selectedTagIds, errors } = setup(
    [tag(1, "First"), tag(2, "Second")],
    [1],
    (_key, ids) => {
      patches.push(Array.from(ids));
      return Promise.reject(new Error("save failed"));
    }
  );
  await flush();

  page.__defaultTagCheckboxes[1].checkbox.setValue(true);
  await flush();

  assert.deepEqual(patches, [[1, 2]]);
  assert.deepEqual(selectedTagIds, [1]);
  assert.deepEqual(Array.from(page.__defaultTagCheckboxes, item => item.checkbox.getValue()), [true, false]);
  assert.equal(page.__defaultTagCheckboxes[1].checkbox.icon, "@FontAwesomeSolid/circle/16");
  assert.equal(errors.length, 1);
});

test("Tags page excludes deleted and cancelled tags when saving defaults", async () => {
  const patches = [];
  const { page, controls, selectedTagIds } = setup([tag(1, "First"), tag(2, "Second")], [1], (_key, ids) => {
    patches.push(Array.from(ids));
    return Promise.resolve();
  });
  await flush();

  const firstItem = page.__tagsContainer.children[0].child.children[0].child;
  firstItem.listeners.deleteTag();
  controls.find(control => control.label === "New Tag").listeners.execute();
  const newItem = page.__tagsContainer.children[1].child.children[0].child;
  newItem.listeners.cancelNewTag();

  assert.equal(page.__tagsContainer.children.length, 1);
  assert.deepEqual(Array.from(page.__defaultTagCheckboxes, item => item.tagId), [2]);
  page.__defaultTagCheckboxes[0].checkbox.setValue(true);
  await flush();
  assert.deepEqual(patches, [[2]]);
  assert.deepEqual(selectedTagIds, [2]);
});

test("Tags page enables default selection when a new tag is saved", async () => {
  const patches = [];
  const { page } = setup([], [], (_key, ids) => {
    patches.push(Array.from(ids));
    return Promise.resolve();
  });
  await flush();

  const addButton = page.children
    .map(child => child.children)
    .flat()
    .map(item => item.child)
    .find(child => child.label === "New Tag");
  addButton.listeners.execute();
  const item = page.__defaultTagCheckboxes[0];
  assert.equal(item.checkbox.enabled, false);

  const row = page.__tagsContainer.children[0].child;
  const tagItem = row.children[0].child;
  tagItem.id = 3;
  tagItem.idInitialized = true;
  tagItem.myAccessRights = { read: true, write: true, delete: true };
  tagItem.listeners.tagSaved();

  assert.equal(item.tagId, 3);
  assert.equal(item.checkbox.enabled, true);
  assert.equal(page.__actionsHeader.width, undefined);
  tagItem.mode = "display";
  tagItem.listeners.changeMode();
  assert.equal(page.__actionsHeader.width, tagItem.actions.getSizeHint().width);
  item.checkbox.setValue(true);
  await flush();
  assert.deepEqual(patches, [[3]]);
});

test("Tags page moves a newly saved owner-role tag ahead of shared tags", async () => {
  const { page } = setup([tag(1, "Shared", { read: true, write: false, delete: false })]);
  await flush();
  const addButton = page.children
    .map(child => child.children)
    .flat()
    .map(item => item.child)
    .find(child => child.label === "New Tag");
  addButton.listeners.execute();
  const row = page.__tagsContainer.children[1].child;
  const tagItem = row.children[0].child;
  tagItem.id = 2;
  tagItem.idInitialized = true;
  tagItem.myAccessRights = { read: true, write: true, delete: true };

  tagItem.listeners.tagSaved();

  assert.equal(page.__tagsContainer.children[0].child, row);
  assert.deepEqual(Array.from(page.__defaultTagCheckboxes, item => item.tagId), [2, 1]);
});
