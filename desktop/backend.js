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
const ADMIN_USERNAME = "admin";
const ADMIN_EMAIL = "admin@localhost";
const PASSWORD_BYTES = 18;
const HEALTH_TIMEOUT_MS = 120_000;
const HEALTH_INTERVAL_MS = 500;
const HEALTH_REQUEST_TIMEOUT_MS = 2_000;
const STOP_GRACE_MS = 10_000;

/** A TCP port nothing is listening on right now. */
function findFreePort() {
  return new Promise((resolve, reject) => {
    const probe = net.createServer();
    probe.once("error", reject);
    probe.listen(0, HOST, () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

/**
 * The local administrator's credentials, generated on first run and kept
 * (owner-readable only) next to the data so later runs reuse them.
 */
function loadOrCreateCredentials(dataDir) {
  const file = path.join(dataDir, CREDENTIALS_FILE);
  if (fs.existsSync(file)) {
    return { ...JSON.parse(fs.readFileSync(file, "utf8")), created: false };
  }
  const credentials = {
    username: ADMIN_USERNAME,
    email: ADMIN_EMAIL,
    password: crypto.randomBytes(PASSWORD_BYTES).toString("base64url"),
  };
  fs.mkdirSync(dataDir, { recursive: true });
  fs.writeFileSync(file, JSON.stringify(credentials, null, 2), { mode: 0o600 });
  return { ...credentials, created: true };
}

/** Environment for the backend process. */
function backendEnv({ dataDir, frontendDir, credentials, baseEnv = process.env }) {
  const env = {
    ...baseEnv,
    DJANGO_SETTINGS_MODULE: "config.settings.lite",
    DJANGO_READ_DOT_ENV_FILE: "False",
    OC_LITE_DATA_DIR: dataDir,
    // Only used while there is no administrator; harmless afterwards.
    DJANGO_SUPERUSER_USERNAME: credentials.username,
    DJANGO_SUPERUSER_EMAIL: credentials.email,
    DJANGO_SUPERUSER_PASSWORD: credentials.password,
  };
  if (frontendDir) env.OC_LITE_FRONTEND_DIR = frontendDir;
  // A PostgreSQL URL inherited from a developer shell must not leak in.
  delete env.DATABASE_URL;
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
 * Spawn the backend and wait until it serves requests. `onSpawn` receives the
 * process at once, so the caller can stop it while it is still starting.
 */
async function startBackend({
  python,
  backendDir,
  dataDir,
  frontendDir,
  logFile,
  healthTimeoutMs,
  onSpawn = () => {},
}) {
  const credentials = loadOrCreateCredentials(dataDir);
  const port = await findFreePort();
  const url = `http://${HOST}:${port}`;
  const { command, args, cwd } = backendCommand({ python, backendDir, port });
  const log = fs.openSync(logFile, "a");
  const child = spawn(command, args, {
    cwd,
    env: backendEnv({ dataDir, frontendDir, credentials }),
    stdio: ["pipe", log, log],
    windowsHide: true,
  });
  fs.closeSync(log); // the child has its own copy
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
