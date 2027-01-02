import { afterEach, describe, expect, it, vi } from "vitest";
import { fetchOGMetadata } from "./metadata";
import { parseRoute } from "./parser";
import type { Env } from "./types";

const env = { API_URL: "https://api.example.com" } as Env;

/** The variables that the backend gets for a link that a crawler follows. */
async function askedFor(link: string) {
  const { pathname, search } = new URL(link, "https://contracts.example.com");
  const fetchMock = vi.fn(async () =>
    Response.json({ data: { ogDocumentInCorpusMetadata: null } })
  );
  vi.stubGlobal("fetch", fetchMock);
  await fetchOGMetadata(parseRoute(pathname, search)!, env);
  const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
  return JSON.parse(init.body as string).variables;
}

describe("fetchOGMetadata", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("asks for the document whose creator the link names", async () => {
    const path = { userSlug: "ann", corpusSlug: "deals", documentSlug: "nda" };
    expect(await askedFor("/d/ann/deals/nda?ann=7&creator=bob")).toEqual({
      ...path,
      documentCreatorSlug: "bob",
    });
    expect(await askedFor("/d/ann/deals/nda?v=2")).toEqual(path);
  });
});
