import React from "react";
import { test, expect } from "../utils/coverage";
import { MessageTree } from "../../src/components/threads/MessageTree";
import { ThreadTestWrapper } from "./utils/ThreadTestWrapper";
import { createMockMessage } from "./utils/mockThreadData";

test.describe("MessageTree", () => {
  for (const [msgType, editable] of [
    ["HUMAN", true],
    ["LLM", false],
  ] as const) {
    for (const canModerate of [true, false]) {
      test(`${msgType} message, moderator ${canModerate}: edit ${editable}, delete true`, async ({
        mount,
        page,
      }) => {
        // Whoever asked an agent is the creator of its answer as well.
        await mount(
          <ThreadTestWrapper>
            <MessageTree
              messages={[
                { ...createMockMessage({ msgType }), children: [], depth: 0 },
              ]}
              currentUserId={canModerate ? "moderator" : "user-1"}
              canModerate={canModerate}
            />
          </ThreadTestWrapper>
        );

        await page.getByRole("button", { name: "Message actions" }).click();
        await expect(
          page.getByRole("menuitem", { name: "Delete message" })
        ).toBeVisible();
        await expect(
          page.getByRole("menuitem", { name: "Edit message" })
        ).toHaveCount(editable ? 1 : 0);
      });
    }
  }
});
