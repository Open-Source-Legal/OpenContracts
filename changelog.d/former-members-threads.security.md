- Whoever started a discussion thread kept reading it, with all later replies, after they
  lost access to its corpus or document, and could still lock or delete it. A thread now
  follows its corpus and document for its creator as well
  (`shared/services/authorization/discussions.py::conversations`, `can_moderate`), and
  they are no longer notified of what moderators do in it. That lasts when the corpus is
  deleted (`Conversation.closed_to_creator`, migration `conversations.0020`). Their own
  messages stay readable to them, and so do private chats. A public thread stays readable,
  but is no longer theirs to run. Threads whose corpus was deleted before this change stay
  open to their creator, because nothing says any more who had lost it.
