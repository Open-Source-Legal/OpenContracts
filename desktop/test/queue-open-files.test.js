"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { after, before, test } = require("node:test");

const queueOpenFiles = require("../scripts/queue-open-files");

const OPEN_FILES_LIMIT = 100;
const FILES = 2000;

let folder;

/** Make fs.open fail as it does in a process that has too many files open. */
function limitOpenFiles() {
  const { open, close } = fs;
  let opened = 0;
  fs.open = (file, ...rest) => {
    const callback = rest.pop();
    if (opened >= OPEN_FILES_LIMIT) {
      const error = Object.assign(new Error("EMFILE: too many open files"), { code: "EMFILE" });
      process.nextTick(callback, error);
      return;
    }
    opened++;
    open(file, ...rest, callback);
  };
  fs.close = (descriptor, callback) => {
    opened--;
    close(descriptor, callback);
  };
}

/** The search for files to sign, which picks up fs.open when it is loaded. */
function findFilesToSign() {
  for (const file of Object.keys(require.cache)) {
    if (/osx-sign|isbinaryfile/.test(file)) delete require.cache[file];
  }
  return require("@electron/osx-sign/dist/cjs/util").walkAsync(folder);
}

before(() => {
  folder = fs.mkdtempSync(path.join(os.tmpdir(), "oc-signing-"));
  for (let i = 0; i < FILES; i++) {
    fs.writeFileSync(path.join(folder, `${i}.so`), Buffer.from([0, 1, 2, 3]));
  }
  limitOpenFiles();
});

after(() => fs.rmSync(folder, { recursive: true }));

test("an app with more files than a process may open can be signed", async () => {
  await assert.rejects(findFilesToSign(), { code: "EMFILE" }, "the hook is still needed");
  queueOpenFiles();
  assert.equal((await findFilesToSign()).length, FILES);
});
