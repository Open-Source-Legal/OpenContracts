/**
 * What the worker asks the backend for a document in a corpus
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchOGMetadata } from "./metadata";
import { parseRoute } from "./parser";
import type { Env } from "./types";

const env: Env = {
  SITE_URL: "https://contracts.example.com",
  API_URL: "https://api.example.com",
  OG_IMAGE_BASE: "https://contracts.example.com/og",
};

/** Ann and Bob each have an "NDA" in Ann's corpus, and both have the same slug. */
function backend(_url: string, init: { body: string }) {
  const { query, variables } = JSON.parse(init.body);
  const creator = variables.documentCreatorSlug ?? "ann";
  return Promise.resolve({
    ok: true,
    json: () =>
      Promise.resolve({
        data: {
          ogDocumentInCorpusMetadata: {
            title: `NDA by ${creator}`,
            description: "",
            iconUrl: null,
            corpusTitle: "Deals",
            corpusDescription: "",
            creatorName: creator,
            isPublic: true,
          },
        },
        query,
      }),
  });
}

describe("fetchOGMetadata for a document in a corpus", () => {
  afterEach(() => vi.unstubAllGlobals());

  const preview = async (link: string) => {
    const fetch = vi.fn(backend);
    vi.stubGlobal("fetch", fetch);
    const url = new URL(link, env.SITE_URL);
    const route = parseRoute(url.pathname, url.searchParams);
    const metadata = await fetchOGMetadata(route!, env);
    return { title: metadata?.title, ...JSON.parse(fetch.mock.calls[0][1].body) };
  };

  it("previews the document whose creator the link names", async () => {
    const { title, query, variables } = await preview("/d/ann/deals/nda?by=bob");
    expect(title).toBe("NDA by bob");
    expect(variables).toEqual({
      userSlug: "ann",
      corpusSlug: "deals",
      documentSlug: "nda",
      documentCreatorSlug: "bob",
    });
    expect(query).toContain("$documentCreatorSlug: String");
    expect(query).toContain("documentCreatorSlug: $documentCreatorSlug");
  });

  it("asks as before when the link names nobody", async () => {
    const { title, query, variables } = await preview("/d/ann/deals/nda");
    expect(title).toBe("NDA by ann");
    expect(variables).not.toHaveProperty("documentCreatorSlug");
    expect(query).not.toContain("documentCreatorSlug");
  });
});
