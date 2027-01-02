import { useCallback } from "react";
import { useLazyQuery } from "@apollo/client";
import { useNavigate } from "react-router-dom";

import {
  GET_DOCUMENT_BY_ID_FOR_REDIRECT,
  GetDocumentByIdForRedirectInput,
  GetDocumentByIdForRedirectOutput,
} from "../graphql/queries";
import { getDocumentUrl } from "../utils/navigationUtils";

/**
 * Navigate to a document's canonical slug path given only its global id.
 *
 * Resolves the document's (and its corpus's) slugs via
 * ``GET_DOCUMENT_BY_ID_FOR_REDIRECT`` — the same query the route manager's
 * ID-fallback uses.
 *
 * With ``corpusId`` the document opens in that corpus, which is the only place
 * where somebody can open it who has no READ on the document itself. If it is not
 * there, or without ``corpusId``, it opens on its own.
 *
 * Shared by the governance graph's node click-through, the corpus map, the
 * collection index and the document References panel's inbound rows.
 */
export function useNavigateToDocumentById(): (
  documentId: string,
  corpusId?: string
) => Promise<void> {
  const navigate = useNavigate();
  const [resolveDocumentById] = useLazyQuery<
    GetDocumentByIdForRedirectOutput,
    GetDocumentByIdForRedirectInput
  >(GET_DOCUMENT_BY_ID_FOR_REDIRECT, { fetchPolicy: "cache-first" });

  return useCallback(
    async (documentId: string, corpusId?: string) => {
      const find = async (variables: GetDocumentByIdForRedirectInput) =>
        (await resolveDocumentById({ variables })).data?.document;

      const inCorpus = corpusId && (await find({ id: documentId, corpusId }));
      const document = inCorpus || (await find({ id: documentId }));
      if (!document) return;
      const url = getDocumentUrl(
        document,
        inCorpus ? inCorpus.linkCorpus : null
      );
      if (url !== "#") navigate(url);
    },
    [resolveDocumentById, navigate]
  );
}
