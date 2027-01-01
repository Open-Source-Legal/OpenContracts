- **`permission_required_tools` counts in chats as well.** An agent asks before each call of these tools, when it was
  chosen for the chat, as the default agent of a corpus, and when it is @-mentioned, and so do the agents of documents
  that it asks (`AgentConfig.ask_first_tools`, `llms/tools/pydantic_ai_tools.py::asks_first`). An approved search is
  cited like any other. When the agent of a document goes on after an approval, it reads again what it had read with one. Chats that are open already go on with the settings they began with.
- **Agents that reply in a thread get no tools that need an approval**, because nobody can give one there, and the reply
  ended at the question (`AgentConfig.can_ask`, `tasks/agent_tasks.py::generate_agent_response`).
