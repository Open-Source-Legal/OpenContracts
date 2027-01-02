import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, render, waitFor } from "@testing-library/react";
import {
  ApolloClient,
  ApolloLink,
  ApolloProvider,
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
  cache,
  openedCorpus,
  openedDocument,
  openedExtract,
  selectedAnnotationIds,
  showStructuralAnnotations,
} from "../../graphql/cache";
import { toGlobalId } from "../../utils/idValidation";
import { navigationCircuitBreaker } from "../../utils/navigationCircuitBreaker";
import {
  navigateToDocument,
  navigateToRelationshipDocument,
} from "../../utils/navigationUtils";
import { CentralRouteManager } from "../CentralRouteManager";

/**
 * Ann and Bob each added an "NDA" to Ann's corpus, and both have the slug `nda`.
 * Ann's is the older one, which a link that names no creator opens.
 */
const person = (slug: string) => ({
  __typename: "UserType",
  id: slug,
  slug,
  username: slug,
});
const nda = (pk: number, creator: string) => ({
  __typename: "DocumentType",
  id: toGlobalId("DocumentType", pk),
  slug: "nda",
  title: `NDA by ${creator}`,
  description: "",
  fileType: "application/pdf",
  isPublic: false,
  pdfFile: null,
  backendLock: false,
  myPermissions: [],
  isLatestVersion: true,
  creator: person(creator),
});
const ndas = [nda(1, "ann"), nda(2, "bob")];
const [anns, bobs] = ndas;
/** Two versions of one document, by different people and with different slugs. */
const leases = [
  { ...nda(3, "bob"), slug: "lease", title: "First lease" },
  { ...nda(4, "ann"), slug: "lease-2", title: "Current lease" },
];
const corpus = {
  __typename: "CorpusType",
  id: toGlobalId("CorpusType", 1),
  slug: "deals",
  title: "Deals",
  description: "",
  isPublic: false,
  myPermissions: [],
  creator: person("ann"),
  labelSet: null,
  icon: null,
  isPersonal: false,
  allowComments: true,
  preferredEmbedder: null,
  preferredLlm: null,
  created: "2027-01-01T00:00:00Z",
  modified: "2027-01-01T00:00:00Z",
  documentCount: 2,
  annotationCount: 0,
  license: "",
  licenseLink: "",
};

let location: Location;
let navigate: NavigateFunction;
let client: ApolloClient<unknown>;
/** What the page of this test asked, and not a late request of the one before. */
let asked: Record<string, unknown>[];
const Browser = () => {
  location = useLocation();
  navigate = useNavigate();
  return null;
};

/** Answers like the server, by the slugs or the ID. */
const serverThatNotes = (requests: Record<string, unknown>[]) =>
  new ApolloLink(
    ({ operationName, variables }) =>
      new Observable((observer) => {
        const timer = setTimeout(() => {
          if (operationName === "ResolveDocumentInCorpusFull") {
            requests.push(variables);
            const { documentSlug, documentCreatorSlug, versionNumber } =
              variables;
            // An earlier slug names the document only where a link asks for a version.
            const named = [
              ...ndas,
              ...leases.slice(versionNumber ? 0 : 1),
            ].find(
              ({ slug, creator }) =>
                slug === documentSlug &&
                [undefined, creator.slug].includes(documentCreatorSlug)
            );
            const versions = named && leases.includes(named) ? leases : [named];
            observer.next({
              data: {
                corpusBySlugs: corpus,
                documentInCorpusBySlugs:
                  (versionNumber ? versions[versionNumber - 1] : named) ?? null,
              },
            });
          } else if (operationName === "ResolveCorpusFull") {
            observer.next({ data: { corpusBySlugs: corpus } });
          } else {
            const document = ndas.find(({ id }) => id === variables.id) ?? null;
            observer.next({ data: { document } });
          }
          observer.complete();
        }, 5);
        return () => clearTimeout(timer);
      })
  );

function open(address: string) {
  // The cache of the app, whose policies say what tells two answers apart.
  asked = [];
  client = new ApolloClient({ cache, link: serverThatNotes(asked) });
  render(
    <ApolloProvider client={client}>
      <MemoryRouter initialEntries={[address]}>
        <CentralRouteManager />
        <Browser />
      </MemoryRouter>
    </ApolloProvider>
  );
}

