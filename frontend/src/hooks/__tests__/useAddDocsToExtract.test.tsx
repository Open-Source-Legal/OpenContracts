import { afterEach, describe, expect, it, vi } from "vitest";
import React from "react";
import { InMemoryCache } from "@apollo/client";
import { MockedProvider, MockedResponse } from "@apollo/client/testing";
import { toast } from "react-toastify";

import { act, cleanup, renderHook } from "../../test-utils/renderHook";
import { useAddDocsToExtract } from "../useAddDocsToExtract";
import { REQUEST_ADD_DOC_TO_EXTRACT } from "../../graphql/mutations";
import { DocumentType } from "../../types/graphql-api";

vi.mock("react-toastify", () => ({
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

const variables = { extractId: "extract-1", documentIds: ["doc-2"] };
const existing = { id: "doc-1", title: "Lease" } as DocumentType;
const added = {
  __typename: "DocumentType",
  id: "doc-2",
  title: "Amendment",
  description: "",
  pageCount: 3,
};

function respond(
  payload: { ok: boolean; message: string; objs: (typeof added)[] } | Error
): MockedResponse {
  const request = { query: REQUEST_ADD_DOC_TO_EXTRACT, variables };
  return payload instanceof Error
    ? { request, error: payload }
    : {
        request,
        result: {
          data: {
            addDocsToExtract: {
              __typename: "AddDocumentsToExtract",
              ...payload,
            },
          },
        },
      };
}

async function addDocs(mock: MockedResponse) {
  const setRows = vi.fn();
  const { result } = renderHook(() => useAddDocsToExtract(setRows), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <MockedProvider mocks={[mock]} cache={new InMemoryCache()}>
        <>{children}</>
      </MockedProvider>
    ),
  });
  await act(async () => {
    await result.current[0]({ variables }).catch(() => undefined);
  });
  return setRows;
}

/** The rows `setRows` would hold after its updater ran on `[existing]`. */
function rowsAfter(setRows: ReturnType<typeof vi.fn>) {
  return setRows.mock.calls.map(([update]) => update([existing]));
}

describe("useAddDocsToExtract", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("appends the added documents and confirms", async () => {
    const setRows = await addDocs(
      respond({ ok: true, message: "Success", objs: [added] })
    );

    expect(rowsAfter(setRows)).toEqual([[existing, added]]);
    expect(toast.success).toHaveBeenCalledWith("Added documents to extract.");
    expect(toast.warning).not.toHaveBeenCalled();
  });

  it("warns with the server's message when it skipped documents", async () => {
    const message =
      "Added 1 document(s); skipped 1 that are not in the extract's corpus.";
    const setRows = await addDocs(
      respond({ ok: true, message, objs: [added] })
    );

    expect(rowsAfter(setRows)).toEqual([[existing, added]]);
    expect(toast.warning).toHaveBeenCalledWith(message);
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("shows the server's refusal as an error", async () => {
    await addDocs(
      respond({ ok: false, message: "Extract not found.", objs: [] })
    );

    expect(toast.error).toHaveBeenCalledWith("Extract not found.");
  });

  it("falls back to a generic error when the server gives no reason", async () => {
    await addDocs(respond({ ok: false, message: "", objs: [] }));

    expect(toast.error).toHaveBeenCalledWith("Could not add documents.");
  });

  it("reports a failed request and leaves the rows alone", async () => {
    const setRows = await addDocs(respond(new Error("network down")));

    expect(setRows).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith("Could not add documents.");
  });
});
