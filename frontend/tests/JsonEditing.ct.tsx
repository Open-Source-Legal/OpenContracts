import React from "react";
import { test, expect } from "./utils/coverage";
import {
  CellEditorHarness,
  ExtractCellEditorHarness,
} from "./JsonEditorsTestWrapper";
import { ExtractCellFormatterTestWrapper } from "./ExtractCellFormatterTestWrapper";

const value = { party: "Acme", terms: { years: 2 } };
const edited = { party: "Globex", terms: { years: 5 }, added: [1] };

test.describe("JSON datacell viewing and editing", () => {
  test("ExtractCellEditor saves the edited JSON", async ({ mount, page }) => {
    await mount(<ExtractCellEditorHarness value={value} />);
    await page.getByRole("button", { name: "Edit JSON" }).click();

    const editor = page.getByRole("textbox", { name: "JSON value" });
    await expect(editor).toHaveValue(JSON.stringify(value, null, 2));

    const save = page.getByRole("button", { name: "Save" });
    await editor.fill('{"party":');
    await expect(page.getByRole("alert")).toBeVisible();
    await expect(save).toBeDisabled();

    await editor.fill(JSON.stringify(edited));
    await save.click();
    await expect(page.getByTestId("saved")).toHaveText(JSON.stringify(edited));
  });

  test("ExtractCellEditor discards edits on Cancel", async ({
    mount,
    page,
  }) => {
    await mount(<ExtractCellEditorHarness value={value} />);
    const open = page.getByRole("button", { name: "Edit JSON" });
    const editor = page.getByRole("textbox", { name: "JSON value" });

    await open.click();
    await editor.fill(JSON.stringify(edited));
    await page.getByRole("button", { name: "Cancel" }).click();
    await open.click();

    await expect(editor).toHaveValue(JSON.stringify(value, null, 2));
  });

  test("sidebar CellEditor saves only valid JSON", async ({ mount, page }) => {
    await mount(<CellEditorHarness value={value} />);
    const editor = page.getByRole("textbox", { name: "JSON value" });
    const save = page.getByRole("button", { name: "Save" });

    await editor.fill("42");
    await expect(save).toBeDisabled();

    await editor.fill(JSON.stringify(edited));
    await save.click();
    await expect(page.getByTestId("saved")).toHaveText(JSON.stringify(edited));
  });

  test("ExtractCellFormatter reports the edit once, on Save", async ({
    mount,
    page,
  }) => {
    const edits: unknown[] = [];
    await mount(
      <ExtractCellFormatterTestWrapper
        value={value}
        cellStatus={null}
        isExtractComplete
        onEdit={(_, data) => edits.push(data)}
      />
    );
    await page.getByText("View/Edit JSON").click();
    await page
      .getByRole("textbox", { name: "JSON value" })
      .fill(JSON.stringify(edited));
    expect(edits).toEqual([]);

    await page.getByRole("button", { name: "Save" }).click();
    await expect.poll(() => edits).toEqual([edited]);
  });

  test("ExtractCellFormatter shows read-only cells as a tree", async ({
    mount,
    page,
  }) => {
    await mount(
      <ExtractCellFormatterTestWrapper
        value={value}
        cellStatus={null}
        isExtractComplete
        readOnly
      />
    );
    await page.getByText("View/Edit JSON").click();

    await expect(page.getByText("View JSON Data")).toBeVisible();
    await expect(page.getByText("Acme")).toBeVisible();
    await expect(page.getByRole("textbox")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Save" })).toHaveCount(0);
  });
});
