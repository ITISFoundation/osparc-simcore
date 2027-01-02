/* ************************************************************************

   osparc - the simcore frontend

   https://osparc.io

   Copyright:
     2020 IT'IS Foundation, https://itis.swiss

   License:
     MIT: https://opensource.org/licenses/MIT

   Authors:
     * Odei Maiz (odeimaiz)

************************************************************************ */

/**
 *
 */

// A port "holds a value" when its current value is neither missing nor an empty string
const hasOutputValue = value => ![null, undefined, ""].includes(value);

qx.Class.define("osparc.node.slideshow.BaseNodeView", {
  extend: qx.ui.splitpane.Pane,
  type: "abstract",

  construct: function() {
    this.base(arguments, "vertical");

    this.set({
      decorator: "border",
    });

    this.setOffset(2);
    osparc.desktop.WorkbenchView.decorateSplitter(this.getChildControl("splitter"));
    osparc.desktop.WorkbenchView.decorateSlider(this.getChildControl("slider"));

    this.__buildLayout();
  },

  statics: {
    HEADER_HEIGHT: 32,
    CARD_MARGIN: 4,
    BUTTONS_BACKGROUND_COLOR: "background-main-3",
    // Window used to coalesce the burst of changeOutputs events a single run produces
    OUTPUTS_NOTIFICATION_DEBOUNCE_MS: 500,

    createSettingsGroupBox: function(label) {
      const settingsGroupBox = new qx.ui.groupbox.GroupBox(label).set({
        appearance: "settings-groupbox",
        maxWidth: 800,
        alignX: "center",
        layout: new qx.ui.layout.VBox(10)
      });
      return settingsGroupBox;
    },

    // Maps every output port that holds a value to a serialized snapshot of it, keyed by port.
    // Two consecutive snapshots can be compared to tell which outputs appeared or changed,
    // regardless of whether the payloads are new object instances with equal content.
    getOutputsSignature: function(outputs) {
      // null-prototype map: port keys come from service metadata and must never
      // hit Object.prototype setters (e.g. a "__proto__" key)
      const signature = Object.create(null);
      if (outputs) {
        outputs.forEach(output => {
          const outValue = output.getValue();
          if (hasOutputValue(outValue)) {
            signature[output.getPortKey()] = JSON.stringify(outValue);
          }
        });
      }
      return signature;
    },

    // True when newSignature gained a port or changed a stored value. Ports that disappeared
    // (e.g. outputs cleared by a new run) are not new outputs.
    hasNewOutputs: function(prevSignature, newSignature) {
      return Object.keys(newSignature).some(portKey => prevSignature[portKey] !== newSignature[portKey]);
    },

    styleView: function(node, view) {
      view.getContentElement().setStyles({
        "border-radius": "4px"
      });
      view.set({
        maxWidth: node.isDynamic() ? null : 800,
        margin: this.CARD_MARGIN,
      });
      if (node.isParameter()) {
        view.set({
          padding: 6
        });
      } else if (node.isDynamic()) {
        view.getMainView().set({
          padding: 0
        });
      } else {
        view.getMainView().set({
          padding: 6
        });
      }
    },
  },

  properties: {
    node: {
      check: "osparc.data.model.Node",
      apply: "__applyNode",
      nullable: true,
      init: null
    }
  },

  events: {
    "startPartialPipeline": "qx.event.type.Data",
    "stopPipeline": "qx.event.type.Event"
  },

  destruct: function() {
    this.detachFromNode();
    this.closeInstructionsWindow();
  },

  members: {
    __header: null,
    __inputsButton: null,
    __preparingInputs: null,
    __preparingInputsListeners: null,
    __instructionsBtn: null,
    __instructionsWindow: null,
    __nodeStartButton: null,
    __nodeStopButton: null,
    __nodeStatusUI: null,
    _mainView: null,
    _settingsLayout: null,
    _iFrameLayout: null,
    _outputsLayout: null,
    __progressBar: null,
    __oldNode: null,
    __outputsListenerId: null,
    __outputsSignature: null,
    __outputsTimerId: null,
    __statusListenerIds: null,

    __buildLayout: function() {
      const layout = new qx.ui.container.Composite(new qx.ui.layout.VBox(0));

      const header = this.__header = this.__buildHeader();
      layout.add(header);

      const progressBar = this.__progressBar = new qx.ui.core.Widget().set({
        visibility: "excluded",
        allowGrowX: true,
        height: 6
      });
      layout.add(progressBar);

      const mainView = this.__buildMainView();
      layout.add(mainView, {
        flex: 1
      });

      this.add(layout, 1);
    },

    __buildHeader: function() {
      const header = new qx.ui.container.Composite(new qx.ui.layout.HBox(10).set({
        alignX: "center"
      })).set({
        padding: 6,
        height: this.self().HEADER_HEIGHT
      });


      const inputsStateBtn = this.__inputsButton = new qx.ui.form.Button().set({
        width: 110,
        label: this.tr("Inputs"),
        icon: "@FontAwesomeSolid/sign-in-alt/14",
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR
      });
      inputsStateBtn.addListener("execute", () => this.showPreparingInputs(), this);
      header.add(inputsStateBtn);

      header.add(new qx.ui.core.Spacer(), {
        flex: 1
      });

      const infoBtn = new qx.ui.form.Button(null, "@MaterialIcons/info_outline/17").set({
        padding: 3,
        backgroundColor: "transparent",
        toolTipText: this.tr("Service Information")
      });
      infoBtn.addListener("execute", () => this.__openServiceDetails(), this);
      header.add(infoBtn);

      const instructionsBtn = this.__instructionsBtn = new qx.ui.form.Button(this.tr("Instructions"), "@FontAwesomeSolid/book/17").set({
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR
      });
      instructionsBtn.addListener("appear", () => this.__openInstructions(), this);
      instructionsBtn.addListener("execute", () => this.__openInstructions(), this);
      header.add(instructionsBtn);

      const startBtn = this.__nodeStartButton = new qx.ui.form.Button().set({
        label: this.tr("Start"),
        icon: "@FontAwesomeSolid/play/14",
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR,
        visibility: "excluded"
      });
      header.add(startBtn);

      const stopBtn = this.__nodeStopButton = new qx.ui.form.Button().set({
        label: this.tr("Stop"),
        icon: "@FontAwesomeSolid/stop/14",
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR,
        visibility: "excluded"
      });
      header.add(stopBtn);

      const nodeStatusUI = this.__nodeStatusUI = new osparc.ui.basic.NodeStatusUI().set({
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR
      });
      nodeStatusUI.getChildControl("label").setFont("text-14");
      header.add(nodeStatusUI);

      header.add(new qx.ui.core.Spacer(), {
        flex: 1
      });

      const outputsBtn = this.__outputsBtn = new qx.ui.form.ToggleButton().set({
        width: 110,
        label: this.tr("Outputs"),
        icon: "@FontAwesomeSolid/sign-out-alt/14",
        backgroundColor: this.self().BUTTONS_BACKGROUND_COLOR
      });
      osparc.utils.Utils.setIdToWidget(outputsBtn, "outputsBtn");
      header.add(outputsBtn);

      return header;
    },

    __buildMainView: function() {
      const hBox = new qx.ui.container.Composite(new qx.ui.layout.HBox());

      const mainView = this._mainView = new qx.ui.container.Composite(new qx.ui.layout.VBox(5));

      this._settingsLayout = this.self().createSettingsGroupBox(this.tr("Settings"));

      this._iFrameLayout = new qx.ui.container.Composite(new qx.ui.layout.VBox());

      hBox.add(mainView, {
        flex: 1
      });

      const outputsLayout = this._outputsLayout = this.self().createSettingsGroupBox(this.tr("Outputs")).set({
        padding: 4,
        width: 280
      });
      this.__outputsBtn.bind("value", outputsLayout, "visibility", {
        converter: value => value ? "visible" : "excluded"
      });
      this.__outputsBtn.addListener("changeValue", e => {
        const outputsVisible = e.getData();
        const separatorStyle = "1px solid var(--qx-theme-background-main-3, #3d3d3d)";
        this._settingsLayout.getContentElement().setStyles({
          "border-right": outputsVisible ? separatorStyle : "none"
        });
      });
      hBox.add(outputsLayout);

      return hBox;
    },

    showPreparingInputs: function() {
      const title = this.tr("Preparing Inputs");
      const width = 650;
      const height = 600;
      const win = osparc.ui.window.Window.popUpInWindow(this.__preparingInputs, title, width, height);
      const closeBtn = win.getChildControl("close-button");
      osparc.utils.Utils.setIdToWidget(closeBtn, "preparingInputsCloseBtn");
    },

    __openServiceDetails: function() {
      const node = this.getNode();
      const metadata = node.getMetadata();
      const serviceDetails = new osparc.info.ServiceLarge(metadata, {
        nodeId: node.getNodeId(),
        label: node.getLabel(),
        studyId: node.getStudy().getUuid()
      });
      osparc.info.ServiceLarge.popUpInWindow(serviceDetails);
    },

    __openInstructions: function() {
      if (this.__instructionsWindow) {
        this.__instructionsWindow.center();
        return;
      }

      const win = this.__instructionsWindow = osparc.node.slideshow.Instructions.popUpInWindow(this.getNode());
      if (win) {
        win.addListener("close", () => {
          this.__instructionsWindow = null;
          osparc.utils.Utils.makeButtonBlink(this.__instructionsBtn, 2);
        }, this);
      }
    },

    closeInstructionsWindow: function() {
      if (this.__instructionsWindow) {
        this.__instructionsWindow.close();
      }
    },

    getHeaderLayout: function() {
      return this.__header;
    },

    getOutputsButton: function() {
      return this.__outputsBtn;
    },

    getMainView: function() {
      return this._mainView;
    },

    getSettingsLayout: function() {
      return this._settingsLayout;
    },

    detachFromNode: function() {
      this.__detachOutputsWatcher();
      this.__detachStatusWatcher();
      if (this.__nodeStatusUI) {
        this.__nodeStatusUI.detachFromNode();
      }
      if (this.__preparingInputs) {
        (this.__preparingInputsListeners || []).forEach(id => this.__preparingInputs.removeListenerById(id));
        this.__preparingInputsListeners = null;
        this.__preparingInputs.detachFromNodes();
      }
    },

    /**
      * @abstract
      */
    _addSettings: function() {
      throw new Error("Abstract method called!");
    },

    /**
      * @abstract
      */
    _addIFrame: function() {
      throw new Error("Abstract method called!");
    },

    _addOutputs: function() {
      return;
    },

    _addLogger: function() {
      return;
    },

    __areInputsReady: function() {
      const wb = this.getNode().getStudy().getWorkbench();
      const upstreamNodeIds = wb.getUpstreamCompNodes(this.getNode(), false);
      for (let i=0; i<upstreamNodeIds.length; i++) {
        const upstreamNodeId = upstreamNodeIds[i];
        if (!osparc.data.model.NodeStatus.isCompNodeReady(wb.getNode(upstreamNodeId))) {
          return false;
        }
      }
      return true;
    },

    __enableIframeContent: function(enable) {
      const iframe = this.getNode().getIFrame();
      if (iframe) {
        // enable/disable user interaction on iframe
        // eslint-disable-next-line no-underscore-dangle
        iframe.__iframe.getContentElement().setStyles({
          "pointer-events": enable ? "auto" : "none"
        });
      }
      if (enable) {
        if ("tapListenerId" in this._iFrameLayout) {
          this._iFrameLayout.removeListenerById(this._iFrameLayout.tapListenerId);
        }
      } else if (!this._iFrameLayout.hasListener("tap")) {
        const tapListenerId = this._iFrameLayout.addListener("tap", () => this.showPreparingInputs());
        this._iFrameLayout.tapListenerId = tapListenerId;
      }
    },

    setUpstreamDependencies: function(upstreamDependencies) {
      this.__inputsButton.setVisibility(upstreamDependencies.length > 0 ? "visible" : "hidden");
      const monitoredNodes = [];
      const workbench = this.getNode().getStudy().getWorkbench();
      upstreamDependencies.forEach(nodeId => monitoredNodes.push(workbench.getNode(nodeId)));
      this.__preparingInputs.setMonitoredNodes(monitoredNodes);
    },

    __dependenciesChanged: function() {
      const preparingNodes = this.__preparingInputs.getPreparingNodes();
      const waiting = Boolean(preparingNodes && preparingNodes.length);
      const buttonsIcon = this.__inputsButton.getChildControl("icon");
      if (waiting) {
        this.__inputsButton.setIcon("@FontAwesomeSolid/circle-notch/14");
      } else {
        this.__inputsButton.setIcon("@FontAwesomeSolid/sign-in-alt/14");
      }
      osparc.service.StatusUI.updateCircleAnimation(buttonsIcon);
      this.__enableIframeContent(!waiting);
    },

    __listenToOutputs: function() {
      this.__detachOutputsWatcher();

      const node = this.getNode();
      const updateLabel = () => {
        let outputCounter = 0;
        node.getOutputs().forEach(output => {
          const outValue = output.getValue();
          if (hasOutputValue(outValue)) {
            outputCounter++;
          }
        });
        this.__outputsBtn.setLabel(this.tr("Outputs (%1)", outputCounter));
      };
      updateLabel();

      // Outputs already present when the view is attached are not "new": take them as the
      // comparison baseline so that opening a study with generated outputs stays silent
      this.__oldNode = node;
      this.__outputsSignature = this.self().getOutputsSignature(node.getOutputs());
      this.__outputsListenerId = node.addListener("changeOutputs", () => {
        updateLabel();
        this.__onOutputsChanged();
      }, this);
    },

    __detachOutputsWatcher: function() {
      if (this.__outputsTimerId) {
        clearTimeout(this.__outputsTimerId);
        this.__outputsTimerId = null;
      }
      if (this.__oldNode && this.__outputsListenerId) {
        this.__oldNode.removeListenerById(this.__outputsListenerId);
      }
      this.__oldNode = null;
      this.__outputsListenerId = null;
    },

    __listenToStatus: function() {
      this.__detachStatusWatcher();

      const node = this.getNode();
      const status = node.getStatus();
      this.__statusListenerIds = [
        status.addListener("changeRunning", () => this.__updateProgress(), this),
        status.addListener("changeProgress", () => this.__updateProgress(), this)
      ];
    },

    __detachStatusWatcher: function() {
      if (this.__statusListenerIds) {
        const status = this.getNode().getStatus();
        this.__statusListenerIds.forEach(listenerId => status.removeListenerById(listenerId));
      }
      this.__statusListenerIds = null;
    },

    __updateProgress: function() {
      const running = this.getNode().getStatus().getRunning();
      const progress = this.getNode().getStatus().getProgress();
      if (["PUBLISHED", "PENDING", "WAITING_FOR_RESOURCES", "WAITING_FOR_CLUSTER"].includes(running) ||
        (["STARTED"].includes(running) && progress === 0)) {
        this.__progressBar.setBackgroundColor("busy-orange");
        this.__progressBar.getContentElement().setStyles({
          width: "100%"
        });
      } else if (["FAILED", "ABORTED"].includes(running)) {
        this.__progressBar.setBackgroundColor("failed-red");
        this.__progressBar.getContentElement().setStyles({
          width: "100%"
        });
      } else if (["SUCCESS"].includes(running)) {
        this.__progressBar.setBackgroundColor("ready-green");
        this.__progressBar.getContentElement().setStyles({
          width: progress + "%"
        });
      } else {
        this.__progressBar.setBackgroundColor("transparent");
        this.__progressBar.getContentElement().setStyles({
          width: "100%"
        });
      }
    },

    __onOutputsChanged: function() {
      // A run writes its outputs port by port, each one firing "changeOutputs":
      // coalesce the burst into a single notification
      if (this.__outputsTimerId) {
        clearTimeout(this.__outputsTimerId);
      }
      this.__outputsTimerId = setTimeout(() => {
        this.__outputsTimerId = null;
        this.__notifyNewOutputs();
      }, this.self().OUTPUTS_NOTIFICATION_DEBOUNCE_MS);
    },

    __notifyNewOutputs: function() {
      const node = this.getNode();
      if (node === null) {
        return;
      }
      const signature = this.self().getOutputsSignature(node.getOutputs());
      const hasNewOutputs = this.self().hasNewOutputs(this.__outputsSignature, signature);
      this.__outputsSignature = signature;
      if (!hasNewOutputs) {
        return;
      }
      osparc.utils.Utils.makeButtonBlink(this.__outputsBtn, 2);
      const flashMsg = this.tr("New Outputs generated");
      osparc.FlashMessenger.getInstance().logAs(flashMsg, "INFO", 2000);
    },

    __applyNode: function(node) {
      if (this.__nodeStatusUI) {
        this.__nodeStatusUI.setNode(node);
      }

      if (node.isDynamic()) {
        node.attachHandlersToStartButton(this.__nodeStartButton);
        osparc.utils.Utils.setIdToWidget(this.__nodeStartButton, "Start_"+node.getNodeId());
        node.attachHandlersToStopButton(this.__nodeStopButton);
      }

      this.__preparingInputs = new osparc.widget.PreparingInputs(node.getStudy());
      this.__preparingInputsListeners = [
        this.__preparingInputs.addListener("changePreparingNodes", () => this.__dependenciesChanged()),
        this.__preparingInputs.addListener("startPartialPipeline", e => this.fireDataEvent("startPartialPipeline", e.getData())),
        this.__preparingInputs.addListener("stopPipeline", () => this.fireEvent("stopPipeline"))
      ];
      this.__dependenciesChanged();

      this.__instructionsBtn.setVisibility(node.getSlideshowInstructions() ? "visible" : "excluded");

      this._mainView.removeAll();
      this._addSettings();
      this._addIFrame();
      this._addOutputs();

      if (this.__progressBar) {
        this.__progressBar.setVisibility(node.isComputational() ? "visible" : "excluded");
        this.__updateProgress();
        this.__listenToStatus();
      }

      this.__listenToOutputs();

      this._addLogger();
    }
  }
});
