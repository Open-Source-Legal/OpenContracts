"""Generated strawberry GraphQL module (graphene migration).

Shape-generated from the graphene schema; stub functions marked PORT(...)
carry the ported business logic. See config/graphql_new/manifest.json.
"""

# mypy: disable-error-code="name-defined, valid-type, arg-type"
#   Code-generation artifacts of the strawberry schema bindings that
#   mypy's static pass cannot resolve, NOT real typing defects:
#     name-defined / valid-type — ``Annotated["XType", strawberry.lazy(...)]``
#       forward-reference strings + the runtime-generated ``*Connection``
#       types (``make_connection_types``).
#     arg-type — resolvers construct result types with ``to_global_id()``
#       (``str``) for ``strawberry.ID`` fields and return Django MODEL
#       instances where the field annotation names the strawberry type
#       (the graphene-django resolver contract). Both are correct at
#       runtime. Hand-written config/graphql/core/* stays fully checked.
# flake8: noqa: E501, F821 — generated strawberry schema module.
# E501: long GraphQL field/argument ``description=`` strings and the
# single-line generated resolver signatures (black cannot split string
# literals). F821: ``Annotated["XType", strawberry.lazy(...)]`` /
# ``cast("QuerySet", ...)`` forward-reference STRINGS that pyflakes
# resolves as names — the whole point of strawberry.lazy is to avoid the
# import (which would then be F401). Both are code-generation artifacts,
# not defects; hand-written modules (config/graphql/core/*, security.py,
# testing.py, filters.py, …) stay fully linted.

from __future__ import annotations

import logging
from typing import Annotated

import strawberry
from django.db import transaction

from config.graphql._util import strip_unset
from config.graphql.core.auth import require_authenticated
from config.graphql.core.relay import (
    register_type,
)
from config.graphql.ratelimits import RateLimits, graphql_ratelimit
from opencontractserver.conversations.models import (
    ChatMessage,
    Conversation,
)
from opencontractserver.conversations.services import ConversationService
from opencontractserver.utils.ids import from_global_id, primary_key

logger = logging.getLogger(__name__)


@strawberry.type(
    name="CreateThreadMutation",
    description="Create a new discussion thread linked to a corpus and/or document.\n\nSupports three modes:\n- corpus_id only: Thread is linked to corpus (corpus-level discussion)\n- document_id only: Thread is linked to document (standalone document discussion)\n- both corpus_id AND document_id: Thread is linked to both (doc-in-corpus discussion)\n\nSecurity Note: Message content is stored as Markdown from TipTap editor.\nMarkdown is safer than HTML (no script injection), and mention links use\nstandard Markdown syntax [text](url) which is parsed to create database relationships.\nPart of Issue #623 - @ Mentions Feature (Extended)\nPart of Issue #677 - Document Discussions UI Enhancement",
)
class CreateThreadMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[
            ConversationType, strawberry.lazy("config.graphql.conversation_types")
        ]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateThreadMutation", CreateThreadMutation, model=None)


