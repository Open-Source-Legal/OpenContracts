// @vitest-environment node
import { execFileSync } from "child_process";
import { readFileSync } from "fs";
import { escapeRegExp } from "lodash";
import { join, resolve } from "path";
import { describe, expect, it } from "vitest";

const frontendDir = resolve(__dirname, "../..");
const { dependencies } = JSON.parse(
  readFileSync(join(frontendDir, "package.json"), "utf8")
);

/** Declared on purpose although no source file imports them. */
const NOT_IMPORTED = new Set([
  // Peer dependencies of the Tiptap packages the app does import.
  "@tiptap/core",
  "@tiptap/pm",
  "@tiptap/suggestion",
  // Run as the `tsc` binary by the build script.
  "typescript",
]);

const sources = execFileSync("git", ["ls-files", "*.ts", "*.tsx", "*.js"], {
  cwd: frontendDir,
  encoding: "utf8",
})
  .split("\n")
  .filter(Boolean)
  .map((file) => readFileSync(join(frontendDir, file), "utf8"))
  .join("\n");

/** True when `name` or one of its subpaths is imported or required. */
const isImported = (name: string) =>
  new RegExp(
    `(?:\\bfrom|\\bimport|\\brequire\\(|\\bimport\\()\\s*["']${escapeRegExp(
      name
    )}(?:["'/?])`
  ).test(sources);

describe("frontend runtime dependencies", () => {
  it("are all imported somewhere, or listed as deliberate exceptions", () => {
    const unused = Object.keys(dependencies).filter(
      (name) =>
        !name.startsWith("@types/") &&
        !NOT_IMPORTED.has(name) &&
        !isImported(name)
    );
    expect(unused).toEqual([]);
  });

  it("has no stale exceptions", () => {
    const stale = [...NOT_IMPORTED].filter(
      (name) => !(name in dependencies) || isImported(name)
    );
    expect(stale).toEqual([]);
  });
});
