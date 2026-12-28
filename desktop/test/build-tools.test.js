"use strict";

/**
 * `overrides` in package.json gives electron-builder 26 newer major versions of
 * tar and minimatch than it asks for: the ones it asks for have known
 * vulnerabilities. These tests run its own code with them. electron-builder 27
 * asks for the patched versions itself; delete the overrides and this file then.
 */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const { createRequire } = require("node:module");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

const { FileMatcher } = require("app-builder-lib/out/fileMatcher");
const { extractArchive } = require("app-builder-lib/out/util/electronGet");

const requireFromBuilder = createRequire(require.resolve("app-builder-lib"));
const requireFromNodeGyp = createRequire(require.resolve("node-gyp/package.json"));

function temporaryFolder(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "oc-build-tools-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

test("electron-builder unpacks the tools it downloads", async (t) => {
  const root = temporaryFolder(t);
  const tool = path.join(root, "source", "tool-1.0", "bin", "tool");
  fs.mkdirSync(path.dirname(tool), { recursive: true });
  fs.writeFileSync(tool, "a program");
  const file = path.join(root, "tool.tar.gz");
  await requireFromBuilder("tar").create(
    { file, gzip: true, cwd: path.join(root, "source") },
    ["tool-1.0"]
  );

  const unpacked = path.join(root, "unpacked");
  await extractArchive(file, unpacked);

  assert.equal(
    fs.readFileSync(path.join(unpacked, "bin", "tool"), "utf8"),
    "a program"
  );
});

test("electron-builder packs only the files its patterns name", () => {
  const app = path.resolve("app");
  const packed = new FileMatcher(app, app, (text) => text, ["*.js", "!menu.js"]).createFilter();
  const isPacked = (...parts) =>
    packed(path.join(app, ...parts), { isDirectory: () => false });

  assert.equal(isPacked("main.js"), true);
  assert.equal(isPacked("menu.js"), false);
  assert.equal(isPacked("package-lock.json"), false);
  assert.equal(isPacked("test", "links.test.js"), false);
});

// node-gyp pipes a download into tar, which tar 8 does another way than tar 7.
// With a node-gyp for the other version, only building a native module fails.
test("node-gyp gets a version of tar it was written for", () => {
  const { satisfies } = requireFromNodeGyp("semver");
  const { version } = requireFromNodeGyp("tar/package.json");
  const { tar: wanted } = requireFromNodeGyp("./package.json").dependencies;

  assert.ok(satisfies(version, wanted), `tar ${version} is not ${wanted}`);
});
