"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

const backend = require("../backend");

const tempDir = () => fs.mkdtempSync(path.join(os.tmpdir(), "oc-desktop-"));

/** A fake `python`: a Node script the shell can spawn in place of the backend. */
function fakeBackend(dir, body) {
  const script = path.join(dir, "manage.py");
  fs.writeFileSync(script, body);
  return { python: process.execPath, backendDir: dir };
}

const SERVE_HEALTH = `
const http = require("node:http");
const port = Number(process.argv[process.argv.indexOf("--port") + 1]);
const fs = require("node:fs");
fs.writeFileSync(process.env.OC_LITE_DATA_DIR + "/seen-env.json", JSON.stringify({
  settings: process.env.DJANGO_SETTINGS_MODULE,
  user: process.env.DJANGO_SUPERUSER_USERNAME,
  hasPassword: Boolean(process.env.DJANGO_SUPERUSER_PASSWORD),
  databaseUrl: process.env.DATABASE_URL || null,
  args: process.argv.slice(2),
}));
http.createServer((request, response) => {
  response.writeHead(request.url === "/api/health/" ? 200 : 404);
  response.end("{}");
}).listen(port, "127.0.0.1");
process.stdin.resume().on("end", () => process.exit(0));
`;

test("findFreePort returns a port that can be bound", async () => {
  const port = await backend.findFreePort();
  await new Promise((resolve, reject) => {
    const server = net.createServer().once("error", reject);
    server.listen(port, backend.HOST, () => server.close(resolve));
  });
});

/** Start the fake backend on `dataDir`, stop it, and return its port. */
async function runOnce(dataDir) {
  const { child, url } = await backend.startBackend({
    ...fakeBackend(tempDir(), SERVE_HEALTH),
    dataDir,
    logFile: path.join(dataDir, "backend.log"),
  });
  await backend.stopBackend(child);
  return Number(new URL(url).port);
}

test("the app keeps its address, which what the frontend remembers is tied to", async () => {
  const dataDir = tempDir();
  const first = await runOnce(dataDir);
  assert.equal(await runOnce(dataDir), first);
});

test("a port that was taken in the meantime is replaced for good", async () => {
  const dataDir = tempDir();
  const first = await runOnce(dataDir);
  const other = net.createServer();
  await new Promise((resolve) => other.listen(first, backend.HOST, resolve));
  const second = await runOnce(dataDir);
  await new Promise((resolve) => other.close(resolve));
  assert.notEqual(second, first);
  assert.equal(await runOnce(dataDir), second);
});

test("a damaged port file does not stop the app", async () => {
  for (const content of ["", "not a port", "0", "-1", "70000", "80.5"]) {
    const dataDir = tempDir();
    fs.writeFileSync(path.join(dataDir, "port"), content);
    assert.ok((await runOnce(dataDir)) > 0, content);
  }
});

test("credentials are generated once, kept private and reused", () => {
  const dir = tempDir();
  const first = backend.loadOrCreateCredentials(dir);
  assert.equal(first.username, "admin");
  assert.ok(first.password.length >= 20);
  if (process.platform !== "win32") {
    const mode = fs.statSync(path.join(dir, "admin-credentials.json")).mode & 0o777;
    assert.equal(mode, 0o600);
  }
  const second = backend.loadOrCreateCredentials(dir);
  assert.equal(second.password, first.password);
  assert.notEqual(backend.loadOrCreateCredentials(tempDir()).password, first.password);
});

test("backend environment selects the lite profile and the app's own Python", () => {
  const env = backend.backendEnv({
    dataDir: "/data",
    frontendDir: "/frontend",
    credentials: { username: "admin", email: "a@b", password: "pw" },
    modelsDir: "/models",
    baseEnv: {
      PATH: "/bin",
      OC_LITE_DATABASE: "/another/workspace.sqlite3",
      DATABASE_URL: "postgres://elsewhere",
      PYTHONHOME: "/usr",
      PYTHONPATH: "/home/me/lib",
    },
  });
  assert.equal(env.DJANGO_SETTINGS_MODULE, "config.settings.lite");
  assert.equal(env.OC_LITE_DATA_DIR, "/data");
  assert.equal(env.OC_LITE_FRONTEND_DIR, "/frontend");
  assert.equal(env.DJANGO_SUPERUSER_PASSWORD, "pw");
  assert.equal(env.PATH, "/bin");
  for (const inherited of ["DATABASE_URL", "OC_LITE_DATABASE", "PYTHONHOME", "PYTHONPATH"]) {
    assert.equal(inherited in env, false, inherited);
  }
  assert.equal(env.PYTHONNOUSERSITE, "1");
  assert.equal(env.NLTK_DATA, path.join("/models", "nltk"));
  assert.equal(env.LOCAL_EMBEDDER_BUNDLED_DIR, path.join("/models", "embedder"));
  const fromCheckout = backend.backendEnv({
    dataDir: "/data",
    credentials: { username: "admin", email: "a@b", password: "pw" },
    baseEnv: {},
  });
  assert.equal("OC_LITE_FRONTEND_DIR" in fromCheckout, false);
  assert.equal("NLTK_DATA" in fromCheckout, false);
});

test("backend command runs run_lite on the loopback interface", () => {
  assert.deepEqual(backend.backendCommand({ python: "py", backendDir: "/app", port: 8123 }), {
    command: "py",
    args: [
      "manage.py",
      "run_lite",
      "--host",
      "127.0.0.1",
      "--port",
      "8123",
      "--stop-with-stdin",
    ],
    cwd: "/app",
  });
});

