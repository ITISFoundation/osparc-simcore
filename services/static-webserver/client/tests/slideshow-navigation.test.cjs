/* global require, __dirname */
/* eslint no-underscore-dangle: ["error", { "allow": ["__applyNode", "__listenToOutputs", "__listenToStatus", "_addIFrame"] }] */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

/** Loads slideshow lifecycle methods with event sources and a controlled clock. */
function createSlideshow() {
  const definitions = {};
  const timers = new Map();
  const messages = [];
  let nextTimerId = 0;
  const context = vm.createContext({
    setTimeout: callback => {
      const id = ++nextTimerId;
      timers.set(id, callback);
      return id;
    },
    clearTimeout: id => timers.delete(id),
    qx: {
      Class: { define: (name, definition) => { definitions[name] = definition; } },
      ui: {
        basic: { Atom: class {} },
        core: { Widget: class {} },
        splitpane: { Pane: class {} },
      },
    },
    osparc: {
      node: { slideshow: { BaseNodeView: class {} } },
      utils: { Utils: { makeButtonBlink() {} } },
      FlashMessenger: { getInstance: () => ({ logAs: message => messages.push(message) }) },
    },
  });
  for (const file of [
    "ui/basic/NodeStatusUI.js", "node/slideshow/BaseNodeView.js", "desktop/SlideshowView.js",
    "node/slideshow/NodeView.js", "desktop/WorkbenchView.js",
  ]) {
    const sourcePath = path.join(__dirname, "../source/class/osparc", file);
    vm.runInContext(fs.readFileSync(sourcePath, "utf8"), context);
  }
  const baseView = definitions["osparc.node.slideshow.BaseNodeView"];
  const statusView = definitions["osparc.ui.basic.NodeStatusUI"];
  context.osparc.desktop = { WorkbenchView: definitions["osparc.desktop.WorkbenchView"].statics };

  /** Provides source-owned listeners and bindings. */
  function createSource() {
    const listeners = new Map();
    const bindings = new Map();
    let nextId = 0;
    return {
      listeners,
      bindings,
      addListener(event, callback) {
        const id = ++nextId;
        listeners.set(id, { event, callback });
        return id;
      },
      removeListenerById(id) {
        assert.ok(listeners.delete(id), "listener must still be registered");
      },
      bind() {
        const id = ++nextId;
        bindings.set(id, true);
        return id;
      },
      removeBinding(id) {
        assert.ok(bindings.delete(id), "binding must still be registered");
      },
      emit(event) {
        for (const listener of listeners.values()) {
          if (listener.event === event) {
            listener.callback();
          }
        }
      },
    };
  }

  /** Creates a computational node with a persistent widget. */
  function createNode() {
    const status = createSource();
    status.getRunning = () => "SUCCESS";
    status.getProgress = () => 100;
    const node = {
      ...createSource(),
      widget: { disposed: false },
      output: null,
      getStatus: () => status,
      getOutputs: () => [{
        getPortKey: () => "result",
        getValue: () => node.output,
      }],
      isFilePicker: () => false,
      isComputational: () => true,
      isDynamic: () => false,
    };
    return node;
  }

  const nodes = { a: createNode(), b: createNode() };
  const children = [];
  const views = [];
  const ui = {
    setCurrentNodeId() {},
    getSlideshow: () => ({ isMovingForward: () => false }),
  };
  const slideshow = {
    ...definitions["osparc.desktop.SlideshowView"].members,
    getStudy: () => ({
      getUi: () => ui,
      getWorkbench: () => ({ getNode: id => nodes[id] }),
    }),
    __mainView: {
      getChildren: () => children,
      remove: view => children.splice(children.indexOf(view), 1),
      addAt: view => children.push(view),
    },
    __prevNextButtons: { setNode() {} },
    __getUpstreamCompDependencies: () => [],
    __getNotReadyDependencies: () => [],
    __getNeedToRunDependencies: () => [],
    __getNodeView(node) {
      assert.equal(node.widget.disposed, false, "node-owned widgets must survive navigation");
      const statusUI = {
        ...statusView.members,
        getNode: () => node,
        getChildControl: () => ({}),
        show() {},
      };
      statusUI.__applyNode(node);
      const view = {
        ...baseView.members,
        getNode: () => node,
        self: () => baseView.statics,
        tr: value => value,
        __outputsBtn: { setLabel() {} },
        __nodeStatusUI: statusUI,
        __progressBar: {
          setBackgroundColor() {},
          getContentElement: () => ({ setStyles() {} }),
        },
        setUpstreamDependencies() {},
        hasListener: () => false,
        addListener() {},
        destroy() {
          node.widget.disposed = true;
          baseView.destruct.call(this);
          statusView.destruct.call(statusUI);
        },
      };
      view.__listenToOutputs();
      view.__listenToStatus();
      views.push(view);
      return view;
    },
  };

  return {
    slideshow,
    nodes,
    views,
    messages,
    timers,
    createSource,
    iframeView: { ...baseView.members, ...definitions["osparc.node.slideshow.NodeView"].members },
    flushTimers() {
      for (const [id, callback] of timers) {
        timers.delete(id);
        callback();
      }
    },
  };
}

