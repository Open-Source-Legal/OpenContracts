- **Open sockets cost less (#2731).**
  - The agent chat socket checks access again for every client frame and every
    30 seconds. For a document that loaded all its annotations, notes and
    relationships each time, in 10 queries plus the user. It now asks one
    small query per resource, on one database thread
    (`BaseService.is_readable`,
    `config/websocket/consumers/unified_agent_conversation.py`). The rules are
    the same.
  - Agent replies in threads sent one Redis message per token to every viewer.
    `opencontractserver/tasks/agent_tasks.py` now joins the tokens and publishes
    every 100 ms (`opencontractserver/utils/text_stream.py`). `AGENT_STREAM_TOKEN`
    keeps its shape; its `token` can hold several words.
