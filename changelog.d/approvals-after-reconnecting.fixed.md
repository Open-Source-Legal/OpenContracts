- **A tool call can be approved over another connection than the one that asked.** After a dropped connection or a
  reload, the chat goes on where it stopped (`config/websocket/consumers/unified_agent_conversation.py::_resume_after_approval`,
  `ConversationService.find_request`), also if it had just begun and the client does not know its ID. Both chats show the
  request again after a reload, the corpus chat can take up one that was put aside, and the dialog waits while there is no
  connection (`frontend/src/components/chat/approvals.ts`, `ApprovalDialog.tsx`, `ReopenApprovalButton.tsx`). If a request
  cannot be answered any more, or was answered elsewhere, the chat says so and goes on. An error
  that came without a text was an empty message, and now shows what is wrong.
- **An @-mentioned agent goes on after an approval.** Its chat is kept in memory, and `resume_with_approval` finds the
  request there (`CoreConversationManager.find_request`). The same goes for visitors without an account.
- **A chat that is opened again shows its messages.** It stayed empty when nothing had changed since the last time, and
  messages that arrived late could appear in the chat that was opened next
  (`frontend/src/components/chat/useChatHistory.ts`).
