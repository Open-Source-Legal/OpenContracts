"""Exercise the installed cell engine with a scripted Pydantic AI provider."""

from unittest.mock import patch

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel


def cell_model(respond):
    return patch(
        "opencontractserver.tasks.data_extract_tasks.abuild_agent_model",
        return_value=FunctionModel(respond),
    )


def cell_answer(answer):
    """Answer from the actual user prompt, through the engine's output tool."""

    def respond(messages, info):
        texts = [
            (
                part.content
                if isinstance(part.content, str)
                else "".join(c for c in part.content if isinstance(c, str))
            )
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        ]
        # The engine sends the document and the question as separate user
        # messages (the document ends at a cache point). Present the question
        # first, then the document, so tests can match on either.
        prompt = "\n\n".join([texts[-1], *texts[:-1]])
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, {"response": answer(prompt)})
            ]
        )

    return cell_model(respond)
