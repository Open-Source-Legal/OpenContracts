// @vitest-environment node
import { execFileSync, execSync } from "child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync } from "fs";
import { createRequire } from "module";
import { tmpdir } from "os";
import { dirname, join, resolve } from "path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

const frontendDir = resolve(__dirname, "../..");
const huskyBin = join(
  dirname(createRequire(import.meta.url).resolve("husky")),
  "bin.js"
);
const { prepare } = JSON.parse(
  readFileSync(join(frontendDir, "package.json"), "utf8")
).scripts;

/**
 * Nothing else in CI notices when the `prepare` script stops installing the
 * git hooks: a wrong directory argument is silently ignored by husky.
 */
describe("husky prepare script", () => {
  let repo: string;

  beforeEach(() => {
    repo = mkdtempSync(join(tmpdir(), "husky-prepare-"));
    execFileSync("git", ["init", "--quiet", repo]);
    cpSync(join(frontendDir, ".husky"), join(repo, "frontend/.husky"), {
      recursive: true,
      filter: (source) => !source.endsWith("_"),
    });
  });

  afterEach(() => rmSync(repo, { recursive: true, force: true }));

  it("points git at the hooks committed under frontend/.husky", () => {
    // `prepare` runs from frontend/; `node <bin>` stands in for the PATH shim.
    execSync(prepare.replace("husky", `node "${huskyBin}"`), {
      cwd: join(repo, "frontend"),
    });

    const hooksPath = execFileSync("git", ["config", "core.hooksPath"], {
      cwd: repo,
      encoding: "utf8",
    }).trim();
    expect(hooksPath).toBe("frontend/.husky/_");
  });
});
