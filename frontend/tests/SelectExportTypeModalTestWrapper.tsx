import React from "react";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import { ToastContainer } from "react-toastify";

import { SelectExportTypeModal } from "../src/components/widgets/modals/SelectExportTypeModal";
import { exportingCorpus } from "../src/graphql/cache";
import { CorpusType } from "../src/types/graphql-api";

interface Props {
  mocks: MockedResponse[];
  corpus: Partial<CorpusType>;
  onClose: () => void;
}

/** Mounts the modal for a chosen corpus, which lives in a reactive var. */
export const SelectExportTypeModalTestWrapper: React.FC<Props> = ({
  mocks,
  corpus,
  onClose,
}) => {
  React.useEffect(() => {
    exportingCorpus(corpus as CorpusType);
    return () => {
      exportingCorpus(null);
    };
  }, [corpus]);

  return (
    <MockedProvider mocks={mocks} addTypename={false}>
      <>
        <SelectExportTypeModal open={true} onClose={onClose} />
        <ToastContainer />
      </>
    </MockedProvider>
  );
};
