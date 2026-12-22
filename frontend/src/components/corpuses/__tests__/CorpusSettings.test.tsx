import { expect, it } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { DocumentNode } from "@apollo/client";
import { MockedProvider } from "@apollo/client/testing";
import { MemoryRouter } from "react-router-dom";

import { CorpusSettings } from "../CorpusSettings";
import {
  SET_CORPUS_VISIBILITY,
  UPDATE_CORPUS,
} from "../../../graphql/mutations";
import { PermissionTypes } from "../../types";

it("saves the slug before publishing locks the corpus", async () => {
  const sent: string[] = [];
  const mock = (query: DocumentNode, field: string, variables: object) => ({
    request: { query, variables },
    result: () => {
      sent.push(field);
      return { data: { [field]: { ok: true, message: "Saved" } } };
    },
  });
  const mocks = [
    mock(SET_CORPUS_VISIBILITY, "setCorpusVisibility", {
      corpusId: "1",
      isPublic: true,
    }),
    mock(UPDATE_CORPUS, "updateCorpus", { id: "1", slug: "new" }),
  ];
  const corpus = {
    id: "1",
    title: "Deals",
    description: "",
    allowComments: false,
    slug: "deals",
    myPermissions: [PermissionTypes.CAN_PERMISSION, PermissionTypes.CAN_UPDATE],
  };
  const { container } = render(
    <MemoryRouter>
      <MockedProvider addTypename={false} mocks={mocks}>
        <CorpusSettings corpus={corpus} />
      </MockedProvider>
    </MemoryRouter>
  );

  fireEvent.click(container.querySelector("#corpus-is-public-checkbox")!);
  const slug = container.querySelector("#corpus-slug-input")!;
  fireEvent.change(slug, { target: { value: "new" } });
  fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent).toEqual(["updateCorpus", "setCorpusVisibility"]);
});