@strawberry.type(
    name="CreateThreadMessageMutation",
    description="Post a new message to an existing thread.",
)
class CreateThreadMessageMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[MessageType, strawberry.lazy("config.graphql.conversation_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("CreateThreadMessageMutation", CreateThreadMessageMutation, model=None)


@strawberry.type(
    name="ReplyToMessageMutation",
    description="Create a nested reply to an existing message.",
)
class ReplyToMessageMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[MessageType, strawberry.lazy("config.graphql.conversation_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("ReplyToMessageMutation", ReplyToMessageMutation, model=None)


@strawberry.type(
    name="UpdateMessageMutation",
    description="Update the content of an existing message.\n\nSecurity Note: Only the message creator or a moderator can edit messages.\nMention links are re-parsed when content is updated.\n\nXSS Prevention Note: The content field contains user-generated markdown text\nthat must be properly escaped when rendered in the frontend to prevent XSS\nattacks. GraphQL's GenericScalar handles JSON serialization safely, but the\nfrontend must use a markdown renderer that sanitizes HTML output.\n\nPart of Issue #686 - Mobile UI for Edit Message Modal",
)
class UpdateMessageMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[MessageType, strawberry.lazy("config.graphql.conversation_types")]
    ) = strawberry.field(name="obj", default=None)


register_type("UpdateMessageMutation", UpdateMessageMutation, model=None)


@strawberry.type(
    name="SaveMessageToWorkspaceMutation",
    description="Save a chat message to the caller's personal 'My Documents' workspace as a markdown document.",
)
class SaveMessageToWorkspaceMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)
    obj: None | (
        Annotated[DocumentType, strawberry.lazy("config.graphql.document_types")]
    ) = strawberry.field(name="obj", default=None)


register_type(
    "SaveMessageToWorkspaceMutation", SaveMessageToWorkspaceMutation, model=None
)


@strawberry.type(
    name="DeleteConversationMutation", description="Soft delete a conversation/thread."
)
class DeleteConversationMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteConversationMutation", DeleteConversationMutation, model=None)


@strawberry.type(name="DeleteMessageMutation", description="Soft delete a message.")
class DeleteMessageMutation:
    ok: bool | None = strawberry.field(name="ok", default=None)
    message: str | None = strawberry.field(name="message", default=None)


register_type("DeleteMessageMutation", DeleteMessageMutation, model=None)


def _mutate_CreateThreadMutation(
    payload_cls,
    root,
    info,
    title,
    initial_message,
    corpus_id=None,
    document_id=None,
    description=None,
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:81

    Port of CreateThreadMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined because mutate stubs take
    # ``payload_cls`` as their first positional argument, which does not
    # match core.auth's ``(root, info, ...)`` calling convention.
    require_authenticated(info)

    @graphql_ratelimit(rate="10/h")
    @transaction.atomic
    def mutate(
        root,
        info,
        title,
        initial_message,
        corpus_id=None,
        document_id=None,
        description=None,
    ):
        ok = False
        obj = None
        message = ""

        try:
            result = ConversationService.start_thread(
                info.context.user,
                title=title,
                content=initial_message,
                corpus_pk=from_global_id(corpus_id)[1] if corpus_id else None,
                document_pk=from_global_id(document_id)[1] if document_id else None,
                description=description,
            )
            ok = result.ok
            message = result.error or "Thread created successfully"
            obj = result.value

        except Exception as e:
            logger.error(f"Error creating thread: {e}")
            message = "Failed to create thread"

        return payload_cls(ok=ok, message=message, obj=obj)

    return mutate(
        root,
        info,
        title=title,
        initial_message=initial_message,
        corpus_id=corpus_id,
        document_id=document_id,
        description=description,
    )


def m_create_thread(
    info: strawberry.Info,
    corpus_id: Annotated[
        str | None,
        strawberry.argument(
            name="corpusId",
            description="ID of the corpus for this thread (optional if document_id provided)",
        ),
    ] = strawberry.UNSET,
    description: Annotated[
        str | None,
        strawberry.argument(name="description", description="Optional description"),
    ] = strawberry.UNSET,
    document_id: Annotated[
        str | None,
        strawberry.argument(
            name="documentId",
            description="ID of the document for this thread (for doc-specific discussions)",
        ),
    ] = strawberry.UNSET,
    initial_message: Annotated[
        str,
        strawberry.argument(
            name="initialMessage", description="Initial message content"
        ),
    ] = strawberry.UNSET,
    title: Annotated[
        str, strawberry.argument(name="title", description="Title of the thread")
    ] = strawberry.UNSET,
) -> CreateThreadMutation | None:
    kwargs = strip_unset(
        {
            "corpus_id": corpus_id,
            "description": description,
            "document_id": document_id,
            "initial_message": initial_message,
            "title": title,
        }
    )
    return _mutate_CreateThreadMutation(CreateThreadMutation, None, info, **kwargs)


def _mutate_CreateThreadMessageMutation(
    payload_cls, root, info, content, conversation_id
):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:223

    Port of CreateThreadMessageMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateThreadMutation.
    require_authenticated(info)

    @graphql_ratelimit(rate="30/m")
    def mutate(root, info, conversation_id, content):
        ok = False
        obj = None
        message = ""

        try:
            user = info.context.user
            # ``from_global_id`` can raise a bare ``Exception`` (via
            # ``binascii.Error``) on malformed base64 — catch it so a bad
            # id surfaces through the unified IDOR-safe envelope.
            try:
                conversation_pk = from_global_id(conversation_id)[1]
            except Exception:
                return payload_cls(
                    ok=False,
                    message="Cannot post in this thread",
                    obj=None,
                )
            saved, error = ConversationService.post_message(
                user, content, conversation_id=conversation_pk
            )
            if saved is None:
                # Hidden and missing look the same.
                if error == ConversationService.NOT_FOUND:
                    error = "Cannot post in this thread"
                return payload_cls(ok=False, message=error, obj=None)
            ok = True
            message = "Message posted successfully"
            obj = saved.message

        except Exception as e:
            logger.error(f"Error creating message: {e}")
            message = "Failed to create message"

        return payload_cls(ok=ok, message=message, obj=obj)

    return mutate(root, info, conversation_id=conversation_id, content=content)


def m_create_thread_message(
    info: strawberry.Info,
    content: Annotated[
        str, strawberry.argument(name="content", description="Message content")
    ] = strawberry.UNSET,
    conversation_id: Annotated[
        str,
        strawberry.argument(
            name="conversationId", description="ID of the conversation/thread"
        ),
    ] = strawberry.UNSET,
) -> CreateThreadMessageMutation | None:
    kwargs = strip_unset({"content": content, "conversation_id": conversation_id})
    return _mutate_CreateThreadMessageMutation(
        CreateThreadMessageMutation, None, info, **kwargs
    )


def _mutate_ReplyToMessageMutation(payload_cls, root, info, content, parent_message_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:321

    Port of ReplyToMessageMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateThreadMutation.
    require_authenticated(info)

    @graphql_ratelimit(rate="30/m")
    def mutate(root, info, parent_message_id, content):
        ok = False
        obj = None
        message = ""

        try:
            user = info.context.user
            # ``from_global_id`` can raise a bare ``Exception`` (via
            # ``binascii.Error``) on malformed base64 — catch it so a bad
            # id surfaces through the unified IDOR-safe envelope.
            try:
                parent_pk = from_global_id(parent_message_id)[1]
            except Exception:
                return payload_cls(
                    ok=False,
                    message="You do not have permission to reply to this message",
                    obj=None,
                )

            saved, error = ConversationService.post_message(
                user, content, parent_id=parent_pk
            )
            if saved is None:
                # Hidden and missing look the same.
                error = {
                    ConversationService.MESSAGE_NOT_FOUND: (
                        "You do not have permission to reply to this message"
                    ),
                    ConversationService.NOT_FOUND: "Cannot reply in this thread",
                }.get(error, error)
                return payload_cls(ok=False, message=error, obj=None)
            ok = True
            message = "Reply posted successfully"
            obj = saved.message

        except Exception as e:
            logger.error(f"Error creating reply: {e}")
            message = "Failed to create reply"

        return payload_cls(ok=ok, message=message, obj=obj)

    return mutate(root, info, parent_message_id=parent_message_id, content=content)


def m_reply_to_message(
    info: strawberry.Info,
    content: Annotated[
        str, strawberry.argument(name="content", description="Reply content")
    ] = strawberry.UNSET,
    parent_message_id: Annotated[
        str,
        strawberry.argument(
            name="parentMessageId", description="ID of the parent message"
        ),
    ] = strawberry.UNSET,
) -> ReplyToMessageMutation | None:
    kwargs = strip_unset({"content": content, "parent_message_id": parent_message_id})
    return _mutate_ReplyToMessageMutation(ReplyToMessageMutation, None, info, **kwargs)


def _mutate_UpdateMessageMutation(payload_cls, root, info, content, message_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:514

    Port of UpdateMessageMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateThreadMutation.
    require_authenticated(info)

    @graphql_ratelimit(rate="30/m")
    def mutate(root, info, message_id, content):
        ok = False
        obj = None
        message = ""

        try:
            user = info.context.user
            message_pk = from_global_id(message_id)[1]

            saved, error = ConversationService.edit_message(user, message_pk, content)
            if saved is None:
                # Hidden, missing and someone else's look the same.
                if error == ConversationService.MESSAGE_NOT_FOUND:
                    error = "You do not have permission to edit this message"
                return payload_cls(ok=False, message=error, obj=None)
            ok = True
            message = (
                "Message updated successfully"
                if saved.mentions_linked
                else "Message updated, but some mentions may not have been recognized"
            )
            obj = saved.message

        except Exception as e:
            logger.error(f"Error updating message: {type(e).__name__}: {e}")
            message = "Failed to update message"

        return payload_cls(ok=ok, message=message, obj=obj)

    return mutate(root, info, message_id=message_id, content=content)


def m_update_message(
    info: strawberry.Info,
    content: Annotated[
        str,
        strawberry.argument(name="content", description="New content for the message"),
    ] = strawberry.UNSET,
    message_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="messageId", description="ID of the message to update"
        ),
    ] = strawberry.UNSET,
) -> UpdateMessageMutation | None:
    kwargs = strip_unset({"content": content, "message_id": message_id})
    return _mutate_UpdateMessageMutation(UpdateMessageMutation, None, info, **kwargs)


def _mutate_DeleteConversationMutation(payload_cls, root, info, conversation_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:433

    Port of DeleteConversationMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateThreadMutation.
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.WRITE_LIGHT)
    def mutate(root, info, conversation_id):
        ok = False
        message = ""

        try:
            user = info.context.user
            # ``from_global_id`` can raise a bare ``Exception`` (via
            # ``binascii.Error``) on malformed base64 — catch it so a bad
            # id surfaces through the unified IDOR-safe envelope.
            try:
                conversation_pk = from_global_id(conversation_id)[1]
            except Exception:
                return payload_cls(
                    ok=False,
                    message="You do not have permission to delete this conversation",
                )

            if not ConversationService.delete(user, Conversation, conversation_pk).ok:
                return payload_cls(
                    ok=False,
                    message="You do not have permission to delete this conversation",
                )

            ok = True
            message = "Conversation deleted successfully"

        except Exception as e:
            logger.error(f"Error deleting conversation: {e}")
            message = "Failed to delete conversation"

        return payload_cls(ok=ok, message=message)

    return mutate(root, info, conversation_id=conversation_id)


def m_delete_conversation(
    info: strawberry.Info,
    conversation_id: Annotated[
        str,
        strawberry.argument(
            name="conversationId", description="ID of the conversation to delete"
        ),
    ] = strawberry.UNSET,
) -> DeleteConversationMutation | None:
    kwargs = strip_unset({"conversation_id": conversation_id})
    return _mutate_DeleteConversationMutation(
        DeleteConversationMutation, None, info, **kwargs
    )


def _mutate_DeleteMessageMutation(payload_cls, root, info, message_id):
    """PORT: /home/user/venv-oc/lib/python3.11/site-packages/graphql_jwt/decorators.py:689

    Port of DeleteMessageMutation.mutate
    """
    # @login_required (graphql_jwt) — inlined; see _mutate_CreateThreadMutation.
    require_authenticated(info)

    @graphql_ratelimit(rate=RateLimits.WRITE_LIGHT)
    def mutate(root, info, message_id):
        ok = False
        message = ""

        try:
            user = info.context.user
            # ``from_global_id`` can raise a bare ``Exception`` (via
            # ``binascii.Error``) on malformed base64 — catch it so a bad
            # id surfaces through the unified IDOR-safe envelope.
            try:
                message_pk = from_global_id(message_id)[1]
            except Exception:
                return payload_cls(
                    ok=False,
                    message="You do not have permission to delete this message",
                )

            if not ConversationService.delete(user, ChatMessage, message_pk).ok:
                return payload_cls(
                    ok=False,
                    message="You do not have permission to delete this message",
                )

            ok = True
            message = "Message deleted successfully"

        except Exception as e:
            logger.error(f"Error deleting message: {e}")
            message = "Failed to delete message"

        return payload_cls(ok=ok, message=message)

    return mutate(root, info, message_id=message_id)


def m_delete_message(
    info: strawberry.Info,
    message_id: Annotated[
        strawberry.ID,
        strawberry.argument(
            name="messageId", description="ID of the message to delete"
        ),
    ] = strawberry.UNSET,
) -> DeleteMessageMutation | None:
    kwargs = strip_unset({"message_id": message_id})
    return _mutate_DeleteMessageMutation(DeleteMessageMutation, None, info, **kwargs)


def _mutate_SaveMessageToWorkspaceMutation(
    payload_cls, root, info, message_id, title, folder_name
):
    """Save one chat message into the caller's personal workspace.

    A chat answer is otherwise unsaved: unlike a research report it has no
    durable artifact, so the moment the conversation scrolls away the analysis
    is only findable by re-reading the thread. This files it as a markdown
    document the user owns, in their own corpus, optionally under a folder.
    """
    require_authenticated(info)

    @graphql_ratelimit(rate="30/m")
    def mutate(root, info, message_id, title, folder_name):
        # History loaded over GraphQL has relay IDs, a message streamed over the
        # agent socket has the bare key.
        result = ConversationService.save_to_workspace(
            info.context.user,
            primary_key(message_id),
            title=title,
            folder_name=folder_name,
        )
        if result.value is None:
            return payload_cls(ok=False, message=result.error, obj=None)
        document, saved_as = result.value
        return payload_cls(
            ok=True, message=f"Saved to My Documents as '{saved_as}'.", obj=document
        )

    return mutate(root, info, message_id, title, folder_name)


def m_save_message_to_workspace(
    info: strawberry.Info,
    message_id: Annotated[
        strawberry.ID,
        strawberry.argument(name="messageId", description="ID of the message to save"),
    ] = strawberry.UNSET,
    title: Annotated[
        str | None,
        strawberry.argument(
            name="title",
            description="Document title. Defaults to a title derived from the message.",
        ),
    ] = strawberry.UNSET,
    folder_name: Annotated[
        str | None,
        strawberry.argument(
            name="folderName",
            description="Optional folder in My Documents; created if it does not exist.",
        ),
    ] = strawberry.UNSET,
) -> SaveMessageToWorkspaceMutation | None:
    kwargs = strip_unset(
        {"message_id": message_id, "title": title, "folder_name": folder_name}
    )
    kwargs.setdefault("title", None)
    kwargs.setdefault("folder_name", None)
    return _mutate_SaveMessageToWorkspaceMutation(
        SaveMessageToWorkspaceMutation, None, info, **kwargs
    )


MUTATION_FIELDS = {
    "create_thread": strawberry.field(
        resolver=m_create_thread,
        name="createThread",
        description="Create a new discussion thread linked to a corpus and/or document.\n\nSupports three modes:\n- corpus_id only: Thread is linked to corpus (corpus-level discussion)\n- document_id only: Thread is linked to document (standalone document discussion)\n- both corpus_id AND document_id: Thread is linked to both (doc-in-corpus discussion)\n\nSecurity Note: Message content is stored as Markdown from TipTap editor.\nMarkdown is safer than HTML (no script injection), and mention links use\nstandard Markdown syntax [text](url) which is parsed to create database relationships.\nPart of Issue #623 - @ Mentions Feature (Extended)\nPart of Issue #677 - Document Discussions UI Enhancement",
    ),
    "create_thread_message": strawberry.field(
        resolver=m_create_thread_message,
        name="createThreadMessage",
        description="Post a new message to an existing thread.",
    ),
    "reply_to_message": strawberry.field(
        resolver=m_reply_to_message,
        name="replyToMessage",
        description="Create a nested reply to an existing message.",
    ),
    "update_message": strawberry.field(
        resolver=m_update_message,
        name="updateMessage",
        description="Update the content of an existing message.\n\nSecurity Note: Only the message creator or a moderator can edit messages.\nMention links are re-parsed when content is updated.\n\nXSS Prevention Note: The content field contains user-generated markdown text\nthat must be properly escaped when rendered in the frontend to prevent XSS\nattacks. GraphQL's GenericScalar handles JSON serialization safely, but the\nfrontend must use a markdown renderer that sanitizes HTML output.\n\nPart of Issue #686 - Mobile UI for Edit Message Modal",
    ),
    "save_message_to_workspace": strawberry.field(
        resolver=m_save_message_to_workspace,
        name="saveMessageToWorkspace",
        description="Save a chat message to the caller's personal 'My Documents' workspace as a markdown document, optionally inside a folder.",
    ),
    "delete_conversation": strawberry.field(
        resolver=m_delete_conversation,
        name="deleteConversation",
        description="Soft delete a conversation/thread.",
    ),
    "delete_message": strawberry.field(
        resolver=m_delete_message,
        name="deleteMessage",
        description="Soft delete a message.",
    ),
}
