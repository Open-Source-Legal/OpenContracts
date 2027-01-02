import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MockedProvider } from "@apollo/client/testing";
import { MemoryRouter, useLocation } from "react-router-dom";

import { DocumentModals } from "../DocumentModals";

const deals = { id: "c", slug: "deals", creator: { id: "a", slug: "ann" } };

vi.mock("../../../../modals/AddToCorpusModal", () => ({
  AddToCorpusModal: ({
    onSuccess,
  }: {
    onSuccess: (id: string, corpus: typeof deals) => void;
  }) => <button onClick={() => onSuccess(deals.id, deals)}>Add</button>,
}));

const Location = () => {
  const { pathname, search } = useLocation();
  return <p data-testid="location">{pathname + search}</p>;
};

describe("DocumentModals", () => {
  it("does not name the author of the original in the link to the copy", () => {
    // Ann adds a document by Bob to her corpus. The copy there is hers.
    render(
      <MockedProvider>
        <MemoryRouter>
          <DocumentModals
            showGraph={false}
            setShowGraph={vi.fn()}
            selectedNote={null}
            setSelectedNote={vi.fn()}
            editingNoteId={null}
            setEditingNoteId={vi.fn()}
            showNewNoteModal={false}
            setShowNewNoteModal={vi.fn()}
            showAddToCorpusModal
            setShowAddToCorpusModal={vi.fn()}
            readOnly
            documentId="d"
            refetch={vi.fn()}
            combinedDocumentData={{
              id: "d",
              slug: "nda",
              creator: { id: "b", slug: "bob" },
            }}
          />
          <Location />
        </MemoryRouter>
      </MockedProvider>
    );
    fireEvent.click(screen.getByText("Add"));
    expect(screen.getByTestId("location").textContent).toBe("/d/ann/deals/nda");
  });
});
