- **One rule, and one way, to write in a chat or thread.** Six places each had their own
  copy of "can read it, and it is not locked", and they had drifted apart. The rule is
  now `shared/services/authorization/discussions.py::postable`; GraphQL and MCP write
  through `ConversationService.post_message` and `edit_message`
  (`opencontractserver/conversations/services/conversation_service.py`). What changes:
  - The agent tool `add_thread_message` only looked at the lock
    (`llms/tools/moderation_tools.py`). It now also needs a user who can read the thread.
  - An agent no longer answers in a thread that was locked after it was mentioned
    (`tasks/agent_tasks.py::generate_agent_response`).
  - An open agent chat stops writing in a thread once it is locked
    (`config/websocket/consumers/unified_agent_conversation.py`). It only looked when
    the agent was built. A message that is sent while a moderator locks the thread no
    longer slips in after the lock.
  - The answer of an agent cannot be edited. `updateMessage` let whoever had asked, and
    moderators, rewrite it while it still looked like the agent's.
  - The note that a deep research run has finished is left out if the user who started
    it can no longer post there (`tasks/research_tasks.py`). It names a private report.
  - Messages sent or edited through GraphQL have the limits that MCP already had: not
    blank, and at most 50,000 characters (`constants/conversations.py`). Spaces around
    the text are removed.
  - `createThread` creates the thread and its first message together, or neither, and
    the author gets the same rights on the first message as on later ones.
  - Mentioned agents are called after the message is saved, so a worker cannot look for
    it too early, and a broker that is down no longer looks like an unrecognised mention.
