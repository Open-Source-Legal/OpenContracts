"""
Constants for chats and discussion threads.
"""

# Maximum length, in characters, of a message that a person writes, through GraphQL
# or MCP. The web composer stops earlier (``MessageComposer.tsx``).
MAX_MESSAGE_LENGTH: int = 50_000
