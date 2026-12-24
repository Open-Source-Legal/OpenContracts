"use strict";

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

const resources = require("../scripts/prepare-resources");

/** A folder with the given empty files. */
function folderWith(...files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "oc-staged-"));
  for (const file of files) {
    fs.mkdirSync(path.dirname(path.join(root, file)), { recursive: true });
    fs.writeFileSync(path.join(root, file), "");
  }
  return root;
}

test("the backend is bundled without its test suite", () => {
  assert.deepEqual(
    resources.backendFiles([
      "manage.py",
      "opencontractserver/tests/fixtures/sample.pdf",
      "opencontractserver/pipeline/embedders/test_embedder.py",
    ]),
    ["manage.py", "opencontractserver/pipeline/embedders/test_embedder.py"]
  );
});

test("Python is laid out differently on Windows", () => {
  assert.equal(resources.pythonExecutable("py", "win32"), path.join("py", "python.exe"));
  assert.equal(resources.pythonExecutable("py", "darwin"), path.join("py", "bin", "python3"));
  assert.equal(resources.standardLibrary("py", "win32"), path.join("py", "Lib"));
  assert.equal(resources.standardLibrary("py", "linux"), path.join("py", "lib", "python3.12"));
});

test("test suites are removed from packages, test helpers are not", () => {
  const root = folderWith("pandas/tests/test_a.py", "numpy/core/tests/b.py", "django/test/client.py");
  resources.removePackageTests(root);
  assert.equal(fs.existsSync(path.join(root, "pandas/tests")), false);
  assert.equal(fs.existsSync(path.join(root, "numpy/core/tests")), false);
  assert.equal(fs.existsSync(path.join(root, "django/test/client.py")), true);
});

test("compiled files that Windows could not open are removed", () => {
  const long = path.join("package", "x".repeat(resources.MAX_COMPILED_PATH_LENGTH));
  const root = folderWith(`${long}.pyc`, `${long}.py`, "package/short.pyc");
  resources.removeLongCompiledPaths(root);
  assert.equal(fs.existsSync(path.join(root, `${long}.pyc`)), false);
  assert.equal(fs.existsSync(path.join(root, `${long}.py`)), true);
  assert.equal(fs.existsSync(path.join(root, "package/short.pyc")), true);
});

test("local files outside the Git index stay out of the installer", (t) => {
  const root = folderWith("manage.py", "config/local.json", "opencontractserver/notes.txt");
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  execFileSync("git", ["init", "-q"], { cwd: root });
  execFileSync("git", ["add", "manage.py"], { cwd: root });
  assert.deepEqual(resources.trackedBackendFiles(root), ["manage.py"]);
});