test("waitForHealth resolves once the server answers", async () => {
  const server = http.createServer((request, response) => {
    response.writeHead(request.url === "/api/health/" ? 200 : 404).end();
  });
  await new Promise((resolve) => server.listen(0, backend.HOST, resolve));
  try {
    await backend.waitForHealth(`http://${backend.HOST}:${server.address().port}`, {
      timeoutMs: 5000,
      intervalMs: 50,
    });
  } finally {
    server.close();
  }
});

test("waitForHealth rejects when the backend exits or never answers", async () => {
  const url = `http://${backend.HOST}:${await backend.findFreePort()}`;
  await assert.rejects(
    backend.waitForHealth(url, { timeoutMs: 5000, intervalMs: 50, hasExited: () => true }),
    /exited during startup/
  );
  await assert.rejects(
    backend.waitForHealth(url, { timeoutMs: 300, intervalMs: 50 }),
    /did not start within/
  );
});

test("startBackend spawns the backend, waits for it, and stopBackend ends it", async () => {
  const dataDir = tempDir();
  const fake = fakeBackend(tempDir(), SERVE_HEALTH);
  const { child, url, credentials } = await backend.startBackend({
    ...fake,
    dataDir,
    logFile: path.join(dataDir, "backend.log"),
  });
  try {
    assert.match(url, /^http:\/\/127\.0\.0\.1:\d+$/);
    assert.equal(credentials.username, "admin");
    const seen = JSON.parse(fs.readFileSync(path.join(dataDir, "seen-env.json"), "utf8"));
    assert.equal(seen.settings, "config.settings.lite");
    assert.equal(seen.user, "admin");
    assert.equal(seen.hasPassword, true);
    assert.equal(seen.databaseUrl, null);
    assert.deepEqual(seen.args.slice(0, 1), ["run_lite"]);
  } finally {
    await backend.stopBackend(child);
  }
  // Exit code 0, not a signal: it was asked to stop and did.
  assert.equal(child.exitCode, 0);
  await backend.stopBackend(child); // stopping twice is harmless
});

test("the log of the previous run is kept", async () => {
  const dataDir = tempDir();
  const logFile = path.join(dataDir, "backend.log");
  for (const code of [3, 4]) {
    const fake = fakeBackend(tempDir(), `console.log("exit ${code}"); process.exit(${code});`);
    await assert.rejects(backend.startBackend({ ...fake, dataDir, logFile }));
  }
  assert.equal(fs.readFileSync(logFile, "utf8").trim(), "exit 4");
  assert.equal(fs.readFileSync(`${logFile}.previous`, "utf8").trim(), "exit 3");
});

test("a log that cannot be replaced or written does not stop the app", async () => {
  const start = async (logFile) => {
    const dataDir = tempDir();
    const { child } = await backend.startBackend({
      ...fakeBackend(tempDir(), `console.log("started");${SERVE_HEALTH}`),
      dataDir,
      logFile,
    });
    await backend.stopBackend(child);
  };
  // As when another program has the log open on Windows: it cannot be renamed.
  const logFile = path.join(tempDir(), "backend.log");
  fs.writeFileSync(logFile, "previous run\n");
  fs.mkdirSync(path.join(`${logFile}.previous`, "in-the-way"), { recursive: true });
  await start(logFile);
  assert.equal(fs.readFileSync(logFile, "utf8"), "previous run\nstarted\n");
  // And when it cannot even be opened.
  await start(path.join(tempDir(), "missing", "backend.log"));
});

test("embedding models can be chosen and downloaded in a packaged app", () => {
  const env = backend.backendEnv({
    dataDir: "/data",
    modelsDir: "/models",
    credentials: { username: "admin", email: "a@b", password: "pw" },
    baseEnv: { LOCAL_EMBEDDER_CACHE_DIR: "/mine", LOCAL_EMBEDDER_MODEL: "another/model" },
  });
  assert.equal(env.LOCAL_EMBEDDER_CACHE_DIR, "/mine");
  assert.equal(env.LOCAL_EMBEDDER_MODEL, "another/model");
  assert.equal("HF_HUB_OFFLINE" in env, false);
});

test("startBackend reports a backend that dies on startup", async () => {
  const dataDir = tempDir();
  const fake = fakeBackend(tempDir(), "process.exit(3);");
  await assert.rejects(
    backend.startBackend({ ...fake, dataDir, logFile: path.join(dataDir, "backend.log") }),
    /exited during startup/
  );
});

test("a backend that is still starting can be stopped", async () => {
  const dataDir = tempDir();
  // Never answers its health check.
  const fake = fakeBackend(
    tempDir(),
    'process.stdin.resume().on("end", () => process.exit(0));'
  );
  let stopped;
  await assert.rejects(
    backend.startBackend({
      ...fake,
      dataDir,
      logFile: path.join(dataDir, "backend.log"),
      onSpawn: (child) => {
        stopped = backend.stopBackend(child);
      },
    }),
    /exited during startup/
  );
  await stopped;
});

test("stopBackend kills a backend that ignores the request", async () => {
  const dataDir = tempDir();
  const fake = fakeBackend(tempDir(), `${SERVE_HEALTH}
process.stdin.removeAllListeners("end");`);
  const { child } = await backend.startBackend({
    ...fake,
    dataDir,
    logFile: path.join(dataDir, "backend.log"),
  });
  await backend.stopBackend(child, { graceMs: 200 });
  assert.equal(child.signalCode, "SIGKILL");
});

test("startBackend reports a Python that does not exist", async () => {
  const dataDir = tempDir();
  await assert.rejects(
    backend.startBackend({
      python: path.join(dataDir, "no-such-python"),
      backendDir: dataDir,
      dataDir,
      logFile: path.join(dataDir, "backend.log"),
    }),
    /exited during startup/
  );
});
