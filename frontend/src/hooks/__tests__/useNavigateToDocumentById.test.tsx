import React from "react";
import { describe, expect, it } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { MockedProvider, type MockedResponse } from "@apollo/client/testing";
import { MemoryRouter, useLocation } from "react-router-dom";

import { GET_DOCUMENT_BY_ID_FOR_REDIRECT } from "../../graphql/queries";
import { useNavigateToDocumentById } from "../useNavigateToDocumentById";

const corpus = {
  id: "deals",
  slug: "deals",
  creator: { id: "a", slug: "ann" },
};
const nda = {
  id: "nda",
  slug: "nda-2",
  title: "NDA",
  creator: { id: "b", slug: "bob", username: "", email: "" },
};
/** What the server answers, with READ on the corpus or on the document itself. */
const answer = (
  corpusId: string | undefined,
  document: object | null
): MockedResponse => ({
  request: {
    query: GET_DOCUMENT_BY_ID_FOR_REDIRECT,
    variables: corpusId ? { id: nda.id, corpusId } : { id: nda.id },
  },
  result: { data: { document } },
});
const inCorpus = answer(corpus.id, { ...nda, linkCorpus: corpus });
const notThere = answer(corpus.id, null);
const alone = answer(undefined, { ...nda, linkCorpus: corpus });
const hidden = answer(undefined, null);

async function follow(mocks: MockedResponse[], corpusId?: string) {
  const { result } = renderHook(
    () => ({ go: useNavigateToDocumentById(), location: useLocation() }),
    {
      wrapper: ({ children }: { children: React.ReactNode }) => (
        <MockedProvider mocks={mocks} addTypename={false}>
          <MemoryRouter initialEntries={["/start"]}>{children}</MemoryRouter>
        </MockedProvider>
      ),
    }
  );
  await waitFor(() => expect(result.current).not.toBeNull());
  await act(() => result.current.go(nda.id, corpusId));
  const { pathname, search } = result.current.location;
  return pathname + search;
}

describe("useNavigateToDocumentById", () => {
  it("opens the document in the corpus, with nothing but READ on that", async () => {
    expect(await follow([inCorpus, hidden], corpus.id)).toBe(
      "/d/ann/deals/nda-2?creator=bob"
    );
  });

  it("opens it on its own if it is not in the corpus, or none is given", async () => {
    expect(await follow([notThere, alone], corpus.id)).toBe("/d/bob/nda-2");
    expect(await follow([alone])).toBe("/d/bob/nda-2");
  });

  it("stays where it is if the viewer cannot open it", async () => {
    expect(await follow([notThere, hidden], corpus.id)).toBe("/start");
  });
});
