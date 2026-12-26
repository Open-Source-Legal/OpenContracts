import { test, expect } from "./utils/coverage";
import { FilterLayoutTestWrapper } from "./FilterLayoutTestWrapper";
import { AnalysesCards } from "../src/components/analyses/AnalysesCards";
import { FilterToAnalysesSelector } from "../src/components/widgets/model-filters/FilterToAnalysesSelector";
import { GET_ANALYSES } from "../src/graphql/queries";
import { AnalysisType, CorpusType } from "../src/types/graphql-api";

const corpus = { id: "test-corpus-id" } as CorpusType;

// The server leaves the analyzer out for those who may not see it.
const analysis = (id: string, analyzer: object | null) => ({
  __typename: "AnalysisType",
  id,
  creator: {
    __typename: "UserType",
    id: "colleague",
    slug: "colleague",
    email: "",
  },
  isPublic: false,
  myPermissions: ["read_analysis"],
  analysisStarted: "2026-01-01T00:00:00Z",
  analysisCompleted: "2026-01-01T00:01:00Z",
  analyzedDocuments: { __typename: "DocumentTypeConnection", edges: [] },
  receivedCallbackFile: null,
  annotations: { __typename: "AnnotationTypeConnection", totalCount: 0 },
  corpusAction: null,
  analyzer: analyzer && {
    __typename: "AnalyzerType",
    id: "analyzer",
    analyzerId: "clause-finder",
    description: "Finds clauses",
    manifest: {},
    inputSchema: {},
    fullLabelList: [],
    hostGremlin: null,
    ...analyzer,
  },
});

const analyses = [analysis("analysis-1", {}), analysis("analysis-2", null)];

test("the analyses of a corpus are listed when an analyzer is private", async ({
  mount,
  page,
}) => {
  await mount(
    <FilterLayoutTestWrapper>
      <AnalysesCards
        analyses={analyses as unknown as AnalysisType[]}
        opened_corpus={corpus}
        pageInfo={null}
        loading={false}
        loading_message=""
        fetchMore={() => undefined}
      />
    </FilterLayoutTestWrapper>
  );
  await expect(page.getByText("clause-finder")).toBeVisible();
  await expect(page.getByText("Finds clauses")).toBeVisible();
  await expect(page.getByText("Private analyzer")).toBeVisible();
});

test("an analysis can be picked as a filter when its analyzer is private", async ({
  mount,
  page,
}) => {
  const answer = {
    request: { query: GET_ANALYSES, variables: { corpusId: corpus.id } },
    result: {
      data: {
        analyses: {
          __typename: "AnalysisTypeConnection",
          pageInfo: {
            __typename: "PageInfo",
            hasNextPage: false,
            hasPreviousPage: false,
            startCursor: null,
            endCursor: null,
          },
          edges: analyses.map((node) => ({
            __typename: "AnalysisTypeEdge",
            node,
          })),
        },
      },
    },
  };
  await mount(
    <FilterLayoutTestWrapper mocks={[answer, answer, answer]}>
      <FilterToAnalysesSelector corpus={corpus} />
    </FilterLayoutTestWrapper>
  );
  await page.getByRole("combobox").click();
  await expect(page.getByText("analysis-1: clause-finder")).toBeVisible();
  await page.getByText("analysis-2: Private analyzer").click();
  await expect(
    page.getByRole("button", { name: "Remove analysis-2: Private analyzer" })
  ).toBeVisible();
});
