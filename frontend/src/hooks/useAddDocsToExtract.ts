import { Dispatch, SetStateAction } from "react";
import { useMutation } from "@apollo/client";
import { toast } from "react-toastify";

import { MUTATION_SUCCESS_MESSAGE } from "../assets/configurations/constants";
import {
  REQUEST_ADD_DOC_TO_EXTRACT,
  RequestAddDocToExtractInputType,
  RequestAddDocToExtractOutputType,
} from "../graphql/mutations";
import { DocumentType } from "../types/graphql-api";

const ADD_DOCS_FAILED = "Could not add documents.";

/**
 * The add-documents mutation of an extract's detail view: appends the added
 * documents to `setRows` and toasts the outcome. The server adds only the
 * documents the extract's corpus can run and names any it skipped in
 * `message`, which then shows as a warning.
 */
export function useAddDocsToExtract(
  setRows: Dispatch<SetStateAction<DocumentType[]>>
) {
  return useMutation<
    RequestAddDocToExtractOutputType,
    RequestAddDocToExtractInputType
  >(REQUEST_ADD_DOC_TO_EXTRACT, {
    onCompleted: ({ addDocsToExtract: { ok, message, objs } }) => {
      setRows((prev) => [...prev, ...objs]);
      if (!ok) toast.error(message || ADD_DOCS_FAILED);
      else if (message && message !== MUTATION_SUCCESS_MESSAGE)
        toast.warning(message);
      else toast.success("Added documents to extract.");
    },
    onError: () => toast.error(ADD_DOCS_FAILED),
  });
}
