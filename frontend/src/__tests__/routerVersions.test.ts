// @vitest-environment node
/**
 * `react-router-dom` re-exports `react-router` and requires one exact release
 * of it. A `resolutions` entry for `react-router` overrides that requirement,
 * and Dependabot bumps the two separately, so the pair drifts apart.
 */
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { describe, expect, it } from "vitest";

const requireHere = createRequire(import.meta.url);
const domManifestPath = requireHere.resolve("react-router-dom/package.json");
const domManifest = JSON.parse(readFileSync(domManifestPath, "utf8"));

describe("react-router", () => {
  it("is installed at the release react-router-dom requires", () => {
    // Resolved from react-router-dom, so this is the copy the app runs with.
    const router = createRequire(domManifestPath)("react-router/package.json");

    expect(router.version).toBe(domManifest.dependencies["react-router"]);
  });
});
