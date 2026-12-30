"use strict";

/**
 * Drives an installed app as a user would, with nothing mocked: first start,
 * upload a PDF, wait for it to be parsed, search it by meaning, open it, quit,
 * start again.
 *
 *   OC_DESKTOP_APP=<path to the app's executable> npm run test:installed
 */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { _electron } = require("playwright-core");

const APP = process.env.OC_DESKTOP_APP;
const SAMPLE_PDF = path.resolve(
  __dirname,
  "../../opencontractserver/tests/fixtures/sample.pdf"
);
const SCREENSHOTS = path.resolve(__dirname, "../dist/screenshots");
const START_TIMEOUT_MS = 300_000;
const PROCESSING_TIMEOUT_MS = 180_000;
const PAGE_TIMEOUT_MS = 60_000;
const POLL_MS = 1_000;

// Programs the app must not depend on, because most computers lack them.
const DECOYS = ["pdftoppm", "pdfinfo", "tesseract", "python", "python3", "node"];

// One word, so that it is also the corpus's part of an address.
const CORPUS = "Leases";

// The sample defines marriage and never says "matrimony": only the embedding
// model can connect the two.
const SEARCH = "matrimony";
const ANSWER = /marriage/i;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(what, timeoutMs, condition) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const result = await condition();
    if (result) return result;
    await sleep(POLL_MS);
  }
  throw new Error(`Timed out: ${what}`);
}

/** A folder of programs that only fail, to go first on the PATH. */
function decoys() {
  const folder = fs.mkdtempSync(path.join(os.tmpdir(), "oc-decoys-"));
  for (const name of DECOYS) {
    fs.writeFileSync(path.join(folder, name), "#!/bin/sh\nexit 1\n", { mode: 0o755 });
  }
  return folder;
}

/** Start the app and wait until its window shows the frontend, signed in. */
async function start(dataDir) {
  const began = Date.now();
  const env = { ...process.env, OC_DESKTOP_DATA_DIR: dataDir };
  delete env.TELEMETRY_ENABLED; // as on a user's computer: off by itself
  if (process.platform !== "win32") env.PATH = `${decoys()}:${env.PATH}`;
  const app = await _electron.launch({
    executablePath: APP,
    // Chromium's sandbox does not work for root, which containers run as.
    args: process.getuid?.() === 0 ? ["--no-sandbox"] : [],
    env,
    timeout: START_TIMEOUT_MS,
  });
  const window = await app.firstWindow();
  const problems = [];
  window.on("pageerror", (error) => problems.push(String(error)));
  window.on("console", (message) => {
    if (message.type() === "error") console.log(`Browser: ${message.text()}`);
  });
  await window.waitForURL(/^http:\/\/127\.0\.0\.1:\d+\//, { timeout: START_TIMEOUT_MS });
  const seconds = ((Date.now() - began) / 1000).toFixed(1);
  console.log(`Backend ready after ${seconds}s at ${new URL(window.url()).origin}`);
  assert.doesNotMatch(window.url(), /\/login/, "the app opens signed in");
  // The data folder is named after it.
  assert.equal(await app.evaluate(({ app }) => app.getName()), "OpenContracts");
  return { app, window, problems, origin: new URL(window.url()).origin };
}

/** GraphQL as the signed-in frontend sends it: from the page, with its token. */
async function graphql(window, query, variables = {}) {
  const body = await window.evaluate(
    async ([text, values]) => {
      const { token } = JSON.parse(sessionStorage.getItem("oc_local_auth_session"));
      const response = await fetch("/graphql/", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ query: text, variables: values }),
      });
      return response.json();
    },
    [query, variables]
  );
  assert.equal(body.errors, undefined, JSON.stringify(body.errors));
  return body.data;
}

const screenshot = (window, name) =>
  window.screenshot({ path: path.join(SCREENSHOTS, `${process.platform}-${name}.png`) });

const isServing = (origin) =>
  fetch(`${origin}/api/health/`).then(
    () => true,
    () => false
  );

async function quit({ app, origin }) {
  await app.close();
  await until("the backend stops with the app", PAGE_TIMEOUT_MS, async () => !(await isServing(origin)));
}

/** One start of the app: `steps` get the running app, which quits afterwards. */
async function run(dataDir, steps) {
  const running = await start(dataDir);
  try {
    await steps(running);
  } catch (error) {
    await screenshot(running.window, "failure");
    throw error;
  } finally {
    await quit(running);
  }
}

/** Every file below `folder` with its size and date. */
function snapshot(folder) {
  const files = fs.readdirSync(folder, { recursive: true, withFileTypes: true });
  return files
    .filter((entry) => entry.isFile())
    .map((entry) => {
      const file = path.join(entry.parentPath, entry.name);
      const { size, mtimeMs } = fs.statSync(file);
      return `${file} ${size} ${mtimeMs}`;
    })
    .sort();
}

const resourcesOf = (app) => app.evaluate(() => process.resourcesPath);

const notice = (window) => window.getByRole("dialog", { name: /where your data is kept/i });

/**
 * The first start says where the data is. The hosted demo's terms do not apply,
 * and no usage statistics are sent (it would name PostHog).
 */
