/** What the two chats show when the server refuses a message. */
import { test, expect } from "./utils/coverage";
import {
  GET_CONVERSATIONS,
  GET_CORPUS_CONVERSATIONS,
} from "../src/graphql/queries";
import { ChatTrayTestWrapper } from "./ChatTrayTestWrapper";
import { CorpusChatTestWrapper } from "./CorpusChatTestWrapper";

const QUESTION = "When does the lease end?";
const CHATS = ["document", "corpus"] as const;

const conversations = {
  __typename: "ConversationTypeConnection",
  edges: [],
  pageInfo: {
    __typename: "PageInfo",
    hasNextPage: false,
    hasPreviousPage: false,
    startCursor: null,
    endCursor: null,
  },
};
const documentMock = {
  request: { query: GET_CONVERSATIONS, variables: { documentId: "doc-1" } },
  result: { data: { conversations } },
};
const corpusMock = {
  request: {
    query: GET_CORPUS_CONVERSATIONS,
    variables: { corpusId: "corpus-1", conversationType: "CHAT" },
  },
  result: { data: { conversations } },
};

test.beforeEach(async ({ page }) => {
  await page.evaluate(() => {
    // Accepts "approve please" and refuses every other question and decision.
    class RefusingSocket {
      static OPEN = 1;
      readyState = 1;
      onopen?: (event: object) => void;
      onmessage?: (event: { data: string }) => void;

      constructor() {
        setTimeout(() => this.onopen?.({}), 0);
      }
      close() {}
      send(text: string) {
        const { query } = JSON.parse(text);
        const answer =
          query === "approve please"
            ? {
                type: "ASYNC_APPROVAL_NEEDED",
                content: "",
                data: {
                  message_id: "41",
                  pending_tool_call: { name: "update_summary", arguments: {} },
                },
              }
            : {
                type: "RATE_LIMITED",
                error: "Rate limit exceeded. Max 20 requests per minute.",
                retry_after: 42,
              };
        // Late enough for the approval dialog to close first.
        setTimeout(
          () => this.onmessage?.({ data: JSON.stringify(answer) }),
          1000
        );
      }
    }
    (window as any).WebSocket = RefusingSocket;
  });
});

for (const chat of CHATS) {
  const open = async (mount: any, page: any) => {
    if (chat === "document") {
      await mount(
        <ChatTrayTestWrapper
          mocks={[documentMock, documentMock]}
          documentId="doc-1"
          corpusId="corpus-1"
        />
      );
      await page.getByTestId("new-chat-button").click();
    } else {
      await mount(
        <CorpusChatTestWrapper
          mocks={[corpusMock, corpusMock]}
          corpusId="corpus-1"
          forceNewChat
        />
      );
    }
    const input = page.locator("textarea").first();
    await expect(input).toBeEnabled({ timeout: 20_000 });
    return input;
  };

  test(`${chat} chat: a refused question returns to the input`, async ({
    mount,
    page,
  }) => {
    const input = await open(mount, page);
    await input.fill(QUESTION);
    await input.press("Enter");

    const notice = page.getByTestId("rate-limit-notice");
    await expect(notice).toBeHidden();
    await expect(notice).toHaveText(
      /Max 20 requests per minute\. Try again in 4[0-2]s\./
    );
    await expect(notice).toHaveText(/Try again in 3\ds\./);
    // Announced once: the countdown is not part of the live region.
    await expect(notice.getByRole("status")).toHaveText(
      "Rate limit exceeded. Max 20 requests per minute."
    );
    await expect(input).toHaveValue(QUESTION);
    await expect(input).toBeEnabled();
    // Neither listed as sent nor waiting for an answer.
    const listed = page.getByText(QUESTION).and(page.locator(":not(textarea)"));
    await expect(listed).toHaveCount(0);
    await expect(
      page.getByTestId("streaming-warmup-ticker-wrapper")
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Reconnect" })).toHaveCount(
      0
    );
  });

  test(`${chat} chat: a refused question does not replace new text`, async ({
    mount,
    page,
  }) => {
    const input = await open(mount, page);
    await input.fill(QUESTION);
    const oneRow = (await input.boundingBox())!.height;
    await input.press("Enter");
    await expect(input).toHaveValue("");
    await input.pressSequentially("And who pays?");

    await expect(page.getByTestId("rate-limit-notice")).toBeVisible();
    await expect(input).toHaveValue(`${QUESTION}\nAnd who pays?`);
    expect((await input.boundingBox())!.height).toBeGreaterThan(oneRow);
  });

  test(`${chat} chat: a refused decision asks again`, async ({
    mount,
    page,
  }) => {
    const input = await open(mount, page);
    await input.fill("approve please");
    await input.press("Enter");

    const approve = page.getByRole("button", { name: "Approve" });
    await approve.click();
    await expect(approve).toHaveCount(0);

    await expect(page.getByTestId("rate-limit-notice")).toBeVisible();
    await expect(approve).toBeVisible();
    await expect(page.getByText("Approved", { exact: true })).toHaveCount(0);
  });
}

test("corpus chat: a refused question from the search bar returns too", async ({
  mount,
  page,
}) => {
  await mount(
    <CorpusChatTestWrapper
      mocks={[corpusMock, corpusMock]}
      corpusId="corpus-1"
      forceNewChat
      initialQuery={QUESTION}
    />
  );
  const input = page.locator("textarea").first();
  const listed = page.getByText(QUESTION).and(page.locator(":not(textarea)"));
  await expect(listed).toHaveCount(1, { timeout: 20_000 });

  await expect(page.getByTestId("rate-limit-notice")).toBeVisible();
  await expect(input).toHaveValue(QUESTION);
  await expect(listed).toHaveCount(0);
});
