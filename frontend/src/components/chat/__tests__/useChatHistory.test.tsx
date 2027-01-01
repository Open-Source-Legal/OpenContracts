import { act, renderHook } from "@testing-library/react";
import { MockedProvider, type MockedResponse } from "@apollo/client/testing";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { GET_CHAT_MESSAGES } from "../../../graphql/queries";
import { useChatHistory } from "../useChatHistory";

const answer = (conversationId: string, delay = 0): MockedResponse => ({
  request: {
    query: GET_CHAT_MESSAGES,
    variables: { conversationId },
  },
  delay,
  result: {
    data: {
      chatMessages: [
        {
          __typename: "ChatMessageType",
          id: `message-of-${conversationId}`,
          msgType: "HUMAN",
          agentType: null,
          agentConfiguration: null,
          content: "Hello",
          state: "COMPLETED",
          data: {},
          createdAt: "2026-01-01T12:00:00Z",
          creator: null,
          mentionedResources: [],
        },
      ],
    },
  },
});

function setup(...mocks: MockedResponse[]) {
  const shown: string[] = [];
  const view = renderHook(
    ({ open }: { open?: string }) =>
      useChatHistory(open, (messages) =>
        shown.push(...messages.map((message) => message.id))
      ),
    {
      initialProps: { open: "a" } as { open?: string },
      wrapper: ({ children }: { children: ReactNode }) => (
        <MockedProvider mocks={mocks}>{children}</MockedProvider>
      ),
    }
  );
  return { shown, view };
}

describe("useChatHistory", () => {
  it("shows a chat again that has not changed since", async () => {
    const { shown, view } = setup(answer("a"), answer("a"));
    await act(() => view.result.current("a"));
    await act(() => view.result.current("a"));
    expect(shown).toEqual(["message-of-a", "message-of-a"]);
  });

  it("does not show what arrives after the user has left", async () => {
    const { shown, view } = setup(answer("a", 50), answer("b"));
    const late = view.result.current("a");
    view.rerender({ open: "b" });
    await act(() => view.result.current("b"));
    await act(() => late);
    expect(shown).toEqual(["message-of-b"]);
  });

  it("reports a failure", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const { shown, view } = setup({
      ...answer("a"),
      result: undefined,
      error: new Error("offline"),
    });
    await act(() => view.result.current("a"));
    expect(error).toHaveBeenCalledOnce();
    expect(shown).toEqual([]);
    error.mockRestore();
  });
});
