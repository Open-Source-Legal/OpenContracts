import React from "react";
import { describe, expect, it } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
  InMemoryCache,
  fromPromise,
  type FetchResult,
} from "@apollo/client";
import { buildSchema, execute } from "graphql";

import { useSummaryVersions } from "../useSummaryVersions";

const schema = buildSchema(`
  type Query { document(id: ID, corpusId: ID): Document }
  type Document {
    id: ID!
    summaryContent(corpusId: ID!): String
    currentSummaryVersion(corpusId: ID!): Int
    summaryRevisions(corpusId: ID!): [Revision!]
  }
  type Revision {
    id: ID! version: Int! created: String! snapshot: String diff: String
    author: User
  }
  type User { id: ID! slug: String }
`);
const revision = {
  id: "r",
  version: 1,
  created: "2027-01-01",
  snapshot: "Two parties",
  diff: "",
  author: { id: "b", slug: "bob" },
};

/** As for somebody who can read the document only in the corpus "deals". */
function summaryIn(corpusId: string) {
  const rootValue = {
    document: (asked: { id: string; corpusId?: string }) =>
      asked.corpusId === "deals"
        ? {
            id: asked.id,
            summaryContent: revision.snapshot,
            currentSummaryVersion: revision.version,
            summaryRevisions: [revision],
          }
        : null,
  };
  const client = new ApolloClient({
    cache: new InMemoryCache(),
    link: new ApolloLink(({ query, variables }) =>
      fromPromise(
        Promise.resolve(
          execute({
            schema,
            document: query,
            rootValue,
            variableValues: variables,
          })
        ) as Promise<FetchResult>
      )
    ),
  });
  return renderHook(() => useSummaryVersions("nda", corpusId), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <ApolloProvider client={client}>{children}</ApolloProvider>
    ),
  });
}

describe("useSummaryVersions", () => {
  it("shows the summary of a document that only the corpus opens", async () => {
    const { result } = summaryIn("deals");
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.currentContent).toBe("Two parties");
    expect(result.current.versions.map(({ version }) => version)).toEqual([1]);
  });

  it("shows none, without an error, where the document cannot be read", async () => {
    const { result } = summaryIn("elsewhere");
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current).toMatchObject({
      versions: [],
      currentVersion: null,
      currentContent: "",
    });
    expect(result.current.error).toBeUndefined();
  });
});
