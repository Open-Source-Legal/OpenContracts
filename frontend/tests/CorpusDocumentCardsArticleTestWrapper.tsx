/**
 * Test wrapper for CorpusDocumentCards. By default in a corpus with an article and
 * an ordinary document that has the same title.
 *
 * Shows where the app navigated to, and whether the article editor was opened.
 */
import React from "react";
import { InMemoryCache } from "@apollo/client";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import {
  DndContext,
  PointerSensor,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { Provider } from "jotai";
import { MemoryRouter, useLocation } from "react-router-dom";

import { DEFAULT_LIST_PAGE_SIZE } from "../src/assets/configurations/constants";
import { CorpusDocumentCards } from "../src/components/documents/CorpusDocumentCards";
import { openedCorpus, selectedFolderId } from "../src/graphql/cache";
import { GET_DOCUMENTS } from "../src/graphql/queries";
import { GET_CORPUS_FOLDERS } from "../src/graphql/queries/folders";
import { CorpusType } from "../src/types/graphql-api";
import { corpusArticleMock } from "./utils/corpusArticleMock";

const CORPUS = {
  id: "Q29ycHVzVHlwZTox",
  slug: "leases",
  title: "Leases",
  creator: { id: "user-1", slug: "owner" },
} as CorpusType;

export interface CardSeed {
  id: string;
  slug: string;
  title?: string;
  creator?: string;
}

const cardOf = ({
  id,
  slug,
  title = "Readme.CAML",
  creator = "owner",
}: CardSeed) => ({
  node: {
    id,
    slug,
    title,
    description: slug,
    backendLock: false,
    processingStatus: "COMPLETED",
    processingError: null,
    canRetry: false,
    fileType: "text/markdown",
    icon: null,
    isPublic: false,
    myPermissions: [],
    creator: { id: creator, slug: creator, __typename: "UserType" },
    is_selected: false,
    is_open: false,
    hasVersionHistory: false,
    versionCount: 1,
    isLatestVersion: true,
    canViewHistory: false,
    docRelationshipCount: 0,
    docTypeLabels: [],
    __typename: "DocumentType",
  },
  __typename: "DocumentTypeEdge",
});

const documentsMock = (cards: CardSeed[]): MockedResponse => ({
  request: {
    query: GET_DOCUMENTS,
    variables: {
      limit: DEFAULT_LIST_PAGE_SIZE,
      annotateDocLabels: true,
      inCorpusWithId: CORPUS.id,
      includeMetadata: true,
      includeCaml: true,
      inFolderId: "__root__",
    },
  },
  result: {
    data: {
      documents: {
        edges: cards.map(cardOf),
        pageInfo: {
          hasNextPage: false,
          hasPreviousPage: false,
          startCursor: null,
          endCursor: null,
          __typename: "PageInfo",
        },
        totalCount: cards.length,
        __typename: "DocumentTypeConnection",
      },
    },
  },
});

const foldersMock: MockedResponse = {
  request: { query: GET_CORPUS_FOLDERS, variables: { corpusId: CORPUS.id } },
  result: { data: { corpusFolders: [] } },
};

const Location = () => {
  const { pathname, search } = useLocation();
  return <p data-testid="location">{pathname + search}</p>;
};

export const CorpusDocumentCardsArticleTestWrapper = ({
  hasArticle = true,
  // The ordinary one is older, so a lookup by title would find it first.
  cards = [
    { id: "doc-other", slug: "other-matter" },
    { id: "doc-article", slug: "article" },
  ],
}: {
  hasArticle?: boolean;
  cards?: CardSeed[];
}) => {
  const [editorOpened, setEditorOpened] = React.useState(false);
  // As in FolderDocumentBrowser: a click is not a drag.
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 8 } })
  );
  openedCorpus(CORPUS);
  selectedFolderId(null);
  const articleMock = corpusArticleMock(
    CORPUS,
    hasArticle ? { id: "doc-article", txtExtractFile: "/media/a.md" } : null
  );

  return (
    <Provider>
      <MemoryRouter initialEntries={["/c/owner/leases"]}>
        <MockedProvider
          mocks={[
            articleMock,
            documentsMock(cards),
            documentsMock(cards),
            foldersMock,
          ]}
          cache={new InMemoryCache()}
          addTypename
        >
          <DndContext sensors={sensors}>
            <Location />
            {editorOpened && <p>Article editor opened</p>}
            <div style={{ height: 600 }}>
              <CorpusDocumentCards
                opened_corpus_id={CORPUS.id}
                viewMode="modern-list"
                canUpdate
                onOpenArticleEditor={() => setEditorOpened(true)}
              />
            </div>
          </DndContext>
        </MockedProvider>
      </MemoryRouter>
    </Provider>
  );
};
