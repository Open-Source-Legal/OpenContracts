"use strict";

/**
 * Starts and stops the OpenContracts lite backend (`manage.py run_lite`) for
 * the desktop shell. No Electron imports, so `node --test` can exercise it.
 */

const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");
const { spawn } = require("node:child_process");

const HOST = "127.0.0.1";
const HEALTH_PATH = "/api/health/";
const CREDENTIALS_FILE = "admin-credentials.json";
const PORT_FILE = "port";
const MAX_PORT = 65_535;
const ADMIN_USERNAME = "admin";
const ADMIN_EMAIL = "admin@localhost";
const PASSWORD_BYTES = 18;
// Generous: a virus scanner reads the whole installation on its first start. A
// backend that fails is noticed at once, whatever this says.
const HEALTH_TIMEOUT_MS = 300_000;
const HEALTH_INTERVAL_MS = 500;
const HEALTH_REQUEST_TIMEOUT_MS = 2_000;
const STOP_GRACE_MS = 10_000;

/** A TCP port nothing is listening on right now: `preferred`, if it is free. */
function findFreePort(preferred = 0) {
  return new Promise((resolve, reject) => {
    const probe = net.createServer();
    probe.once("error", (error) => (preferred ? resolve(findFreePort()) : reject(error)));
    probe.listen(preferred, HOST, () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

/**
 * The port of the last run, if it is still free. The window stores what the
 * frontend remembers (settings, the notice already read) by address, port
 * included: under another port all of that would be gone.
 */
async function choosePort(dataDir) {
  const file = path.join(dataDir, PORT_FILE);
  const last = fs.existsSync(file) ? Number(fs.readFileSync(file, "utf8")) : 0;
  const usable = Number.isInteger(last) && last > 0 && last <= MAX_PORT;
  const port = await findFreePort(usable ? last : 0);
  if (port !== last) fs.writeFileSync(file, String(port));
  return port;
}

/**
 * The local administrator's credentials, generated on first run and kept
 * (owner-readable only) next to the data so later runs reuse them.
 */
function loadOrCreateCredentials(dataDir) {
  const file = path.join(dataDir, CREDENTIALS_FILE);
  if (fs.existsSync(file)) {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  }
  const credentials = {
    username: ADMIN_USERNAME,
    email: ADMIN_EMAIL,
    password: crypto.randomBytes(PASSWORD_BYTES).toString("base64url"),
  };
  fs.mkdirSync(dataDir, { recursive: true });
  fs.writeFileSync(file, JSON.stringify(credentials, null, 2), { mode: 0o600 });
  return credentials;
}

/**
 * Environment for the backend process. `modelsDir` holds the models and language
 * data a packaged app brings along, so that it needs no download.
 */
function backendEnv({ dataDir, frontendDir, modelsDir, credentials, baseEnv = process.env }) {
  const env = {
    ...baseEnv,
    // The user's own Python setup must not change the app's, nor the app its
    // own files: they are read-only, or signed. Windows defaults to a legacy
    // text encoding.
    PYTHONNOUSERSITE: "1",
    PYTHONDONTWRITEBYTECODE: "1",
    PYTHONUTF8: "1",
    PYTHONUNBUFFERED: "1",
    DJANGO_SETTINGS_MODULE: "config.settings.lite",
    DJANGO_READ_DOT_ENV_FILE: "False",
    OC_LITE_DATA_DIR: dataDir,
    // Only used while there is no administrator; harmless afterwards.
    DJANGO_SUPERUSER_USERNAME: credentials.username,
    DJANGO_SUPERUSER_EMAIL: credentials.email,
    DJANGO_SUPERUSER_PASSWORD: credentials.password,
  };
  if (frontendDir) env.OC_LITE_FRONTEND_DIR = frontendDir;
  if (modelsDir) {
    env.NLTK_DATA = path.join(modelsDir, "nltk");
    env.LOCAL_EMBEDDER_BUNDLED_DIR = path.join(modelsDir, "embedder");
  }
  // Inherited from a developer shell, these would break or redirect the backend.
  for (const name of ["DATABASE_URL", "OC_LITE_DATABASE", "PYTHONHOME", "PYTHONPATH"]) delete env[name];
  return env;
}

/**
 * The command line that runs the backend on `port`. It stops when its standard
 * input closes: that is how stopBackend asks (Windows has no SIGTERM), and it
 * happens by itself when the shell crashes, so no backend is left behind.
 */
function backendCommand({ python, backendDir, port }) {
  return {
    command: python,
    args: ["manage.py", "run_lite", "--host", HOST, "--port", String(port), "--stop-with-stdin"],
    cwd: backendDir,
  };
}

function isHealthy(url) {
  return new Promise((resolve) => {
    const request = http.get(
      `${url}${HEALTH_PATH}`,
      { timeout: HEALTH_REQUEST_TIMEOUT_MS },
      (response) => {
        response.resume();
        resolve(response.statusCode === 200);
      }
    );
    request.on("timeout", () => request.destroy());
    request.on("error", () => resolve(false));
  });
}

/**
 * Resolve once the backend answers its health check; reject if it exits
 * first (`hasExited`) or does not come up in time.
 */
async function waitForHealth(
  url,
  { timeoutMs = HEALTH_TIMEOUT_MS, intervalMs = HEALTH_INTERVAL_MS, hasExited = () => false } = {}
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (hasExited()) throw new Error("The OpenContracts backend exited during startup.");
    if (await isHealthy(url)) return;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  throw new Error(`The OpenContracts backend did not start within ${timeoutMs / 1000}s.`);
}

/**
 * Start a new log and keep the previous one: it explains a crash. On Windows
 * another program can lock the file. The app then goes on with the old log, or
 * without one ("ignore"), rather than not start.
 */
function openLog(logFile) {
  try {
    if (fs.existsSync(logFile)) fs.renameSync(logFile, `${logFile}.previous`);
  } catch (error) {
    console.warn(`Could not start a new log: ${error.message}`);
  }
  try {
    return fs.openSync(logFile, "a");
  } catch (error) {
    console.warn(`Running without a log: ${error.message}`);
    return "ignore";
  }
}

/**
 * Spawn the backend and wait until it serves requests. `onSpawn` receives the
 * process at once, so the caller can stop it while it is still starting.
 */
async function startBackend({
  python,
  backendDir,
  dataDir,
  frontendDir,
  modelsDir,
  logFile,
  healthTimeoutMs,
  onSpawn = () => {},
}) {
  const credentials = loadOrCreateCredentials(dataDir);
  const port = await choosePort(dataDir);
  const url = `http://${HOST}:${port}`;
  const { command, args, cwd } = backendCommand({ python, backendDir, port });
  const log = openLog(logFile);
  const child = spawn(command, args, {
    cwd,
    env: backendEnv({ dataDir, frontendDir, modelsDir, credentials }),
    stdio: ["pipe", log, log],
    windowsHide: true,
  });
  if (log !== "ignore") fs.closeSync(log); // the child has its own copy
  // Writing to or closing the pipe of a process that just died is not news.
  child.stdin.on("error", () => {});
  let exited = false;
  child.once("exit", () => {
    exited = true;
  });
  child.once("error", () => {
    exited = true;
  });
  onSpawn(child);
  try {
    await waitForHealth(url, { hasExited: () => exited, timeoutMs: healthTimeoutMs });
  } catch (error) {
    await stopBackend(child);
    throw error;
  }
  return { child, url, credentials };
}

/** Ask the backend to stop, and force it if it has not within the grace period. */
function stopBackend(child, { graceMs = STOP_GRACE_MS } = {}) {
  return new Promise((resolve) => {
    const neverStarted = child && child.pid === undefined;
    if (!child || neverStarted || child.exitCode !== null || child.signalCode !== null) {
      resolve();
      return;
    }
    const force = setTimeout(() => child.kill("SIGKILL"), graceMs);
    child.once("exit", () => {
      clearTimeout(force);
      resolve();
    });
    child.stdin.end();
  });
}

module.exports = {
  HOST,
  backendCommand,
  backendEnv,
  findFreePort,
  loadOrCreateCredentials,
  startBackend,
  stopBackend,
  waitForHealth,
};
