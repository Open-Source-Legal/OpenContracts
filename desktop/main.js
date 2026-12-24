"use strict";

/**
 * OpenContracts as a desktop app: start the single-process backend
 * (docs/configuration/lite_profile.md) on a free local port, show it in a
 * window, stop it when the app quits.
 */

const path = require("node:path");
const { app, BrowserWindow, Menu, dialog, ipcMain, shell } = require("electron");

const { startBackend, stopBackend } = require("./backend");
const { linkDestination } = require("./links");
const { menuTemplate } = require("./menu");
const { signIn } = require("./session");

const WINDOW = { width: 1440, height: 900, minWidth: 960, minHeight: 640 };
const WEB_PREFERENCES = {
  contextIsolation: true,
  nodeIntegration: false,
  sandbox: true,
  preload: path.join(__dirname, "preload.js"),
};
const INK = "#1f2328";
const MUTED = "#6b7280";

// Documents and the database do not belong in a Windows profile that roams.
if (process.env.OC_DESKTOP_DATA_DIR) {
  app.setPath("userData", path.resolve(process.env.OC_DESKTOP_DATA_DIR));
} else if (process.platform === "win32" && process.env.LOCALAPPDATA) {
  app.setPath("userData", path.join(process.env.LOCALAPPDATA, app.getName()));
}

// A packaged app carries its Python runtime, the backend and the frontend
// build under resources/; a development run uses this checkout.
const resource = (...parts) =>
  app.isPackaged
    ? path.join(process.resourcesPath, ...parts)
    : path.resolve(__dirname, "..", ...parts);

const bundledPython = () =>
  process.platform === "win32"
    ? path.join(process.resourcesPath, "python", "python.exe")
    : path.join(process.resourcesPath, "python", "bin", "python3");

const config = () => ({
  python:
    process.env.OC_DESKTOP_PYTHON || (app.isPackaged ? bundledPython() : "python3"),
  backendDir:
    process.env.OC_DESKTOP_BACKEND_DIR || (app.isPackaged ? resource("backend") : resource()),
  frontendDir: app.isPackaged ? resource("frontend") : undefined,
  modelsDir: app.isPackaged ? resource("models") : undefined,
  dataDir: path.join(app.getPath("userData"), "data"),
  logFile: path.join(app.getPath("userData"), "backend.log"),
});

const STARTING_PAGE =
  "data:text/html;charset=utf-8," +
  encodeURIComponent(`<!doctype html><meta charset="utf-8"><title>OpenContracts</title>
<style>
  body { margin: 0; height: 100vh; display: grid; place-items: center; background: #fff;
         color: ${INK}; font: 15px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif; }
  main { max-width: 440px; padding: 32px; }
  h1 { font-size: 22px; font-weight: 650; margin: 0 0 12px; letter-spacing: -0.01em; }
  p { margin: 0; color: ${MUTED}; }
</style><main><h1>Starting OpenContracts</h1>
<p>Preparing your local workspace. The first start takes a little longer.</p></main>`);

let backendProcess = null;
let backendUrl = null;
let backendCredentials = null;
let session = null; // for the next page that asks (preload.js)
let quitting = false;

function failAndQuit(title, message) {
  if (quitting) return;
  quitting = true;
  dialog.showErrorBox(title, `${message}\n\nSee ${config().logFile} for details.`);
  app.quit();
}

/** Keep the window on the backend; other links open in the user's browser. */
function openElsewhere(target) {
  const destination = linkDestination(target, backendUrl);
  if (destination === "browser") shell.openExternal(target);
  return destination !== "app";
}

app.on("web-contents-created", (_event, contents) => {
  contents.on("will-navigate", (event, target) => {
    if (openElsewhere(target)) event.preventDefault();
  });
  contents.setWindowOpenHandler(({ url }) => ({
    action: openElsewhere(url) ? "deny" : "allow",
    // Not inherited: without the preload script the window could never sign in.
    overrideBrowserWindowOptions: { webPreferences: WEB_PREFERENCES },
  }));
});

ipcMain.on("take-session", (event) => {
  const fromBackend = linkDestination(event.senderFrame?.url, backendUrl) === "app";
  event.returnValue = fromBackend ? session : null;
  if (fromBackend) session = null;
});

/** Open the app signed in, or its login page when the account does not work. */
async function openSignedIn(window) {
  session = await signIn({ url: backendUrl, credentials: backendCredentials });
  if (window.isDestroyed()) return; // closed in the meantime
  await window.loadURL(session ? backendUrl : `${backendUrl}/login`);
}

/** Sign in again in the window the menu was used from; links can open more. */
async function signInAgain(window) {
  if (!backendUrl || !window || window.isDestroyed()) return;
  try {
    await openSignedIn(window);
  } catch (error) {
    // The page went elsewhere, or the window closed, while it was loading.
    console.warn(`Could not sign in again: ${error.message}`);
  }
}

function setMenu() {
  const template = menuTemplate({
    platform: process.platform,
    signInAgain,
    openDataFolder: () => shell.openPath(config().dataDir),
    openLog: () => shell.openPath(config().logFile),
    openLink: (url) => shell.openExternal(url),
  });
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

async function launch() {
  const window = new BrowserWindow({
    ...WINDOW,
    backgroundColor: "#ffffff",
    title: "OpenContracts",
    webPreferences: WEB_PREFERENCES,
  });
  setMenu();
  await window.loadURL(STARTING_PAGE);

  try {
    const { child, url, credentials } = await startBackend({
      ...config(),
      onSpawn: (spawned) => {
        backendProcess = spawned;
      },
    });
    if (quitting) return;
    backendUrl = url;
    backendCredentials = credentials;
    child.once("exit", () =>
      failAndQuit("OpenContracts stopped", "The OpenContracts backend stopped unexpectedly.")
    );
    await openSignedIn(window);
  } catch (error) {
    failAndQuit("OpenContracts could not start", error.message);
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.whenReady().then(launch);
  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", () => {
    quitting = true;
  });
  app.on("will-quit", (event) => {
    if (!backendProcess) return;
    // Let the backend shut down (and SQLite checkpoint) before the app exits.
    event.preventDefault();
    const child = backendProcess;
    backendProcess = null;
    stopBackend(child).finally(() => app.quit());
  });
}
