/* ************************************************************************

   osparc - the simcore frontend

   https://osparc.io

   Copyright:
     2023 IT'IS Foundation, https://itis.swiss

   License:
     MIT: https://opensource.org/licenses/MIT

   Authors:
     * Odei Maiz (odeimaiz)

************************************************************************ */

qx.Class.define("osparc.file.FileUploader", {
  extend: qx.core.Object,

  /**
    * @param node {osparc.data.model.Node} Node owning the widget
    */
  construct: function(node) {
    this.base(arguments);

    this.set({
      node
    });

    this.__presignedLinkData = null;
  },

  properties: {
    node: {
      check: "osparc.data.model.Node"
    }
  },

  events: {
    "uploadAborted": "qx.event.type.Event",
    "fileUploaded": "qx.event.type.Event",
  },

  statics: {
    PROGRESS_VALUES: {
      NOT_STARTED: 0,
      FETCHING_PLINK: 1,
      CHUNKING: 2,
      COMPLETING: 99,
      COMPLETED: 100,
    },

    createChunk: function(file, fileSize, chunkIdx, chunkSize) {
      const start = chunkIdx * chunkSize;
      const chunkEnd = Math.min(start + chunkSize, fileSize);
      const chunkBlob = file.slice(start, chunkEnd);
      return chunkBlob;
    }
  },

  members: {
    __presignedLinkData: null,
    __uploadedParts: null,
    __fileMetadata: null,

    // Request to the server an upload URL.
    retrieveUrlAndUpload: function(file) {
      if (this.getNode() === null) {
        return;
      }

      // take the token to upload the file
      osparc.file.FilePicker.lockRTCToken(this.getNode());
      const locationId = 0;
      const studyId = this.getNode().getStudy().getUuid();
      const nodeId = this.getNode() ? this.getNode().getNodeId() : osparc.utils.Utils.uuidV4();
      const fileId = file.name;
      const fileUuid = studyId +"/"+ nodeId +"/"+ fileId;
      const fileSize = file.size;
      this.getNode().getStatus().setProgress(this.self().PROGRESS_VALUES.FETCHING_PLINK);
      const dataStore = osparc.store.Data.getInstance();
      dataStore.getPresignedLink(false, locationId, fileUuid, fileSize)
        .then(presignedLinkData => {
          if (presignedLinkData.resp.urls) {
            this.__presignedLinkData = presignedLinkData;

            this.__fileMetadata = {
              location: presignedLinkData.locationId,
              dataset: studyId,
              path: presignedLinkData.fileUuid,
              name: file.name
            };

            try {
              this.__uploadFile(file);
            } catch (error) {
              console.error(error);
              this.__abortUpload();
            }
          }
        });
    },

    // Use XMLHttpRequest to upload the file to S3.
    __uploadFile: async function(file) {
      const presignedLinkData = this.__presignedLinkData;
      this.getNode().getStatus().setProgress(this.self().PROGRESS_VALUES.CHUNKING);

      // create empty object, it will be filled up with etags and 1 based chunk ids when chunks get uploaded
      this.__uploadedParts = [];
      for (let chunkIdx = 0; chunkIdx < presignedLinkData.resp.urls.length; chunkIdx++) {
        this.__uploadedParts.push({
          "number": chunkIdx+1,
          "e_tag": null
        });
      }
      const fileSize = presignedLinkData.fileSize;
      const chunkSize = presignedLinkData.resp["chunk_size"];
      for (let chunkIdx = 0; chunkIdx < presignedLinkData.resp.urls.length; chunkIdx++) {
        if (this.getNode()["fileUploadAbortRequested"]) {
          this.__abortUpload();
          break;
        }
        const chunkBlob = this.self().createChunk(file, fileSize, chunkIdx, chunkSize);
        try {
          const eTag = await this.__uploadChunk(chunkBlob, chunkIdx);
          if (eTag) {
            // remove double double quotes ""e_tag"" -> "e_tag"
            this.__uploadedParts[chunkIdx]["e_tag"] = eTag.slice(1, -1);
            const uploadedParts = this.__uploadedParts.filter(uploadedPart => uploadedPart["e_tag"] !== null).length;
            const progress = uploadedParts/this.__uploadedParts.length;
            // normalize progress value between CHUNKING and COMPLETING
            const min = this.self().PROGRESS_VALUES.CHUNKING;
            const max = this.self().PROGRESS_VALUES.COMPLETING;
            const nProgress = Math.min(Math.max(100*progress-min, min), max);
            this.getNode().getStatus().setProgress(nProgress);
            if (this.__uploadedParts.every(uploadedPart => uploadedPart["e_tag"] !== null)) {
              this.__checkCompleteUpload();
            }
          }
        } catch (err) {
          console.error(err);
          this.__abortUpload();
        }
      }
    },

    __uploadChunk: function(chunkBlob, chunkIdx) {
      return new Promise((resolve, reject) => {
        // From https://github.com/minio/cookbook/blob/master/docs/presigned-put-upload-via-browser.md
        const url = this.__presignedLinkData.resp.urls[chunkIdx];
        const xhr = new XMLHttpRequest();
        xhr.onload = () => {
          if (xhr.status == 200) {
            const eTag = xhr.getResponseHeader("etag");
            resolve(eTag);
          } else {
            reject(xhr.response);
          }
        };
        xhr.open("PUT", url, true);
        xhr.send(chunkBlob);
      });
    },

    // Use XMLHttpRequest to complete the upload to S3
    __checkCompleteUpload: function() {
      if (this.getNode()["fileUploadAbortRequested"]) {
        this.__abortUpload();
        return;
      }

      const presignedLinkData = this.__presignedLinkData;
      this.getNode().getStatus().setProgress(this.self().PROGRESS_VALUES.COMPLETING);
      const completeUrl = presignedLinkData.resp.links.complete_upload;
      const xhr = new XMLHttpRequest();
      xhr.onloadend = () => {
        const resp = JSON.parse(xhr.responseText);
        if ("error" in resp && resp["error"]) {
          console.error(resp["error"]);
          this.__abortUpload();
        } else if ("data" in resp) {
          if (xhr.status == 202) {
            console.log("waiting for completion", this.__fileMetadata.name);
            // @odeimaiz: we need to poll the received new location in the response
            // we do have links.state -> poll that link until it says ok
            // right now this kind of work if files are small and this happens fast
            this.__pollFileUploadState(resp["data"]["links"]["state"]);
          } else if (xhr.status == 200) {
            this.__completeUpload();
          }
        }
      };
      xhr.open("POST", completeUrl, true);
      xhr.setRequestHeader("Content-Type", "application/json");
      const body = {
        parts: this.__uploadedParts
      };
      xhr.send(JSON.stringify(body));
    },

    __pollFileUploadState: function(stateLink) {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", stateLink, true);
      xhr.setRequestHeader("Content-Type", "application/json");
      xhr.onloadend = () => {
        const resp = JSON.parse(xhr.responseText);
        if ("data" in resp && resp["data"] && resp["data"]["state"] === "ok") {
          this.__completeUpload(resp["data"]);
        } else {
          const interval = 2000;
          qx.event.Timer.once(() => this.__pollFileUploadState(stateLink), this, interval);
        }
      };
      xhr.send();
    },

    __completeUpload: function(completionData = null) {
      console.log("file upload completed", this.__fileMetadata.name);
      this.getNode()["fileUploadAbortRequested"] = false;

      this.__presignedLinkData = null;
      if (
        "location" in this.__fileMetadata &&
        "dataset" in this.__fileMetadata &&
        "path" in this.__fileMetadata &&
        "name" in this.__fileMetadata
      ) {
        const outFileValue = {
          store: this.__fileMetadata["location"],
          dataset: this.__fileMetadata["dataset"],
          path: this.__fileMetadata["path"],
          label: this.__fileMetadata["name"]
        };
        if (completionData) {
          if (completionData["e_tag"]) {
            outFileValue["eTag"] = completionData["e_tag"];
          }
          if (completionData["last_modified"]) {
            outFileValue["lastModified"] = completionData["last_modified"];
          }
        }
        osparc.file.FilePicker.setOutputValueFromStore(this.getNode(), outFileValue);
      } else {
        console.error("metadata info missing", this.__fileMetadata);
      }
      this.fireEvent("fileUploaded");
      this.getNode().fireEvent("fileUploaded");
    },

    __abortUpload: function() {
      this.getNode()["fileUploadAbortRequested"] = false;

      const aborted = () => {
        this.__presignedLinkData = null;
        // avoid interfering with the progress update
        setTimeout(() => this.fireEvent("uploadAborted"), osparc.desktop.StudyEditor.AUTO_SAVE_INTERVAL*2);
      };
      const abortUrl = this.__presignedLinkData.resp.links.abort_upload;
      if (abortUrl) {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", abortUrl, true);
        xhr.onload = () => aborted();
        xhr.send();
      } else {
        aborted();
      }
    }
  }
});