const shows = (title: string) =>
  waitFor(() => expect(openedDocument()?.title).toBe(title));
const address = () => location.pathname + location.search;

describe("CentralRouteManager with two documents that share a slug", () => {
  beforeEach(async () => {
    await cache.reset();
    navigationCircuitBreaker.reset();
    authToken("");
    authStatusVar("ANONYMOUS");
    authInitCompleteVar(true);
    openedCorpus(null);
    openedDocument(null);
    openedExtract(null);
    selectedAnnotationIds([]);
    showStructuralAnnotations(false);
  });

  afterEach(() => client?.stop());

  it.each([
    ["/d/ann/deals/nda?by=bob", "NDA by bob"],
    ["/d/ann/deals/nda?by=ann", "NDA by ann"],
    ["/d/ann/deals/nda", "NDA by ann"],
  ])("opens %s as the %s", async (link, title) => {
    open(link);
    await shows(title);
    expect(address()).toBe(link);
  });

  it("asks as before when a link names no creator", async () => {
    open("/d/ann/deals/nda");
    await shows("NDA by ann");
    expect(asked).toEqual([
      { userSlug: "ann", corpusSlug: "deals", documentSlug: "nda" },
    ]);
  });

  it("does not open another document when the named one is not there", async () => {
    open("/d/ann/deals/nda?by=carol");
    await waitFor(() => expect(location.pathname).toBe("/404"));
    expect(openedDocument()).toBeNull();
  });

  it("goes from one to the other and back, as from a list of both", async () => {
    open("/d/ann/deals/nda?by=ann");
    await shows("NDA by ann");
    await act(async () =>
      navigateToDocument(bobs, corpus, navigate, address())
    );
    await shows("NDA by bob");
    expect(address()).toBe("/d/ann/deals/nda?by=bob");
    await act(async () => navigate(-1));
    await shows("NDA by ann");
  });

  it("keeps the creator when the state of the viewer changes", async () => {
    open("/d/ann/deals/nda?by=bob&ann=7");
    await shows("NDA by bob");
    await act(async () => {
      showStructuralAnnotations(true);
    });
    await waitFor(() => expect(location.search).toContain("structural=true"));
    expect(new URLSearchParams(location.search).get("by")).toBe("bob");
    await shows("NDA by bob");
    expect(asked).toHaveLength(1);
  });

  it("drops the creator with the document", async () => {
    open("/d/ann/deals/nda?by=bob");
    await shows("NDA by bob");
    await act(async () => navigate("/c/ann/deals"));
    await waitFor(() => expect(openedDocument()).toBeNull());
    await act(async () => {
      showStructuralAnnotations(true);
    });
    await waitFor(() => expect(location.search).toContain("structural=true"));
    expect(address()).toBe("/c/ann/deals?structural=true");
  });

  it.each([
    [anns, "ann"],
    [bobs, "bob"],
  ])("leads from an ID to that document (%#)", async (document, creator) => {
    open(`/d/ann/deals/${document.id}?ann=7`);
    await shows(document.title);
    expect(location.pathname).toBe("/d/ann/deals/nda");
    expect(new URLSearchParams(location.search).get("by")).toBe(creator);
    expect(new URLSearchParams(location.search).get("ann")).toBe("7");
  });

  it.each(["?by=ann&v=1&ann=7", "?v=1&ann=7"])(
    "names the creator of the version that %s leads to",
    async (search) => {
      open(`/d/ann/deals/lease-2${search}`);
      await waitFor(() => expect(location.pathname).toBe("/d/ann/deals/lease"));
      // The new address is looked up as well, and has to lead to the same version.
      await waitFor(() => expect(asked).toHaveLength(2));
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
      expect(location.pathname).toBe("/d/ann/deals/lease");
      expect(Object.fromEntries(new URLSearchParams(location.search))).toEqual({
        by: "bob",
        v: "1",
        ann: "7",
      });
      await shows("First lease");
    }
  );

  it("does not name a creator that a relationship view does not know", () => {
    const visited: string[] = [];
    for (const creator of [undefined, { slug: "bob" }]) {
      navigateToRelationshipDocument(
        { id: bobs.id, title: bobs.title, slug: bobs.slug, creator },
        corpus,
        (path) => visited.push(path)
      );
    }
    expect(visited).toEqual(["/d/ann/deals/nda", "/d/ann/deals/nda?by=bob"]);
  });
});
