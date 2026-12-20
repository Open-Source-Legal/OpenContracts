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
        content = next(
            part.content
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        # The engine may send a multi-part prompt (text plus a CachePoint
        # marker); tests answer from the text parts only.
        prompt = (
            content
            if isinstance(content, str)
            else "".join(part for part in content if isinstance(part, str))
        )
        return ModelResponse(
            parts=[
                ToolCallPart(info.output_tools[0].name, {"response": answer(prompt)})
            ]
        )

    return cell_model(respond)
