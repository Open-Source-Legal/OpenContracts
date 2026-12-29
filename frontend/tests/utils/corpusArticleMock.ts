import { MockedResponse } from "@apollo/client/testing";

import {
  GET_CORPUS_ARTICLE,
  GetCorpusArticleOutput,
} from "../../src/graphql/queries";

type Corpus = NonNullable<GetCorpusArticleOutput["corpus"]>;
type Article = NonNullable<Corpus["readmeCamlDocument"]>;

/**
 * What the server says about the article of a corpus. Without `article` the
 * corpus has none.
 *
 * Give the description that other mocks have for the corpus: it is the same row
 * in the Apollo cache.
 */
export function corpusArticleMock(
  corpus: { id: string; description?: string; descriptionPreview?: string },
  article: Partial<Article> | null = null
): MockedResponse {
  const { id, description = "" } = corpus;
  return {
    request: { query: GET_CORPUS_ARTICLE, variables: { corpusId: id } },
    result: {
      data: {
        corpus: {
          id,
          description,
          descriptionPreview: corpus.descriptionPreview ?? description,
          readmeCamlDocument: article && {
            id: "doc-readme-1",
            title: "Readme.CAML",
            txtExtractFile: null,
            modified: "2024-03-15T10:30:00Z",
            creator: {
              id: "user-1",
              slug: "author",
              email: "author@example.com",
              __typename: "UserType",
            },
            ...article,
            __typename: "DocumentType",
          },
          __typename: "CorpusType",
        },
      },
    },
  };
}
