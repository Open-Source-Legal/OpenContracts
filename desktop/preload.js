"use strict";

/**
 * Runs before the frontend's own scripts and stores the session the shell
 * signed in with. The main process hands it out once, and only to the backend's
 * own pages, so signing out in the app stays signed out.
 */

const { ipcRenderer } = require("electron");

const session = ipcRenderer.sendSync("take-session");
if (session) window.sessionStorage.setItem(session.key, session.value);
