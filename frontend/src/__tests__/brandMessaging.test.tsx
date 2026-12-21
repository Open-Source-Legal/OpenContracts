/**
 * One message across every surface a visitor or crawler reads.
 *
 * The tagline and description live in `assets/configurations/constants.ts`.
 * Several files cannot import that module (the HTML shell, the PWA manifest,
 * the docs site config, the README), so they repeat the copy. Before this
 * test those copies had drifted into five different pitches. It fails when
 * any one of them stops matching the constants.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { render, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";

import {
  BRAND_DESCRIPTION,
  BRAND_NAME,
  BRAND_TAGLINE,
  BRAND_TITLE,
} from "../assets/configurations/constants";
import { Footer } from "../components/layout/Footer";
import { MetaTags } from "../components/seo/MetaTags";
import defaultLanding from "../config/landingContent/default.json";

const FRONTEND_ROOT = join(dirname(fileURLToPath(import.meta.url)), "../..");
const REPO_ROOT = join(FRONTEND_ROOT, "..");

const read = (root: string, path: string): string =>
  readFileSync(join(root, path), "utf8");

/** Collapse the line wrapping prettier applies inside the HTML shell. */
const flatten = (text: string): string => text.replace(/\s+/g, " ").trim();

const shell = new DOMParser().parseFromString(
  read(FRONTEND_ROOT, "index.html"),
  "text/html"
);

const metaContent = (selector: string): string | null | undefined =>
  shell.querySelector(selector)?.getAttribute("content");

describe("brand messaging", () => {
  it("derives the title from the name and the tagline", () => {
    expect(BRAND_TITLE).toBe(
      `${BRAND_NAME} — the open-source document backend for legal AI`
    );
    expect(BRAND_TAGLINE.endsWith(".")).toBe(false);
  });

  describe("HTML shell (index.html)", () => {
    it("uses the brand title for <title> and og:title", () => {
      expect(flatten(shell.title)).toBe(BRAND_TITLE);
      expect(metaContent('meta[property="og:title"]')).toBe(BRAND_TITLE);
    });

    it("uses the brand description for the meta description", () => {
      expect(metaContent('meta[name="description"]')).toBe(BRAND_DESCRIPTION);
    });

    it("describes the application the same way in structured data", () => {
      const jsonLd = JSON.parse(
        shell.querySelector('script[type="application/ld+json"]')
          ?.textContent ?? "{}"
      );
      const app = jsonLd["@graph"].find(
        (node: { "@type": string }) => node["@type"] === "WebApplication"
      );
      expect(app.name).toBe(BRAND_NAME);
      expect(app.description).toBe(`${BRAND_TAGLINE}. ${BRAND_DESCRIPTION}`);
    });
  });

  it("names the installed app with the brand title (manifest.json)", () => {
    const manifest = JSON.parse(read(FRONTEND_ROOT, "public/manifest.json"));
    expect(manifest.short_name).toBe(BRAND_NAME);
    expect(manifest.name).toBe(BRAND_TITLE);
  });

  it("opens the default landing page with the tagline", () => {
    const { primary, accent } = defaultLanding.hero;
    expect(`${primary} ${accent}`).toBe(`${BRAND_TAGLINE}.`);
  });

  it("describes the docs site with the tagline (mkdocs.yml)", () => {
    expect(read(REPO_ROOT, "mkdocs.yml")).toContain(
      `site_description: ${BRAND_TAGLINE}\n`
    );
    expect(read(REPO_ROOT, "docs/index.md")).toContain(`## ${BRAND_TAGLINE}\n`);
  });

  it("leads the README with the tagline and lists it for the default variant", () => {
    const readme = read(REPO_ROOT, "README.md");
    expect(readme).toContain(`**${BRAND_TAGLINE}.**`);
    expect(readme).toContain(`_${BRAND_TAGLINE}._`);
  });

  describe("MetaTags defaults", () => {
    afterEach(() => {
      window.document
        .querySelectorAll("[data-rh], meta[property^='og:']")
        .forEach((tag) => tag.remove());
    });

    it("falls back to the brand title and description on pages with no entity", async () => {
      render(
        <HelmetProvider>
          <MemoryRouter initialEntries={["/"]}>
            <MetaTags />
          </MemoryRouter>
        </HelmetProvider>
      );

      await waitFor(() => expect(window.document.title).toBe(BRAND_TITLE));
      const content = (selector: string) =>
        window.document.querySelector(selector)?.getAttribute("content");
      expect(content('meta[property="og:title"]')).toBe(BRAND_TITLE);
      expect(content('meta[name="description"]')).toBe(BRAND_DESCRIPTION);
      expect(content('meta[property="og:description"]')).toBe(
        BRAND_DESCRIPTION
      );
    });
  });

  it("signs the footer with the tagline", () => {
    const { container } = render(
      <MemoryRouter>
        <Footer />
      </MemoryRouter>
    );
    expect(container.textContent).toContain(`${BRAND_TAGLINE}. Built by`);
  });
});
