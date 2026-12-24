"use strict";

/**
 * electron-builder hook. To find what to sign on macOS, @electron/osx-sign opens
 * every file of the app at once, and the bundled Python has more of them than a
 * process may open. After this, opening one file too many waits for its turn.
 */

const fs = require("node:fs");
const gracefulFs = require("graceful-fs");

module.exports = function queueOpenFiles() {
  gracefulFs.gracefulify(fs);
};
