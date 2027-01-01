import { useCallback, useRef } from "react";
import { useApolloClient } from "@apollo/client";
import {
  GET_CHAT_MESSAGES,
  type GetChatMessagesInputs,
  type GetChatMessagesOutputs,
} from "../../graphql/queries";

type StoredMessages = GetChatMessagesOutputs["chatMessages"];

/**
 * Load the stored messages of a chat and show them, unless the user has left it for
 * another one by then. Each call shows them, also if nothing has changed since the
 * chat was open the last time: the view was emptied in between.
 */
export function useChatHistory(
  openConversationId: string | undefined,
  show: (messages: StoredMessages) => void
): (conversationId: string) => Promise<void> {
  const client = useApolloClient();
  const latest = useRef({ openConversationId, show });
  latest.current = { openConversationId, show };

  return useCallback(
    async (conversationId) => {
      try {
        const { data } = await client.query<
          GetChatMessagesOutputs,
          GetChatMessagesInputs
        >({
          query: GET_CHAT_MESSAGES,
          variables: { conversationId },
          fetchPolicy: "network-only",
        });
        if (latest.current.openConversationId === conversationId) {
          latest.current.show(data?.chatMessages ?? []);
        }
      } catch (error) {
        console.error("Failed to load the messages of the chat:", error);
      }
    },
    [client]
  );
}
