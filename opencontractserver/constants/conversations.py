"""
Constants for chats and discussion threads.
"""

# Maximum length, in characters, of a message that a person writes, through GraphQL
# or MCP. The web composer stops earlier (``MessageComposer.tsx``).
MAX_MESSAGE_LENGTH: int = 50_000

# The text of the message of an agent that stopped at a tool call which needs approval,
# and the text it gets with the decision.
AWAITING_APPROVAL_TEXT = "Awaiting user approval for tool execution."
APPROVED_TEXT = "The user approved this tool call."
REJECTED_TEXT = "The user rejected this tool call."

# What the client of an agent chat is told about a request for approval that nobody can
# answer any more. The frontend has the kind too (``constants.ts``).
WS_ERROR_REQUEST_CLOSED: str = "REQUEST_CLOSED"
REQUEST_DECIDED_TEXT = (
    "This request was already {decision}, for example in another window."
)
REQUEST_CLOSED_TEXT = (
    "This request for approval can't be answered any more. If you still need it, "
    "please ask again."
)
