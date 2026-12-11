/* ************************************************************************

   osparc - the simcore frontend

   https://osparc.io

   Copyright:
     2018 IT'IS Foundation, https://itis.swiss

   License:
     MIT: https://opensource.org/licenses/MIT

   Authors:
     * Pedro Crespo (pcrespov)

************************************************************************ */

/**
 *
 *  TODO: add a check to prevent bots to register users
*/

qx.Class.define("osparc.auth.ui.RegistrationView", {
  extend: osparc.auth.core.BaseAuthPage,

  events: {
    "toVerifyPhone": "qx.event.type.Data",
    "to2FAValidationCode": "qx.event.type.Data"
  },

  /*
  *****************************************************************************
     MEMBERS
  *****************************************************************************
  */

  members: {
    __submitBtn: null,
    __cancelBtn: null,

    // overrides base
    _buildPage: function() {
      this._addTitleHeader(this.tr("Registration"));

      // form
      // email, password1 == password2
      const email = new qx.ui.form.TextField().set({
        required: true
      });
      osparc.utils.Utils.setIdToWidget(email, "registrationEmailFld");
      this._form.add(email, this.tr("Type your email"), null, "email");
      this.addListener("appear", () => {
        email.focus();
        email.activate();
      });

      const password1 = new osparc.ui.form.PasswordField().set({
        required: true
      });
      osparc.utils.Utils.setIdToWidget(password1.getChildControl("passwordField"), "registrationPass1Fld");
      this._form.add(password1, this.tr("Type a password"), null, "password1");

      const password2 = new osparc.ui.form.PasswordField().set({
        required: true
      });
      osparc.utils.Utils.setIdToWidget(password2.getChildControl("passwordField"), "registrationPass2Fld");
      this._form.add(password2, this.tr("Retype the password"), null, "password2");

      const urlFragment = osparc.utils.Utils.parseURLFragment();
      const invitationToken = urlFragment.params ? urlFragment.params.invitation || null : null;
      if (invitationToken) {
        osparc.auth.Manager.getInstance().checkInvitation(invitationToken)
          .then(data => {
            if (data && data.email) {
              email.set({
                value: data.email,
                enabled: false
              });
            }
          })
          .catch(err => osparc.FlashMessenger.logError(err));
      }

      // validation
      const validator = new qx.ui.form.validation.Manager();
      validator.add(email, qx.util.Validate.email());
      validator.add(password1, osparc.auth.core.Utils.passwordLengthValidator);
      validator.add(password2, osparc.auth.core.Utils.passwordLengthValidator);
      validator.setValidator(() => osparc.auth.core.Utils.checkSamePasswords(password1, password2));

      this.beautifyFormFields();
      const formRenderer = new osparc.ui.form.renderer.LoginSinglePlaceholder(this._form);
      this.add(formRenderer);

      // buttons
      const grp = new qx.ui.container.Composite(new qx.ui.layout.HBox(5));

      const submitBtn = this.__submitBtn = new osparc.ui.form.FetchButton(this.tr("Submit")).set({
        center: true,
        appearance: "form-button"
      });
      osparc.utils.Utils.setIdToWidget(submitBtn, "registrationSubmitBtn");
      grp.addAt(submitBtn, 1, {
        flex:1
      });

      const cancelBtn = this.__cancelBtn = new qx.ui.form.Button(this.tr("Cancel")).set({
        appearance: "form-button-text"
      });
      grp.addAt(cancelBtn, 0, {
        flex:1
      });

      // interaction
      submitBtn.addListener("execute", () => {
        if (this._form.validate()) {
          const valid = validator.validate();
          if (valid) {
            this.__submit({
              email: email.getValue(),
              password: password1.getValue(),
              confirm: password2.getValue(),
              invitation: invitationToken ? invitationToken : ""
            }, submitBtn);
          }
        }
      }, this);

      cancelBtn.addListener("execute", e => this.fireDataEvent("done", null), this);

      this.add(grp);
    },

    __submit: function(userData, submitButton) {
      submitButton.setFetching(true);
      osparc.auth.Manager.getInstance().register(userData)
        .then(resp => {
          if (resp.status === 202) {
            if (resp.nextStep === "PHONE_NUMBER_REQUIRED") {
              this.fireDataEvent("toVerifyPhone", userData.email);
            } else if (["SMS_CODE_REQUIRED", "EMAIL_CODE_REQUIRED"].includes(resp.nextStep)) {
              this.fireDataEvent("to2FAValidationCode", {
                userEmail: userData.email,
                nextStep: resp.nextStep,
                message: resp.message,
                retryAfter: resp.retryAfter
              });
            } else {
              throw new Error(this.tr("Unexpected registration step"));
            }
            // we don't need the form any more, so remove it and mock-navigate-away
            // and thus tell the password manager to save the content
            this._form.dispose();
            window.history.replaceState(null, window.document.title, window.location.pathname);
            return;
          }
          this.fireDataEvent("done", resp.message);
          osparc.FlashMessenger.getInstance().log(resp);
        })
        .catch(err => osparc.FlashMessenger.logError(err, this.tr("Cannot register user")))
        .finally(() => submitButton.setFetching(false));
    },

    _onAppear: function() {
      // Listen to "Enter" key
      const commandEnter = new qx.ui.command.Command("Enter");
      this.__submitBtn.setCommand(commandEnter);

      // Listen to "Esc" key
      const commandEsc = new qx.ui.command.Command("Esc");
      this.__cancelBtn.setCommand(commandEsc);
    },

    _onDisappear: function() {
      this.__submitBtn.setCommand(null);
      this.__cancelBtn.setCommand(null);
    }
  }
});
