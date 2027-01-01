import { beforeEach, describe, expect, it } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
  InMemoryCache,
  Observable,
} from "@apollo/client";
import {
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
  openedCorpus,
  openedDocument,
  openedExtract,
} from "../../graphql/cache";
import { navigationCircuitBreaker } from "../../utils/navigationCircuitBreaker";
import { CentralRouteManager } from "../CentralRouteManager";

let location: Location;
let navigate: NavigateFunction;
const Browser = () => {
  location = useLocation();
  navigate = useNavigate();
  return null;
};

/** What the server knows by a slug. Nobody may open what is "private". */
function row(address?: string) {
  if (!address || address === "private") return null;
  const slug = address === "old-name" ? "new-name" : address;
  return { id: slug, slug, title: slug, creator: { id: "u", slug: "alice" } };
}

function open(address: string) {
  const client = new ApolloClient({
    cache: new InMemoryCache({ addTypename: false }),
    defaultOptions: { query: { fetchPolicy: "no-cache" } },
    link: new ApolloLink(
      ({ variables: { corpusSlug, documentSlug, extractId } }) =>
        new Observable((observer) => {
          // A later answer than the effects of the navigation, as from a server.
          const timer = setTimeout(() => {
            observer.next({
              data: {
                corpusBySlugs: row(corpusSlug),
                extract: row(extractId),
                documentBySlugs: row(documentSlug),
                documentInCorpusBySlugs: row(documentSlug),
              },
            });
            observer.complete();
          }, 5);
          return () => clearTimeout(timer);
        })
    ),
  });
  render(
    <ApolloProvider client={client}>
      <MemoryRouter initialEntries={[address]}>
        <CentralRouteManager />
        <Browser />
      </MemoryRouter>
    </ApolloProvider>
  );
}

const opened = () => [
  openedCorpus()?.slug,
  openedDocument()?.slug,
  openedExtract()?.id,
];

describe("CentralRouteManager between two pages that exist", () => {
  beforeEach(() => {
    navigationCircuitBreaker.reset();
    authToken("");
    authStatusVar("ANONYMOUS");
    authInitCompleteVar(true);
    openedCorpus(null);
    openedDocument(null);
    openedExtract(null);
  });

  const PAGES: Record<string, Array<string | undefined>> = {
    "/c/alice/deals": ["deals", undefined, undefined],
    "/c/alice/leases": ["leases", undefined, undefined],
    "/d/alice/one": [undefined, "one", undefined],
    "/d/alice/two": [undefined, "two", undefined],
    "/d/alice/deals/one": ["deals", "one", undefined],
    "/d/alice/deals/two": ["deals", "two", undefined],
    "/d/alice/leases/two?v=2": ["leases", "two", undefined],
    "/e/alice/rents": [undefined, undefined, "rents"],
    "/e/alice/parties": [undefined, undefined, "parties"],
  };
  const links = Object.keys(PAGES).flatMap((from) =>
    Object.keys(PAGES)
      .filter((to) => to !== from)
      .map((to) => [from, to])
  );

  it.each(links)("follows a link from %s to %s and back", async (from, to) => {
    open(from);
    await waitFor(() => expect(opened()).toEqual(PAGES[from]));
    for (const [move, page] of [
      [() => navigate(to), to],
      [() => navigate(-1), from],
    ] as const) {
      await act(async () => move());
      await waitFor(() => expect(opened()).toEqual(PAGES[page]));
      expect(location.pathname).toBe(page.split("?")[0]);
    }
  });

  it.each([
    ["/c/alice/old-name?tab=documents", "/c/alice/new-name"],
    ["/d/alice/old-name", "/d/alice/new-name"],
    ["/d/alice/old-name/two", "/d/alice/new-name/two"],
  ])("moves from %s to its current address", async (from, to) => {
    open("/d/alice/deals/one");
    await waitFor(() => expect(opened()).toEqual(["deals", "one", undefined]));
    await act(async () => navigate(from));
    await waitFor(() => expect(location.pathname).toBe(to));
    expect(opened()).toContain("new-name");
  });

  it("follows a link to a page that the visitor may not open", async () => {
    open("/d/alice/deals/one");
    await waitFor(() => expect(opened()).toEqual(["deals", "one", undefined]));
    await act(async () => navigate("/d/alice/deals/private"));
    await waitFor(() => expect(location.pathname).toBe("/404"));
    expect(location.state.returnTo).toContain("/d/alice/deals/private");
  });
});
