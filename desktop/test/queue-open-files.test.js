"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { test } = require("node:test");

const OPEN_FILES_LIMIT = 100;
const FILES = 2000;

const WALK = `
  if (process.argv[2] === "queued") require("./scripts/queue-open-files")();
  const { walkAsync } = require("@electron/osx-sign/dist/cjs/util");
  walkAsync(process.argv[1]).then(
    (found) => console.log(found.length),
    (error) => console.log(error.code)
  );`;

/** Look for files to sign, in a process that may open only a few at once. */
function walk(folder, mode) {
  const limited = `ulimit -n ${OPEN_FILES_LIMIT} && exec "$@"`;
  const command = [process.execPath, "-e", WALK, folder, mode];
  const cwd = path.resolve(__dirname, "..");
  return spawnSync("sh", ["-c", limited, "sh", ...command], { cwd, encoding: "utf8" });
}

test(
  "signing an app with more files than a process may open",
  { skip: process.platform === "win32" && "Windows has no such limit" },
  () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), "oc-signing-"));
    try {
      for (let i = 0; i < FILES; i++) {
        fs.writeFileSync(path.join(folder, `${i}.so`), Buffer.from([0, 1, 2, 3]));
      }
      assert.equal(walk(folder, "as is").stdout.trim(), "EMFILE");
      const queued = walk(folder, "queued");
      assert.equal(queued.stdout.trim(), String(FILES), queued.stderr);
    } finally {
      fs.rmSync(folder, { recursive: true });
    }
  }
);