async function readNotice(window) {
  await notice(window).waitFor({ timeout: PAGE_TIMEOUT_MS });
  await screenshot(window, "first-start");
  assert.doesNotMatch(await notice(window).innerText(), /demo|deleted|CC0|PostHog/i);
  await window.getByRole("button", { name: "Continue", exact: true }).click();
  await notice(window).waitFor({ state: "detached", timeout: PAGE_TIMEOUT_MS });
}

async function firstRun({ app, window, problems, origin }) {
  const resources = await resourcesOf(app);
  const installed = snapshot(resources);
  const { me } = await graphql(window, "{ me { username isSuperuser } }");
  assert.deepEqual(me, { username: "admin", isSuperuser: true });
  await readNotice(window);

  // The corpus every account starts with, before anything was uploaded to it.
  await window.goto(`${origin}/corpuses`);
  await window.getByText("My Documents", { exact: true }).first().click();
  await window.waitForURL(/\/c\/[^/]+\/My-Documents/, { timeout: PAGE_TIMEOUT_MS });

  const { createCorpus } = await graphql(
    window,
    `mutation ($title: String!) {
       createCorpus(title: $title, description: "Installed app") { ok objId } }`,
    { title: CORPUS }
  );
  const { uploadDocument } = await graphql(
    window,
    `mutation ($file: String!, $corpus: ID) {
       uploadDocument(base64FileString: $file, filename: "sample.pdf", title: "Sample",
         description: "Installed app", makePublic: false, addToCorpusId: $corpus) {
         ok message document { id } } }`,
    { file: fs.readFileSync(SAMPLE_PDF).toString("base64"), corpus: createCorpus.objId }
  );
  assert.ok(uploadDocument.ok, uploadDocument.message);

  const began = Date.now();
  const document = await until("the PDF is parsed", PROCESSING_TIMEOUT_MS, async () => {
    const { document: current } = await graphql(
      window,
      `query ($id: ID!) { document(id: $id) {
         slug creator { slug } backendLock processingStatus pageCount icon } }`,
      { id: uploadDocument.document.id }
    );
    assert.notEqual(current.processingStatus, "FAILED");
    return current.backendLock ? null : current;
  });
  assert.equal(document.processingStatus, "COMPLETED");
  assert.equal(document.pageCount, 9);
  assert.ok(document.icon, "the PDF has a thumbnail, drawn without Poppler");

  const [hit] = await until("search by meaning finds it", PROCESSING_TIMEOUT_MS, async () => {
    const { semanticSearch } = await graphql(
      window,
      `query ($text: String!, $corpus: ID) {
         semanticSearch(query: $text, corpusId: $corpus, limit: 3) { annotation { rawText } } }`,
      { text: SEARCH, corpus: createCorpus.objId }
    );
    // Passages become searchable one after the other.
    return ANSWER.test(semanticSearch[0]?.annotation.rawText) ? semanticSearch : null;
  });
  console.log(
    `Parsed and searchable after ${((Date.now() - began) / 1000).toFixed(1)}s; ` +
      `"${SEARCH}" finds: ${hit.annotation.rawText.slice(0, 80)}`
  );

  await window.goto(`${origin}/documents`);
  await window.getByText("Sample").first().waitFor({ timeout: PAGE_TIMEOUT_MS });
  await screenshot(window, "documents");
  const owner = `${origin}/d/${document.creator.slug}`;
  // In its corpus the PDF comes from the browser's copy, otherwise from the server.
  for (const address of [`${owner}/${document.slug}`, `${owner}/${CORPUS}/${document.slug}`]) {
    await window.goto(address);
    await window.locator("canvas").first().waitFor({ timeout: PAGE_TIMEOUT_MS });
  }
  await sleep(3 * POLL_MS); // let the page finish drawing for the picture
  await screenshot(window, "document");
  // The Word viewer is WebAssembly. This is the smallest module there is.
  const wasm = () => WebAssembly.compile(Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0)).then(Boolean);
  assert.ok(await window.evaluate(wasm), "the page may run WebAssembly");
  assert.deepEqual(problems, []);
  // Before it quits: the files of an AppImage are there only while it runs.
  assert.deepEqual(snapshot(resources), installed, "the app must not change its own files");
}

async function secondRun({ window }) {
  const { documents } = await graphql(window, "{ documents { edges { node { title } } } }");
  const titles = documents.edges.map((edge) => edge.node.title);
  assert.ok(titles.includes("Sample"), `the document is still there: ${titles}`);
  // The header's name: in a small window, its links are behind a menu button.
  await window
    .getByText("[OpenContracts]", { exact: true })
    .first()
    .waitFor({ timeout: PAGE_TIMEOUT_MS });
  await sleep(3 * POLL_MS); // the notice would open by now
  assert.equal(await notice(window).count(), 0, "the notice was already read");
}

async function main() {
  assert.ok(APP, "Set OC_DESKTOP_APP to the executable of the installed app.");
  fs.mkdirSync(SCREENSHOTS, { recursive: true });
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), "oc installed app ü "));
  try {
    await run(dataDir, firstRun);
    await run(dataDir, secondRun);
    console.log("The installed app works.");
  } catch (error) {
    const log = path.join(dataDir, "backend.log");
    if (fs.existsSync(log)) console.error(fs.readFileSync(log, "utf8").slice(-8000));
    throw error;
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true, maxRetries: 5, retryDelay: POLL_MS });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
