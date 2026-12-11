/*
 * oSPARC - The SIMCORE frontend - https://osparc.io
 * Copyright: 2019 IT'IS Foundation - https://itis.swiss
 * License: MIT - https://opensource.org/licenses/MIT
 * Authors: Ignacio Pascual (ignapas)
 */

qx.Class.define("osparc.ui.basic.NodeStatusUI", {
  extend: qx.ui.basic.Atom,

  construct: function(node) {
    this.base(arguments, this.tr("Idle"), "@FontAwesomeSolid/clock/12");

    this.exclude();
    if (node) {
      this.setNode(node);
    }
  },

  properties: {
    appearance: {
      init: "chip",
      refine: true
    },

    node: {
      check: "osparc.data.model.Node",
      apply: "__applyNode",
      nullable: false,
      init: null
    }
  },

  destruct: function() {
    this.__detachFromNode();
  },

  members: {
    __bindings: null,
    __listeners: null,

    // The node outlives this widget and qx only unregisters bindings and
    // listeners from the side being disposed: keep the registrations made on
    // the node so they can be released from the source side on destruction
    __trackBinding: function(source, id) {
      if (this.__bindings === null) {
        this.__bindings = [];
      }
      this.__bindings.push({
        source,
        id
      });
    },

    __trackListener: function(source, id) {
      if (this.__listeners === null) {
        this.__listeners = [];
      }
      this.__listeners.push({
        source,
        id
      });
    },

    __detachFromNode: function() {
      (this.__bindings || []).forEach(binding => binding.source.removeBinding(binding.id));
      (this.__listeners || []).forEach(listener => listener.source.removeListenerById(listener.id));
      this.__bindings = null;
      this.__listeners = null;
    },

    __applyNode: function(node) {
      this.__detachFromNode();
      this.show();
      if (node.isFilePicker()) {
        this.__setupFilePicker();
      } else if (node.isComputational()) {
        this.__setupComputational();
      } else if (node.isDynamic()) {
        this.__setupInteractive();
      } else {
        this.exclude();
      }
      const errorsBindingId = node.bind("errors", this, "toolTipText", {
        converter: errors => {
          const parts = [];
          if (errors) {
            errors.forEach(error => {
              parts.push(qx.log.appender.Formatter.escapeHTML(error["msg"]));
              const hint = osparc.data.model.Node.getRuntimeErrorHint(error);
              if (hint) {
                parts.push(hint);
              }
            });
          }
          return parts.length ? parts.join("<br>") : null;
        }
      });
      this.__trackBinding(node, errorsBindingId);
    },

    __setupComputational: function() {
      const status = this.getNode().getStatus();
      const labelBindingId = status.bind("running", this.getChildControl("label"), "value", {
        converter: state => {
          if (state) {
            this.show();
            const labelValue = osparc.service.StatusUI.getLabelValue(state);
            return qx.lang.String.firstUp(labelValue.toLowerCase());
          }
          this.exclude();
          return null;
        },
        onUpdate: (source, target) => {
          const state = source.getRunning();
          target.setTextColor(osparc.service.StatusUI.getColor(state));
        }
      });
      this.__trackBinding(status, labelBindingId);

      const iconBindingId = status.bind("running", this.getChildControl("icon"), "source", {
        converter: state => osparc.service.StatusUI.getIconSource(state),
        onUpdate: (source, target) => {
          target.show();
          const state = source.getRunning();
          switch (state) {
            case "SUCCESS":
            case "FAILED":
            case "ABORTED":
              osparc.utils.Utils.removeClass(this.getChildControl("icon").getContentElement(), "rotate");
              target.setTextColor(osparc.service.StatusUI.getColor(state));
              return;
            case "PUBLISHED":
            case "PENDING":
            case "WAITING_FOR_RESOURCES":
            case "WAITING_FOR_CLUSTER":
            case "STARTED":
            case "RETRY":
              osparc.utils.Utils.addClass(this.getChildControl("icon").getContentElement(), "rotate");
              target.setTextColor(osparc.service.StatusUI.getColor(state));
              return;
            case "UNKNOWN":
            case "NOT_STARTED":
            default:
              target.exclude();
              return;
          }
        }
      });
      this.__trackBinding(status, iconBindingId);
    },

    __setupInteractive: function() {
      const status = this.getNode().getStatus();
      const labelBindingId = status.bind("interactive", this.getChildControl("label"), "value", {
        converter: state => osparc.service.StatusUI.getLabelValue(state),
        onUpdate: (source, target) => {
          const state = source.getInteractive();
          target.setTextColor(osparc.service.StatusUI.getColor(state));
        }
      });
      this.__trackBinding(status, labelBindingId);

      const iconBindingId = status.bind("interactive", this.getChildControl("icon"), "source", {
        converter: state => osparc.service.StatusUI.getIconSource(state),
        onUpdate: (source, target) => {
          osparc.service.StatusUI.updateCircleAnimation(this.getChildControl("icon"));
          const props = qx.util.PropertyUtil.getProperties(osparc.data.model.NodeStatus);
          const state = source.getInteractive();
          if (props["interactive"]["check"].includes(state)) {
            target.setTextColor(osparc.service.StatusUI.getColor(state));
          } else {
            target.resetTextColor();
          }
        }
      });
      this.__trackBinding(status, iconBindingId);
    },

    __setupFilePicker: function() {
      this.getChildControl("icon").exclude();

      const node = this.getNode();
      const outputsBindingId = node.bind("outputs", this.getChildControl("label"), "value", {
        converter: outputs => {
          if (osparc.file.FilePicker.getOutput(outputs)) {
            let outputLabel = osparc.file.FilePicker.getOutputLabel(outputs);
            if (outputLabel === "" && osparc.file.FilePicker.isOutputDownloadLink(outputs)) {
              outputLabel = osparc.file.FilePicker.extractLabelFromLink(outputs);
            }
            return outputLabel;
          }
          return this.tr("Select a file");
        }
      });
      this.__trackBinding(node, outputsBindingId);

      const status = node.getStatus();
      const progressListenerId = status.addListener("changeProgress", e => {
        const progress = e.getData();
        if (progress > 0 && progress < 100) {
          this.getChildControl("label").setValue(this.tr("Uploading..."));
        }
      });
      this.__trackListener(status, progressListenerId);
    }
  }
});
