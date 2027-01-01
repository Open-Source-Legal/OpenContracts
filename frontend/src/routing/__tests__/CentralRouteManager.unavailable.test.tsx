import { beforeEach, describe, expect, it } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
  InMemoryCache,
  Observable,
} from "@apollo/client";
import { getMainDefinition } from "@apollo/client/utilities";
import {
  createPath,
  MemoryRouter,
  useLocation,
  useNavigate,
  type Location,
  type NavigateFunction,
} from "react-router-dom";

import {
  authInitCompleteVar,
  authStatusVar,
  authToken,
  routeError,
  showSelectedAnnotationOnly,
} from "../../graphql/cache";
import { authSessionEpochVar } from "../../utils/authSession";
import { navigationCircuitBreaker } from "../../utils/navigationCircuitBreaker";
import { CentralRouteManager } from "../CentralRouteManager";

let location: Location;
let navigate: NavigateFunction;
const Browser = () => {
  location = useLocation();
  navigate = useNavigate();
  return null;
};

/** Open an address on a server that finds nothing for the visitor. */
function open(address: string, { slow = false } = {}) {
  const lookups: Array<() => void> = [];
  const client = new ApolloClient({
    cache: new InMemoryCache(),
    link: new ApolloLink(
      ({ query }) =>
        new Observable((observer) => {
          const fields = getMainDefinition(query).selectionSet.selections;
          const answer = () => {
            const data = Object.fromEntries(
              fields.map((field) => [
                field.kind === "Field" && field.name.value,
                null,
              ])
            );
            observer.next({ data });
            observer.complete();
          };
          lookups.push(answer);
          if (!slow) answer();
        })
    ),
  });
  render(
    <ApolloProvider client={client}>
      <MemoryRouter initialEntries={["/about", address]} initialIndex={1}>
        <CentralRouteManager />
        <Browser />
      </MemoryRouter>
    </ApolloProvider>
  );
  return lookups;
}

const go = (move: () => void) => act(async () => move());
const answerAll = (lookups: Array<() => void>) =>
  act(async () => lookups.forEach((answer) => answer()));
const reach404From = (address: string) =>
  waitFor(() => {
    expect(location.pathname).toBe("/404");
    expect(location.state?.returnTo).toContain(address);
  });

const PAGES = [
  "/c/alice/deals",
  "/c/alice/deals/discussions/7",
  "/d/alice/lease",
  "/d/alice/deals/lease",
  "/e/alice/7",
  "/extracts/7",
  "/research/rents",
  "/label_sets/7",
];

describe("CentralRouteManager on a page that the visitor may not open", () => {
  beforeEach(() => {
    navigationCircuitBreaker.reset();
    authToken("");
    authStatusVar("ANONYMOUS");
    authInitCompleteVar(true);
    // As in a fresh app, which writes this into the query of every page.
    showSelectedAnnotationOnly(true);
  });

  it.each(PAGES)(
    "leads %s to /404, which keeps the address",
    async (address) => {
      open(address);
      await reach404From(address);
    }
  );

  it("keeps the address of each visit to /404", async () => {
    open("/c/alice/deals");
    await reach404From("/c/alice/deals");
    await go(() => navigate("/c/alice/leases"));
    await reach404From("/c/alice/leases");
    await go(() => navigate(-1));
    await reach404From("/c/alice/deals");
  });

  it("keeps the query as it was when the lookup ended", async () => {
    const lookups = open("/c/alice/deals?tab=documents", { slow: true });
    await waitFor(() => expect(lookups).toHaveLength(1));
    await go(() =>
      navigate({ search: "?tab=documents&labels=ALWAYS" }, { replace: true })
    );
    await answerAll(lookups);
    await reach404From("labels=ALWAYS");
  });

  it.each([...PAGES, "/users/alice"])(
    "does not take a visitor away who has left %s",
    async (address) => {
      const lookups = open(address, { slow: true });
      await waitFor(() => expect(lookups).toHaveLength(1));
      await go(() => navigate("/login"));
      await answerAll(lookups);
      expect(location.pathname).toBe("/login");
      expect(routeError()).toBeNull();
    }
  );

  // A discussion is looked up after its corpus. Old links have an ID for a
  // slug, and are looked up by both.
  it.each([
    "/c/alice/deals/discussions/7",
    `/c/alice/${btoa("CorpusType:42")}`,
    `/d/alice/${btoa("DocumentType:7")}`,
    `/d/alice/deals/${btoa("DocumentType:7")}`,
  ])(
    "does not take a visitor away during the second lookup of %s",
    async (address) => {
      const lookups = open(address, { slow: true });
      await waitFor(() => expect(lookups).toHaveLength(1));
      await answerAll(lookups);
      await waitFor(() => expect(lookups).toHaveLength(2));
      await go(() => navigate("/login"));
      await answerAll(lookups);
      expect(location.pathname).toBe("/login");
    }
  );

  it("ignores an answer for an earlier session", async () => {
    const lookups = open("/c/alice/deals", { slow: true });
    await waitFor(() => expect(lookups).toHaveLength(1));
    await act(async () => {
      authSessionEpochVar(authSessionEpochVar() + 1);
      lookups[0]();
      // React renders the new session only after the answer has arrived.
      await new Promise((resolve) => setTimeout(resolve));
    });
    await waitFor(() => expect(lookups).toHaveLength(2));
    expect(location.pathname).toBe("/c/alice/deals");
    await answerAll(lookups);
    await reach404From("/c/alice/deals");
  });

  it("uses a pending lookup for a visitor who comes back", async () => {
    const lookups = open("/c/alice/deals", { slow: true });
    await waitFor(() => expect(lookups).toHaveLength(1));
    await go(() => navigate("/login"));
    await go(() => navigate(-1));
    await answerAll(lookups);
    await reach404From("/c/alice/deals");
  });

  it("looks up another version while the first one is pending", async () => {
    const lookups = open("/d/alice/lease?v=1", { slow: true });
    await waitFor(() => expect(lookups).toHaveLength(1));
    await go(() => navigate("/d/alice/lease?v=2"));
    await waitFor(() => expect(lookups).toHaveLength(2));
    await answerAll(lookups);
    await reach404From("v=2");
  });

  it("waits while a restored session cannot be verified", async () => {
    authToken("token");
    const lookups = open("/c/alice/deals");
    await act(async () => {});
    expect(lookups).toHaveLength(0);
    expect(createPath(location)).toContain("/c/alice/deals");
    act(() => void authStatusVar("AUTHENTICATED"));
    await waitFor(() => expect(lookups).toHaveLength(1));
  });
});
