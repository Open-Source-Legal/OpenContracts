/**
 * Two documents in one corpus can share a slug, and `?creator=` says which is meant.
 * Ann owns the corpus. Bob added his "NDA" first, so the path alone opens Bob's.
 */
import { beforeEach, describe, expect, it } from "vitest";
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
} from "../../graphql/cache";
import { navigationCircuitBreaker } from "../../utils/navigationCircuitBreaker";
import { CentralRouteManager } from "../CentralRouteManager";

const DEALS = "/d/ann/deals";
/** A global ID, as in links from chat sources, which know no slug. */
const BOBS_ID = btoa("DocumentType:1");

const person = (slug: string) => ({
  __typename: "UserType",
  id: `user-${slug}`,
  username: slug,
  email: "",
  slug,
});
const document = (id: string, slug: string, creator: string) => ({
  __typename: "DocumentType",
  id,
  slug,
  title: slug,
  description: "",
  fileType: "application/pdf",
  isPublic: false,
  pdfFile: null,
  backendLock: false,
  myPermissions: [],
  isLatestVersion: true,
  creator: person(creator),
});
const bobs = document(BOBS_ID, "NDA-2", "bob");
const anns = document("anns", "NDA-2", "ann");
/** Uploaded by Ann before new versions belonged to the first author. */
const bobsSecondVersion = document("bobs-v2", "NDA-5", "ann");
const corpus = {
  __typename: "CorpusType",
  id: "corpus",
  slug: "deals",
  title: "Deals",
  description: "",
  isPublic: false,
  myPermissions: [],
  labelSet: null,
  creator: person("ann"),
};

/** `DocumentAddressService.resolve`, for these documents. */
function opens(variables: Record<string, unknown>) {
  const {
    documentSlug,
    documentCreatorSlug: creator,
    versionNumber,
  } = variables;
  const isNamed = ({ slug, creator: by }: typeof bobs) =>
    slug === documentSlug && (!creator || by.slug === creator);
  if (versionNumber === 2)
    return [bobs, bobsSecondVersion].some(isNamed) ? bobsSecondVersion : null;
  return [bobs, anns].find(isNamed) ?? null;
}

let location: Location;
let navigate: NavigateFunction;
let asked: Record<string, unknown>[];
const Browser = () => {
  location = useLocation();
  navigate = useNavigate();
  return null;
};

function open(address: string) {
  const client = new ApolloClient({
    cache,
    link: new ApolloLink(
      ({ operationName, variables }) =>
        new Observable((observer) => {
          asked.push(variables);
          const timer = setTimeout(() => {
            observer.next({
              data:
                operationName === "GetDocumentByIdForRedirect"
                  ? {
                      // Somebody reads it through the corpus only.
                      document:
                        variables.id === BOBS_ID &&
                        variables.corpusId === corpus.id
                          ? {
                              ...bobs,
                              linkCorpus: {
                                __typename: "CorpusType",
                                id: corpus.id,
                                slug: corpus.slug,
                                creator: corpus.creator,
                              },
                            }
                          : null,
                    }
                  : {
                      corpusBySlugs: corpus,
                      documentInCorpusBySlugs: opens(variables),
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

const query = () => Object.fromEntries(new URLSearchParams(location.search));
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

describe("CentralRouteManager with two documents of one slug in a corpus", () => {
  beforeEach(async () => {
    await cache.reset();
    asked = [];
    navigationCircuitBreaker.reset();
    authToken("");
    authStatusVar("ANONYMOUS");
    authInitCompleteVar(true);
    openedCorpus(null);
    openedDocument(null);
    openedExtract(null);
    selectedAnnotationIds([]);
  });

  it("opens the one that is named, and follows links between them", async () => {
    open(`${DEALS}/NDA-2?creator=ann`);
    await waitFor(() => expect(openedDocument()?.id).toBe(anns.id));
    for (const [move, expected] of [
      [() => navigate(`${DEALS}/NDA-2?creator=bob`), bobs],
      [() => navigate(-1), anns],
      [() => navigate(1), bobs],
      [() => navigate(`${DEALS}/NDA-2?creator=ann&ann=7`), anns],
    ] as const) {
      await act(async () => move());
      await waitFor(() => expect(openedDocument()?.id).toBe(expected.id));
      await settle();
      expect(openedDocument()?.id).toBe(expected.id);
      expect(location.pathname).toBe(`${DEALS}/NDA-2`);
      expect(query().creator).toBe(expected.creator.slug);
    }
  });

  it("opens the older one without a name, and leaves the address alone", async () => {
    open(`${DEALS}/NDA-2`);
    await waitFor(() => expect(openedDocument()?.id).toBe(bobs.id));
    await settle();
    expect(location.pathname + location.search).toBe(`${DEALS}/NDA-2`);
    expect(asked[0]).not.toHaveProperty("documentCreatorSlug");
  });

  it("keeps the name in the address when the viewer changes it", async () => {
    open(`${DEALS}/NDA-2?creator=ann`);
    await waitFor(() => expect(openedDocument()?.id).toBe(anns.id));
    await settle();
    const before = asked.length;
    act(() => {
      selectedAnnotationIds(["7"]);
    });
    await waitFor(() => expect(query()).toEqual({ creator: "ann", ann: "7" }));
    await settle();
    expect(openedDocument()?.id).toBe(anns.id);
    // It is the same document, so nothing is looked up again.
    expect(asked.length).toBe(before);
  });

  it("names the document that a link by ID leads to", async () => {
    open(`${DEALS}/${BOBS_ID}?ann=7`);
    await waitFor(() => expect(location.pathname).toBe(`${DEALS}/NDA-2`));
    await waitFor(() => expect(openedDocument()?.id).toBe(bobs.id));
    await settle();
    expect(query()).toEqual({ creator: "bob", ann: "7" });
  });

  it("moves to the slug and the creator of the version that is open", async () => {
    open(`${DEALS}/NDA-2?creator=bob&v=2`);
    await waitFor(() => expect(location.pathname).toBe(`${DEALS}/NDA-5`));
    await settle();
    expect(openedDocument()?.id).toBe(bobsSecondVersion.id);
    expect(query()).toEqual({ creator: "ann", v: "2" });
  });

  it("finds nothing where the one that is named is gone", async () => {
    open(`${DEALS}/NDA-2?creator=carol`);
    await waitFor(() => expect(location.pathname).toBe("/404"));
    expect(location.state.returnTo).toBe(`${DEALS}/NDA-2?creator=carol`);
  });
});
