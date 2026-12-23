import React, { useState } from "react";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import { InMemoryCache } from "@apollo/client";
import { relayStylePagination } from "@apollo/client/utilities";
import { MemoryRouter } from "react-router-dom";
import { ToastContainer } from "react-toastify";
import { Provider as JotaiProvider } from "jotai";
import { authStatusVar, backendUserObj } from "../src/graphql/cache";
import { UserType } from "../src/types/graphql-api";
import { Documents } from "../src/views/Documents";

interface DocumentsTestWrapperProps {
  mocks: MockedResponse[];
  withRelayCache?: boolean;
  /** Reactive vars live in the browser, so a test cannot set them itself. */
  signedIn?: boolean;
}

export const DocumentsTestWrapper: React.FC<DocumentsTestWrapperProps> = ({
  mocks,
  withRelayCache = false,
  signedIn = false,
}) => {
  useState(() => {
    if (signedIn) {
      authStatusVar("AUTHENTICATED");
      backendUserObj({ id: "1", username: "testuser" } as UserType);
    }
  });

  // Defining the cache inside the wrapper avoids Playwright CT trying to
  // serialize a recursive InMemoryCache instance through the test boundary.
  const cache = withRelayCache
    ? new InMemoryCache({
        typePolicies: {
          Query: {
            fields: {
              documents: relayStylePagination([
                "inCorpusWithId",
                "inFolderId",
                "textSearch",
                "hasLabelWithId",
                "hasAnnotationsWithIds",
                "includeCaml",
                "title",
              ]),
            },
          },
        },
        addTypename: false,
      })
    : undefined;

  return (
    <MockedProvider mocks={mocks} cache={cache} addTypename={false}>
      <MemoryRouter>
        <JotaiProvider>
          <Documents />
          <ToastContainer />
        </JotaiProvider>
      </MemoryRouter>
    </MockedProvider>
  );
};
