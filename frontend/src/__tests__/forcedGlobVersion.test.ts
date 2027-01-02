// @vitest-environment node
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

/**
 * `resolutions` in package.json forces `glob` past the major versions its
 * consumers ask for, to clear security advisories. This runs one of them (nyc,
 * which finds uninstrumented sources with glob) against real files.
 */
const nyc = createRequire(import.meta.url).resolve("nyc/bin/nyc.js");

describe("nyc with the forced glob version", () => {
  let dir: string;

  beforeEach(() => {
    dir = mkdtempSync(path.join(tmpdir(), "nyc-glob-"));
    writeFileSync(path.join(dir, "package.json"), "{}");
    writeFileSync(path.join(dir, "run.js"), "module.exports = 1;\n");
    writeFileSync(path.join(dir, "never-run.js"), "module.exports = 2;\n");
  });

  afterEach(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  it("reports files that no test loaded", () => {
    const report = execFileSync(
      process.execPath,
      [nyc, "--all", "--reporter=text", process.execPath, "run.js"],
      { cwd: dir, encoding: "utf8" }
    );

    expect(report).toContain("run.js");
    expect(report).toContain("never-run.js");
  });
});
