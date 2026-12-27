/**
 * ``CRUDWidget`` with and without a file control. The document edit form leaves
 * out all the file settings, because a document's file cannot be exchanged there.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { CRUDWidget } from "../CRUDWidget";

type Item = { title: string; icon?: string };

const renderForm = (
  data: Item,
  onChange: (updates: Partial<Item>) => void,
  disabled: boolean
) => (
  <input
    aria-label="Title"
    value={data.title}
    disabled={disabled}
    onChange={(event) => onChange({ title: event.target.value })}
  />
);

const fileInput = (container: HTMLElement) =>
  container.querySelector('input[type="file"]');

describe("CRUDWidget", () => {
  it("shows only the form when no file settings are given", () => {
    const handleInstanceChange = vi.fn();
    const { container } = render(
      <CRUDWidget<Item>
        mode="EDIT"
        modelName="document"
        instance={{ title: "Lease" }}
        showHeader
        handleInstanceChange={handleInstanceChange}
        renderForm={renderForm}
      />
    );

    expect(screen.getByText("Edit Document: Lease")).toBeInTheDocument();
    expect(fileInput(container)).toBeNull();

    fireEvent.change(screen.getByLabelText("Title"), {
      target: { value: "Sublease" },
    });
    expect(handleInstanceChange).toHaveBeenCalledWith({ title: "Sublease" });
  });

  it("shows a file control when the model has a file", () => {
    const { container } = render(
      <CRUDWidget<Item>
        mode="EDIT"
        modelName="corpus"
        instance={{ title: "Matter" }}
        hasFile
        fileField="icon"
        fileLabel="Corpus Icon"
        fileIsImage
        acceptedFileTypes="image/*"
        showHeader={false}
        handleInstanceChange={vi.fn()}
        renderForm={renderForm}
      />
    );

    expect(screen.getByText("Corpus Icon")).toBeInTheDocument();
    expect(fileInput(container)).toHaveAttribute("accept", "image/*");
  });
});
