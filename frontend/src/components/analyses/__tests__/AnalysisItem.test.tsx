import { MockedProvider } from "@apollo/client/testing";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { toast } from "react-toastify";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { REQUEST_DELETE_ANALYSIS } from "../../../graphql/mutations";
import { AnalysisType, CorpusType } from "../../../types/graphql-api";
import { AnalysisItem } from "../AnalysisItem";

vi.mock("react-toastify", () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}));

const analysis = {
  id: "analysis-1",
  analysisCompleted: "2026-12-28T00:00:00Z",
  myPermissions: ["read_analysis", "remove_analysis"],
  annotations: { totalCount: 3 },
  analyzer: { analyzerId: "labels", description: "Labels clauses" },
} as unknown as AnalysisType;

const deleteAnalysis = (ok: boolean, message: string) => {
  render(
    <MockedProvider
      mocks={[
        {
          request: {
            query: REQUEST_DELETE_ANALYSIS,
            variables: { id: analysis.id },
          },
          result: { data: { deleteAnalysis: { ok, message } } },
        },
      ]}
      addTypename={false}
    >
      <MemoryRouter>
        <AnalysisItem
          analysis={analysis}
          corpus={{ id: "corpus-1" } as CorpusType}
        />
      </MemoryRouter>
    </MockedProvider>
  );
  fireEvent.click(screen.getByLabelText("Delete analysis"));
};

describe("AnalysisItem", () => {
  beforeEach(() => vi.clearAllMocks());

  it("says that the analysis is being deleted", async () => {
    deleteAnalysis(true, "SUCCESS");
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith("Analysis deleting...")
    );
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("says why the server refused to delete it", async () => {
    const reason = "This cannot be deleted, because records in it are kept.";
    deleteAnalysis(false, reason);
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(reason));
    expect(toast.success).not.toHaveBeenCalled();
  });
});
