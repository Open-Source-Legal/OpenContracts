/**
 * Component tests for DocumentReferencesPanel — one document's slice of the
 * corpus reference web: outbound citations ("Cites", grouped by canonical
 * key with mention counts) and inbound citations ("Cited by", grouped by
 * source document).
 *
 * NOTE: each JSX-component import is kept in its own ``import`` statement,
 * separate from all other imports, per the Playwright CT split-import rule.
 */
import { test, expect } from "./utils/coverage";
import { MockedProvider } from "@apollo/client/testing";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { DocumentReferencesPanel } from "../src/components/knowledge_base/document/DocumentReferencesPanel";
import { LocationProbe } from "./utils/LocationProbe";
import { docScreenshot } from "./utils/docScreenshot";
import {
  GET_CORPUS_REFERENCES_FOR_DOCUMENT,
  GET_DOCUMENT_BY_ID_FOR_REDIRECT,
} from "../src/graphql/queries";

const CORPUS_ID = "Q29ycHVzVHlwZTox";
const DOC_ID = "RG9jdW1lbnRUeXBlOjE=";
const EXHIBIT_ID = "RG9jdW1lbnRUeXBlOjI=";
const OTHER_DOC_ID = "RG9jdW1lbnRUeXBlOjM=";

const REFERENCE_ROWS = [
  // Outbound: two mentions of the same statute section → one grouped row ×2.
  {
    id: "ref1",
    referenceType: "LAW",
    canonicalKey: "dgcl:145",
    resolutionStatus: "RESOLVED",
    sourceAnnotation: {
      id: "ann1",
      rawText: "Section 145 of the Delaware General Corporation Law",
      linkUrl: "/d/owner/dgcl/dgcl-145",
      document: { id: DOC_ID, title: "Acme S-1 primary" },
    },
    targetDocument: { id: "Doc:statute", title: "DGCL § 145" },
  },
  {
    id: "ref2",
    referenceType: "LAW",
    canonicalKey: "dgcl:145",
    resolutionStatus: "RESOLVED",
    sourceAnnotation: {
      id: "ann2",
      rawText: "as permitted by Section 145 of the DGCL",
      linkUrl: "/d/owner/dgcl/dgcl-145",
      document: { id: DOC_ID, title: "Acme S-1 primary" },
    },
    targetDocument: { id: "Doc:statute", title: "DGCL § 145" },
  },
  // Outbound: an unresolved citation stays a ghost.
  {
    id: "ref3",
    referenceType: "LAW",
    canonicalKey: "securities-act:4(a)(2)",
    resolutionStatus: "EXTERNAL",
    sourceAnnotation: {
      id: "ann3",
      rawText: "Section 4(a)(2) of the Securities Act",
      linkUrl: null,
      document: { id: DOC_ID, title: "Acme S-1 primary" },
    },
    targetDocument: null,
  },
  // Outbound: an exhibit cross-reference.
  {
    id: "ref4",
    referenceType: "DOCUMENT",
    canonicalKey: null,
    resolutionStatus: "RESOLVED",
    sourceAnnotation: {
      id: "ann4",
      rawText: "filed as Exhibit 1.1 hereto",
      linkUrl: "/d/owner/corpus/exhibit-1-1",
      document: { id: DOC_ID, title: "Acme S-1 primary" },
    },
    targetDocument: { id: EXHIBIT_ID, title: "Exhibit 1.1: EX-1.1" },
  },
  // Inbound: another document cites this one.
  {
    id: "ref5",
    referenceType: "DOCUMENT",
    canonicalKey: null,
    resolutionStatus: "RESOLVED",
    sourceAnnotation: {
      id: "ann5",
      rawText: "as described in the primary S-1",
      linkUrl: "/d/owner/corpus/acme-s1",
      document: { id: OTHER_DOC_ID, title: "Amendment No. 1" },
    },
    targetDocument: { id: DOC_ID, title: "Acme S-1 primary" },
  },
];

