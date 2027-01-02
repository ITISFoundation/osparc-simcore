/* global require, __dirname */
/* eslint no-underscore-dangle: ["error", { "allow": ["__applyMonitoredNodes", "__applyNode", "__getNodeView", "__listenToOutputs", "__listenToStatus", "__preparingInputs", "_addIFrame"] }] */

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
      utils: { Utils: { makeButtonBlink() {}, setIdToWidget() {} } },
      service: { StatusUI: { updateCircleAnimation() {} } },
      FlashMessenger: { getInstance: () => ({ logAs: message => messages.push(message) }) },
    },
  });
  for (const file of [
    "ui/basic/NodeStatusUI.js", "node/slideshow/BaseNodeView.js", "desktop/SlideshowView.js",
    "node/slideshow/NodeView.js", "desktop/WorkbenchView.js", "widget/PreparingInputs.js",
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
      emit(event, data) {
        for (const listener of listeners.values()) {
          if (listener.event === event) {
            listener.callback({ getData: () => data });
          }
        }
      },
      fireDataEvent(event, data) {
        this.emit(event, data);
      },
      fireEvent(event) {
        this.emit(event);
      },
    };
  }

  /** Supplies layout and control dependencies for PreparingInputs. */
  function Control() {
    let selection = [];
    return {
      ...createSource(),
      set(properties) { Object.assign(this, properties); return this; },
      add() {},
      _add() {},
      _setLayout() {},
      removeAll() {},
      setEnabled(value) { this.enabled = value; },
      setFetching(value) { this.fetching = value; },
      setIcon() {},
      setLabel() {},
      setVisibility() {},
      getChildControl: () => ({}),
      hasListener: () => false,
      getSelection: () => selection,
      setSelection(value) {
        selection = value;
        this.emit("changeSelection", value);
      },
    };
  }
  context.qx.ui.layout = { VBox: Control, HBox: Control };
  context.qx.ui.container = { Composite: Control };
  context.qx.ui.basic.Label = Control;
  context.qx.ui.form = { RadioGroup: Control, ToggleButton: Control };
  context.osparc.ui = {
    form: { FetchButton: Control },
    basic: {
      NodeStatusUI: function(node) {
        const statusUI = {
          ...statusView.members,
          getNode: () => node,
          getChildControl: () => ({}),
          show() {},
        };
        statusUI.__applyNode(node);
        return statusUI;
      },
    },
  };
  context.osparc.data = { model: { NodeStatus: {
    isCompNodeReady: node => node.getStatus().getRunning() === "SUCCESS",
  } } };

  /** @param {Object} study Study event source. */
  function createPreparingInputs(study) {
    const definition = definitions["osparc.widget.PreparingInputs"];
    const preparing = { ...new Control(), ...definition.members, base() {}, tr: value => value };
    let monitoredNodes;
    preparing.getMonitoredNodes = () => monitoredNodes;
    preparing.setMonitoredNodes = nodes => {
      monitoredNodes = nodes;
      preparing.__applyMonitoredNodes(nodes);
    };
    definition.construct.call(preparing, study);
    return preparing;
  }
  context.osparc.widget = { PreparingInputs: createPreparingInputs };

  /** Creates a computational node with a persistent widget. */
  function createNode() {
    const status = createSource();
    status.getRunning = () => "SUCCESS";
    status.getProgress = () => 100;
    const node = {
      ...createSource(),
      widget: { disposed: false, getChildControl: () => ({ exclude() {} }) },
      output: null,
      getStatus: () => status,
      getOutputs: () => [{
        getPortKey: () => "result",
        getValue: () => node.output,
      }],
      isFilePicker: () => false,
      isComputational: () => true,
      isDynamic: () => false,
      isParameter: () => false,
      getLogger: () => node.widget,
      getStudy: () => study,
      getLabel: () => "Synthetic node",
      getNodeId: () => "synthetic-node",
      getSlideshowInstructions: () => null,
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
  const study = {
    ...createSource(),
    getUi: () => ui,
    getWorkbench: () => ({ getNode: id => nodes[id] }),
    isPipelineRunning: () => false,
  };
  const slideshow = {
    ...definitions["osparc.desktop.SlideshowView"].members,
    getStudy: () => study,
    __mainView: {
      getChildren: () => children,
      remove: view => children.splice(children.indexOf(view), 1),
      addAt: view => children.push(view),
    },
    __prevNextButtons: { setNode() {} },
    __getUpstreamCompDependencies: () => [],
    __getNotReadyDependencies: () => [],
    __getNeedToRunDependencies: () => [],
    __getNodeView(node, view = {}) {
      assert.equal(node.widget.disposed, false, "node-owned widgets must survive navigation");
      const statusUI = {
        ...statusView.members,
        getNode: () => node,
        getChildControl: () => ({}),
        show() {},
      };
      statusUI.__applyNode(node);
      Object.assign(view, {
        ...baseView.members,
        _mainView: { set() {} },
        getContentElement: () => ({ setStyles() {} }),
        set() {},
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
      });
      view.__listenToOutputs();
      view.__listenToStatus();
      views.push(view);
      return view;
    },
  };
  const createView = slideshow.__getNodeView.bind(slideshow);
  context.osparc.node.slideshow.BaseNodeView = baseView.statics;
  context.osparc.node.slideshow.NodeView = function() {
    return { setNode(node) { createView(node, this); } };
  };
  slideshow.__getNodeView = definitions["osparc.desktop.SlideshowView"].members.__getNodeView;

  return {
    slideshow,
    nodes,
    views,
    messages,
    timers,
    createSource,
    createPreparingInputs,
    Control,
    study,
    baseView,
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

test("App Mode only handles maximize and restore for the current dynamic slide when steps are revisited", () => {
  const { slideshow, nodes, createSource } = createSlideshow();
  const widgets = {};
  const changes = [];
  slideshow.setMaximized = value => changes.push(value);
  for (const id of ["a", "b"]) {
    widgets[id] = [createSource(), createSource()];
    nodes[id].isDynamic = () => true;
    nodes[id].requestStartNode = () => {};
    nodes[id].getIFrame = () => widgets[id][0];
    nodes[id].getLoadingPage = () => widgets[id][1];
  }
  let workbenchCalls = 0;
  widgets.a[0].addListener("maximize", () => workbenchCalls++);
  for (const id of ["a", "b", "a", "a"]) {
    slideshow.nodeSelected(id);
    changes.length = 0;
    widgets[id][0].emit("maximize");
    widgets[id][1].emit("restore");
    assert.deepEqual(changes, [true, false]);
    changes.length = 0;
    const otherId = id === "a" ? "b" : "a";
    widgets[otherId][0].emit("maximize");
    widgets[otherId][1].emit("restore");
    assert.deepEqual(changes, []);
  }

  slideshow.nodeSelected("missing");
  widgets.a[0].emit("maximize");
  widgets.a[1].emit("restore");
  assert.deepEqual(changes, []);
  assert.ok(workbenchCalls > 0);
  assert.equal(widgets.a[0].listeners.size, 1);
  assert.equal(widgets.a[1].listeners.size, 0);
  assert.equal(widgets.b[0].listeners.size, 0);
  assert.equal(widgets.b[1].listeners.size, 0);
});

test("App Mode no longer changes shared iframe interaction when upstream state changes after detachment", () => {
  const { nodes, study, Control, baseView } = createSlideshow();
  const styles = [];
  const forwarded = [];
  const iframe = { __iframe: { getContentElement: () => ({ setStyles: value => styles.push(value) }) } };
  nodes.b.getIFrame = () => iframe;
  const view = {
    ...baseView.members,
    getNode: () => nodes.b,
    self: () => baseView.statics,
    tr: value => value,
    __inputsButton: new Control(),
    __instructionsBtn: new Control(),
    __outputsBtn: new Control(),
    _mainView: new Control(),
    _iFrameLayout: new Control(),
    _addSettings() {},
    _addIFrame() {},
    _addOutputs() {},
    _addLogger() {},
    fireDataEvent: (...args) => forwarded.push(args),
    fireEvent: (...args) => forwarded.push(args),
  };
  view.__applyNode(nodes.b);
  view.setUpstreamDependencies(["a"]);
  nodes.a.getStatus().getRunning = () => "STARTED";
  nodes.a.getStatus().emit("changeRunning");
  assert.equal(styles.at(-1)["pointer-events"], "none");
  const preparing = view.__preparingInputs;
  preparing.emit("startPartialPipeline", ["a"]);
  assert.equal(forwarded.length, 1);
  const writesBeforeDetachment = styles.length;

  view.detachFromNode();
  view.detachFromNode();
  nodes.a.getStatus().getRunning = () => "SUCCESS";
  nodes.a.getStatus().emit("changeRunning");
  assert.equal(styles.length, writesBeforeDetachment);
  nodes.a.getStatus().emit("changeOutput");
  study.emit("changePipelineRunning");
  preparing.emit("changePreparingNodes");
  preparing.emit("startPartialPipeline", ["a"]);
  preparing.emit("stopPipeline");

  assert.equal(styles.length, writesBeforeDetachment);
  assert.equal(forwarded.length, 1);
  assert.equal(nodes.a.getStatus().listeners.size, 0);
  assert.equal(nodes.a.getStatus().bindings.size, 0);
  assert.equal(nodes.a.bindings.size, 0);
  assert.equal(study.listeners.size, 0);
  assert.equal(preparing.listeners.size, 0);
});

test("Preparing Inputs releases old subscriptions when monitored nodes are replaced", () => {
  const { nodes, study, createPreparingInputs } = createSlideshow();
  const otherListenerId = study.addListener("changePipelineRunning", () => {});
  const preparing = createPreparingInputs(study);
  preparing.setMonitoredNodes([nodes.a]);
  assert.equal(nodes.a.getStatus().listeners.size, 3);
  assert.equal(nodes.a.getStatus().bindings.size, 2);
  assert.equal(nodes.a.bindings.size, 1);

  preparing.setMonitoredNodes([nodes.b]);
  assert.equal(nodes.a.getStatus().listeners.size, 0);
  assert.equal(nodes.a.getStatus().bindings.size, 0);
  assert.equal(nodes.a.bindings.size, 0);
  assert.equal(nodes.b.getStatus().listeners.size, 3);
  assert.equal(nodes.b.getStatus().bindings.size, 2);
  assert.equal(study.listeners.size, 3);

  preparing.detachFromNodes();
  preparing.detachFromNodes();
  assert.equal(nodes.b.getStatus().listeners.size, 0);
  assert.equal(nodes.b.getStatus().bindings.size, 0);
  assert.equal(nodes.b.bindings.size, 0);
  assert.equal(study.listeners.size, 1);
  assert.ok(study.listeners.has(otherListenerId));
  assert.equal(nodes.a.widget.disposed, false);
  assert.equal(nodes.b.widget.disposed, false);
});
