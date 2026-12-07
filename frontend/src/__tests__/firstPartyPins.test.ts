/**
 * First-party packages are pinned to one exact release.
 *
 * `@os-legal/*` and `docxodus` are published from repositories this project
 * owns and are 0.x-style releases: a patch may change the DOM, the test ids
 * or the character offsets this app relies on. A range such as `^0.1.4` lets
 * a lockfile regeneration move one of them with no reviewed change to
 * `package.json`. An exact pin makes every release arrive as its own diff,
 * with the component suite run against it.
 *
 * The rule and the Python side of it are described in
 * `docs/development/dependency_pinning.md`; the Python side is enforced by
 * `opencontractserver/shared/first_party_pins_audit.py`.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

type Manifest = Partial<
  Record<
    | "dependencies"
    | "devDependencies"
    | "peerDependencies"
    | "optionalDependencies"
    | "resolutions",
    Record<string, string>
  >
>;

const SECTIONS = [
  "dependencies",
  "devDependencies",
  "peerDependencies",
  "optionalDependencies",
  "resolutions",
] as const;

const FIRST_PARTY_SCOPE = "@os-legal/";
const FIRST_PARTY_PACKAGES = ["docxodus"];

/** One release and nothing else: no range, tag, alias, URL or workspace. */
const EXACT_VERSION = /^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$/;

/**
 * A `resolutions` key may be a path (`parent/child`, `**\/child`); the
 * package it pins is the last one named.
 */
function packageName(key: string): string {
  const scoped = key.match(/(@[^/]+\/[^/]+)$/);
  return scoped ? scoped[1] : key.slice(key.lastIndexOf("/") + 1);
}

function isFirstParty(key: string): boolean {
  const name = packageName(key);
  return (
    name.startsWith(FIRST_PARTY_SCOPE) || FIRST_PARTY_PACKAGES.includes(name)
  );
}

/** `section > package@specifier` for each first-party entry that can float. */
function unpinnedFirstParty(manifest: Manifest): string[] {
  return SECTIONS.flatMap((section) =>
    Object.entries(manifest[section] ?? {})
      .filter(
        ([key, specifier]) =>
          isFirstParty(key) && !EXACT_VERSION.test(specifier)
      )
      .map(([key, specifier]) => `${section} > ${key}@${specifier}`)
  );
}

describe("first-party package pins", () => {
  it("accepts exact releases, including pre-releases", () => {
    expect(
      unpinnedFirstParty({
        dependencies: {
          "@os-legal/ui": "0.1.19",
          "@os-legal/caml": "0.2.0-beta.1",
          docxodus: "12.4.1",
          react: "^18.3.1",
        },
        resolutions: { "@os-legal/caml": "0.2.0-beta.1" },
      })
    ).toEqual([]);
  });

  it.each([
    "^0.1.4",
    "~0.1.4",
    ">=0.1.4",
    "0.1.x",
    "0.1",
    "*",
    "latest",
    "workspace:*",
    "npm:@os-legal/ui@0.1.19",
    "github:Open-Source-Legal/os-legal-ui",
  ])("flags the floating specifier %s", (specifier) => {
    expect(
      unpinnedFirstParty({ dependencies: { "@os-legal/ui": specifier } })
    ).toEqual([`dependencies > @os-legal/ui@${specifier}`]);
  });

  it("checks every section, and resolutions written as paths", () => {
    expect(
      unpinnedFirstParty({
        devDependencies: { docxodus: "^12.4.1" },
        resolutions: {
          "@os-legal/caml-react/@os-legal/caml": "^0.1.2",
          "**/docxodus": "12.4.1",
          "some-parent/lodash": ">=4.18.0",
        },
      })
    ).toEqual([
      "devDependencies > docxodus@^12.4.1",
      "resolutions > @os-legal/caml-react/@os-legal/caml@^0.1.2",
    ]);
  });

  describe("package.json", () => {
    const manifest: Manifest = JSON.parse(
      readFileSync(
        join(dirname(fileURLToPath(import.meta.url)), "../../package.json"),
        "utf8"
      )
    );

    it("pins every first-party package exactly", () => {
      expect(unpinnedFirstParty(manifest)).toEqual([]);
    });

    it("still depends on the packages this guard is for", () => {
      // Guards against a scan that passes because it matched nothing.
      const firstParty = SECTIONS.flatMap((section) =>
        Object.keys(manifest[section] ?? {}).filter(isFirstParty)
      );

      expect(firstParty).toEqual(
        expect.arrayContaining([
          "@os-legal/caml",
          "@os-legal/caml-react",
          "@os-legal/react-contract-annotate",
          "@os-legal/ui",
          "docxodus",
        ])
      );
    });
  });
});