const makeMock = (rows: typeof REFERENCE_ROWS, includeHistorical = false) => ({
  request: {
    query: GET_CORPUS_REFERENCES_FOR_DOCUMENT,
    variables: {
      corpusId: CORPUS_ID,
      documentId: DOC_ID,
      includeHistorical,
    },
  },
  result: {
    data: {
      corpusReferences: {
        edges: rows.map((node) => ({
          node: {
            targetIsSuperseded: false,
            targetVersionNumber: null,
            currentTargetVersionNumber: null,
            currentTargetDocument: null,
            targetCorpus: null,
            corpus: null,
            ...node,
          },
        })),
      },
    },
  },
});

test.describe("DocumentReferencesPanel", () => {
  test("keeps the cited version link beside a separate current version link", async ({
    mount,
    page,
  }) => {
    const rows = [
      {
        ...REFERENCE_ROWS[0],
        sourceAnnotation: {
          ...REFERENCE_ROWS[0].sourceAnnotation,
          linkUrl: "/d/owner/dgcl/dgcl-145?v=1",
        },
        targetIsSuperseded: true,
        targetVersionNumber: 1,
        currentTargetVersionNumber: 3,
        currentTargetDocument: {
          id: "current-law",
          title: "DGCL § 145",
          slug: "dgcl-145-3",
          creator: { slug: "clerk" },
        },
        targetCorpus: { slug: "dgcl", creator: { slug: "owner" } },
      },
    ];
    await mount(
      <MemoryRouter>
        <MockedProvider mocks={[makeMock(rows)]} addTypename={false}>
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
      </MemoryRouter>
    );
    await expect(page.getByRole("link", { name: "cited v1" })).toHaveAttribute(
      "href",
      "/d/owner/dgcl/dgcl-145?v=1"
    );
    await expect(
      page.getByRole("link", { name: "current v3" })
    ).toHaveAttribute("href", "/d/owner/dgcl/dgcl-145-3?creator=clerk");
  });

  test("routes an external cited version through the app's URL safety gate", async ({
    mount,
    page,
  }) => {
    // ``link_url`` may be an absolute external citation (LAW references point
    // at the statute's own site). An in-tab router navigation would tear the
    // SPA down, so the link must open the same way every other reference does.
    const external = "https://delcode.delaware.gov/title8/c001/sc04/#145";
    const rows = [
      {
        ...REFERENCE_ROWS[0],
        sourceAnnotation: {
          ...REFERENCE_ROWS[0].sourceAnnotation,
          linkUrl: external,
        },
        targetIsSuperseded: true,
        targetVersionNumber: 1,
      },
    ];
    await mount(
      <MemoryRouter>
        <MockedProvider mocks={[makeMock(rows)]} addTypename={false}>
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
      </MemoryRouter>
    );
    // The CT harness page is already loaded, so stub the real window here.
    await page.evaluate(() => {
      (window as any).__openedUrls = [];
      window.open = ((url: string) => {
        (window as any).__openedUrls.push(url);
        return null;
      }) as any;
    });
    await page.getByRole("link", { name: "cited v1" }).click();
    await expect
      .poll(() => page.evaluate(() => (window as any).__openedUrls))
      .toEqual([external]);
    // Still mounted: the click never navigated the app away.
    await expect(
      page.getByTestId("references-panel-outbound-row").first()
    ).toBeVisible();
  });

  test("splits outbound and inbound, grouping repeat citations", async ({
    mount,
    page,
  }) => {
    const component = await mount(
      <MemoryRouter>
        <MockedProvider
          mocks={[makeMock(REFERENCE_ROWS), makeMock(REFERENCE_ROWS)]}
          addTypename={false}
        >
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
      </MemoryRouter>
    );

    const panel = page.locator('[data-testid="references-panel"]');
    await expect(panel).toBeVisible({ timeout: 10000 });

    // Outbound: three groups (DGCL §145 ×2, Securities Act ghost, exhibit).
    await expect(
      page.locator('[data-testid="references-panel-outbound-row"]')
    ).toHaveCount(3);
    await expect(panel).toContainText("Cites");
    await expect(panel).toContainText("DGCL § 145");
    await expect(panel).toContainText("×2");
    await expect(panel).toContainText("Exhibit 1.1: EX-1.1");

    // Resolution state is now a per-row status chip, not a faint italic note:
    // resolved rows (DGCL §145, Exhibit 1.1) carry a "Linked" chip; the
    // unresolved law citation carries an "Awaiting source" chip. A header
    // summary breaks down the split.
    await expect(panel).toContainText("Awaiting source");
    await expect(
      page.locator('[data-testid="references-panel-status-linked"]')
    ).toHaveCount(2);
    await expect(
      page.locator('[data-testid="references-panel-status-awaiting"]')
    ).toHaveCount(1);
    await expect(
      page.locator('[data-testid="references-panel-summary"]')
    ).toContainText("1 awaiting");

    // Inbound: one source document.
    await expect(
      page.locator('[data-testid="references-panel-inbound-row"]')
    ).toHaveCount(1);
    await expect(panel).toContainText("Cited by");
    await expect(panel).toContainText("Amendment No. 1");

    await docScreenshot(page, "annotations--references-panel--with-data");

    await component.unmount();
  });

  test("marks in-flight references with an 'In progress' badge", async ({
    mount,
    page,
  }) => {
    // The DGCL citations were written by an enrichment run still in flight
    // (is_provisional). The group's badge becomes "In progress", taking
    // precedence over the (preliminary) Linked state.
    const provisionalRows = REFERENCE_ROWS.map((r) => ({
      ...r,
      isProvisional: r.canonicalKey === "dgcl:145",
    }));
    const component = await mount(
      <MemoryRouter>
        <MockedProvider
          mocks={[makeMock(provisionalRows), makeMock(provisionalRows)]}
          addTypename={false}
        >
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
      </MemoryRouter>
    );

    const panel = page.locator('[data-testid="references-panel"]');
    await expect(panel).toBeVisible({ timeout: 10000 });

    // The provisional DGCL group carries the "In progress" chip...
    await expect(
      page.locator('[data-testid="references-panel-status-provisional"]')
    ).toHaveCount(1);
    await expect(panel).toContainText("In progress");
    // ...and no longer the "Linked" chip; only the finalized exhibit row does.
    await expect(
      page.locator('[data-testid="references-panel-status-linked"]')
    ).toHaveCount(1);
    // The header summary reflects the provisional split (not counted as linked).
    await expect(
      page.locator('[data-testid="references-panel-summary"]')
    ).toContainText("in progress");

    await docScreenshot(page, "annotations--references-panel--in-progress");

    await component.unmount();
  });

  test("clicking an outbound citation navigates to its link target", async ({
    mount,
    page,
  }) => {
    // The DGCL row carries a site-relative linkUrl; openSafeUrl must route it
    // through the SPA router (not a hard load). A matching <Route> renders a
    // marker once navigation lands.
    const component = await mount(
      <MemoryRouter initialEntries={["/"]}>
        <MockedProvider
          mocks={[makeMock(REFERENCE_ROWS), makeMock(REFERENCE_ROWS)]}
          addTypename={false}
        >
          <Routes>
            <Route
              path="/d/owner/dgcl/dgcl-145"
              element={<div data-testid="nav-arrived">arrived</div>}
            />
            <Route
              path="*"
              element={
                <DocumentReferencesPanel
                  documentId={DOC_ID}
                  corpusId={CORPUS_ID}
                />
              }
            />
          </Routes>
        </MockedProvider>
      </MemoryRouter>
    );

    const dgclRow = page
      .locator('[data-testid="references-panel-outbound-row"]')
      .filter({ hasText: "DGCL § 145" });
    await expect(dgclRow).toBeVisible({ timeout: 10000 });
    await dgclRow.click();

    await expect(page.locator('[data-testid="nav-arrived"]')).toBeVisible();

    await component.unmount();
  });

  test("clicking an inbound row resolves the source doc and navigates", async ({
    mount,
    page,
  }) => {
    // Inbound rows have no link_url — they resolve the source document's slugs
    // via GET_DOCUMENT_BY_ID_FOR_REDIRECT, then navigate to its canonical path.
    // Nothing is mocked for the lookup in the corpus, as for a document that is no
    // longer there, so the resulting path is the document's standalone canonical
    // path: /d/{creator}/{doc}.
    const redirectMock = {
      request: {
        query: GET_DOCUMENT_BY_ID_FOR_REDIRECT,
        variables: { id: OTHER_DOC_ID },
      },
      result: {
        data: {
          document: {
            id: OTHER_DOC_ID,
            slug: "amendment-1",
            title: "Amendment No. 1",
            creator: {
              id: "VXNlcjox",
              slug: "acme",
              username: "acme",
              email: "acme@example.com",
            },
          },
        },
      },
    };

    const component = await mount(
      <MemoryRouter initialEntries={["/"]}>
        <MockedProvider
          mocks={[
            makeMock(REFERENCE_ROWS),
            makeMock(REFERENCE_ROWS),
            redirectMock,
          ]}
          addTypename={false}
        >
          <Routes>
            <Route
              path="/d/acme/amendment-1"
              element={<div data-testid="inbound-nav-arrived">arrived</div>}
            />
            <Route
              path="*"
              element={
                <DocumentReferencesPanel
                  documentId={DOC_ID}
                  corpusId={CORPUS_ID}
                />
              }
            />
          </Routes>
        </MockedProvider>
      </MemoryRouter>
    );

    const inboundRow = page
      .locator('[data-testid="references-panel-inbound-row"]')
      .filter({ hasText: "Amendment No. 1" });
    await expect(inboundRow).toBeVisible({ timeout: 10000 });
    await inboundRow.click();

    await expect(
      page.locator('[data-testid="inbound-nav-arrived"]')
    ).toBeVisible({ timeout: 10000 });

    await component.unmount();
  });

  test("an inbound row opens a document that only the corpus opens", async ({
    mount,
    page,
  }) => {
    const inTheCorpus = {
      request: {
        query: GET_DOCUMENT_BY_ID_FOR_REDIRECT,
        variables: { id: OTHER_DOC_ID, corpusId: CORPUS_ID },
      },
      result: {
        data: {
          document: {
            id: OTHER_DOC_ID,
            slug: "amendment-1",
            title: "Amendment No. 1",
            creator: { id: "u2", slug: "bob", username: "", email: "" },
            linkCorpus: {
              id: CORPUS_ID,
              slug: "deals",
              creator: { id: "u1", slug: "ann" },
            },
          },
        },
      },
    };
    await mount(
      <MemoryRouter initialEntries={["/"]}>
        <MockedProvider
          mocks={[
            makeMock(REFERENCE_ROWS),
            makeMock(REFERENCE_ROWS),
            inTheCorpus,
          ]}
          addTypename={false}
        >
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
        <LocationProbe />
      </MemoryRouter>
    );
    await page
      .getByTestId("references-panel-inbound-row")
      .filter({ hasText: "Amendment No. 1" })
      .click();
    await expect(page.getByTestId("router-location")).toHaveText(
      "/d/ann/deals/amendment-1?creator=bob"
    );
  });

  test("can reveal historical citations from the empty current view", async ({
    mount,
    page,
  }) => {
    const component = await mount(
      <MemoryRouter>
        <MockedProvider
          mocks={[
            makeMock([]),
            makeMock([REFERENCE_ROWS[4]], true),
            makeMock([]),
          ]}
          addTypename={false}
        >
          <DocumentReferencesPanel documentId={DOC_ID} corpusId={CORPUS_ID} />
        </MockedProvider>
      </MemoryRouter>
    );

    await expect(
      page.locator('[data-testid="references-panel-empty"]')
    ).toBeVisible({ timeout: 10000 });

    await page
      .getByRole("checkbox", { name: "Show superseded versions" })
      .check();
    await expect(
      page.getByText(REFERENCE_ROWS[4].sourceAnnotation.document.title)
    ).toBeVisible();
    await page
      .getByRole("checkbox", { name: "Show superseded versions" })
      .uncheck();
    await expect(
      page.locator('[data-testid="references-panel-empty"]')
    ).toBeVisible();

    await component.unmount();
  });

  test("explains corpus requirement when mounted without a corpus", async ({
    mount,
    page,
  }) => {
    const component = await mount(
      <MemoryRouter>
        <MockedProvider mocks={[]} addTypename={false}>
          <DocumentReferencesPanel documentId={DOC_ID} />
        </MockedProvider>
      </MemoryRouter>
    );

    await expect(
      page.locator('[data-testid="references-panel-no-corpus"]')
    ).toBeVisible({ timeout: 10000 });

    await component.unmount();
  });
});