test("App Mode preserves shared widgets and only notifies once when steps are revisited", () => {
  const { slideshow, nodes, messages, flushTimers } = createSlideshow();
  for (const id of ["a", "b", "a", "a", "b", "a"]) {
    slideshow.nodeSelected(id);
  }

  assert.equal(nodes.a.widget.disposed, false);
  assert.equal(nodes.b.widget.disposed, false);
  assert.equal(nodes.a.listeners.size, 1);
  assert.equal(nodes.a.getStatus().listeners.size, 2);
  assert.equal(nodes.a.bindings.size, 1);
  assert.equal(nodes.a.getStatus().bindings.size, 2);
  assert.equal(nodes.b.listeners.size, 0);
  assert.equal(nodes.b.getStatus().listeners.size, 0);
  assert.equal(nodes.b.bindings.size, 0);
  assert.equal(nodes.b.getStatus().bindings.size, 0);

  nodes.a.output = "new result";
  nodes.a.emit("changeOutputs");
  flushTimers();
  assert.deepEqual(messages, ["New Outputs generated"]);

  nodes.b.output = "hidden result";
  nodes.b.emit("changeOutputs");
  flushTimers();
  assert.equal(messages.length, 1);
});

test("App Mode cancels pending output notifications when leaving a step", () => {
  const { slideshow, nodes, timers, messages, flushTimers } = createSlideshow();
  slideshow.nodeSelected("a");
  nodes.a.output = "new result";
  nodes.a.emit("changeOutputs");
  assert.equal(timers.size, 1);

  slideshow.nodeSelected("b");
  assert.equal(timers.size, 0);
  flushTimers();
  assert.deepEqual(messages, []);

  slideshow.nodeSelected("a");
  nodes.a.emit("changeOutputs");
  flushTimers();
  assert.deepEqual(messages, []);
});

test("App Mode listener cleanup remains safe when a detached view is cleaned up again", () => {
  const { slideshow, nodes, views } = createSlideshow();
  slideshow.nodeSelected("a");
  slideshow.nodeSelected("b");
  views[0].detachFromNode();

  assert.equal(nodes.a.listeners.size, 0);
  assert.equal(nodes.a.getStatus().listeners.size, 0);
  assert.equal(nodes.a.bindings.size, 0);
  assert.equal(nodes.a.getStatus().bindings.size, 0);
  assert.equal(nodes.a.widget.disposed, false);
  assert.equal(nodes.b.listeners.size, 1);
  assert.equal(nodes.b.getStatus().listeners.size, 2);
});

test("App Mode ignores iframe events when a dynamic slide has detached", () => {
  const { createSource, iframeView } = createSlideshow();
  const iframe = { ...createSource(), getSource: () => "synthetic-iframe" };
  const handler = createSource();
  const node = {
    getIFrame: () => iframe,
    getLoadingPage: () => ({}),
    getIframeHandler: () => handler,
    getStatus: () => ({ getLockState: () => ({ isLockedBySomeoneElse: () => false }) }),
  };
  const oldLayout = {
    removeAll() {},
    add(widget) { widget.parent = this; },
  };
  let baseCleanupCalls = 0;
  const view = {
    ...iframeView,
    getNode: () => node,
    _iFrameLayout: oldLayout,
    _mainView: { add() {} },
    base() { baseCleanupCalls++; },
  };
  view._addIFrame();
  assert.equal(iframe.parent, oldLayout);
  assert.equal(iframe.listeners.size, 1);
  assert.equal(handler.listeners.size, 1);

  view.detachFromNode();
  view.detachFromNode();
  const activeLayout = {};
  iframe.parent = activeLayout;
  iframe.emit("load");
  handler.emit("iframeStateChanged");

  assert.equal(iframe.parent, activeLayout);
  assert.equal(iframe.listeners.size, 0);
  assert.equal(handler.listeners.size, 0);
  assert.equal(baseCleanupCalls, 2);
});
