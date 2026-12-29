import { useQuery } from "@apollo/client";

import {
  GET_CORPUS_ARTICLE,
  GetCorpusArticleInput,
  GetCorpusArticleOutput,
} from "../graphql/queries";

/**
 * The article of a corpus: its front page, and what the article editor opens.
 *
 * The server tells it apart by its path. A document that is only titled like
 * one, such as the article of another corpus filed in a folder, is not it.
 */
export function useCorpusArticle(
  corpusId: string | null | undefined,
  { skip = false }: { skip?: boolean } = {}
) {
  const { data, loading, refetch } = useQuery<
    GetCorpusArticleOutput,
    GetCorpusArticleInput
  >(GET_CORPUS_ARTICLE, {
    variables: { corpusId: corpusId ?? "" },
    skip: skip || !corpusId,
  });
  const article = data?.corpus?.readmeCamlDocument ?? null;

  return {
    article,
    /** Whether there is an article with a text to show. */
    hasArticle: Boolean(article?.txtExtractFile),
    /** Whether the answer is there, so that no article means there is none. */
    loaded: Boolean(data),
    loading,
    refetch,
  };
}
