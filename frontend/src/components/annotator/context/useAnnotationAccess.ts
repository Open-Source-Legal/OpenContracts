import { canEditAnnotationsInCorpus } from "../../../utils/annotationPermissions";
import { useCorpusState } from "./CorpusAtom";
import { useDocumentPermissions, useSelectedDocument } from "./DocumentAtom";

/** Creation depends on a live path, checked by the same server rule as the mutation. */
export function useAnnotationAccess(readOnly: boolean) {
  const { selectedCorpus, canUpdateCorpus, annotationCreationDocumentId } =
    useCorpusState();
  const { selectedDocument } = useSelectedDocument();
  const { permissions } = useDocumentPermissions();
  const corpusId = selectedCorpus?.id;
  return {
    canCreate: Boolean(
      !readOnly &&
      corpusId &&
      selectedDocument?.id &&
      annotationCreationDocumentId === selectedDocument.id
    ),
    canEdit: canEditAnnotationsInCorpus({
      readOnly,
      corpusId,
      canUpdateCorpus,
      documentPermissions: permissions,
    }),
  };
}
