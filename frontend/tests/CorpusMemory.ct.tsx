import React from "react";
import { test, expect } from "./utils/coverage";
import { CorpusMemoryTestWrapper } from "./CorpusMemoryTestWrapper";

const NOTES = "## Collection Patterns\n\n- **Leases**: rent sits in section 4";
const SHARED = "- **Exhibits**: schedules are attached as separate files";

test.describe("CorpusMemory", () => {
  test("a reader sees both memories and can edit only their own", async ({
    mount,
    page,
  }) => {
    await mount(
      <CorpusMemoryTestWrapper
        viewer="reader"
        personal={NOTES}
        shared={SHARED}
      />
    );
    const mine = page.getByRole("region", { name: "Your private notes" });
    const shared = page.getByRole("region", { name: "Shared memory" });

    // Rendered as markdown, not as source.
    await expect(mine.getByRole("listitem")).toHaveText(
      "Leases: rent sits in section 4"
    );
    await expect(shared.getByRole("listitem")).toContainText("Exhibits");

    await expect(mine.getByRole("button", { name: /^Edit/ })).toBeVisible();
    await expect(mine.getByText("Show history")).toBeVisible();
    await expect(shared.getByRole("button")).toHaveCount(0);
  });

  test("a visitor sees only the shared memory", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper viewer="visitor" shared={SHARED} />);
    await expect(page.getByRole("region")).toHaveCount(1);
    await expect(page.getByText("Exhibits")).toBeVisible();
    await expect(page.getByRole("button")).toHaveCount(0);
  });

  test("private notes show without the shared memory", async ({
    mount,
    page,
  }) => {
    await mount(
      <CorpusMemoryTestWrapper viewer="reader" personal={NOTES} sharedClosed />
    );
    await expect(page.getByRole("region")).toHaveCount(1);
    await expect(
      page.getByRole("region", { name: "Your private notes" })
    ).toContainText("rent sits in section 4");
  });

  test("an edit is saved, shown and added to the open history", async ({
    mount,
    page,
  }) => {
    await mount(<CorpusMemoryTestWrapper viewer="reader" personal="- Old" />);
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: "Show history" }).click();
    await expect(mine.getByText("No changes recorded yet.")).toBeVisible();

    await mine.getByRole("button", { name: /^Edit/ }).click();
    const editor = mine.getByRole("textbox");
    await expect(editor).toHaveValue("- Old");
    await editor.fill("- New");
    await mine.getByRole("button", { name: "Save" }).click();

    await expect(editor).toBeHidden();
    await expect(mine.locator("ins")).toHaveText("- New");
    await expect(mine.locator("del")).toHaveText("- Old");
    await expect(mine.getByText("You", { exact: true })).toBeVisible();
  });

  test("cancelling leaves the memory as it was", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper personal="- Old" />);
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await mine.getByRole("textbox").fill("- Discarded");
    await mine.getByRole("button", { name: "Cancel" }).click();

    await expect(mine.getByRole("listitem")).toHaveText("Old");
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await expect(mine.getByRole("textbox")).toHaveValue("- Old");
  });

  test("a change made meanwhile is reported and the text is kept", async ({
    mount,
    page,
  }) => {
    await mount(
      <CorpusMemoryTestWrapper personal="- Old" agentAddsFirst="- Learned" />
    );
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await mine.getByRole("textbox").fill("- Mine");
    await mine.getByRole("button", { name: "Save" }).click();

    await expect(
      mine.getByText("This memory changed while you were editing.")
    ).toBeVisible();
    await expect(mine.getByRole("textbox")).toHaveValue("- Mine");

    // Saving again is the decision to replace it. The history keeps both.
    await mine.getByRole("button", { name: "Save" }).click();
    await expect(mine.getByRole("listitem")).toHaveText("Mine");
    await mine.getByRole("button", { name: "Show history" }).click();
    await expect(mine.getByText("Your agent", { exact: true })).toBeVisible();
    await expect(
      mine.locator("del").filter({ hasText: "Learned" })
    ).toBeVisible();
  });

  test("a failed save keeps the text", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper personal="- Old" failing="save" />);
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await mine.getByRole("textbox").fill("- Mine");
    await mine.getByRole("button", { name: "Save" }).click();
    await expect(mine.getByText("Network down")).toBeVisible();
    await expect(mine.getByRole("textbox")).toHaveValue("- Mine");
    await expect(mine.getByRole("textbox")).toBeEnabled();
  });

  test("a save is not reported as failed when only the refresh fails", async ({
    mount,
    page,
  }) => {
    await mount(<CorpusMemoryTestWrapper personal="- Old" failing="refresh" />);
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await mine.getByRole("textbox").fill("- New");
    await mine.getByRole("button", { name: "Save" }).click();

    await expect(mine.getByText("Your change was saved")).toBeVisible();
    await expect(mine.getByRole("textbox")).toBeHidden();
    await expect(mine.getByText("Network down")).toBeHidden();
  });

  test("a refusal is still explained when the refresh after it fails", async ({
    mount,
    page,
  }) => {
    await mount(
      <CorpusMemoryTestWrapper
        personal="- Old"
        agentAddsFirst="- Learned"
        failing="refresh"
      />
    );
    const mine = page.getByRole("region", { name: "Your private notes" });
    await mine.getByRole("button", { name: /^Edit/ }).click();
    await mine.getByRole("textbox").fill("- Mine");
    // The unseen change is never adopted, so a second try is refused as well.
    for (let attempt = 0; attempt < 2; attempt++) {
      await mine.getByRole("button", { name: "Save" }).click();
      await expect(
        mine.getByText("This memory changed while you were editing.")
      ).toBeVisible();
      await expect(mine.getByRole("textbox")).toHaveValue("- Mine");
    }
  });

  test("the shared history names people and marks what agents wrote", async ({
    mount,
    page,
  }) => {
    const change = { created: "2026-12-20T09:30:00Z", diff: "@@\n+- Tip" };
    await mount(
      <CorpusMemoryTestWrapper
        shared="- Tip"
        sharedHistory={[
          {
            ...change,
            id: "3",
            author: { id: "U1", slug: "olivia" },
            byAgent: false,
          },
          {
            ...change,
            id: "2",
            author: { id: "U2", slug: "bob" },
            byAgent: true,
          },
          { ...change, id: "1", author: null, byAgent: false },
        ]}
      />
    );
    const shared = page.getByRole("region", { name: "Shared memory" });
    await shared.getByRole("button", { name: "Show history" }).click();
    await expect(shared.locator("ol > li > strong")).toHaveText([
      "olivia",
      "bob, through an agent",
      "Deleted account",
    ]);
    await shared.getByRole("button", { name: "Hide history" }).click();
    await expect(shared.locator("ins")).toHaveCount(0);
  });

  test("says when memory is off and when there is nothing yet", async ({
    mount,
    page,
  }) => {
    await mount(<CorpusMemoryTestWrapper enabled={false} />);
    await expect(page.getByText("Agent memory is off")).toBeVisible();
    await expect(page.getByText("Nothing recorded yet.")).toHaveCount(2);
  });

  test("explains a corpus the viewer cannot read", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper viewer="stranger" />);
    await expect(page.getByText("is not available to you")).toBeVisible();
  });

  test("says when loading fails", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper failing="load" />);
    await expect(
      page.getByText("Could not load this corpus's memory.")
    ).toBeVisible();
  });

  test("says when the history fails to load", async ({ mount, page }) => {
    await mount(<CorpusMemoryTestWrapper failing="history" />);
    await page.getByText("Show history").first().click();
    await expect(page.getByText("Could not load the history.")).toBeVisible();
  });
});
