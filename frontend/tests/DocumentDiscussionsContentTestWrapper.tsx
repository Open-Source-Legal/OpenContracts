import React, { useEffect, useState } from "react";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import { createStore, Provider as JotaiProvider } from "jotai";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { rawPermissionsAtom } from "../src/components/annotator/context/DocumentAtom";
import { authToken } from "../src/graphql/cache";

interface DocumentDiscussionsContentTestWrapperProps {
  children: React.ReactNode;
  mocks?: MockedResponse[];
  initialRoute?: string;
  useRoutes?: boolean;
  /** What the person may do with the document itself, as the server names it. */
  documentPermissions?: string[];
}

/**
 * Test wrapper for DocumentDiscussionsContent that handles:
 * - MockedProvider for GraphQL
 * - JotaiProvider for state
 * - MemoryRouter for routing
 * - Authentication state via authToken reactive variable
 *
 * CreateThreadButton (rendered inside DocumentDiscussionsContent) returns null
 * for unauthenticated users, so this wrapper ensures auth state is set correctly.
 */
export function DocumentDiscussionsContentTestWrapper({
  children,
  mocks = [],
  initialRoute = "/",
  useRoutes = false,
  documentPermissions = ["read_document"],
}: DocumentDiscussionsContentTestWrapperProps) {
  const [store] = useState(() => {
    const created = createStore();
    created.set(rawPermissionsAtom, documentPermissions);
    return created;
  });

  // Set auth token on mount to simulate authenticated user
  useEffect(() => {
    authToken("test-auth-token");
    return () => {
      authToken("");
    };
  }, []);

  return (
    <MemoryRouter initialEntries={[initialRoute]}>
      <MockedProvider mocks={mocks} addTypename={true}>
        <JotaiProvider store={store}>
          {useRoutes ? (
            <Routes>
              <Route path="*" element={children} />
            </Routes>
          ) : (
            children
          )}
        </JotaiProvider>
      </MockedProvider>
    </MemoryRouter>
  );
}
