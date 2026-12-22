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

/** Change the slug and the visibility, save, and return what was sent. */
const publishWithSlug = (slug: string, slugSaved: boolean) => {
  const sent: string[] = [];
  const mock = (
    query: DocumentNode,
    field: string,
    variables: object,
    ok = true
  ) => ({
    request: { query, variables },
    result: () => {
      sent.push(field);
      const message = ok ? "Saved" : "Slug is taken";
      return { data: { [field]: { ok, message } } };
    },
  });
  const mocks = [
    mock(SET_CORPUS_VISIBILITY, "setCorpusVisibility", {
      corpusId: "1",
      isPublic: true,
    }),
    mock(UPDATE_CORPUS, "updateCorpus", { id: "1", slug }, slugSaved),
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
  const slugInput = container.querySelector("#corpus-slug-input")!;
  fireEvent.change(slugInput, { target: { value: slug } });
  fireEvent.click(screen.getByRole("button", { name: /save changes/i }));
  return { sent, slugInput };
};

it("saves the slug before publishing locks the corpus", async () => {
  const { sent } = publishWithSlug("new", true);

  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent).toEqual(["updateCorpus", "setCorpusVisibility"]);
});

it("does not publish a corpus whose new slug was refused", async () => {
  const { sent, slugInput } = publishWithSlug("taken", false);

  await waitFor(() => expect(slugInput).toHaveValue("deals"));
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(sent).toEqual(["updateCorpus"]);
});
