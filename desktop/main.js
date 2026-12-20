"use strict";

/**
 * Reference desktop shell for the OpenContracts lite run profile
 * (docs/configuration/lite_profile.md): start the single-process backend on a
 * free local port, show it in a window, stop it when the app quits.
 */

const path = require("node:path");
const { app, BrowserWindow, dialog } = require("electron");

const { startBackend, stopBackend } = require("./backend");

const WINDOW = { width: 1440, height: 900, minWidth: 960, minHeight: 640 };
const INK = "#1f2328";
const MUTED = "#6b7280";
const ACCENT = "#f26d5b";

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
  dataDir: path.join(app.getPath("userData"), "data"),
  logFile: path.join(app.getPath("userData"), "backend.log"),
});

const escapeHtml = (text) =>
  String(text).replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );

const page = (body) =>
  "data:text/html;charset=utf-8," +
  encodeURIComponent(`<!doctype html><meta charset="utf-8"><title>OpenContracts</title>
<style>
  body { margin: 0; height: 100vh; display: grid; place-items: center; background: #fff;
         color: ${INK}; font: 15px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif; }
  main { max-width: 440px; padding: 32px; }
  h1 { font-size: 22px; font-weight: 650; margin: 0 0 12px; letter-spacing: -0.01em; }
  p { margin: 0 0 20px; color: ${MUTED}; }
  dl { margin: 0 0 28px; display: grid; grid-template-columns: auto 1fr; gap: 8px 20px; }
  dt { color: ${MUTED}; } dd { margin: 0; font-family: ui-monospace, Menlo, monospace; }
  a { display: inline-block; padding: 10px 18px; border-radius: 10px; background: ${ACCENT};
      color: #fff; font-weight: 600; text-decoration: none; }
</style><main>${body}</main>`);

const startingPage = () =>
  page("<h1>Starting OpenContracts</h1><p>Preparing your local workspace…</p>");

const welcomePage = (url, credentials) =>
  page(`<h1>Your workspace is ready</h1>
<p>A local administrator account was created for you. These details are also
saved with your data.</p>
<dl><dt>Username</dt><dd id="username">${escapeHtml(credentials.username)}</dd>
<dt>Password</dt><dd id="password">${escapeHtml(credentials.password)}</dd></dl>
<a id="continue" href="${url}/login">Continue to sign in</a>`);

let backendProcess = null;

async function launch() {
  const window = new BrowserWindow({
    ...WINDOW,
    backgroundColor: "#ffffff",
    title: "OpenContracts",
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  await window.loadURL(startingPage());

  const settings = config();
  try {
    const { child, url, credentials } = await startBackend(settings);
    backendProcess = child;
    await window.loadURL(
      credentials.created ? welcomePage(url, credentials) : `${url}/login`
    );
  } catch (error) {
    dialog.showErrorBox(
      "OpenContracts could not start",
      `${error.message}\n\nSee ${settings.logFile} for details.`
    );
    app.quit();
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.whenReady().then(launch);
  app.on("window-all-closed", () => app.quit());
  app.on("will-quit", (event) => {
    if (!backendProcess) return;
    // Let the backend shut down (and SQLite checkpoint) before the app exits.
    event.preventDefault();
    const child = backendProcess;
    backendProcess = null;
    stopBackend(child).finally(() => app.quit());
  });
}
