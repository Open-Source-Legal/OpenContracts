import {
  ApolloClient,
  ApolloLink,
  InMemoryCache,
  Observable,
} from "@apollo/client";
import { describe, expect, it } from "vitest";

import { evictArticles, evictCorpusDocumentCaches } from "../cacheEvictions";
import { GET_CORPUS_ARTICLE, GetCorpusArticleOutput } from "../queries";

/** A server where each corpus has an article until `remove` takes it away. */
function serve() {
  let removed = false;
  let requests = 0;
  const link = new ApolloLink(({ variables }) => {
    requests += 1;
    const corpus = {
      __typename: "CorpusType",
      id: variables.corpusId,
      description: removed ? "" : "About",
      descriptionPreview: removed ? "" : "About",
      readmeCamlDocument: removed
        ? null
        : {
            __typename: "DocumentType",
            id: `article-of-${variables.corpusId}`,
            title: "Readme.CAML",
            txtExtractFile: "/media/readme.md",
            modified: "2026-01-01T00:00:00Z",
            creator: { __typename: "UserType", id: "u", slug: "u", email: "" },
          },
    };
    return Observable.of({ data: { corpus } });
  });
  const client = new ApolloClient({ link, cache: new InMemoryCache() });
  return {
    client,
    remove: () => (removed = true),
    requests: () => requests,
  };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

describe("the article of a corpus after its documents changed", () => {
  it.each([
    ["evictCorpusDocumentCaches", evictCorpusDocumentCaches],
    ["evictArticles", evictArticles],
  ])("%s asks for it again", async (_name, evict) => {
    const { client, remove } = serve();
    // As useCorpusArticle does: from the cache, if it is there.
    const seen: Array<GetCorpusArticleOutput["corpus"]> = [];
    const subscription = client
      .watchQuery<GetCorpusArticleOutput>({
        query: GET_CORPUS_ARTICLE,
        variables: { corpusId: "corpus-1" },
      })
      .subscribe(({ data }) => {
        if (data?.corpus) seen.push(data.corpus);
      });
    await settle();
    expect(seen.at(-1)?.readmeCamlDocument?.id).toBe("article-of-corpus-1");

    remove();
    evict(client.cache);
    await settle();
    expect(seen.at(-1)?.readmeCamlDocument).toBeNull();
    // The description comes from the article.
    expect(seen.at(-1)?.description).toBe("");
    subscription.unsubscribe();
  });

  it("forgets it for a corpus that nobody shows now", async () => {
    const { client, remove, requests } = serve();
    const ask = async (corpusId: string) =>
      (
        await client.query<GetCorpusArticleOutput>({
          query: GET_CORPUS_ARTICLE,
          variables: { corpusId },
        })
      ).data.corpus?.readmeCamlDocument;
    expect(await ask("corpus-2")).not.toBeNull();
    expect(await ask("corpus-2")).not.toBeNull();
    expect(requests()).toBe(1);
    remove();
    evictCorpusDocumentCaches(client.cache);
    expect(await ask("corpus-2")).toBeNull();
  });
});
